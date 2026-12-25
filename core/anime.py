"""TV 番剧主流程 + 给 UI 的查询/操作（剧场版/OVA 在 movies.py，两者只共用 engine 底层）。

一条标准条目进来 → 按 info_hash 去重 → 用『番名对照(AnimeAlias)』定位到唯一的番
(命中即知；未命中则查一次 bgm，有对应番就复用、否则新建) → 入库种子(带 anime_id) →
由 flush_ready_downloads 按『缓冲窗口 + 优先级』对每集只下一份。
"""
import asyncio
import functools
import logging
import re
from collections import Counter
from contextvars import ContextVar
from datetime import date, datetime, timedelta
from typing import NamedTuple

from sqlalchemy.exc import DatabaseError, IntegrityError
from sqlalchemy.orm import aliased, defer
from sqlmodel import and_, func, or_, select

import config
from core import engine, health
from db import get_session
from db.dialect import ALIAS_TITLE_LEN
from db.models import Anime, AnimeTorrent, Movie, MovieTorrent, SourceGroup, AnimeAlias
from services import enrich, fetch
from services.notify import (cooldown_active as notify_cooldown_active,
                             enabled as notify_enabled, event as notify_event,
                             state as notify_state)
from services.notify import QB_DOWN_TEXT, QB_UP_TEXT
from sources.names import name_score
from sources.parse import (airing_quarter, candidate_names, extract_episode_abs, kw_match, parse_title, parse_version, quarter_of,
                           quarter_sort_key,
                           search_query_names, season_from_name, strip_season)

log = logging.getLogger("autorss")

# 串行化『选集→占位下载』，防止 worker flush 与 UI 补下并发对同一集重复放行
_download_lock = asyncio.Lock()
# 【重识别的轮次锁】(R22) 它是第五条"跨 await 持业务库整数主键"的后台线，而 R21/R22 的
# `engine.maintenance_blockers()` 只列了四条（downloading 行 / qB 同步 / 采集轮 / 剧场版扫描轮）——
# `retry_unmatched` 一条都不占：单轮最多 50 部，每部 `await enrich.resolve()`（预算 120 秒，
# 全项目最长的 await 之一），出 await 后 `enrich_anime` 用 `s.get(Anime, anime_id)` 在
# **当前 engine** 上按同一个整数主键写回。用户此刻点『切回本地 SQLite』（设置页那一节明写
# "切错了再切回来即可，数据不会丢"，正是两库主键各自独立的场景）→ 闸返回 [] → 放行 →
# 协程回到**新库**按那个 id 写回，把另一部番的身份整个改写。
# 页面上的批量『刷新资料』走 `reenrich_scope`，同一条路，所以锁加在这一层、两个入口共用。
_enrich_lock = asyncio.Lock()
# 收录集数刚到 ANIME_META_REFRESH_EPS 倍数的番 id，等延迟重识别协程顺手刷一次 bgm 资料（见 refresh_meta_due）。
# 只在内存里：重启丢了也不要紧，下一个倍数会再记上。切库后残留的 id 指向新库的另一部番也无害——
# 刷的是那部番按它自己的 bangumi_id 取来的资料。
_meta_due: set[int] = set()
_meta_tries: dict[int, int] = {}      # {番 id: 连着几次没问成 bgm}：没问成就留在 _meta_due 里下一轮再试，满 REENRICH_MAX_TRIES 次放弃

# 状态词表统一在 engine（两条线共用，见那里的定义与口径说明）。此处把本模块用到的都转出：
# 一是供 pages 沿用 anime.HAVE_STATUSES，二是让本文件内引用风格一致（全用不带前缀的名字）。
TRACKED_STATUSES = engine.TRACKED_STATUSES
HAVE_STATUSES = engine.HAVE_STATUSES
HANDLED_STATUSES = engine.HANDLED_STATUSES
DOWNLOADABLE_STATUSES = engine.DOWNLOADABLE_STATUSES
MANUAL_TERMINAL_STATUSES = engine.MANUAL_TERMINAL_STATUSES


# ==== 『该集有着落』：自动路径挑集时的唯一判据（E-73）====
# 有着落 = 已有一份（HAVE：sent/downloading/stalled，含已归档），或【该集已删】（deleted 且 ep_dropped：
# 用户删的是这一集的最后一份 = 这一集不要了）。flush / 即时同集闸 / 补下 / 批量补下 / 下载计划 /
# 锁源补 / 补齐 / 换源兜底 / 恢复订阅 / 单部作品下发 / 锁源缺集统计 全部用它，别各写一份 ——
# 前置过滤漏改一处的后果不是"多下"：页面标『将下载』，即时同集闸却把整组兄弟静默改成 skipped。
# 只删重复份的 deleted 行（ep_dropped=0）不算：留下那份以后被清回待下 / 落 error，还得能自动补回来。
# 分组键照旧是 dedup_key（歧义段带源）；只有"是不是最后一份"按粗键 (番, 集) 判（见 _is_last_copy）。
# 【用户标了『不属于本季』的行一律不算】(E-77 方案 C，foreign_season) 那是别的季的旧正片，不占本季的集号：
# 它在这里不算，上面列的十几条路径就全部跟着放行本季那一集（不用逐处再改）。标记由用户点按钮产生，唯一的例外见 _set_aside_last_season。
def _covered(t) -> bool:
    """这一行让它所在的那一集"有着落"吗（见上）。t 可以是 ORM 行，也可以是带 status/ep_dropped/foreign_season
    三列的投影 Row（列漏了会当场 AttributeError，别用 getattr 兜成 False —— 那会静默把别季行算回占位）。"""
    if t.foreign_season:
        return False
    return t.status in HAVE_STATUSES or (t.status == "deleted" and bool(t.ep_dropped))


# 同一判据的 SQL 写法（WHERE 里用）。改判据时与 _covered 一起改（含 foreign_season 那一半）。
_COVERED_SQL = and_(AnimeTorrent.foreign_season == False,   # noqa: E712
                    or_(AnimeTorrent.status.in_(HAVE_STATUSES),
                        and_(AnimeTorrent.status == "deleted", AnimeTorrent.ep_dropped == True)))  # noqa: E712


def _is_last_copy(s, t) -> bool:
    """删掉 t 之后，这一集（同番同集号，【不分源】）还剩不剩一份：不剩 → True（t 就是最后一份）。

    "一份" = status ∈ HAVE（含交付中、停滞、已归档）。【用粗键 (番, 集)，不用 dedup_key】：
    歧义段里按源判会判出更多 True，之后集号身份一变（ambiguous_range 变了、_refold 折号），
    这个 True 就盖住整集，留下的那份一死就漏。粗键判出的 True 是 dedup_key 判出的子集，只会更保守。
    【『不属于本季』的行】(E-77 C) t 本身是 → 恒 False：删一条别季的行永远不是"本季这一集不要了"；
    兄弟里的别季行也不算"还剩一份"（它不占本季的集号）。
    """
    if t.foreign_season:
        return False
    return s.exec(select(AnimeTorrent.id).where(
        AnimeTorrent.anime_id == t.anime_id, AnimeTorrent.episode == t.episode,
        AnimeTorrent.id != t.id, AnimeTorrent.foreign_season == False,   # noqa: E712
        AnimeTorrent.status.in_(HAVE_STATUSES))).first() is None


def _mark_user_deleted(s, t, drop: bool = True) -> None:
    """用户删除一行：置 deleted，并记下它是不是该集最后一份（ep_dropped）。调用方负责 commit。

    drop=False（E-81）：用户在确认框里选了"换一份 / 以后自动补"——这一集还要，只是不要这一份：不置 ep_dropped，
    并把同组被集去重压成 skipped 的兄弟放回待下（否则 skipped 永远不复活，"以后自动补"就是空话）。
    单集删走它；整部番删文件（_delete_anime_files_inner）按同一判据另写：要先整批置 deleted 再逐行判，理由见那里。修正版退旧版（_retire_old_versions）不走：那是程序删的，
    同组新版已经在盘上，不是"用户不要这一集"。"""
    t.status = "deleted"
    t.ep_dropped = drop and _is_last_copy(s, t)
    s.add(t)
    if not drop:
        _requeue_skipped_siblings(s, t)


def _requeue_skipped_siblings(s, t) -> int:
    """不置 ep_dropped 的删除之后：t 同组（dedup_key，歧义段带源）、非别季的 skipped 兄弟放回 pending，
    前提是这一组此刻没有 _covered 行（还有一份在盘上就不必补）。口径同 restore_anime。返回放回条数。
    别季的行（标了的，和 _slot_impostor 认得出的）、普通番的特别篇 / 未知集不放：前者删它与本季这一集无关，
    后者彼此不是"同一集"、后台也不自动下。"""
    if t.foreign_season:
        return 0
    a, grp = _swap_group(s, t)
    if a is None or t.episode is None or (t.episode < 0 and not engine.is_single_work(a.platform, a.total_episodes)):
        return 0
    if any(_covered(r) for r in grp):
        return 0
    n = 0
    for r in grp:
        # 占槽的别季旧集（还没标）不放回，与 _release_freed_slots 同口径：放回去 flush 可能正好挑中它，前一季的内容又占了本季这一集
        if r.status == "skipped" and not r.foreign_season and not _slot_impostor(a, r):
            r.status = "pending"
            s.add(r)
            n += 1
    return n


def _user_delete_row(torrent_id: int, drop: bool = True) -> None:
    """按 id 开一个会话走 _mark_user_deleted —— 单集删除 await 之后的三个分支用（"最后一份"按写库那一刻的库状态算）。"""
    with get_session() as s:
        t = s.get(AnimeTorrent, torrent_id)
        if t is not None:
            _mark_user_deleted(s, t, drop)
            s.commit()


def _clear_stale_dropped(s, anime_id: int) -> None:
    """集号身份变了（并番搬行 / 折号展开）之后：该番里"该集已删"的行，所在那一集若已有一份（HAVE），清掉标记。

    并番时两边各自的 True 会盖住对方同集那份；折号会把一行挪进另一集 —— 那一集明明有货，标记却说"不要了"，
    留下那份以后被清回待下 / 落 error 就再也补不回来。按粗键清，清多了只会多下。调用方负责 commit。
    标了『不属于本季』的行不碰（E-77 C）：它的标记在标记期间本来就不起作用（_covered 不算它），留着是为了
    用户撤销时原样恢复；而 _is_last_copy 对它恒 False，不跳过就会被顺手清掉。"""
    for t in s.exec(select(AnimeTorrent).where(
            AnimeTorrent.anime_id == anime_id, AnimeTorrent.status == "deleted",
            AnimeTorrent.ep_dropped == True, AnimeTorrent.foreign_season == False)):   # noqa: E712
        if not _is_last_copy(s, t):
            t.ep_dropped = False
            s.add(t)


def delete_drops_episode(torrent_id: int) -> bool:
    """页面用：现在删这一条，会不会把这一集标成"该集已删"（它是同集最后一份）。

    判据就是 _is_last_copy —— 确认框与 toast 的措辞跟真正写库的那一刻同一个口径，别在页面按已渲染的行自己数。
    【普通番的特别篇 / 未知集一律 False】(r39 F17) 粗键对 -1/-2 也成立，会把所有 SP、所有批量包当成"同一集"：
    删 SP1 时说"这一集仅剩的一份…同集其它版本不会再自动下"，可 SP2 根本不是同一集，而且它们本来就不自动下。
    单部作品不在此列：它的 -2 就是整部作品，deliver_single_works 按 any(_covered) 判，删光了确实就不再下。"""
    with get_session() as s:
        t = s.get(AnimeTorrent, torrent_id)
        if t is None:
            return False
        if t.episode is not None and t.episode < 0:
            a = s.get(Anime, t.anime_id) if t.anime_id else None
            if a is None or not engine.is_single_work(a.platform, a.total_episodes):
                return False
        return _is_last_copy(s, t)


def _anime_path_parts(a, t=None):
    """该番保存路径三要素 (季度, 文件夹名, 季号)——下载入口(带种子行 t)与显示/relocate 入口(anime_save_path)
    统一走它，消除两处回退链不一致（B2）。季度：a.quarter → t.quarter → 'unknown'；名字：bgm 日文/中文名
    → 种子解析名 → a.title → 'unknown'；季号：有 a 用 a.season，否则用 t.season。"""
    quarter = ((a.quarter if a else "") or (t.quarter if t else "")) or "unknown"
    folder = (((a.jp_name or a.display_name) if a else "")
              or (t.anime_title if t else "") or (a.title if a else "") or "unknown")
    season = a.season if a else (t.season if t else 1)
    return quarter, folder, season


def _is_auto(kind: str) -> bool:
    return kind == "auto"


def _ep_text(e, single_work: bool = False) -> str:
    """推送正文里的集号段：『第3集』『第3.5集』；特别篇/未知集用仪表盘同一套词、不套『第…集』
    （以前套了，推出来是『第特别篇集』）。single_work：番是单部作品，其 -2 按特别篇算（见 engine.is_special_ep）。"""
    if e is None:
        return "第?集"
    if engine.is_special_ep(e, single_work):
        return "特别篇"
    if e < 0:
        return "未知集"
    return f"第{int(e) if float(e).is_integer() else e}集"


def _ep_log(e):
    """日志里的集号：库里集号是 float，整数集号去掉 .0（6.0 → 6），6.5 原样。
    -1/-2 也只去 .0、不换成『特别篇/未知集』：日志行里多半不知道这部是不是单部作品
    （-2 的含义取决于它，见 engine.is_special_ep），照数字写不会说错。"""
    return int(e) if isinstance(e, float) and e.is_integer() else e


@functools.lru_cache(maxsize=1024)
def _parse_date(s):
    """把 'YYYY-MM-DD'(或 'YYYY-MM'/'YYYY') 解析成 date；解析不出返回 None。

    【带缓存】(R36 体检) `_binding_looks_wrong_rows` 对每一行种子调 `_episode_cannot_belong`，
    后者第一句就是解析这部番的 air_date —— 同一个字符串有多少条种子就 strptime 多少遍，
    仪表盘一次渲染 1636 次、约 33 ms（真库 100 番）。库里不同的 air_date 只有几十个，缓存后
    `suspect_wrong_binding` 34 → 12 ms。输入是不可变的 str，返回 date 也不可变，缓存安全。

    【装饰器只许在这一层，不许上飘】它是纯函数：唯一输入就是入参串，不读 config、不查库。
    上面任何一层（`_aired_before_start` 体内读 `config.ANIME_START_DATE`、`binding_looks_wrong` 查库）
    都不能加缓存 —— 缓存键会漏掉真实输入，改了开始使用日旧结论照旧返回，而现有用例一条都抓不到
    （核实时实测）。守卫：tests/test_perf_r36 改 ANIME_START_DATE 后 `_aired_before_start` 必须翻转。
    切库不用 cache_clear：str → date 的映射与哪个库无关。maxsize 别改成无上限的 functools.cache ——
    设置页的输入校验也走这里，长驻进程不该有无界缓存。
    """
    s = (s or "").strip()
    for fmt in ("%Y-%m-%d", "%Y-%m", "%Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def _aired_before(air_date, start) -> bool:
    """开播日是否早于【已解析的】开始日 start。start/开播日为 None → False。批量循环传入解析好的 start，免逐番重解析。"""
    aired = _parse_date(air_date)
    return bool(start and aired and aired < start)


def _aired_before_start(air_date) -> bool:
    """该番开播日是否早于『开始使用日』(config.ANIME_START_DATE)。开始日空/开播日未知 → False(不判超期)。"""
    return _aired_before(air_date, _parse_date(config.ANIME_START_DATE))


# 【离季余量】判"这条种子还可能属于所绑的那一季吗"时留的宽限。26 周＝半年。
# 迟发、补流、BD 补档、字幕组追补都在这个量级内。真库上做过灵敏度扫描：
# 余量取 8/13 周会误伤『金牌得主 第二季』（本季 9 集、种子在首播后 26 周才来，是正常补流），
# 而 26/52/104 周三档的命中集合完全相同（只剩真正绑错的那一部）——26 是这个平台的下沿，
# 不是凑出来的数。
# 【r39 复测，有意不进设置页】2026-10-29 生产副本上平台是 18~53 周（命中 #6×24、#100×9、#165×3）；
# ≤17 误伤 #87 的正常补流，≥54 时 #6 第二季的行开始漏判（104 周只剩一半）—— 上面"104 相同"已不成立。
# 放大到 ≥40 还会识不破"隔一年出续作、标题不写季号、用绝对编号"的第二季（12 集番晚 52 周，在 40 处翻转），
# 后果是并进第一季记录或判成超期忽略、一集不下。生产库只有 Re:Zero 一对系列，验证不了这一类，
# 往哪边调都只会把"看得见的待确认"换成"看不见的漏集"，所以保持常量（DECISIONS E-72）。
_OFF_SEASON_SLACK_WEEKS = 26


class _EpRow(NamedTuple):
    """`_episode_cannot_belong` / `_binding_looks_wrong_rows` 需要的最小种子行。

    判据只读 `episode` 与 `release_time` 两个属性，所以全库扫的时候按列投影成它，
    不去建整行的 ORM 实体。字段名必须与 AnimeTorrent 一致——判据是同一份代码。
    foreign_season（E-77 C）只给 `_binding_looks_wrong_rows` 剔『不属于本季』的行用；投影成 _EpRow 的调用方
    要么在 SQL 里已经滤掉了这类行（suspect_wrong_binding），要么根本不问它（_slot_impostor），所以默认 False。
    """
    episode: float | None
    release_time: object
    foreign_season: bool = False


def _episode_cannot_belong(a, item) -> bool:
    """这条种子的集号【不可能】属于 a 所绑的那一季 —— 即 bgm 多半匹配错了季。

    两个条件同时成立才算数，缺一不可：
      ① 集号超出该季总集数 —— 但**这一条单独完全不够**。真库实测：98 部有 bgm 的番里
         有 15 部（15%）满足它，其中 8 部正在正常追番下载。原因是"用全系列绝对编号"
         是字幕组的常规写法（『相反的你和我 第二季』本季 13 集、种子写 14–21），
         绑定本身是对的，集号归一交给 ep_offset 那套机制处理。只按这一条判就会把它们
         全推进『待确认』，等于把自动化关掉。
      ② 种子的发布时间已经远远超出该季的播出窗口（首播日 + 总集数周 + 半年余量）。
         一季播完很久之后不会再有新集 —— 除非我们绑错了季。

    真实案例（本项目实测）：`[百冬练习组&LoliHouse] Re:从零开始的异世界生活 … - 78`
    标题没有季标记 → season=1 → 两个候选名【一致】命中 bgm 140001『第一季』(2016-04-03，26 集)
    → 不是平票、直接绑上 → air_date 2016 早于开始使用日 → 整部番判『超期忽略』，一集不下。
    而正确答案是 633836『第四季 夺还篇』(绝对第 78 集 = 该季第 1 集)。
    这条判据抓的就是"第 78 集 > 26 集，且种子比该季首播晚了 543 周（本季跨度只有 26 周）"。

    【为什么不直接拒绝绑定】绑定本身还有用：元数据、封面、ep_offset 的学习都要它，
    而"绑错了哪一季"人来看一眼就知道。所以只降级成『待确认』等人工，不清空 bangumi_id。
    """
    ep = getattr(item, "episode", None)
    total = a.total_episodes or 0
    if not isinstance(ep, (int, float)) or ep < 1 or total <= 0:
        return False          # 特别篇(-1)/未知(-2) 不参与：先行特典本来就可能早于首播
    aired = _parse_date(a.air_date)
    rel = getattr(item, "release_time", None)
    if aired is None or rel is None:
        return False          # 判不了就不判（与本项目"宁可不判，绝不误判"的一贯口径一致）
    weeks = (rel.date() - aired).days / 7
    span = total + _OFF_SEASON_SLACK_WEEKS      # 本季窗口 + 半年余量，两侧共用同一个跨度
    if ep > total and weeks > span:
        return True                             # 条件①+②，见上
    # ③【发布得远早于本季首播】—— 与②对称的另一半，而且【不看集号】。
    # docstring 里"一季播完很久之后不会再有新集"的镜像同样成立：**一季首播之前不会有本季的集**。
    # 这一侧此前永远走不到，因为条件① `ep > total` 先把它挡死了：字幕组补发的旧季正片，
    # 集号天然落在 [1, total] 里（第一季第 3 集就写 03），于是"发布时间比所绑季首播早了两年半"
    # 这个极强的信号一次都没被看过。
    # 真库实证：anime#6『超超超超超喜欢你的100个女朋友 第三季』(bgm 首播 2026-07-05, 12 集)
    # 底下挂着 24 条 `[ANi] 超超超超超喜歡你的 100 個女朋友 - 01..24`——标题不带季标记，
    # 全是【第一季】的正片，发布时间早 134~143 周，而且已经 sent 进了第三季的目录。
    # 它们填满了 1..12 这些槽位，于是 sweep_finished 把一部才播 8 周的番判成了完结。
    # 【余量为什么用同一个 span 而不是更小的数】更小（如 4 周）能多抓一部 anime#8
    # （21 条【第一季】的种子早 3.6~19.4 周），但真库里 0.3~2.3 周早发的 7 部都是**正常**的
    # （bgm 记的是电视首播日，而流媒体/抢先场常早几天）——3.6 与 2.3 之间那道缝只有 9 部番的证据，
    # 太薄，不足以定成永久规则。收紧到几周是行为变更，记在 docs/DECISIONS.md E-34（已拍板：维持同一个 span）。
    return weeks < -span


class _AnimeWin(NamedTuple):
    """`_slot_impostor` / `_episode_cannot_belong` 要的番侧窗口：只读这两个属性（字段名与 Anime 一致）。
    巡检口径按列投影（join 一次取齐）时用它，不去建整行 Anime。"""
    total_episodes: int | None
    air_date: str | None
    ep_start: int | None = None
    ep_offset: int | None = None


def _slot_impostor(a, row) -> bool:
    """这一行【占了本季 1..T 的槽位、却不可能属于本季】—— 巡检口径（coverage / seen）里不该算它。(r39 A6)

    实际只会命中 `_episode_cannot_belong` 的条件③（发布比本季首播早 T+26 周以上）：
    真库 anime#6 第三季底下挂着第一季的 '- 01..12'，它们占满 1..12，于是第三季才播 8 集就被判下齐、
    缺的 9..12 也一声不吭（真第 9~12 集被『同集已有』挡成 skipped）。
    【超出总集数的行一律保留】条件①②（集号超界 + 发布晚于窗口）的行不在这里剔：is_finished 的
    _coverage_has_two_numberings 闸、missing_episodes 的 over 闸数的就是超界集号，剔了它们这两道闸就瞎了 ——
    下一季用绝对编号 T+1..T+k 下齐后本季会被判下齐、开了停订时停掉下一季（漏集）。
    判据只调现有的 _episode_cannot_belong，不另抄一份。"""
    ep = getattr(row, "episode", None)
    return (isinstance(ep, (int, float)) and 1 <= ep <= (a.total_episodes or 0)
            and _episode_cannot_belong(a, row))


def binding_looks_wrong(s, a) -> bool:
    """这部番的 bgm 绑定看着不对 —— 从库里【已有的种子】推，不需要手上正好有一条 item。

    两条判据，命中任一即为可疑：
      ① 有种子的集号【不可能属于所绑的那一季】（见 _episode_cannot_belong）；
      ② 所绑条目只有 1 集，却收到了多个不同的正片集号 —— 典型是被绑到了单集特典上。

    `_episode_cannot_belong(a, item)` 只用到 item 的 `episode` 与 `release_time` 两个属性，
    而 AnimeTorrent 行恰好同名，可以直接当 item 传进去。这样同一个判据就能用在
    "手上没有 item、只有一部番"的场合（批量重算超期、以后的巡检/页面提示）。

    【为什么必须有这个形态】"绑错季 → 待确认"的闸原来只装在两个【有 item】的地方
    （建番、自动升确认），而决定『超期忽略』的地方是**三处** —— 第三处
    `apply_start_date_filter()` 是批量重算，它手上一条 item 都没有。
    于是用户在设置页点一次『应用开始使用日过滤』，被降级的番就被打回『超期忽略』，
    修复等于没做。真库实测：anime#100（Re:Zero，绑成 2016 年第一季）点一次就掉回去。
    这是本轮第三次同款广度错误，所以这次把判据做成"给一部番就能算"，而不是再加第三处拷贝。
    """
    if a is None or a.bangumi_id is None:
        return False
    rows = s.exec(select(AnimeTorrent).where(AnimeTorrent.anime_id == a.id)).all()
    return _binding_looks_wrong_rows(a, rows)


def _binding_looks_wrong_rows(a, rows) -> bool:
    """`binding_looks_wrong` 的判据本体，只是种子行【已经取好了】。

    【为什么要分成两个函数】判据本身要在两种场合用：
      · 单部番（4 个闸）——手上只有一部番，顺手查一次它的种子最简单；
      · 全库扫（`suspect_wrong_binding`，挂在仪表盘上每次渲染都跑）——
        逐部番各查一次是 N+1：真库 99 部番实测 120~155ms，而它跑在
        **同步的页面构建路径**上，30 秒的定时刷新还会再来一遍。
    判据只有这一份实现，两个形态都指向它——别把判据抄第二遍（见 tests/test_single_definition.py）。
    【用户标了『不属于本季』的行不算证据】(E-77 C) 用户已经看过、说了"这批是别的季的"，绑定本身就是对的；
    再拿它们报"绑定看着不对"只会让告警永远消不掉。剔在这一处，四个调用点（单部番 / 全库扫 / 锁源兜底 /
    待确认原因回填）一起生效。
    """
    if a is None or a.bangumi_id is None:
        return False
    rows = [t for t in rows if not t.foreign_season]
    if any(_episode_cannot_belong(a, t) for t in rows):
        return True
    # 【第二条判据：单集条目收到了多集正片】bgm 上一部作品常拆成很多条目——正片、
    # 特别篇、PV、单集特典各占一条。搜名字时特典与正片同名，而 resolve 只按名字投票，
    # 于是整部番可能被绑到那条【只有 1 集】的特典上。
    # 真库实证：anime#96 绑到 664060『AKANE On My Mind〜饅頭こわい』(1 集·类型=其他)，
    # 而它的种子是「朱音落语」第 3~12 集、已下 10 集；正确答案是 576121『落语朱音』(12 集·TV)。
    # 后果不只是名字错：total_episodes=1 让完结判定永远算不对，归档目录名也是特典的名字。
    #
    # 判据要数【不同的集号】而不是种子条数：一部真的单集作品会有多个字幕组/多个版本的种子，
    # 那是正常的。全库实测：命中 1 部（就是 #96），另有 3 部真单集作品不受影响，零误报。
    eps = {t.episode for t in rows
           if isinstance(t.episode, (int, float)) and t.episode >= 1}
    return (a.total_episodes or 0) == 1 and len(eps) > 1


def apply_start_date_filter() -> int:
    """按『开始使用日』重算超期忽略。超期忽略 = (rejected=True, confirmed=False)——人工拒绝必是 confirmed=True，
    故此组合唯一表示超期忽略、可与人工决定区分。可逆、只动该动的番：
    · 超期(开播<开始日) 且 仍待确认(未确认未拒) → 判超期忽略(置 rejected，confirmed 保持 False)，不自动下；
    · 已不超期(改早开始日/未知开播日/关闭) 且 当前是超期忽略 → 释放回待确认(清 rejected)。
    人工确认(confirmed=True)、人工拒绝(rejected 且 confirmed=True) 一律不碰——改日期不会掀翻用户的手动决定。返回变更数。"""
    changed = 0
    start = _parse_date(config.ANIME_START_DATE)   # 循环外解析一次（本次调用内 config 值恒定）
    with get_session() as s:
        for a in s.exec(select(Anime)):
            out = _aired_before(a.air_date, start)
            if out and not a.rejected and not a.confirmed:      # 超期 + 待确认 → 判超期忽略
                # 【绑定看着不对的番不判超期】它的 air_date 来自一个多半绑错了的 bgm 条目
                # （绑错季时往往绑到十年前的初代），拿这个日期去判超期就是拿错误的前提做结论，
                # 而结论是"从主列表消失、永久停更"。留在『待确认』等人工看一眼。
                # 只在真要翻状态时才查种子，避免给每部番都多一次查询。
                if binding_looks_wrong(s, a):
                    continue
                a.rejected = True
                s.add(a); changed += 1
            elif not out and a.rejected and not a.confirmed:    # 不再超期 + 当前是超期忽略 → 释放回待确认
                a.rejected = False
                a.confirm_reason = "released"
                s.add(a); changed += 1
        if changed:
            s.commit()
            log.info("开始使用日过滤：%d 部番超期状态变更", changed)
    return changed


def ignore_confirmed_before_start() -> int:
    """一次性：把『开始使用日之前开播、当前已确认(追番中)』的番也转为超期忽略(rejected=True, confirmed=False)。
    供设置里手动触发——自动确认与人工确认都是 confirmed=True、无法区分，故这步须用户显式执行；执行后想留哪部再单独恢复。
    未设开始使用日则不动。返回处理数。"""
    start = _parse_date(config.ANIME_START_DATE)   # 解析一次：判空 + 循环内复用
    if not start:
        return 0
    changed = 0
    with get_session() as s:
        for a in s.exec(select(Anime).where(Anime.confirmed == True, Anime.rejected.is_not(True))):  # noqa: E712
            if _aired_before(a.air_date, start):
                # 【第五处写 rejected 的地方，同样要让路】判据与 apply_start_date_filter 逐字相同：
                # 绑定看着不对的番，它的 air_date 来自一个多半绑错了的 bgm 条目，
                # 拿这个日期去判超期就是拿错误的前提做结论，而结论是"从主列表消失、永久停更"。
                if binding_looks_wrong(s, a):
                    continue
                a.confirmed, a.rejected = False, True
                s.add(a); changed += 1
        if changed:
            s.commit()
            log.info("一次性：把 %d 部开始日前的已确认老番转为超期忽略", changed)
    return changed


def start_date_preview(sd: str) -> dict:
    """只读：按开始日 sd 预演『应用开始使用日过滤』会动哪些番，给确认框报数。

    判据必须与 apply_start_date_filter + ignore_confirmed_before_start 逐条相同（含 binding_looks_wrong 让路），
    否则确认框报的数和点下去真动的番对不上——那个框存在的意义就是让人在停掉在追番之前看清是哪几部。
    返回 {"stop": [会被停掉的在追番名], "ignored": 待确认→超期忽略 数, "released": 超期忽略→待确认 数}。
    预览与执行之间有新番入库时，数字可能差一两部。"""
    start = _parse_date(sd)
    stop, ignored, released = [], 0, 0
    with get_session() as s:
        for a in s.exec(select(Anime)):
            out = _aired_before(a.air_date, start)
            if out and not a.rejected:
                if binding_looks_wrong(s, a):
                    continue
                if a.confirmed:
                    stop.append(display_of(a))
                else:
                    ignored += 1
            elif not out and a.rejected and not a.confirmed:
                released += 1
    return {"stop": stop, "ignored": ignored, "released": released}


# 版本关键词判据统一在 sources.parse.kw_match（源组的 title_filter 与单番的 pref_keyword 共用一份，
# 免得两处一个大小写敏感、一个不敏感——用户填 1080p、标题写 1080P 时表现完全不同）。
_kw_match = kw_match


def _apply_bgm(a: Anime, info: dict | None, keep_path: bool = False) -> None:
    """把 enrich 结果写进 TV 番（engine 落库 + 按 bgm 规范名纠正季号）。

    写完还要补一次集号归一（_learn_offset_from_bgm 学偏移、_refold_absolute_episodes 折存量行）：
    回折的判据要同时有 ep_offset 和 total_episodes，而这两个值
    【谁先到不一定】——种子先带来双编号标题(学到 offset)、bgm 后到(补上 total) 是常见顺序。
    只在"学到 offset 那一刻"折一次的话，这种顺序下判据当时不成立、折不动，
    而此后再也没有第二次机会，原来的混编号问题原样存活（同一集两个键各下一份到同一目录）。
    这里是 total 落库的唯一入口，补一次正好补上另一半。判据幂等，白跑一次只是一条查询。
    """
    from sqlmodel import Session
    sess = Session.object_session(a) if a.id else None      # a 已在调用方的 session 里；用同一个折，随调用方一起提交
    old_total, old_start, old_id = a.total_episodes, a.ep_start, a.bangumi_id
    engine.apply_bgm_meta(a, info, keep_path)
    if info and "ep_start" in info and a.bangumi_id != old_id:
        a.ep_start = info["ep_start"]       # 换了条目：上一个条目的首集号不能留着（这次没问到就是空，后台再补问）
    if a.finished_at is not None and a.total_episodes != old_total:
        # 【总集数一变，"1..total 全部到手"这个结论就作废】——分割播出的番被 bgm 并成
        # 24 集、或先前少记了一集，都会走到这里。巡检的 stale 分支本来也会撤销，
        # 但那要等下一个周期；而这中间用户看到的是一个【已经知道不对】的完结徽标，
        # 且开了停订的话新集会被一直挡在门外。与合并两部番时的处理同口径（见 _merge_anime）。
        log.info("总集数 %s → %s，撤销已下齐标记：%s", old_total, a.total_episodes, display_of(a))
        a.finished_at = None
    # 季号以 bgm 规范名为准：ANi 罗马音标题常写 "Season 3" 本地解析不到而回 1，
    # 而 bgm 规范名带『第三季』，能纠正（名字没季标记则保留本地解析值）。
    sn = season_from_name(a.display_name) or season_from_name(a.jp_name)
    if sn:
        a.season = sn
    _learn_offset_from_bgm(sess, a, old_start)
    if sess is not None:
        if a.ep_offset and a.total_episodes:
            _refold_absolute_episodes(sess, a)
        _set_aside_last_season(sess, a)     # 是不是"上一季的"跟着绑定走：换了条目、改了集数就重新认


def _learn_offset_from_bgm(s, a, old_start: int | None) -> None:
    """用 bgm 的本季首集号定集号偏移：O = ep_start − 1。只在 O ≥ T（两套编号的取值域不相交，见 _foldable）时采用。

    以前偏移只有标题里的双编号写法一个来源，真库 1621 条种子只命中 5 条；分割两季的番于是两套编号各下一份、
    判不了下齐、锁源缺集配不上对，只能从发布时间里猜（_best_offset）。bgm 每部续作都记着自己从第几集起，
    2026-12 生产库里能由发布时间推出偏移的 5 部（#27/#104/#121/#132/#140）与它逐部一致。
    O < T 的不采用：那会造出歧义段、改成每个组各下一份（见 ambiguous_range）；这种番按原号记账，见 _abs_off。
    已从标题学到的不覆盖。换绑到另一个条目、或者 bgm 补记了集数变得折不动（O < T）时，由 bgm 首集号来的那个偏移先撤掉
    （存量行展开回原号）再重定 —— 留着的话 _abs_off 不认，缺集不报、还误报编号打架。后一种只在没有组用季内号时撤：
    有的话第 13 集是哪一集说不清（全系列号的是本季第 1 集），得留着走歧义段按组去重，撤了真终集会被挡掉。"""
    if a.ep_offset and old_start and a.ep_offset == old_start - 1 and (a.ep_start != old_start or (
            a.ep_offset < (a.total_episodes or 0) and not _has_season_numbers(s, a))):
        if s is not None:
            _unfold_episodes(s, a)
        a.ep_offset = None
    o = (a.ep_start or 1) - 1
    if a.ep_offset is None and a.total_episodes and o >= a.total_episodes:
        a.ep_offset = o
        log.info("集号偏移：%s → offset=%d（bgm 记本季从第 %d 集起、共 %d 集）",
                 display_of(a), o, a.ep_start, a.total_episodes)


def _has_season_numbers(s, a) -> bool:
    """本季的种子里有没有写季内号的：标题里两个号都写了，或者号不超过前几季的集数。"""
    return s is not None and any(extract_episode_abs(r) or 1 <= _orig_episode(r) <= a.ep_offset for r in s.exec(
        select(AnimeTorrent.raw_title).where(AnimeTorrent.anime_id == a.id, AnimeTorrent.foreign_season.is_not(True))))


def _abs_off(a) -> int:
    """【接着上一季编号、又折不动】的番，前面有几集：0 < O < T（O＝bgm 首集号 − 1）。其余一律 0。

    这种番库里存的就是原号，正片范围是 O+1..O+T 而不是 1..T（真库：JOJO 第二部分 2..12，相反的你和我 第二季 13..25）。
    O ≥ T 的已经折成 1..T，用不着它；从标题学到过偏移的走歧义段那一套，也不用它。"""
    o = (getattr(a, "ep_start", None) or 1) - 1
    return o if 0 < o < (a.total_episodes or 0) and not a.ep_offset else 0


def last_ep(a) -> int:
    """本季正片集号的上界：超过它的才算"超出 bgm 记载"。平常就是总集数，接着上一季编号的番是 O+T。"""
    return (a.total_episodes or 0) + _abs_off(a)


def _run_end(a) -> int:
    """字幕组沿着编号往下数时，本季最后一集在标题里写的号：折成季内号的番是 O+T，其余同 last_ep。"""
    return a.ep_offset + a.total_episodes if _foldable(a) else last_ep(a)


def _top_priority() -> int:
    """当前启用源组里的最高优先级（『最高优先级即时下载』的判据）。"""
    with get_session() as s:
        vals = [g.priority or 0 for g in s.exec(
            select(SourceGroup).where(SourceGroup.enabled == True))]  # noqa: E712
    return max(vals) if vals else 0


# ---------------- 管线 ----------------

# 【本轮 bgm 熔断】bgm 连接被吞（被墙/挂死）时 enrich.resolve 每部都要等满整体预算（120s），
# 季初几十部新番 → 一轮拖一两小时，下载放行与外部心跳全被堵在后面。
# 连续 BGM_ROUND_BREAKER 部都因"没问成"没识别成，本轮剩下的新番就不再去问，走与识别失败
# 完全相同的路径（进『待识别』、种子照常入库），由 retry_unmatched 在后台按退避重来。
# 状态只活在一轮里：poll_once 开头 bgm_round_start() 重置；没开轮的调用方（默认 None）不熔断。
# 用 ContextVar 而不是模块变量：与 enrich 的失败记账同理，别的协程的调用不该吃到采集轮的熔断。
_bgm_round: ContextVar[dict | None] = ContextVar("autorss_bgm_round", default=None)


def bgm_round_start() -> None:
    """采集轮开头调：清零本轮的连续失败计数与跳过数。"""
    _bgm_round.set({"streak": 0, "skipped": 0})


def bgm_round_end() -> None:
    """采集轮正常跑完时调：本轮有跳过的就记一行。"""
    st = _bgm_round.get()
    if st and st["skipped"]:
        log.warning("本轮 bgm 连不上，剩下 %d 部跳过识别（进『待识别』，后台重试）", st["skipped"])


async def _resolve_anime(item) -> int:
    """把一条种子映射到唯一的 Anime，返回 anime_id。

    ① 番名对照命中 → 直接返回（不查 bgm）；
    ② 未命中 → 富集拿 bgm_id：有对应番则复用，否则新建；无论如何登记一条对照。
    """
    with get_session() as s:
        alias = s.exec(select(AnimeAlias).where(
            AnimeAlias.title == alias_key(item.anime_title),
            AnimeAlias.season == item.season)).first()
        if alias is not None:
            return alias.anime_id

    # 未命中：富集定身份（尽力而为，拿不到就当独立新番）
    rnd = _bgm_round.get()
    th = config.BGM_ROUND_BREAKER
    if rnd is not None and th > 0 and rnd["streak"] >= th:
        rnd["skipped"] += 1
        info = None
    else:
        before = (enrich.net_failures(), enrich.budget_timeouts())
        info = await enrich.resolve(item.search_names, item.release_time, item.episode, item.info_hash)
        if rnd is not None:
            # 只有"没识别成且这次确实没问成 bgm"才累计；查无 / 识别成都说明 bgm 通着，清零
            unreached = info is None and (enrich.net_failures(), enrich.budget_timeouts()) != before
            rnd["streak"] = rnd["streak"] + 1 if unreached else 0

    with get_session() as s:
        alias = s.exec(select(AnimeAlias).where(  # 重入保护：再查一次
            AnimeAlias.title == alias_key(item.anime_title),
            AnimeAlias.season == item.season)).first()
        if alias is not None:
            return alias.anime_id

        bgm_id = info.get("bangumi_id") if info else None
        anime = None
        misfit = None
        if bgm_id is not None:
            anime = s.exec(select(Anime).where(Anime.bangumi_id == bgm_id)).first()
            # 【复用已有的番之前，同样问一句"这一集可能属于它吗"】(r38) 这道检查以前只在下面新建番的那一支里，
            # 而按 bgm 命中已有记录时直接复用并登记别名 —— Re:Zero 第四季的『- 85』搜到第一季的 140001、库里正好有
            # 绑 140001 的第一季记录（超期忽略），就被并了进去，此后这个组的每一集都落在那里、一集都不下。
            # 不并进去：另建一条『待确认·疑似绑错季』（不带 bgm），等人工绑定；也不让后台自动重试再把它绑回去。
            if anime is not None and _episode_cannot_belong(anime, item):
                misfit = anime
                anime, info, bgm_id = None, None, None
        if anime is None:
            # 未匹配到 bgm 的番，即使来自自动源也不自动确认/下载——进『待识别』等人工绑定
            auto = _is_auto(item.policy) and bgm_id is not None
            anime = Anime(
                title=item.anime_title, season=item.season, quarter=item.quarter,
                confirmed=auto,
                confirm_reason=(None if auto else "unmatched" if _is_auto(item.policy) else "review"),
            )
            _apply_bgm(anime, info)   # 落 air_date 等 bgm 字段（下面判超期要用）
            # 【匹配到了错误的季 → 留给人工，别让它掉进任何一个自动结论】
            # 这一支必须排在超期判定【前面】并且互斥：绑错季时 air_date 往往是十年前的初代
            # （Re:Zero 绑成 2016 年的第一季），超期判定会二话不说把它打成『超期忽略』——
            # 一部正在更新的番就此静默停更，而界面上它和用户手动拒绝的番长得一模一样。
            # 判据见 _episode_cannot_belong：要"集号超出本季"【且】"发布时间远超本季窗口"，
            # 单看前者会误伤 15% 的正常番（它们只是用了全系列绝对编号）。
            if _episode_cannot_belong(anime, item):
                anime.confirmed, anime.rejected = False, False   # → 『待确认』，等人工看一眼
                anime.confirm_reason = "wrong_season"
                log.warning("bgm 可能匹配到了错误的季，留待人工确认：%s（绑到 bgm %s『%s』"
                            "首播 %s 共 %s 集，而本条是第 %s 集、发布于 %s）",
                            item.anime_title, anime.bangumi_id, anime.display_name or anime.title,
                            anime.air_date, anime.total_episodes, _ep_log(item.episode),
                            item.release_time.date() if item.release_time else "?")
            elif _aired_before_start(anime.air_date):
                anime.confirmed, anime.rejected = False, True   # 早于开始使用日 → 超期忽略，不自动下（种子照常入库）
            elif auto and _movie_like(s, anime, item.info_hash):
                # 混进番剧表的剧场版：剧场版逐版本人工点下，别自动追，放进待确认等人看（理由见 _movie_like）
                anime.confirmed, anime.rejected = False, False
                anime.confirm_reason = "movie"
                log.info("像是剧场版（%s），不自动追、留待确认：%s", anime.platform or "剧场版表里也有",
                         item.anime_title)
            if misfit is not None:
                anime.confirmed, anime.rejected = False, False
                anime.confirm_reason = "wrong_season"
                anime.enrich_tries = max(1, config.REENRICH_MAX_TRIES)   # 别让后台重试再把它绑回那个错的条目
                log.warning("bgm 指向已有的『%s』(#%s，共 %s 集、首播 %s)，但这一条（第 %s 集、发布于 %s）不可能属于它："
                            "另建一条待确认，等人工绑定：%s", display_of(misfit), misfit.id, misfit.total_episodes,
                            misfit.air_date, _ep_log(item.episode),
                            item.release_time.date() if item.release_time else "?", item.anime_title)
            s.add(anime)
            s.commit()          # Anime 无唯一约束，(title,季) 的去重由 AnimeAlias 负责，此处不会撞约束
            s.refresh(anime)
        # 登记番名对照（并发/竞态下可能已存在则忽略）
        akey = alias_key(item.anime_title)
        if not s.exec(select(AnimeAlias).where(
                AnimeAlias.title == akey, AnimeAlias.season == item.season)).first():
            s.add(AnimeAlias(title=akey, season=item.season, anime_id=anime.id))
            try:
                s.commit()
            except DatabaseError:
                # 捕获 DatabaseError 而不只是 IntegrityError（并发下已存在）：MySQL 侧
                # anime_alias.title 是 VARCHAR(191)，超长番名（畸形标题解析出来的）写进去抛的是
                # DataError。只接 IntegrityError 的话它会一路逃到 poll_once 的 per-item except，
                # 该条目每轮复报一次『处理失败』且永远入不了库（SQLite 上不会，只在 MySQL 上）。
                # 对照登记失败不致命：番已经建好了，下次同名条目再试一次即可。
                s.rollback()
                log.warning("番名对照登记失败（跳过，不影响入库）：%s 第%s季", akey[:60], item.season)
        return anime.id


def rekey_aliases() -> int:
    """给存量别名补上按【当前】strip_season 算出来的新键，返回新增行数。启动时跑，幂等。(E-39)

    别名表存的是"某组解析出的 (标题, 季) → 番"。解析规则变了（E-39 开始剥英文/裸 S 季标记），
    新来的种子算出的键与库里存量键对不上 → alias miss → 走一次 bgm；**万一那一刻 bgm 不通，
    `_resolve_anime` 会新建一条 Anime，番就临时裂成两条**（E-35 那个形状）。所以规则一变，
    就把存量键按新规则再算一遍、缺的补上 —— 旧键留着不删（老标题形态的种子还会来）。

    【不用标记位、每次启动都跑】它按数据本身判（"新键在不在"），跑几遍结果一样；
    168 行的表扫一遍不到一毫秒。R26/R27 那三个带作用域的标记位踩的坑，这里一个都碰不到。
    """
    n = 0
    with get_session() as s:
        rows = list(s.exec(select(AnimeAlias)))
        have = {(r.title, r.season) for r in rows}
        for r in rows:
            new = alias_key(strip_season(r.title))
            if not new or new == r.title or (new, r.season) in have:
                continue
            s.add(AnimeAlias(title=new, season=r.season, anime_id=r.anime_id))
            have.add((new, r.season))
            n += 1
        if n:
            s.commit()
    if n:
        log.info("别名表按新的季标记规则补了 %d 个键（旧键保留）", n)
    return n


_SXXE4_RE = re.compile(r"S\d{1,2}E(\d{4})(?!\d)", re.I)


def repair_truncated_episodes() -> int:
    """把早年解析器截断成前 3 位的四位集号改回来（S01E1174 存成了 117），返回改了几行。启动时跑，幂等。(r37 #4)

    E-23 修好了解析，但存量回填只在当时的测试库上做过。真库航海王 4 条（S01E1174~1177）至今都存着 117：
    一确认，这 4 集共用去重键 (番, 117)，只会下其中一集、另外 3 集永远收不到。
    只改同时满足三条的行：还没下（DOWNLOADABLE 或 skipped —— 下过的连同盘上文件一起，不碰）；
    标题是 SxxE+4 位；存的集号恰好等于那 4 位的前 3 位、而现在的解析给的正是那 4 位。
    不用标记位：判据看数据本身，修过的行第二遍就不满足了。"""
    n = 0
    with get_session() as s:
        rows = list(s.exec(select(AnimeTorrent).where(
            AnimeTorrent.status.in_(tuple(DOWNLOADABLE_STATUSES) + ("skipped",)),
            AnimeTorrent.episode >= 100, AnimeTorrent.episode < 1000)))
        for t in rows:
            if t.episode_manual:
                continue   # 用户亲手改过集号（r39 I10）：人工值优先，自动修复一律不碰
            m = _SXXE4_RE.search(t.raw_title or "")
            if not m or float(t.episode) != float(int(m.group(1)[:3])):
                continue
            ep = parse_title(t.raw_title)[3]
            if ep != int(m.group(1)):
                continue
            log.info("修正截断的集号：#%s %s 第%s集 → 第%s集", t.id, t.anime_title, int(t.episode), ep)
            t.episode = float(ep)
            if t.status == "skipped":      # 当初是被"同集已有一份"挡下的 —— 那一份其实是别的集，放回待下
                t.status = "pending"
            s.add(t)
            n += 1
        if n:
            s.commit()
    return n


def alias_key(title: str) -> str:
    """番名对照的键：按 anime_alias.title 的列长截断。**查询侧与插入侧必须都用它。**

    【为什么必须截断，而且两侧口径要一致】MySQL 上这一列是 VARCHAR(191)：
      · 插入侧：超长番名在 STRICT_TRANS_TABLES 下【报错】（DataError），别名根本存不进去；
      · 查询侧：拿一个 250 字符的参数去比 VARCHAR(191) 里的值，【永远不可能相等】。
    两者叠加就是一条静默的死路：每来一条该番的种子 → 对照查不到 → 当成新番建一部 →
    别名又插不进去 → 下一条重复一遍。在真实 MySQL 上实测：4 条种子建出 4 部重复番、0 条别名，
    而日志里只有一行"番名对照登记失败（不影响入库）"，看不出它其实每轮都在增番。
    SQLite 上没有这个上限，但两边【一律截断】才能保证同一个库在迁移前后行为一致。

    191 字符对真实番名绰绰有余（生产库实测最长 39）；会超的都是解析畸形标题得到的垃圾串，
    截断之后它们至少能稳定地对应到同一部番，而不是每条种子各建一部。
    """
    return (title or "")[:ALIAS_TITLE_LEN]


# 制作公司/发行方前缀：`Animatica「番名」`。ANi 的部分标题带这一层，别的源不带，
# 于是同一部番在别名表里多出一个键。只在【比对】时剥，不改番名本身（见 canonical_alias）。
# 【规则收得很紧，且量过】要求整个名字就是「拉丁前缀 + 「…」」这一个形状：
# 真库 169 个番名里含方头/直角括号的只有 2 个，这条规则精确命中该命中的那一个，
# 而 `『你们先走我断后』，于是10年后我成为了传说`（括号在最前但后面还有正文）不受影响。
# 本项目在 `【我推的孩子】` 这类"番名自带括号"上踩过一次坑，所以宁可窄。
_STUDIO_PREFIX_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9\s.\-]{0,20}「([^」]+)」\s*$")


def canonical_alias(title: str) -> str:
    """把别名键再归一一步，【只用于"这两条是不是同一部番"的比对】，不写库。

    比 alias_key 更激进：剥掉制作公司前缀。不拿它当存储键，是因为归一得越狠、
    把两部【不同】的番并到一起的风险越大——而存储键一旦并错，种子就会挂到错的番上，
    不可逆；比对错了只是多提示一次，用户看一眼就否掉。
    """
    t = (title or "").strip()
    m = _STUDIO_PREFIX_RE.match(t)
    return (m.group(1) if m else t).strip()


@functools.lru_cache(maxsize=16384)
def _title_names(raw: str) -> tuple:
    return tuple(candidate_names(raw or ""))


def _alike(ours, theirs) -> bool:
    """两组名字像不像同一部作品（下限是设置项『番名相似度下限』，0＝不核对、一律算像）。"""
    return config.BGM_NAME_MATCH <= 0 or name_score(ours, theirs) * 100 >= config.BGM_NAME_MATCH


def suspect_mixed_works() -> list[dict]:
    """收着另一部作品的番：有的番名和所绑 bgm 条目（中文名、原名、别名）对得上，有的怎么都对不上。(R45)

    【为什么要有】识别时的核对（enrich._resolve_inner）只管第一次遇到的番名；登记过的对照直接命中、再也不问。
    老版本绑错的留在库里，本番跟它同集号的集被当成"已有别的版本"跳过，界面上没有任何迹象：
    真库 #123『朱色假面』收着『假面骑士MY-TH』，第 2~8 集一集没下，是翻日志才发现的。
    【判据】番名连同它种子标题里的各种写法一起比；对不上的，再看和本番里对得上的番名像不像（同一部的另一种译名，
    靠标题里的罗马音连得上）。一个对得上的都没有就不报：那是整部的译名差得远，不是混进来的。
    2026-12 生产副本 165 部番、258 个番名：报 3 部，正是 #123 / #135 / #146，没有误报。
    只报不改：拆不拆由人点（split_anime）。同系列的不同作品名字本来就像，这里认不出。"""
    if config.BGM_NAME_MATCH <= 0:
        return []
    with get_session() as s:
        shows = {a.id: a for a in s.exec(select(Anime).where(Anime.bangumi_id.is_not(None), Anime.aka.is_not(None)))}
        # 每个（番名、季、组）取一条标题做样本：同一个组各集的写法一样，全表几千条标题逐条拆名字太慢
        names: dict = {}
        for aid, title, season, raw in s.exec(
                select(AnimeTorrent.anime_id, AnimeTorrent.anime_title, AnimeTorrent.season,
                       func.max(AnimeTorrent.raw_title))
                .group_by(AnimeTorrent.anime_id, AnimeTorrent.anime_title, AnimeTorrent.season, AnimeTorrent.source)):
            if aid in shows:
                names.setdefault(aid, {}).setdefault((alias_key(title), season), {title}).update(_title_names(raw))
        out = []
        for aid, by_key in names.items():
            if len(by_key) < 2:
                continue
            known, rest = shows[aid].aka.split("\n"), dict(by_key)
            while hit := [k for k, ns in rest.items() if _alike(ns, known)]:
                for k in hit:
                    known = [*known, *rest.pop(k)]
            if not rest or len(rest) == len(by_key):
                continue
            rows = list(s.exec(select(AnimeTorrent).where(AnimeTorrent.anime_id == aid)))
            theirs = [t for t in rows if _name_key(t) in rest]
            mine = [t for t in rows if _name_key(t) not in rest and t.episode is not None and t.episode >= 1]
            # 本番有这一集的种子、一份都没着落，而让那一集算"有着落"的是它们的：就是被占了位置（停在待下还是跳过都一样）
            held = {t.episode for t in theirs if _covered(t)} - {t.episode for t in mine if _covered(t)}
            out.append({"id": aid, "name": display_of(shows[aid]), "born": shows[aid].created_at,
                        "ignored": bool(shows[aid].rejected), "keys": sorted(rest), "torrents": len(theirs),
                        "groups": sorted({t.source for t in theirs if t.source}),
                        "eps": sorted({t.episode for t in theirs if t.episode is not None and t.episode >= 1}),
                        "lost": sorted({t.episode for t in mine} & held)})
    return sorted(out, key=lambda d: d["id"])


def suspect_wrong_binding() -> list[dict]:
    """绑定看着不对、**却还在追番中**的番（只读，不改任何东西）。(R26)

    【为什么现有的闸看不到它】`binding_looks_wrong` 全项目有 4 个调用点，
    但它们**全是"不让番【进入】追番中"的闸**（建番、自动升确认、批量重算超期、合并前）——
    没有任何一处对【已经 confirmed 的番】重算，三条巡检也都不看它，页面上一次都没引用过。
    于是一部**先被确认、之后才收到矛盾种子**的番会永久停在错状态。

    真库实证：anime#6『超超超超超喜欢你的100个女朋友 第三季』(bgm 598058, season=3,
    total_episodes=12) 的 `binding_looks_wrong` 返回 True，`_episode_cannot_belong`
    逐条命中它 **24 条**种子（发布时间比本季首播早 130 多周，是第一季的正片），
    而它 `confirmed=True / rejected=False` —— 仍然挂在"追番中"。

    **只报不改**：自动改状态的代价太大（confirmed=False 会让整部番掉出 subscribed_where、
    停掉自动下载），而判据本身有 bgm 数据质量的残留风险。与 `suspect_duplicate_anime`
    同一个位置、同一种处理方式：报到仪表盘，用户去详情页重绑或删掉那批种子。
    """
    out = []
    with get_session() as s:
        animes = list(s.exec(select(Anime).where(
            Anime.confirmed == True, Anime.rejected.is_not(True),            # noqa: E712
            Anime.bangumi_id.is_not(None))))
        if not animes:
            return out
        # 【一次取齐，不逐部番查】原来的写法是 N+1（而且是 2N+：判据里查一次、
        # 取 bad 明细又查一次），99 部番实测 120~155ms —— 而这个函数挂在仪表盘的
        # **同步构建路径**上，每次渲染 + 每 30 秒的定时刷新各跑一遍，直接冻事件循环。
        # 判据只用到 episode / release_time 两列，所以按列投影、不建 ORM 实体：
        # 19k 条种子的库上，这个差别是"几万个对象"和"几万个元组"。
        # 不加 anime_id IN (...) 过滤是有意的：番数上千时 IN 会撞 SQLite 的 999 变量上限，
        # 而这里本来就要扫全表，交给下面的 `if aid in wanted` 在 Python 侧筛更稳。
        wanted = {a.id for a in animes}
        by_anime: dict = {}
        # 『不属于本季』的行（E-77 C）在 SQL 里就滤掉：判据（_binding_looks_wrong_rows）本来就不认它，
        # 下面的 bad / trigger_eps 也不该再数它 —— 用户标完，这条告警就该自然消失。
        for aid, ep, rel in s.exec(select(AnimeTorrent.anime_id, AnimeTorrent.episode,
                                          AnimeTorrent.release_time).where(
                AnimeTorrent.foreign_season == False)):   # noqa: E712
            if aid in wanted:
                by_anime.setdefault(aid, []).append(_EpRow(ep, rel))
        for a in animes:
            rows = by_anime.get(a.id, ())
            if not _binding_looks_wrong_rows(a, rows):
                continue
            bad = [t for t in rows if _episode_cannot_belong(a, t)]
            _pos = {int(t.episode) for t in rows
                    if isinstance(t.episode, (int, float)) and t.episode >= 1}
            _bad_eps = {int(t.episode) for t in bad
                        if isinstance(t.episode, (int, float)) and t.episode >= 1}
            # 【trigger_eps 要把两条判据都覆盖】`_binding_looks_wrong_rows` 命中的可能是
            # ① 集号不可能属于这一季，也可能是 ② total_episodes==1 却收到多个正片集号。
            # 判据②命中时 bad 恒为空 —— 只拿坏集号当已读指纹的话，那一整类的指纹里
            # 没有任何随事实变化的量，读过一次就**永远不会复活**（core/alerts 的指纹靠它）。
            _trigger = set(_bad_eps)
            if (a.total_episodes or 0) == 1 and len(_pos) > 1:
                _trigger |= _pos
            out.append({"id": a.id, "name": display_of(a), "bgm": a.bangumi_id,
                        "season": a.season, "total": a.total_episodes,
                        "bad": len(bad), "born": a.created_at, "trigger_eps": _trigger,
                        "eps": sorted(_bad_eps)[:8]})
    return out


def _movie_like(s, a, extra_hash: str | None = None) -> bool:
    """这条番剧记录像不像一部【混进番剧表的剧场版】：bgm 说它是剧场版、同一个 bgm 在剧场版表里也有一条、
    或它的种子（含正要入库的 extra_hash）剧场版表也收了。

    剧场版是"逐版本人工点下"的（见 config.ANIME_START_DATE 那条产品决定）。像剧场版的番不自动追，
    放进『待确认·像是剧场版』让人决定 —— 不是静默跳过：要在番剧表里下就点确认（单部作品会自动挑一份），
    想放剧场版目录就去剧场版页下。后两种判据还是 E-52 那个形状（两张表各交付同一个 hash）。"""
    if (a.platform or "") == "剧场版":
        return True
    if a.bangumi_id is not None and s.exec(
            select(Movie.id).where(Movie.bangumi_id == a.bangumi_id)).first() is not None:
        return True
    hashes = [extra_hash] if extra_hash else []
    if a.id is not None:
        hashes += list(s.exec(select(AnimeTorrent.info_hash).where(AnimeTorrent.anime_id == a.id)))
    return bool(hashes) and s.exec(
        select(MovieTorrent.id).where(MovieTorrent.info_hash.in_(hashes))).first() is not None


def movie_twin(anime_id: int) -> dict | None:
    """这部番在剧场版表里的"同体"：共用种子（info_hash 跨表相交）或同一个 bgm subject 的 Movie，以及共用的种子数。(E-52 的闸用)

    `suspect_movie_as_anime` 是仪表盘的全表巡检（只报不改）；这里是**按钮级**的一问：
    『确认下载』『恢复订阅』『继续订阅』落下去之前先看这一部（pages/anime_detail.subscribe_gated）。返回 {"m", "m_name", "shared"} 或 None（没有同体）。
    shared 按 info_hash 跨表相交数（两张种子表各自唯一、跨表没有约束，见 E-52）。
    """
    with get_session() as s:
        a = s.get(Anime, anime_id)
        if a is None:
            return None
        mine = {h for h in s.exec(select(AnimeTorrent.info_hash).where(AnimeTorrent.anime_id == anime_id))}
        # 【先按种子相交找，再按 bgm 找】(R34 对抗审计) E-52 自己写的病因是"番剧侧对剧场版标题更宽松"——
        # 那正是番剧侧绑错到 TV 条目、两边 bgm **不同**的形状；只看 bgm 的话同 hash 照样静默交付第二份。
        # 同一个 hash 落在两张表里，本身就是最硬的"同体"证据。
        m = None
        if mine:
            mt = s.exec(select(MovieTorrent).where(MovieTorrent.info_hash.in_(mine))).first()
            if mt is not None:
                m = s.get(Movie, mt.movie_id)
        if m is None and a.bangumi_id is not None:
            m = s.exec(select(Movie).where(Movie.bangumi_id == a.bangumi_id)).first()
        if m is None:
            return None
        theirs = {h for h in s.exec(select(MovieTorrent.info_hash).where(MovieTorrent.movie_id == m.id))}
        return {"m": m.id, "m_name": m.display_name or m.title, "shared": len(mine & theirs)}


def suspect_movie_as_anime() -> list[dict]:
    """同一个 bgm subject **同时**是一部番和一部剧场版（只读，不改任何东西）。(R30)

    【怎么发现的】拿真库反查不变量时发现 `info_hash` 在两张种子表里各出现一次
    —— 而两张表各自有唯一约束、**跨表没有**。顺着查到根因：
    同一条 bgm subject 在 `Anime` 与 `Movie` 里各有一行，同一条种子被两边都收了。

    真库实证（正好 2 对，且恰好就是 anime 表里仅有的两条 `platform='剧场版'`）：
      anime#71『剧场版 暗杀教室 大家的时间』(bgm 583746) ↔ movie#20
      anime#91『剧场版 鬼灭之刃 无限城篇 第一章 猗窝座再袭』(bgm 501958) ↔ movie#69

    【为什么现有的三条检测都看不到它】
      · `_merge_anime` 只按 `Anime.bangumi_id` 相同合并 —— 对面那条在**另一张表**里；
      · `suspect_duplicate_anime` 比的是 `AnimeAlias` 的交集，剧场版根本没有别名表；
      · `platform_spec` 只是把 bgm 判定的类型标出来（紫标），不比对两张表。

    【今天不会出事，但一点就出事】这两条 anime 现在都是"超期忽略"（rejected=1, confirmed=0），
    不在 `subscribed_where()` 里、不会自动下。可用户在『已忽略』页点一下『恢复订阅』，
    两边就会各自交付**同一个 info_hash**：qB 对已存在的 hash 返回失败，
    `add_to_qb` 的幂等兜底查到"它确实在 qB 里"于是判成功 ——
    于是**两条记录都说自己已交付，而文件只落在其中一个目录**，另一条指向一个空目录。

    **只报不改**：程序判不出该留哪一条（剧场版那条通常才是对的，但番剧那条底下可能已经下过东西）。
    与其他 `suspect_*` 同一个位置、同一种处理：报到仪表盘，用户自己决定删哪条。
    """
    out = []
    with get_session() as s:
        movies = {m.bangumi_id: m for m in s.exec(
            select(Movie).where(Movie.bangumi_id.is_not(None)))}
        if not movies:
            return out
        for a in s.exec(select(Anime).where(Anime.bangumi_id.is_not(None))):
            m = movies.get(a.bangumi_id)
            if m is None:
                continue
            out.append({
                "a": a.id, "a_name": display_of(a), "bgm": a.bangumi_id,
                "a_state": ("追番中" if (a.confirmed and not a.rejected)
                            else "已忽略" if (a.confirmed and a.rejected)
                            else "超期忽略/待确认"),
                # 原始位与出生时刻给 core/alerts 的已读指纹用（理由同 suspect_duplicate_anime）
                "a_confirmed": bool(a.confirmed), "a_rejected": bool(a.rejected),
                "a_born": a.created_at, "m_born": m.created_at,
                "m": m.id, "m_name": m.display_name or m.title,
                "an": len(s.exec(select(AnimeTorrent.id).where(
                    AnimeTorrent.anime_id == a.id)).all()),
                "mn": len(s.exec(select(MovieTorrent.id).where(
                    MovieTorrent.movie_id == m.id)).all()),
            })
    return out


def suspect_duplicate_anime() -> list[dict]:
    """疑似"同一部番被拆成了两条记录"的配对（只读，不改任何东西）。

    【为什么现有的守卫看不到它】全项目"一部番不该有两条记录"的判据只有一种形态：
    `Anime.bangumi_id 相同 → _merge_anime`。而分裂的真实成因往往是【两条绑到了不同的
    bgm subject】——那时守卫恒不成立，界面上也没有任何提示。

    真库实证：anime#60『北斗神拳 拳王军杂兵们的挽歌 第二季』(bgm 637339) 与
    anime#86『北斗神拳 -FIST OF THE NORTH STAR-』(bgm 454438，2026-04 的另一部重制)。
    ANi 的标题带 `Animatica「…」` 前缀、别的源不带，于是产生了第三个别名键，
    第三个键没命中任何已有别名 → 新建一部 → 它绑到了别的 subject → 被判超期忽略，
    挂在它下面的 5 集（第 16~20 集）**永远不会被下**。

    【只报不合】绑到不同 subject 的两条，程序判不出哪条是对的；自动合并会删行且不可逆，
    而 `_merge_movie` 那边已经因为"两边都下过就拒绝"付过一次学费。这里只把配对交给用户，
    合并走详情页现成的绑定回显（bind_preview / confirm_bind_merge）。

    判据：两条番的别名（连同季号）在 canonical_alias 归一后有交集；bgm 绑定相同、不同、两边都没绑的都报
    （同 bgm 的为什么也要报，见下面循环里 E-18 那段注释）。
    """
    by_key: dict = {}        # {(归一后的标题, 季号): {番 id}}：只对同一键下的番配对，不必两两求交集
    with get_session() as s:
        for aid, title, season in s.exec(select(AnimeAlias.anime_id, AnimeAlias.title, AnimeAlias.season)):
            # 【必须带上 season】别名表的唯一键就是 (title, season)，季号被剥进单独一列正是这张表的设计。
            # 只按标题求交集的话，同名不同季的两条会被报成"多半是同一部番"——而横幅给的指引是
            # "把错的那条改绑成对的 bgm，身份守卫会自动合并"，用户照做就是 _merge_anime 删掉一整行。
            # 真库里同一个别名标题挂着多个 season 的已经有 3 组（『超超超超超喜欢你的100个女朋友』{1,3}、
            # 『相反的你和我』{1,2}、『GRANDBLUE碧蓝之海3』{1,3}），只是它们目前都指向同一个 anime_id
            # 所以还没炸；哪一季的 bgm 解析结果一不同（那正是 #60/#86 的成因）就会误报。
            by_key.setdefault((canonical_alias(title), season), set()).add(aid)
        pairs: dict = {}     # {(x, y): {共有的标题}}
        for (title, _), ids in by_key.items():
            ids = sorted(ids)
            for i, x in enumerate(ids):
                for y in ids[i + 1:]:
                    pairs.setdefault((x, y), set()).add(title)
        if not pairs:
            return []
        animes = {a.id: a for a in s.exec(select(Anime).options(_NO_SUMMARY).where(
            Anime.id.in_({i for p in pairs for i in p})))}
    out = []
    for (x, y), shared in sorted(pairs.items()):
        ax, ay = animes.get(x), animes.get(y)
        if ax is None or ay is None:
            continue
        # 【同 bgm 的那种现在也要报】(E-18 之后)
        # 以前跳过它的理由是"身份守卫会自己合"，而 E-18 之后【自动路径一律不合、不删行】——
        # 于是同 bgm_id 的两条会一直留着，正需要有人看见并到详情页走人工路径合并。
        # 两边都是 None 的那种同样要报：身份守卫全都要求 bangumi_id is not None，
        # 那一对没有任何人会去合，而原来那个等式对它恒成立、把最该报的一类静默跳过了。
        # 【`*_born` 与 `*_confirmed` 是给 core/alerts 的已读指纹用的】前者是行的出生时刻
        # （身份要靠它，因为 id 会被回收），后者是订阅态的原始位——展示串 `a_state` 那种
        # 三态不是单射，拿它当指纹会漏掉"待确认 ↔ 超期忽略"这种真变化。理由见 core/alerts。
        out.append({"a": x, "b": y, "shared": sorted(shared),
                    "a_name": display_of(ax), "b_name": display_of(ay),
                    "a_bgm": ax.bangumi_id, "b_bgm": ay.bangumi_id,
                    "a_rejected": bool(ax.rejected), "b_rejected": bool(ay.rejected),
                    "a_confirmed": bool(ax.confirmed), "b_confirmed": bool(ay.confirmed),
                    "a_born": ax.created_at, "b_born": ay.created_at})
    return out


# 【定义在 engine 里】(E-4) engine.relocate 的 _clear 也要用它（"搬不动就清成 pending"对 -1/-2 是错的：
# 清了没有任何路径会再下它），而 engine 不能 import anime。这里保留同名，调用点一个都不用改。
auto_downloadable_ep = engine.auto_downloadable_ep


def _warn_unknown_episode(it) -> None:
    """集号没解析出来（-2）时报一次。

    只在【真正新入库】的种子上调用，所以一个种子一辈子只有一条。曾放在
    sources/nyaa.py 的 _parse 里——那是解析层，每轮抓取对 feed 里每条都跑一遍、
    且在 hash 去重之前，于是同一个种子每 20 分钟复报一次，直到它滑出 RSS 窗口
    （实测一条剧场版刷了 160+ 条）。-2 本身是设计内的一等状态（models 里就是默认值、
    有『未知集』KPI 可点开处理），日志只需留痕、不该当持续告警。
    """
    if it.episode == -2:
        log.warning("集数解析失败 - %s", it.raw_title)


def _orig_episode(raw_title: str) -> float:
    """这一行【标题里原本写的集号】——归一之前的值。

    parse_title 是纯函数、raw_title 原样入库，所以任何时刻都能复算出来；而 episode 列可能已经被
    折算过、或被用户在详情页手工改过。折算要拿它当【幂等锚】：只动"集号还等于标题原值"的行，
    于是重复调用不会折第二次（bgm 改了 total_episodes 触发再次回折时尤其要紧）。
    【它挡不住人工值】(r39 I10) 用户改出来的值可能恰好落进判据（O=12<T=24 时把 '- 20' 改成 8：
    8+12 == 标题原值 20 → 展开分支又推回 20；O≥T 时把误折成 1 的 '- 13' 改回 13：13 == 原值 → 回折分支
    又折成 1），靠值判据分不出"旧规则折的"和"人改的"。人工值不被推回靠的是 episode_manual 标记，不靠这里。
    """
    return parse_title(raw_title or "")[3]


def _foldable(a) -> bool:
    """这部番能不能安全地做绝对号→季内号折算。

    设前面各季共 O 集（ep_offset）、本季 T 集（total_episodes）：
      · 绝对编号的取值域是 [O+1, O+T]
      · 季内编号的取值域是 [1, T]
    两者【不相交】当且仅当 O+1 > T，即 **O ≥ T**。只有此时 `ep > T` 这个判据才是完备且无误的：
    每个绝对号都 > T、每个季内号都 ≤ T，一条都不会认错（**前提是 bgm 的 T 准确**；
    T 少记一集时那一集会被误折，这是 bgm 数据质量的残留风险，与判据本身无关）。

    **O < T 时一条都不折**，这是本次修正的核心。此前无条件用 `ep > T` 折，在 O < T 时只折得动
    (T, O+T] 那一段、[O+1, T] 这段折不动，于是【同一个源】的前半季（未折）与后半季（已折）
    双双落在键 [O+1, T] 上——两批内容不同的集撞成同一个去重键，flush 每键只放行一份，
    实测 O=12/T=24 的番会静默漏掉整整 12 集。而完全不折时，季内源自己就覆盖了全季，
    绝对源的行只是多出来的重复份：**漏集是不可逆的损失，多下一份只是占盘**，两害相权取后者。

    也考虑过"按源取证"（某源出现过 ep>T 就判定它整源用绝对编号）：对抗验证实测它会被两种常见
    情形骗过——bgm 少记一集（総集編/第0話没算进 eps），以及字幕组中途接手（库里没有它 ≤O 的行）——
    一旦误判，整源被平移 offset，漏得比现在更多，且没有撤销入口。故不采用。
    """
    return bool(a.ep_offset and a.total_episodes and a.ep_offset >= a.total_episodes)


def _in_season_by_date(a, ep, rel) -> bool:
    """(T, O+T] 里的这个号，按发布时间看其实是【季内号】—— 不许折。

    bgm 少记一集时，季内编号的组会发出第 T+1 集；O 与 T 差不多大（分割两季的番几乎都是）时它正好落在绝对域里，
    折了就变成第 1 集、被"这一集已有"挡掉，漏一集。两种读法的应播日差 O 周（≥ T 周），看发布时间贴着哪个就分得清。
    没有首播日 / 发布时间就不拦（照旧按集号判）。判错的一侧只会是"没折"：很晚才补发的全系列号留着原号，多下一份。"""
    aired = _parse_date(a.air_date)
    if aired is None or rel is None:
        return False
    day = rel.date()
    return (abs((day - aired).days - 7 * (ep - 1)) < abs((day - aired).days - 7 * (ep - _prior_eps(a) - 1)))


def ambiguous_range(a) -> tuple | None:
    """该番的【集号歧义段】(O, T]，没有则 None。O=ep_offset、T=total_episodes，仅在 O < T 时存在。

    这一段上两套编号的取值范围重叠：绝对号 O+k 与季内号 O+k 写出来一模一样，却是【不同的两集】
    （绝对号 O+k 其实是本季第 k 集）。所以【集去重不能在这一段按集号生效】——
    实测绝对源先把键 13..24 占住之后，季内源真正的第 13..24 集会被 have_eps 永久挡掉，
    flush 跳过、『补下本番』也恒返回 0，用户看到的还是一句『同集已有更优版本』。
    这一段改成按 (集号, 源) 去重：同一集最多每源一份，宁可多下也不漏（漏集不可逆，多下只占盘）。
    """
    if not (a and a.ep_offset and a.total_episodes and a.ep_offset < a.total_episodes):
        return None
    return (a.ep_offset, a.total_episodes)


def dedup_key(amb, aid, ep, source):
    """集去重键：歧义段带上源，其余按 (番, 集)。amb=ambiguous_range(番) 的结果（None=无歧义段）。

    **每一条**去重路径都必须共用它，否则同一条种子会因走哪条路而命运不同：
    flush 的 have_eps、_download_candidates、download_anime_torrent 的同集闸、
    download_plan 的标注、以及 _revive_orphaned_skipped 的分组
    以及 restore_anime 的"复活 skipped 兄弟"。
    （后两条以前都按 (番,集) 算、不在名单里——歧义段上另一个源的同号集会把真正的那一集
    掩蔽掉，它的 skipped 兄弟永远不会被复活。两次都是同一种广度错误。）
    此后补齐、_release_freed_slots、locked_out_candidates 等路径也接上了它，完整名单以 grep dedup_key 为准。
    """
    if amb and isinstance(ep, (int, float)) and amb[0] < ep <= amb[1]:
        return (aid, ep, source or "")
    return (aid, ep)


def _unfold_episodes(s, a) -> int:
    """把折过的行还原成标题原值，返回行数。折过的行满足『标题原值 == 现集号 + offset』，展开后 orig == ep，天然幂等；
    用户亲手定的集号（r39 I10）不动。用在两处：总集数变大后不再可折（O < T）、换绑之后偏移作废。"""
    off, n = a.ep_offset or 0, 0
    if not off:
        return 0
    for t in s.exec(select(AnimeTorrent).where(AnimeTorrent.anime_id == a.id)):
        ep = t.episode
        if (not t.episode_manual and isinstance(ep, (int, float)) and ep >= 1
                and _orig_episode(t.raw_title) == ep + off):
            t.episode = ep + off
            s.add(t)
            n += 1
    if n:
        _clear_stale_dropped(s, a.id)   # 挪进了已有货的那一集的"该集已删"标记作废（E-73）
        log.info("集号展开：%s 把 %d 条折过的行还原成标题原值（offset=%d 不再适用）", a.title, n, off)
    return n


# ---------------- 混进本季的上一季旧集 (R44) ----------------
# 【为什么要认】_foldable 只保证两套编号的取值域不相交，前提是 1..T 里的号都是本季的。真库 #86：ANi 用 13~24 发第二季，
# 播到第 18 集那天又用同一个标题把第一季 01~12 整批补发。13~24 折成 1~12 之后，第一季的 07~12 先占了位置，
# 本季 19~24 全被当成"已有"跳过，还判成已下齐 —— 静默漏半季。
# 【错哪边】把本季的错标成上一季：标了的行不算"见过"，照样报缺集，或者用另一套号的那份再下一次；漏认：静默漏集。
# 所以拿不准时宁可标，但每一条都要有证据，不凭"看着早了几天"。

class _Mark(NamedTuple):
    """认旧集要用的一条种子。"""
    src: str
    n: float             # 标题里写的号
    rel: datetime | None
    at: datetime         # 发布时间，没有就用入库时间（只拿来排先后、看是不是同一批）
    look: str            # 标题去掉数字（分辨率留着）：同一套编号发出来的，只有数字不一样
    t: object            # 种子行；正要入库、还没有行的那条是 None


_BATCH_GAP = timedelta(hours=12)     # 同一个组接连放出、前后不隔这么久的算一批（每天一集的不算）
_HALF_WEEK = timedelta(days=3.5)


def _prior_eps(a) -> int:
    """本季之前有几集（两套编号差多少）；没有前几季、或者还不知道就是 0。"""
    return int(a.ep_offset or (a.ep_start or 1) - 1)


def _season_marks(s, a, item=None) -> list:
    """人工改过集号的（含用户点过『撤销』的）、标题自带双编号的（那是季内号）不算证据，也不会被标。"""
    def _mark(raw, src, n, rel, at, t):
        return _Mark(src or "", n, rel, rel or at, re.sub(r"\d+(?![\dpP])", "", raw or ""), t)
    out = [_mark(t.raw_title, t.source, _orig_episode(t.raw_title), t.release_time, t.created_at, t)
           for t in s.exec(select(AnimeTorrent).where(AnimeTorrent.anime_id == a.id))
           if not t.episode_manual and not extract_episode_abs(t.raw_title)]
    if item is not None and not item.episode_abs:
        out.append(_mark(item.raw_title, item.source, item.episode, item.release_time, datetime.now(), None))
    return [m for m in out if isinstance(m.n, (int, float)) and m.n >= 1 and float(m.n).is_integer()]


def _is_season_number(a, marks, src, n, rel) -> bool:
    """超出总集数 T 的这个号其实是【季内号】（bgm 少记了集数），不是全系列号。看这个组自己是怎么发的：
      · 它发过更小的全系列号 → 接着往下数的，是全系列号（停播几周之后按首播日推会推错）；
      · 按发布时间贴着季内号的应播日（_in_season_by_date）→ 季内号；
      · T+1，它前后一周内刚放过第 T 集、又没有更大的号（整季一次放出的番）→ 季内号；以后有了更大的号再改认。"""
    t = a.total_episodes
    own = [m for m in marks if m.src == src]

    def _alone(n, rel) -> bool:
        return _in_season_by_date(a, n, rel) or (
            n == t + 1 and rel is not None and not any(t + 1 < m.n <= _prior_eps(a) + t for m in own)
            and any(m.n == t and m.rel is not None and abs(rel - m.rel) <= timedelta(weeks=1) for m in own))
    first = min((m for m in own if m.n > max(t, _prior_eps(a))), key=lambda m: (m.n, m.at), default=None)
    return _alone(n, rel) and (first is None or first.n >= n or _alone(first.n, first.rel))


def _batches(pool) -> list:
    """同一个组接连放出的三集以上算一批。整批补旧季那天正好有本季的一集：同一个号在一串里出现两次（写法也相同），
    离左邻右舍远的那条摘出来另算，别把它也当成旧季的。"""
    out, runs, spare = [], {}, []
    for m in sorted(pool, key=lambda m: m.at):
        r = runs.setdefault(m.src, [])
        if r and m.at - r[-1].at > _BATCH_GAP:
            r = runs[m.src] = []
        if not r:
            out.append(r)
        r.append(m)
    for r in out:
        same: dict = {}
        for i, m in enumerate(r):
            gap = min((abs(m.at - o.at) for o in r[max(i - 1, 0):i + 2] if o is not m), default=timedelta(0))
            same.setdefault((m.n, m.look), []).append((gap, i, m))
        away = {id(x[2]) for v in same.values() for x in sorted(v)[1:]}
        spare += [m for m in r if id(m) in away]
        r[:] = [m for m in r if id(m) not in away]
    return [r for r in out if len({m.n for m in r}) >= 3] + (_batches(spare) if spare else [])


def _last_season_marks(a, marks) -> list:
    """marks 里哪些是上一季的旧集。low＝可能是旧集的小号，high＝全系列号（一定是本季的）；O＝前几季的集数。

    用全系列号的组：
      ① 第 k 集和第 k+O 集它都发过 —— 一个组不会给同一集起两个号。标题写法不同、前后又不到半周的除外：
         那是同一集的两种版本（简体写季内号、繁体写全系列号）；
      ② 一批里有一条 ① —— 整批都是；
      ③ 已有两集以上写法相同的 ①，其余不超过它最大号的、或在那之后才放出的也是；接着它最大号按周往下走的除外 ——
         那是发了几集之后改写季内号、把前几集也重发了一遍；
      ④ 比 T 大、又不超过 O 的号（前面不止一季），一定是前几季的。
    用季内号的组：一批里有两集以上，它又单独、按周发过一遍（写法相同）→ 这一批是上一季的（见 _twice）。
    别的组还多一条：没锁它，而它的第 k 集比最早发出第 k+O 集的组早 ANIME_TWO_NUMBERING_DAYS 天以上；整批放出、对应的
      那几集却不是一次放出来的，早一天就算。逐周跟着发、只是早几天的（先行配信）不算。"""
    total, off = a.total_episodes or 0, _prior_eps(a)
    if not total or off <= 0:
        return []
    low = [m for m in marks if m.n <= off]
    highs = [m for m in marks if max(total, off) < m.n <= off + total
             and not (m.t is not None and m.t.foreign_season and not m.t.foreign_auto)
             and not _is_season_number(a, marks, m.src, m.n, m.rel)]
    srcs = {m.src for m in highs}
    highs += [m for m in marks if off < m.n <= total and m.src in srcs]     # O<T：这一段两套号都有，只认用全系列号的组
    high: dict = {}
    for m in sorted(highs, key=lambda m: m.at):
        high.setdefault(m.src, {}).setdefault(m.n, m)
    first = {n: min((h for hs in high.values() if (h := hs.get(n)) and h.rel), key=lambda h: h.rel, default=None)
             for n in {m.n for m in highs}}      # 每个全系列号最早是谁发的。只跟它比：慢几周才补齐的组谁跟它比都显得早（真库 #140）
    batches = _batches(low)
    batched = {id(m): b for b in batches for m in b}
    drop = {id(h): i for i, b in enumerate(_batches(highs)) for h in b}

    def _paired(m) -> bool:
        h = high.get(m.src, {}).get(m.n + off)
        # 第 1 集只配上第 T+1 集不算：T+1 也可能是 bgm 少记的那一集
        return (h is not None and (m.n + off > total + 1 or len(high[m.src]) > 1)
                and (m.look == h.look or abs(m.at - h.at) > _HALF_WEEK))

    def _early(m) -> bool:
        if m.src in high or m.src == a.pref_source or m.rel is None:
            return False
        h = first.get(m.n + off)
        there = {drop.get(id(x), -id(x)) for y in batched.get(id(m), ()) if (x := first.get(y.n + off))}
        return h is not None and h.rel - m.rel > timedelta(days=1 if len(there) > 1 else config.ANIME_TWO_NUMBERING_DAYS)

    def _twice(b) -> bool:
        if b[0].src in high:
            return False
        solo = [m for m in low if m.src == b[0].src and id(m) not in batched and m.look in {x.look for x in b}]
        nums, week = {m.n for m in b}, timedelta(weeks=1)
        later = [m for m in solo if m.n in nums and m.at > b[-1].at + week]
        if any(x.n < y.n and abs(y.at - x.at - week * (y.n - x.n)) <= _HALF_WEEK for x in later for y in later):
            return True      # 按周往下走才算；整季放出之后挑几集重发的不算
        # 单独发的在前：还要这一批超前于它自己的步子，播完之后整季重发（BD）的不算
        last = max((m for m in solo if m.at < b[0].at), key=lambda m: m.n, default=None)
        return (len({m.n for m in solo if m.n in nums and m.at < b[0].at - week}) >= 2
                and b[0].at < last.at + timedelta(weeks=max(nums) - last.n) - _HALF_WEEK)

    sure = {id(m) for m in low if _paired(m) or _early(m)}
    for b in batches:
        if any(id(m) in sure for m in b) or _twice(b):
            sure |= {id(m) for m in b}
    pairs: dict = {}
    for m in low:
        if _paired(m) and m.look == high[m.src][m.n + off].look:
            pairs.setdefault(m.src, {}).setdefault(m.n, m.at)
    for src, hs in high.items():
        own, p, top = [m for m in low if m.src == src], pairs.get(src, {}), max(hs)
        end, at = top, hs[top].at
        while (m := next((m for m in own if m.n + off == end + 1
                          and abs(m.at - at - timedelta(weeks=1)) <= _HALF_WEEK), None)) is not None:
            end, at = end + 1, m.at
        sure |= {id(m) for m in own if m.n > total or (len(p) >= 2 and (
            m.n + off <= top or (m.n + off > end and m.at > min(p.values()))))}
    return [m for m in low if id(m) in sure]


def _set_aside_last_season(s, a, item=None) -> bool:
    """把混进来的上一季旧集（判据见 _last_season_marks）标成『不属于本季』：不占本季的集号、不自动下，文件和行都在；
    被它们挤成 skipped 的本季集放回待下。返回正要入库的 item 自己是不是上一季的（由调用方写进那一行）。

    『不属于本季』本来只许用户点（E-77 C），这里是唯一的例外：不标就漏集。自动标的另记一列 foreign_auto，每次按手头的
    全部种子重算：证据没了（换绑、锁了这个组、后到的种子说明先前认错）就自己撤掉；用户手标的、点过『撤销』的一概不碰。
    正在交付的行这次不动，巡检会再过一遍。"""
    marks = _season_marks(s, a, item)
    old = {id(m) for m in _last_season_marks(a, marks)}
    on, eps, back = [], set(), False
    for m in marks:
        t = m.t
        if t is None or t.status == "downloading":
            continue
        if id(m) in old and not t.foreign_season:
            t.foreign_season = t.foreign_auto = True
            on.append(t.episode)
        elif id(m) not in old and t.foreign_auto:
            t.foreign_season = t.foreign_auto = False
            back = True
        elif (_foldable(a) and max(a.total_episodes, a.ep_offset) < m.n <= a.ep_offset + a.total_episodes
              and t.episode in (m.n, m.n - a.ep_offset) and t.episode != (ep := m.n if _is_season_number(a, marks, m.src, m.n, m.rel) else m.n - a.ep_offset)):
            eps.add(t.episode)       # 这个号是哪套编号，要看这个组后来还发了什么：认定变了就挪过去
            t.episode = ep
        else:
            continue
        eps.add(t.episode)
        s.add(t)
    if eps:
        s.flush()
        freed = _release_freed_slots(s, a, eps)
        if back:
            _clear_stale_dropped(s, a.id)    # 同手动撤销：同集另有一份时，"该集已删"不再作数
        if on:
            log.warning("上一季的旧集混在本季里：%s 第 %s 集（%d 条）标为『不属于本季』%s", display_of(a),
                        ep_ranges(set(on)), len(on), f"；本季同集 {freed} 条跳过的放回待下" if freed else "")
    return any(m.t is None and id(m) in old for m in marks)


def _sweep_last_season() -> None:
    """巡检兜底：入库那一刻正在交付、没标上的，之后再没有新种子来触发的，合并 / 换绑过的。排在判下齐前面。"""
    with get_session() as s:
        for a in s.exec(select(Anime).options(_NO_SUMMARY).where(
                Anime.confirmed == True, Anime.rejected.is_not(True),   # noqa: E712
                or_(Anime.ep_start > 1, Anime.ep_offset.is_not(None), Anime.id.in_(
                    select(AnimeTorrent.anime_id).where(AnimeTorrent.foreign_auto))))).all():
            _set_aside_last_season(s, a)
        s.commit()


def _refold_absolute_episodes(s, a) -> int:
    """把该番已入库的【绝对编号】行折回季内集号；不可折的番则把【旧规则误折过的行】展开回去。
    返回改动行数。

    判据与 _learn_and_normalize_episode 的 ② 完全一致：该番可折（见 _foldable）+ 集号在
    绝对域 (T, O+T] 内。不碰特别篇/未知集。改的只是集号这个【去重键】，文件路径按番建目录、
    与集号无关，故已下载的行一并折算是安全的（而且必须折：不折的话它不在 have_eps 的季内键上，
    同一集还会被再下一份）。
    【人工改过集号的行两个分支都跳过】(r39 I10) 值判据（_orig_episode 幂等锚）分不出人改的值，
    不推回人工值靠 episode_manual 保证；判据本身不为此收窄 —— 非人工行照旧按值展开/回折。
    """
    if not _foldable(a):
        # 【存量回滚】O < T（判不出来、现在一条都不折）的番，库里可能还留着【旧规则】折出来的行——
        # 旧规则无条件按 ep > T 折，在 O < T 时只折得动 (T, O+T] 那一段，于是同一个源的前后半季
        # 撞成同一个键、静默漏掉半季。升级后若不展开回去，老库的行为与升级前一模一样。
        return _unfold_episodes(s, a) if a.total_episodes else 0
    marks = _season_marks(s, a)
    total, off = a.total_episodes, a.ep_offset
    n = 0
    for t in s.exec(select(AnimeTorrent).where(AnimeTorrent.anime_id == a.id)):
        if t.episode_manual:
            continue    # 用户亲手定的集号（r39 I10），见 docstring
        ep = t.episode
        if not (isinstance(ep, (int, float)) and total < ep <= off + total and ep - off >= 1):
            continue
        if _orig_episode(t.raw_title) != ep:
            continue    # 已经折过 —— 幂等锚，见 _orig_episode（人工改过的行上面已跳过）
        if extract_episode_abs(t.raw_title) or _is_season_number(a, marks, t.source or "", ep, t.release_time):
            continue    # 标题自带双编号 → 这个 ep 已经是季内号（同 _learn_and_normalize_episode 的守卫）
        t.episode = ep - off
        s.add(t)
        n += 1
    if n:
        _clear_stale_dropped(s, a.id)   # 同上（E-73）
        log.info("集号回折：%s 把 %d 条绝对编号种子折回季内集号（offset=%d）", a.title, n, a.ep_offset)
    _set_aside_last_season(s, a)        # 排在折完之后：要放回待下的本季集，这时集号才对得上
    return n


def _learn_and_normalize_episode(s, a, item) -> float:
    """跨源集号归一：返回这条种子该按哪个集号入库（顺带学习该番的 ep_offset）。

    有的源用【全系列绝对集号】（第二季第 4 集写成 16），有的用【季内集号】（写 04）。集去重键是
    (anime_id, episode)，两种写法会被当成两集各下一份到【同一个目录】——库里真的发生过
    （anime 16「地狱模式 第二季」total_episodes=13，ANi 的 16 与 LoliHouse 的 4 是同一集，
    两条 save_path 完全相同）。而且只要两源继续更新就每周复发，删一次挡不住下周。

    归一只在【有确凿证据】时做：
      · 学：bgm 记着本季从第几集起（见 _learn_offset_from_bgm，绑定 / 刷资料时就定好了）；或者标题写成 '16(88)' 的双编号种子直接给出 offset = 88 - 16（LoliHouse 系常带）。
      · 用：该番的两套编号取值域【互不相交】(见 _foldable，要求 O ≥ T)，且这条落在绝对域
        (T, O+T] 内 → 减去 offset。O < T 时两域重叠、判不出来，就一条都不折（宁可重复，不可漏集）。
    推不出 offset、或 O < T 判不出来，就【什么都不做】，绝不按发布时间瞎配对
    （补番/跳周/合集都会误判成同集而漏下）。
    """
    ep = item.episode
    if a is None or not isinstance(ep, (int, float)) or ep < 1:
        return ep                       # 特别篇/未知集不参与
    # ① 学：双编号种子给出确凿偏移（只在还没学到时写，别被个别错标题改掉已定的值）
    if a.ep_offset is None and item.episode_abs and item.episode_abs > ep:
        a.ep_offset = int(item.episode_abs - ep)
        s.add(a)
        log.info("集号偏移：%s 第%s季 → offset=%d（据 %s）", a.title, a.season, a.ep_offset, item.raw_title[:40])
        # 【学到的这一刻要把存量行也回折】否则归一只对【之后】进来的种子生效：
        # 已经以绝对编号入库的那些行（16）与新折算出的季内号（4）在库里并存，
        # 而集去重键是 (anime_id, episode) → flush 认为是两集，各放行一份到【完全相同】的目录。
        # 判据与下面 ② 逐字相同，故天然幂等；只在首次学到 offset 时跑一次，成本可忽略。
        _refold_absolute_episodes(s, a)
    # ② 用：本条落在【绝对域】(T, O+T] 内 → 折回季内集号。
    # 上界 O+T 也是判据的一部分：合法的绝对号不可能超过它，卡住它就顺手挡掉把分辨率/年份/
    # 三位话数误解析成集号的垃圾值（'- 1080'、[201] 之类），免得被减去 offset 后变成一个像样的集号。
    if item.episode_abs:
        return ep     # 标题自己写了『季内(绝对)』两个号（如 '13(25)'），ep 就是季内号，再折就错了
    if (_foldable(a) and a.total_episodes < ep <= a.ep_offset + a.total_episodes and ep - a.ep_offset >= 1
            and not _is_season_number(a, _season_marks(s, a), item.source or "", ep, item.release_time)):
        return ep - a.ep_offset
    return ep


# ---------------- 已入库种子的优先级提权（r39 I8）----------------
# 【为什么要有它】同一个 hash 常被几个源各收一次（ANi 的种子 Mikan 兜底@20 和 ANi nyaa@100 都有），
# 而 process_item 见过 hash 就跳过 —— 谁先入库，行上就永远是谁的优先级。低优先级源先收到时，
# 这一行在 flush 挑同集候选时排在别的组后面，用户给 ANi 定的高优先级等于没生效
# （生产 #141 第 2 集：ANi/mikan@20 先入库，喵萌@80 两天后进来反而胜出）。
# 只往上提、只提待下的；提完这一行的优先级等于该源，下一轮不会再命中。
# 不改 source/site/download_url/状态/入库时间，不触发即时下，不碰番的确认状态
# （升确认会把用户刚『绑定 bgm』打回待确认的番几分钟内翻走，像是操作被改回去了）。
# 补齐、手动入库不走 poll_once，不提权；剧场版的优先级只影响审批显示，不做。

def promotable_hashes(hashes, priority) -> set:
    """本批 hash 里：库里是待下、且行优先级低于本源优先级的那些。priority<=0 直接返回空、不查库。"""
    if not priority or priority <= 0:
        return set()
    hs = [h for h in hashes if h]
    if not hs:
        return set()
    with get_session() as s:
        return set(s.exec(select(AnimeTorrent.info_hash).where(
            AnimeTorrent.info_hash.in_(hs), AnimeTorrent.status == "pending",
            AnimeTorrent.priority < priority)))


def promote_known(item) -> None:
    """按 hash 重读这一行，仍是待下且优先级低于 item.priority 才提上去。只写 priority 这一列。"""
    with get_session() as s:
        t = s.exec(select(AnimeTorrent).where(AnimeTorrent.info_hash == item.info_hash)).first()
        if t is None or t.status != "pending" or (t.priority or 0) >= (item.priority or 0):
            return
        old = t.priority or 0
        t.priority = item.priority
        s.add(t)
        s.commit()
        a = s.get(Anime, t.anime_id) if t.anime_id else None
        log.info("提权：%s 第%s集 优先级 %d→%d（%s 也收到了这个种子）",
                 display_of(a) if a is not None else t.anime_title, _ep_log(t.episode), old, item.priority, item.source)


async def process_item(item, known_hashes: set | None = None,
                       qb_alive: bool | None = None) -> bool:
    """处理一条标准条目。返回 True 表示是新种子（之前没见过）。

    known_hashes：调用方批量预取的"库里已有的 hash"集合（见 engine.existing_hashes）。
    传了就用它做去重、不再单独查库；不传则照旧自己查一次。

    qb_alive：本轮开头【只探一次】的 qB 可达性（poll_once 传进来）。
    【为什么不在这里各探各的】"最高优先级即时下载"默认开着，而种入的 ANi 组 priority=100，
    于是几乎每条新种子都走那条路、一条都不走 flush。qB 没开机时，download_anime_torrent
    会先真去源站把种子取回来（最长 180 秒），才发现 qB 连不上——一轮 7 条新条目 = 7 次无用 GET。
    可原样把 qb_precheck 搬进来也不对：qB 在线时每个新条目都要多打一次 GET /app/version
    （实测 1 → 8 次/轮），拿常态的开销换罕态的浪费，净收益为负。
    每轮探一次、传下来，两头都不亏。None＝调用方没探（零散入口），按老路走不额外拦。
    """
    # 1) 种子级去重：同一 hash 见过就跳过（跨源相等）
    if known_hashes is not None:
        if item.info_hash in known_hashes:
            return False
    else:
        with get_session() as s:
            if s.exec(select(AnimeTorrent).where(
                    AnimeTorrent.info_hash == item.info_hash)).first() is not None:
                return False

    if _name_blocked(item.anime_title, item.season):
        return False

    # 2) 定位到唯一的番（对照命中不查 bgm；未命中查一次）
    anime_id = await _resolve_anime(item)

    # 3) 入库种子（带 anime_id）。一般不在这里下：交给 flush_ready_downloads。
    with get_session() as s:
        a = s.get(Anime, anime_id)
        episode = _learn_and_normalize_episode(s, a, item)   # 跨源集号归一（绝对编号 → 季内编号）
        foreign = a is not None and _prior_eps(a) > 0 and _set_aside_last_season(s, a, item)
        torrent = AnimeTorrent(
            info_hash=item.info_hash,
            anime_id=anime_id,
            source=item.source,
            site=item.site,
            anime_title=item.anime_title,
            raw_title=item.raw_title,
            season=item.season,
            episode=episode,
            quarter=a.quarter if a else item.quarter,
            download_url=item.download_url,
            release_time=item.release_time,
            priority=item.priority,
            status="pending",
            foreign_season=foreign, foreign_auto=foreign,
        )
        s.add(torrent)
        try:
            s.commit()
        except IntegrityError:
            # 并发写入（如同时的剧场版发现）已插了同 hash → 视作已存在，跳过
            s.rollback()
            return False
        s.refresh(torrent)
        torrent_id = torrent.id
        # 自动升确认只认 auto 源贡献的种子（人工审核源按策略要人点头）；判据与动作见 _auto_promote
        if a is not None and _is_auto(item.policy):
            _auto_promote(s, a, exclude_torrent_id=torrent_id)
        _rearm_enrich_on_new_episode(s, a, episode, torrent_id)
        _note_meta_refresh(s, a, episode, torrent_id)
        should_download = is_subscribed(a)
        lock = a.pref_source if a else None   # 锁定源：入库即下也只放行锁定组
        kw = a.pref_keyword if a else None     # 版本关键词：即时下载也只放行命中该版本的

    log.info("新增 - %s - %s 第%s季 第%s集", item.source, item.anime_title, item.season, _ep_log(episode))
    _warn_unknown_episode(item)
    # 最高优先级即时下载：开关开 + 自动下的番 + 来自最高优先级组 + (未锁源或正是锁定源) → 入库就下，不等缓冲窗口。
    # 只放行正集（见 auto_downloadable_ep）：与 flush 同一判据，别让一条种子是否被下取决于它走了哪条路。
    if (config.ANIME_TOP_PRIORITY_INSTANT and should_download
            and qb_alive is not False          # 本轮开头探过且 qB 不可达 → 别白取一次种
            and auto_downloadable_ep(item.episode)
            and (item.priority or 0) >= _top_priority()
            and (not lock or lock == (item.source or ""))
            and (not kw or _kw_match(kw, item.raw_title))):
        await download_anime_torrent(torrent_id)
    return True


def _auto_promote(s, a, exclude_torrent_id: int | None = None) -> None:
    """自动升确认：『已识别、未确认、未拒』且从没下过任何一集的番 → 转自动下（confirmed=True）。
    像剧场版的只把原因改成 movie、不升；早于开始使用日的不升、留在待确认。

    两个调用方各自先判"这次该不该考虑升"：process_item 要这条种子来自 auto 源；后台重试识别
    （_retry_unmatched_inner）要番是 auto 源建的（confirm_reason == "unmatched"），另加几道闸见 _promote_after_retry。
    exclude_torrent_id：刚入库的那条种子，不算"已下过"。

    救回『review/泛 feed 先建番把 auto 主力番静默压进待确认』与『bgm 瞬时失败先建的番』。

    【限定"从没下过任何一集的番"】——它要救的两种情形都还没交付过东西；
    而『补齐(backfill)』和『手动绑定 bgm』也用 confirmed=False 表达"这批要你人工审"，
    对这些番不能自作主张改回去，否则：
      · 番未超期 → 被改回 confirmed=True，补齐进来的待审种子下一轮就被自动下走，
        详情页那句"后台将暂停自动下新集，直到你去待确认页重新点确认"当场失效；
      · 番超期(早于开始使用日，续季/老番补齐正是这种) → 若判成『超期忽略』，
        从主列表消失、永久停更，而它压根不在弹窗指引的『待确认』页，用户无从发现。
    判据用"有没有 HANDLED 状态的种子"：补齐/重绑的番按定义已下过，待救的两种情形则没有。
    【绑错季的番不许被自动升确认】_episode_cannot_belong 在 _resolve_anime 的"新建番"分支里只判一次，
    而升确认的入口条件与被降级的番完全吻合：
    待确认(0,0) + 有 bangumi_id + 一集都没下过 —— 一条新种子进来就会把它升回『追番中』。

    【作用域，别记错】下面还有一道 `not _aired_before_start(a.air_date)`，
    所以"绑到十年前的老季"那一类（如 Re:Zero 绑成 2016 年第一季）本来就被超期判据挡住了，
    不靠这道闸。这道闸真正管的是**另一半**：绑错的季【不早于】开始使用日时
    （绑到同年另一个 cour、绑到今年的衍生作），超期判据一点忙都帮不上，
    没有它就会被静默升成『追番中』并开始自动下。判据与建番时那次逐字相同，不引入第二套口径。
    """
    q = select(AnimeTorrent).where(AnimeTorrent.anime_id == a.id,
                                   AnimeTorrent.status.in_(HANDLED_STATUSES))
    if exclude_torrent_id is not None:
        q = q.where(AnimeTorrent.id != exclude_torrent_id)
    if (a.confirmed or a.rejected or a.bangumi_id is None
            or binding_looks_wrong(s, a) or s.exec(q).first()):
        return
    # 超期的【不在这里替用户做忽略决定】，只是不自动确认、留在『待确认』等人工。
    # 写成 a.rejected=True 会咬到一类用户刚刚亲手操作过的番：
    # 『待识别』番按定义一集都没下过（没有 bangumi_id → 从不自动确认 → 从不下载），
    # 于是上面那道"有没有 HANDLED 种子"的守卫对它恒不成立。用户在详情页点『重新识别』或
    # 『绑定 bgm』拿回 bangumi_id（UI 明说"回到待确认，去点确认下载"）后，只要该番
    # air_date 早于开始使用日（长番/续季必然如此），下一条 auto 源新种子进来就会走到这里
    # 把它判成超期忽略：番当场从『待确认』页消失、掉进『已忽略』、永久不再自动下，
    # 而用户按指引回到『待确认』时那里是空的，只会以为"绑完就再没更新过"。
    # 新入库的番仍在 _resolve_anime 建番处按开始使用日判超期，这条没丢；
    # 对【已有】的番重算超期本来就有设置页那个带二次确认的显式入口，不该由后台悄悄代劳。
    if _movie_like(s, a):
        # 像剧场版的不自动升确认（同建番那一支，理由见 _movie_like）；原因改成『像是剧场版』，
        # 待确认卡上说得清为什么要人看
        if a.confirm_reason != "movie":
            a.confirm_reason = "movie"
            s.add(a)
            s.commit()
    elif not _aired_before_start(a.air_date):
        a.confirmed = True
        s.add(a)
        s.commit()


def _rearm_enrich_on_new_episode(s, a, episode, torrent_id: int) -> None:
    """待识别番的后台重试次数已用完、这条种子又带来一个新集号 → 把次数退回到"只剩最后一次"、
    清掉上次尝试时间，让后台重试到点再问一次 bgm。

    重试阶梯只有 REENRICH_MAX_TRIES 次、约 15 小时就走完；新番开播头几天 bgm 条目常常还没建或名字没对上，
    试满之后番就一直停在『待识别』、新集照样入库却永远不下，只有人去点『重新识别』才救得回来。
    新集号到来是 bgm 那边最可能已经补上的时刻，借它再问一次。
    每个集号只触发一次（别的源早发过的同一集不算新集），所以多源同集不会把 bgm 打成每条一问。
    绑错季（wrong_season）的不复位：那一支有意把次数打满，别让后台重试再把它绑回那个错的条目。"""
    cap = max(1, config.REENRICH_MAX_TRIES)
    if (a is None or a.bangumi_id is not None or a.rejected or a.confirm_reason == "wrong_season"
            or (a.enrich_tries or 0) < cap or episode is None):
        return
    if s.exec(select(AnimeTorrent.id).where(
            AnimeTorrent.anime_id == a.id, AnimeTorrent.episode == episode,
            AnimeTorrent.id != torrent_id)).first() is not None:
        return
    a.enrich_tries = cap - 1
    a.last_enrich_at = None
    s.add(a)
    s.commit()
    log.info("待识别：%s 来了新的%s，后台重试次数已用完，再排一次 bgm 识别", display_of(a), _ep_text(episode))


def _note_meta_refresh(s, a, episode, torrent_id: int) -> None:
    """这条种子带来的是一个新集号、而且收录的不同集号数正好到 ANIME_META_REFRESH_EPS 的倍数 →
    记进 _meta_due，等后台刷一次 bgm 资料（评分、总集数会随播出变）。
    只记绑了 bgm、没被忽略的番；别的源早发过的同一集不算新集；只数正整数集号（特别篇、x.5 不算）。"""
    n = config.ANIME_META_REFRESH_EPS
    if (n <= 0 or a is None or not a.bangumi_id or a.rejected or episode is None
            or episode < 1 or not float(episode).is_integer()):
        return
    if s.exec(select(AnimeTorrent.id).where(
            AnimeTorrent.anime_id == a.id, AnimeTorrent.episode == episode,
            AnimeTorrent.id != torrent_id)).first() is not None:
        return
    eps = {e for e in s.exec(select(AnimeTorrent.episode).where(
        AnimeTorrent.anime_id == a.id, AnimeTorrent.episode >= 1).distinct()) if float(e).is_integer()}
    if len(eps) % n == 0:
        _meta_due.add(a.id)


async def refresh_meta_due() -> int:
    """给 _meta_due 里的番刷 bgm 资料。**整轮持 `_enrich_lock`**：与延迟重识别、批量刷新资料同一条线
    （跨 await 按主键写回，`engine.maintenance_blockers()` 靠这把锁看见它）。"""
    async with _enrich_lock:
        return await _refresh_meta_due_inner()


async def _refresh_meta_due_inner() -> int:
    """与『刷新资料』按钮同一条路：已绑 bgm 的按 subject id 直取、只刷资料不改绑定，不动已下番的归档目录。
    刷完对这批番判一次下齐（bgm 的总集数可能变了）。返回刷到的部数。"""
    ids = sorted(_meta_due)
    _meta_due.clear()
    hit = set()
    for aid in ids:
        with get_session() as s:
            a = s.get(Anime, aid)
            if a is None or not a.bangumi_id or a.rejected:   # 记下之后被解绑 / 忽略了：不刷（不走按名识别）
                continue
        # 刷没刷上看 report，不看返回值：keep_binding 时没问到 bgm 也返回 True（绑定还在）
        rep: dict = {}
        fails = enrich.net_failures()
        try:
            await enrich_anime(aid, freeze_empty_path=True, keep_binding=True, report=rep)
        except Exception as e:
            log.warning("定期刷新 bgm 资料失败 anime=%s: %s", aid, e)
        if rep.get("applied"):
            hit.add(aid)
        elif enrich.net_failures() > fails and _meta_tries.get(aid, 0) + 1 < config.REENRICH_MAX_TRIES:
            _meta_tries[aid] = _meta_tries.get(aid, 0) + 1
            _meta_due.add(aid)       # 网络没问成（不是 bgm 答了"没有"）：下一轮再试，不等再收 N 个新集号
            continue
        _meta_tries.pop(aid, None)
    if hit:
        log.info("每收录 %d 集刷新 bgm 资料：%d 部", config.ANIME_META_REFRESH_EPS, len(hit))
        try:
            await sweep_finished(hit)
        except Exception:
            log.exception("刷新 bgm 资料后判已下齐失败（不影响刷新结果，等下一轮巡检）")
    return len(hit)


_EPS_ASK_EVERY = timedelta(hours=24)
_eps_asked: dict = {}        # {番 id: 上次补问的时刻}：bgm 还没列分集的番一天只问一次


async def fill_main_eps(limit: int = 20) -> int:
    """给还不知道本季首集号的番（ep_start 为空：老库升级上来的、绑定那一刻没问成的）向 bgm 补问正片数与首集号。
    只问没被忽略、没下齐的；每次最多 limit 部，跟着待识别重试的节拍跑，老库一两个小时补完。返回补上的部数。"""
    async with _enrich_lock:
        now = datetime.now()
        with get_session() as s:
            want = [(aid, bid) for aid, bid in s.exec(select(Anime.id, Anime.bangumi_id).where(
                Anime.bangumi_id.is_not(None), Anime.ep_start.is_(None), Anime.rejected.is_not(True),
                Anime.finished_at.is_(None)).order_by(Anime.id.desc()))
                if now - _eps_asked.get(aid, datetime.min) >= _EPS_ASK_EVERY][:limit]
        hit = set()
        for aid, bid in want:
            got = await enrich.main_eps(bid)
            if got is None:
                break                      # bgm 没答上来：这一批剩下的也别排队等超时，下个节拍再来
            _eps_asked[aid] = now
            n, start = got
            with get_session() as s:
                a = s.get(Anime, aid)
                if a is None or a.bangumi_id != bid or not n:
                    continue
                _apply_bgm(a, {"total_episodes": n, "ep_start": start}, keep_path=True)
                s.add(a)
                s.commit()
                hit.add(aid)
    if hit:
        log.info("向 bgm 补问正片集数：%d 部", len(hit))
        await sweep_finished(hit)
    return len(hit)


_aka_asked: dict = {}        # {番 id: 上次补问的时刻}，同 _eps_asked


async def fill_aka(limit: int = 60) -> int:
    """给还没存条目别名的番（老库升级上来的）向 bgm 补问，返回补上的部数。
    已忽略、已下齐的也补：别的作品混进忽略的番里，是一集都不会下的那种漏。"""
    async with _enrich_lock:
        now = datetime.now()
        with get_session() as s:
            want = [(aid, bid) for aid, bid in s.exec(select(Anime.id, Anime.bangumi_id).where(
                Anime.bangumi_id.is_not(None), Anime.aka.is_(None)).order_by(Anime.id.desc()))
                if now - _aka_asked.get(aid, datetime.min) >= _EPS_ASK_EVERY][:limit]
        n = missed = 0
        for aid, bid in want:
            got = await enrich.names_of(bid)
            _aka_asked[aid] = now
            missed = missed + 1 if got is None else 0
            if missed >= 3:
                break                  # 接连拿不到多半是 bgm 挂了，别排队等超时；一天后再问
            if got is None:
                continue
            with get_session() as s:
                a = s.get(Anime, aid)
                if a is not None and a.bangumi_id == bid:
                    a.aka = got
                    s.add(a)
                    s.commit()
                    n += 1
    if n:
        log.info("向 bgm 补问条目别名：%d 部", n)
    return n


def torrent_status(torrent_id: int) -> str | None:
    """某一条此刻的状态：页面据此分辨"没下成"是失败，还是它本来就在下 / 已下（幂等短路）。"""
    with get_session() as s:
        t = s.get(AnimeTorrent, torrent_id)
        return t.status if t else None


async def download_anime_torrent(torrent_id: int, force: bool = False,
                                 prefs_gate: bool | None = None) -> bool | None:
    """交付一条种子。**整段包在 `engine.delivering()` 里**（见 engine._delivering）。
    prefs_gate：放行前要不要按番此刻的订阅/锁定源/版本关键词复核一次，见内层。

    包装放在这一层而不是函数体内部：函数体从进锁到最后一次回写有一百多行、
    多条 return 与 raise，任何一条漏掉注销都会让那一行被永久当成"正在交付中" ——
    而 R24 之前它压根没有注销这回事，一次库抖动就把切库/迁移永久拒死。

    【为什么是 with 而不是手写 try/finally + 手写键】(R35) 原来登记在内层锁里、注销在这一层的
    finally 里，键是两处各写一遍的**字符串字面量** `("AnimeTorrent", id)`，而查询侧
    `is_delivering` 用的是 `model_cls.__name__` —— 三处靠"字面量恰好等于类名"对齐，没有守卫。
    写错一个字母的后果不是查不到而已：登记进去的键查不到 ⇒ `sweep_stale_delivering` 把**真在途**
    的行当成残骸复位 ⇒ 集去重当场解除、同一集被另一个源下第二份到同一目录。
    `delivering()` 一处生成键、语言保证注销，三个毛病一起没了。
    """
    with engine.delivering(AnimeTorrent, torrent_id):
        return await _download_anime_torrent_inner(torrent_id, force, prefs_gate)


async def _download_anime_torrent_inner(torrent_id: int, force: bool = False,
                                        prefs_gate: bool | None = None) -> bool | None:
    """取种子文件并加入 qBittorrent。

    【三态返回】True=已交付 / False=**这一条自己**的毛病（坏种子、源站给不出、被 qB 明确拒）
    / None=**系统性**失败（qB 连不上、保存路径算不出来），与这一条种子无关。
    False 也包括『放行前复核没过』（见下面 prefs_gate 那段）：行原样留在待下，什么都不写。

    三态而不是两态，是因为调用方里有"同一集逐条试候选、试到成功为止"的循环
    （见 _download_candidates）：把两类失败揉成一个 False，那个循环就会
      · qB 抖动时拿同一集的【第二个 hash】再发一次 —— 两份可能都进了 qB，其中一条还留在 pending、
        UI 上永远看不见；
      · 遇到共因失败（下载目录配错/磁盘满）时把该集【全部】候选一次烧成 error，
        而 flush 只挑 pending —— 这一集从此再不会被自动放行，且没有任何提示。
    收到 None 的循环应当【当场收手】，本轮不再试同集的其它候选。

    【并发下不会对同一集放行两份】worker flush 与 UI 补下可能同时挑中同一集的不同源。
    真正扛住这件事的是下面那句『原子占位』：它在【任何 await 之前】就把状态落库成 downloading，
    而 downloading ∈ TRACKED_STATUSES，后到的协程一进来就被上面的幂等短路挡掉。
    单线程事件循环 + 该段内无 await ⇒ 这段本身就是原子的。
    _download_lock 因此是【冗余的保险】：实测去掉它并发测试仍全绿，而去掉原子占位则当场重复下载。
    留着它是为了将来万一有人往这段里加 await。
    force=True：强制下这一条（无视当前状态、跳过集去重），用于详情页手动指定下载。
    prefs_gate：None＝跟着 force 走（非 force 复核、force 不复核，E-54『force 不受订阅闸约束』不变）；
    True/False 由调用方显式指定 —— 『只补这几集』『挑组补齐』『锁定源兜底 B 步』是有意越过锁定的，传 False；
    修正版替换走 force 越过同集闸，但仍要复核，传 True。
    """
    if not config.QB_ENABLED:
        return False  # 无 qB 模式：只采集元数据，不发送种子（保持 pending）

    async with _download_lock:
        with get_session() as s:
            t = s.get(AnimeTorrent, torrent_id)
            if t is None:
                return False
            # 【占位行永远不许第二条协程进来】(R34 对抗审计 P1) E-49 之后占位段不再清 archived_at，
            # 于是"已归档的可 force 重下"这条例外会把**正在交付中**的已归档行也放进来（downloading +
            # archived_at≠None）—— 双击『下载』= 两条协程交付同一行，两次取种都失败时第二条按
            # orig_status='downloading' 恢复、还把 prev_status 清掉，清扫只能落 pending：已归档行掉出 HAVE，
            # flush 当场为同一集换源下第二份到归档文件所在目录。HEAD 之前靠"锁内清 archived_at"侥幸挡住。
            if t.status == "downloading":
                return False
            if t.status in engine.TRACKED_STATUSES and not (force and t.archived_at is not None):
                return False  # 已在下/已下：幂等短路（force 也不例外）。例外：已归档的可 force 重新下（重新交回 qB）
            if not force and t.status not in DOWNLOADABLE_STATUSES:
                return False  # 非 force：只放行 pending/error；skipped/deleted 需 force 才强制下
            # 【『不属于本季』的行永不自动下】(E-77 C) 兜底总闸：各自动/批量入口的候选里都已剔掉它，这里再挡一次，
            # 免得哪条前置过滤漏改。与下面的放行前复核同口径：在 HAVE 去重之前、什么状态都不写、返回 False（不是 None，
            # 别让批量补下因为一条别季行整批收手）。force（用户对准这一条点『下载』）不受影响。
            if not force and t.foreign_season:
                log.info("这条标了『不属于本季』，自动路径不下它，留在原状态 - #%s %s", torrent_id, t.raw_title)
                return False
            # 【放行前按番此刻的偏好复核】(r39 D4) 调用方的候选是在 await 之前一次选好的，而每次交付最长 180 秒：
            # flush 一轮放行十几集的途中，用户改了锁定源 / 版本关键词、点了忽略或打回待确认，后面那些条目
            # 照旧按旧偏好下出去（下错组的那份盘上多一份，忽略了的番还在下）。这里在锁内、任何 await 之前再核一次。
            # 判据与 flush / 即时下 / 补下同口径（锁定源精确相等、_kw_match、is_subscribed），改其中一处要一起改。
            # 放在 HAVE 去重之前：被挡的行不能被顺手标成 skipped。返回 False 而不是 None：None 会让批量补下
            # 因为某一部番中途被忽略就把其它番整批停掉；同集剩下的候选也是按旧偏好选的，会逐个 False，不改任何状态。
            if (not force) if prefs_gate is None else prefs_gate:
                a0 = s.get(Anime, t.anime_id) if t.anime_id else None
                if not is_subscribed(a0):
                    log.info("放行前复核：番已不在订阅中（忽略/打回待确认/已完结停订），这条留在待下 - #%s %s",
                             torrent_id, t.raw_title)
                    return False
                if a0.pref_source and a0.pref_source != (t.source or ""):
                    log.info("放行前复核：本番此刻锁定 %s、这条是 %s，留在待下 - #%s %s",
                             a0.pref_source, t.source, torrent_id, t.raw_title)
                    return False
                if a0.pref_keyword and not _kw_match(a0.pref_keyword, t.raw_title):
                    log.info("放行前复核：没命中本番此刻的版本关键词『%s』，留在待下 - #%s %s",
                             a0.pref_keyword, torrent_id, t.raw_title)
                    return False
            anime_id = t.anime_id
            episode = t.episode
            season = t.season
            title = t.anime_title
            orig_status = t.status   # 供失败恢复：force 从终态(deleted/excluded)重下若失败，别降级成会触发复活/重下的 error
            orig_archived = t.archived_at   # 同上：force 重下【已归档】的集若失败，要把归档标记原样放回去
            # 这四个 qB 实时态进锁时【不】清（E-49：挪到交付成功那一刻再清），但 await 期间 sync 可能碰过它们。
            # 失败要恢复原状态时必须连它们一起放回：只还状态不还进度，归档/停滞行会重新满足
            # in-flight（TRACKED 且 progress<1）→ sync 查不到 → 两轮后判 error →
            # 盘上的文件脱离 HAVE_STATUSES，UI 再没有入口能删它，同集还会被自动重下一份。
            orig_qb = (t.qb_progress, t.qb_state, t.qb_synced_at, t.qb_progress_at)
            # 跨表【不】去重：番剧/剧场版各下到各自目录（用户要各归各、重复提交也接受）。qB 按 hash 物理去重、
            # 不会真下两遍；某侧删文件后另一侧由 sync 落 error——不再造 progress=1 的幽灵 pointer（曾致删/下竞态静默丢文件）。
            # 同集去重：同一 (anime_id, 集) 已有别的种子在下/已下、或【该集已删】→ 跳过（force 时不去重，强制下这条）。
            # 判据是 _COVERED_SQL（E-73）：只删了重复份的 deleted 不挡（留下那份死了还得能补回来）；
            # 删的是该集最后一份（ep_dropped）＝这一集不要了，挡。这是 7 个非 force 入口的兜底总闸
            # （即时下 / flush / 补下该番 / 补下全部 / 补齐下发 / 锁源补 / 单部作品下发），前置过滤与它必须同口径。
            # 只对【正集】去重：特别篇(-1)/未知集(-2) 除单部作品下发外（-2，那条路径自己按 _covered 挡，见 deliver_single_works），
            # 只可能由 force 路径进来（其余自动/批量路径都被 auto_downloadable_ep 挡在外面），而 force 本就不走这道闸——
            # 同一部番的多个特别篇、多个批量包彼此不是同一集，逐条点就该逐条下。
            if not force and auto_downloadable_ep(episode) and anime_id:
                # 歧义段((O,T]，见 ambiguous_range)按 (集号,源) 去重：那一段同键的两行不一定是同一集，
                # 只按集号挡会把真·另一集永久压成 skipped。口径必须与 flush/补下逐字一致。
                _amb = ambiguous_range(s.get(Anime, anime_id))
                _same_src = [AnimeTorrent.source == (t.source or "")] if (
                    _amb and _amb[0] < episode <= _amb[1]) else []
                dup = s.exec(select(AnimeTorrent).where(
                    AnimeTorrent.anime_id == anime_id,
                    AnimeTorrent.episode == episode,
                    _COVERED_SQL,                             # 含 stalled：instant 路径不经 flush 的 have_eps，
                    AnimeTorrent.id != torrent_id,           # 这里是它唯一的集去重闸，口径必须与 flush 一致
                    *_same_src,
                )).first()
                if dup is not None:
                    t.status = "skipped"
                    s.add(t)
                    s.commit()
                    log.info("跳过重复集 - %s 第%s季 第%s集（已有一份或该集已删）", title, season, _ep_log(episode))
                    return False
            # 【该集已删时 force 失败不许假承诺】(E-73) 用户在"该集已删"的集上点『下载』要的是这一条；
            # 失败后若照常排进重试队列 / 落回待下，页面会挂"X 之后自动重发 / 等它回来自动重发"，
            # 而 flush 与同集闸都认这一集"有着落"、永远不会重发它。从终态/已归档/停滞出发的走 _keep_orig 恢复原态，不归这里管。
            # 只对正集判（r39 F17）：粗键会把同番所有特别篇 / 未知集当成"同一集"，删了 SP1 再 force 下 SP2 失败时
            # 会被说成"该集已删"。-1/-2 本来就不自动重发（_retry 落 error），用不着这句提示。
            _dropped_any = False
            if force and anime_id and auto_downloadable_ep(episode):
                _amb_f = ambiguous_range(s.get(Anime, anime_id))
                _dropped_any = s.exec(select(AnimeTorrent.id).where(
                    AnimeTorrent.anime_id == anime_id, AnimeTorrent.episode == episode,
                    AnimeTorrent.status == "deleted", AnimeTorrent.ep_dropped == True,   # noqa: E712
                    AnimeTorrent.foreign_season == False,   # noqa: E712  别季行的标记不起作用（同 _covered）
                    AnimeTorrent.id != torrent_id,
                    *([AnimeTorrent.source == (t.source or "")] if (
                        _amb_f and _amb_f[0] < episode <= _amb_f[1]) else []),   # 分组同 dedup_key
                )).first() is not None
            t.status = "downloading"  # 原子占位：先落库再 await，后到的协程一进来就被短路挡掉
            # 【记下占位前的状态】(E-49) 协程活不到回写那一步（进程被杀 / 库抖）时行停在 downloading，
            # sweep_stale_delivering 按它还原（先问 qB，见那里的 E-57 段），而不是一律写成 pending。
            # 归档标记与 qB 实时态【不在这里清】：清了就得靠回写放回去，崩溃时放不回。
            # 交付成功那一刻再清（见下面 save_path 那段），失败路径的 _keep_orig 照旧原样放回。
            t.prev_status = orig_status
            # 【登记"本协程真的在管这一行"】(R24) 落库的 downloading 只说明"某进程某一刻开始交付"，
            # 不说明"此刻真的有协程在管"。回写撞上库抖动时异常直接冒出去、行永久停在 downloading，
            # 而它既不被 sync 复查、又占着 HAVE_STATUSES、还把切库/迁移永久拒死。
            # 登记与注销都在外层包装的 `with engine.delivering(...)` 里（R35 收敛到一处，见那里）。
            s.add(t)
            s.commit()
            url = t.download_url
            info_hash = t.info_hash
            a = s.get(Anime, anime_id) if anime_id else None
            # 季度/番名/季号统一由 _anime_path_parts 算（与 anime_save_path 同口径，B2）：季度/季号以 bgm 纠正后的
            # Anime 为准（种子行是入库快照、重识别后会过时；有下载时 keep_path 已锁死 a.quarter 与名字）；名字优先 bgm 日文原名。
            quarter, folder_name, season = _anime_path_parts(a, t)
            # 推送正文用的名字在这儿定（还在会话里）：bgm 纠正后的展示名，没识别的番才退回种子解析名。
            # (R36 体检 notify-6) 以前是 `t.anime_title[集号]`：同一部番三种写法、跨季同集号分不清。
            shown = display_of(a) if a is not None else title
            single = a is not None and engine.is_single_work(a.platform, a.total_episodes)

    # 失败落定态：从用户终态(deleted/excluded) force 重下若失败，恢复原终态而非 error——
    # 否则 deleted→error 会让该集丢掉"该集已删"这份着落（_covered，E-73），被 _revive_orphaned_skipped 复活 skipped 兄弟、
    # flush 自动把用户删过的集重新下回来（违反 deleted『不重下』）。pending/error/skipped 仍落 error。
    # 已归档的集 force 重下失败时也恢复原态（连同下面的 archived_at 一起还原）：
    # 归档＝文件还在盘上、只是从 qB 移除了。取种/交付失败什么都没改变，它仍是「已归档·已下」。
    # 若像以前那样降级成 error：① 该集脱离 HAVE_STATUSES → flush 当场挑同集另一个 pending 源，
    # 一个轮询周期内把第二份下到同一目录；② 详情页删除按钮、delete_anime_files 全按 HAVE 门控，
    # 于是那份归档旧文件在 UI 里再也没有任何入口能标记或删除，成了永久孤儿。
    # 【停滞也要保留原状态】停滞＝半成品文件在盘上、已脱离轮询、明确留给人工处理。
    # 人工点『下载』抢救、取种却暂时性失败时，若把它降级成 error/pending，就同时丢掉了：
    # ① 停滞标记（用户再也找不到这条异常）；② HAVE 身份 —— 于是 flush 当场为这一集换源下第二份，
    # 而半成品文件还在盘上。原状态本身就是最准确的落点，失败什么也没改变。
    _keep_orig = (orig_status in MANUAL_TERMINAL_STATUSES or orig_status == "stalled"
                  or orig_archived is not None)
    fail_status = orig_status if _keep_orig else "error"
    # 【qB 连不上】时的落点：pending 而不是 error。error 不会被 flush 自动重试（见那里注释），
    # qB 一次重启就能把这一轮放行的几十集全打成 error、等人工补下。种子本身没毛病，留在待下，
    # 下轮 flush 自然重发。从终态 force 重下的仍恢复原终态（同 fail_status，别把用户的处理抹掉）。
    # 【该集已删】(E-73) 落 pending 也没人重发（flush 认这一集有着落），落 error 并写明要人再点一次。
    _dropped_key = _dropped_any and not _keep_orig
    _drop_note = "；该集已删，后台不会自动重发，请再点『下载』" if _dropped_key else ""
    defer_status = orig_status if _keep_orig else ("error" if _dropped_key else "pending")

    def _fail(status: str = "", reason: str = "") -> None:
        """失败回写：恢复状态，并把归档标记与进度一起放回去。

        【qb_progress 必须一起还原】E-49 之后进锁时已不再把它清成 0（挪到交付成功那一刻），但 await 期间 sync 可能碰过它。
        归档行本是 sent+progress=1 的已完成态，若失败后只还原 status/archived_at、而进度被改过（<1）又没放回，
        这行就重新满足 _inflight_where（TRACKED 且 progress<1）→ 被 sync 当成在下的种子去问 qB，
        而它早已从 qB 移除 → 两轮宽限后落 error：盘上那份归档文件脱离 HAVE_STATUSES，
        UI 上再没有任何入口能删它，同时集去重闸失效、同集会被自动重下一份到同一目录。
        """
        st = status or fail_status
        _set_status(torrent_id, st)
        with get_session() as s2:
            t2 = s2.get(AnimeTorrent, torrent_id)
            if t2 is not None and t2.status == st:
                t2.fail_reason = reason[:300]
                t2.prev_status = None       # 占位已回写，记号用完即清（E-49）
                if _keep_orig:      # 恢复原状态的同时，把 await 期间 sync 可能碰过的 qB 实时态整组放回
                    t2.archived_at = orig_archived
                    (t2.qb_progress, t2.qb_state,
                     t2.qb_synced_at, t2.qb_progress_at) = orig_qb
                s2.add(t2)
                s2.commit()

    def _retry(reason: str) -> None:
        """暂时性失败 → 排进重试队列：状态回 pending，等 retry_at 到点由 flush 自动重发。
        退避表用满就落 error 留人工（整机断网期间除外：按最后一档继续排队，r39 D7b）。从终态(deleted/excluded/已归档) force 重下的不进队列——
        恢复原终态即可，否则用户特意删过的集会被自动重下回来。"""
        # 【只有 flush 真会重发的行才进队列】否则 UI 会挂出"某时刻后自动重发"，而后台永远不动它：
        # · 终态(deleted/excluded/已归档) force 重下 —— 恢复原终态，不该被自动下回来
        # · 特别篇(-1)/未知集(-2) —— flush 明确不放行它们（见 auto_downloadable_ep），排队等于骗人。
        #   落 error 反而对：详情页会显示失败 + 真实原因，人工对准那条点『下载』即可重试。
        # · 该集已删(E-73) 的集上 force 的 —— 同理，flush 认这一集有着落，不会重发它。
        if _keep_orig or not auto_downloadable_ep(episode) or _dropped_key:
            _fail(reason=reason + _drop_note)
            return
        with get_session() as s2:
            t2 = s2.get(AnimeTorrent, torrent_id)
            if t2 is None:
                return
            nxt = engine.next_retry_at(t2.retry_count)
            if nxt is None and health.network_down():
                # 【整机断网期间用满不转失败】(r39 D7b) 退避表合计约 40 小时，断网更久时这一集会落 error，
                # 而 error 不会被 flush 自动重试 —— 网络恢复后也没人重发，就是漏集。整机断网时这次失败
                # 说明不了种子有毛病，按表的最后一档继续排队；只认"所有源都连不上"，单个站挂了照旧用满落 error 告警。
                _last = engine.retry_backoff_min()[-1]
                nxt = datetime.now() + timedelta(minutes=_last)
                log.warning("整机断网：退避表已用满也不转失败，按最后一档 %d 分钟后再试 - %s", _last, title)
            t2.prev_status = None           # 占位已回写（E-49）
            if nxt is None:
                t2.status, t2.retry_at = "error", None
                log.error("重试 %d 次仍失败，落失败等人工 - %s：%s", t2.retry_count, title, reason)
                # 【失败通知不在这里发】_fail 是同步嵌套函数，await 不了；更重要的是这条路径是
                # 交付主链路，不该为了一条旁枝通知增加任何风险。失败/停滞由 sweep_alerts 统一报，
                # 那里还能顺带合并（批量补下一次落好几条 error，逐条推送本身就是噪声）。
            else:
                t2.status, t2.retry_at = "pending", nxt
                t2.retry_count += 1
                log.warning("暂时性失败，第 %d 次重试排在 %s - %s：%s",
                            t2.retry_count, nxt.strftime("%H:%M"), title, reason)
            t2.fail_reason = reason[:300]
            s2.add(t2)
            s2.commit()

    # 组装保存路径（含越界校验），TV 按设置可加 Season N 子目录
    save_path = engine.build_save_path(quarter, folder_name, season=season,
                                       sub_dir=config.ANIME_DOWN_PATH)
    if save_path is None:
        log.error("拒绝越界保存路径 - %s -> %s / %s", title, quarter, folder_name)
        # 【留在待下，不记失败】(r38) 这是下载目录配置的毛病，跟这一条种子无关：以前记 error，flush 不重试 error，
        # 只有一个候选的集就此卡死，填好目录之后也只能一集集手动补下。放回待下，配置一改好下一轮自然接上。
        _fail(status=defer_status,
              reason=("未配置下载目录，请到设置页填『工作目录』"
                      if not (config.DOWN_PATH or config.ANIME_DOWN_PATH)
                      else "拒绝越界保存路径（检查下载目录设置）") + _drop_note)
        # None 而不是 False：路径算不出来是【下载目录配置】的毛病，同一集换个源照样算不出来。
        # 返回 False 会让调用方的候选循环把该集剩下的候选全部烧成 error。
        return None
    stage = "取种"
    try:
        data = await engine.fetch_torrent_bytes(url)
        stage = "交付"
        # 分类不带后缀（可在设置页改名，见 config.QB_CATEGORY_ANIME），标签只放季度
        # （qB 里按分类归大类、按标签筛季度）
        ok = await engine.add_to_qb(data, save_path, config.QB_CATEGORY_ANIME, quarter,
                                    info_hash=info_hash)
    except asyncio.CancelledError:
        # 被取消（关停等）→ 复位，别永久卡 downloading。走 _retry 而不是写死 pending：
        # 从 deleted/excluded 强制重下时若正好被取消，写 pending 会让该集不再含任何"已处理"状态，
        # 于是被 _revive_orphaned_skipped 复活 + flush 自动重下——用户删掉的集又被下回来。
        # 取种最长 180s，这期间关程序就会中招，窗口并不小；下次启动重发一次即可，不该留个 error。
        _retry(f"关停中断（{stage}中）")
        raise
    except Exception as e:
        if stage == "取种":     # 源站超时/502/DNS…——与种子本身无关，排进重试队列
            _retry(f"取种失败：{fetch.redact(e)}")
        else:                   # 交付阶段的意外异常：不在约定的重试范围内，落失败留人工看
            # 【脱敏】(R21) fail_reason 会**持久化进库**并在详情页展示，异常的 str() 带完整 URL。
            # 番剧侧的 download_url 来自公开 RSS、通常没有凭据，但同一段代码也服务于人工补下，
            # 而 redact 的代价是零 —— 四处一起套，别再留一处例外（那正是这类缺陷复发的方式）。
            log.error("下载失败 - %s - %s", title, fetch.redact(e))
            _fail(reason=f"交付异常：{fetch.redact(e)}")
        return False

    if ok is None:             # qB 连不上：留在待下，下轮 flush 自动重发（别记 error 要人工）
        log.warning("qB 连不上，%s - %s 第%s季 第%s集",
                    "该集已删、不会自动重发（落失败等人再点）" if _dropped_key else "本集留待下轮重发",
                    title, season, _ep_log(episode))
        _fail(defer_status, reason=("qB 连不上" + _drop_note) if _dropped_key else "qB 连不上，等它回来自动重发")
        return None            # 系统性：调用方别拿同集的另一个 hash 再发一次（两份都可能进 qB）
    if not ok:
        # qB 明确拒了这一条。成因里既有"这条自己的毛病"（种子无效），也有共因（路径不可写/磁盘满），
        # 但 qB 不告诉我们是哪种，只能按可换源处理——换源若也拒，各自记各自的 error，语义仍是对的。
        _fail(reason="qB 未接受（种子无效 / 保存路径不可写 / 磁盘满）")
        return False
    with get_session() as s:   # 记实际保存路径：改季度/重绑后据此移动或提醒旧位置
        t = s.get(AnimeTorrent, torrent_id)
        if t is not None:
            t.save_path = save_path
            # 交付成功 → 清空重试痕迹，下次再失败从头退避
            t.retry_count, t.retry_at, t.fail_reason = 0, None, ""
            # 重新下（从已归档/停滞/终态出发）：到这一刻才清归档标记 + 重置 qB 实时态，让它作为
            # 『全新在下』被重新跟踪、从新完成点重算归档倒计时 —— 否则会带着旧 qb_progress=1/旧完成时间，
            # 被下一轮完成归档立刻再归档掉。(E-49) 以前在进锁占位时就清，崩溃后放不回来。
            t.archived_at = None
            t.qb_progress, t.qb_state, t.qb_synced_at, t.qb_progress_at = 0.0, "", None, None
            t.prev_status = None
            s.add(t)
            if force and not t.foreign_season:
                # 【用户亲手又要了这一集】(E-73) 能交付进"该集已删"那一集的只有 force；按粗键清掉同集的标记，
                # 以后这一份死了（被清回待下 / 落 error）后台照常补。清多了只会多下。
                # 别季行（E-77）不算"又要了本季这一集"：它不占本季集号，清了会把本季那一集自动下回来。
                engine.clear_ep_dropped(s, t.anime_id, t.episode)
            s.commit()
    if config.QB_SYNC_STATUS:
        _set_status(torrent_id, "sent")
        engine.qb_kick.set()   # 唤醒 qB 同步循环，立即开始跟这个新交付的种子
    else:
        engine.settle_sent(AnimeTorrent, torrent_id)  # 关跟踪：发送即已下，落定 qb_progress=1、脱离 in-flight
    log.info("已加入qB - %s 第%s季 第%s集", title, season, _ep_log(episode))
    await notify_event("delivered", f"{shown} 第{season}季 {_ep_text(episode, single)}" if season
                       else f"{shown} {_ep_text(episode, single)}")
    return True


def _set_status(torrent_id: int, status: str) -> None:
    engine.set_torrent_status(AnimeTorrent, torrent_id, status)


def _revive_orphaned_skipped() -> None:
    """换源兜底：某集的胜出源事后转 error（qB 侧失败/消失），而该集已无在下/已下/已删时，把当初被同集去重
    压成 skipped 的兄弟种子放回 pending——否则 flush/补下都只挑 pending/error、永不碰 skipped，该集会永久卡死
    在唯一失败源上、别的可用源被 skipped 终态排除。只对『已确认未拒绝』的自动番生效；"该集已删"（删的是最后一份，
    E-73）的集不复活（用户不要这一集了，与 restore_anime 口径一致）。幂等：skipped→pending 后不再是 skipped，收敛于源数上限。"""
    with get_session() as s:
        auto_ids = set(s.exec(select(Anime.id).where(
            *subscribed_where())))
        if not auto_ids:
            return
        # 【先问"哪几部番有触发行"】下面的复活条件要求同一个 dedup_key 组里出现
        # error / excluded / pending 且 retry_count>0 之一，而 dedup_key 的第一元恒是 anime_id ——
        # 没有任何触发行的番，它名下的行不可能进任何一个被复活的组。先用一条只回番 id 的查询把范围
        # 收到"有触发行的番"：稳态（没有失败/排除/重试中的行）直接返回，不必把只增不减的已下行整表拉进 Python。
        # 触发判据必须与下面循环里往 sts 里加 error / excluded / pending_failing 的三处逐字对应：
        # 这里写窄了，被漏掉的那种形状的集就永久卡在失败源上（漏集）。
        auto_ids = set(s.exec(select(AnimeTorrent.anime_id).where(
            AnimeTorrent.anime_id.in_(auto_ids), AnimeTorrent.foreign_season == False,   # noqa: E712
            or_(AnimeTorrent.status.in_(("error", "excluded")),
                and_(AnimeTorrent.status == "pending", AnimeTorrent.retry_count > 0))).distinct()))
        if not auto_ids:
            return
        # 只取判断要用的那几列：这一段几乎是全表扫（error+skipped+excluded+pending+已处理的全部状态），
        # 整行 ORM 装配的开销随 sent 行数线性增长，而下面只用到投影出来的这几列。
        # 真正要改写的那几行在下面按 id 单独取（通常只有个位数）。
        # 『不属于本季』的行（E-77 C）整个不取：它不复活（永不自动下），它的 error/排除也不算"本季首选源不行了"。
        # foreign_season 列仍要投影出来 —— 下面的 _covered 读它。
        rows = list(s.exec(select(AnimeTorrent.id, AnimeTorrent.anime_id,
                                  AnimeTorrent.episode, AnimeTorrent.status,
                                  AnimeTorrent.source, AnimeTorrent.retry_count, AnimeTorrent.ep_dropped,
                                  AnimeTorrent.foreign_season).where(
            AnimeTorrent.anime_id.in_(auto_ids), AnimeTorrent.foreign_season == False,   # noqa: E712
            AnimeTorrent.status.in_(("error", "skipped", "excluded", "pending") + HANDLED_STATUSES))))
        # 【分组键必须与 flush 同口径：dedup_key，不是 (番, 集)】歧义段（O<T 的番在 (O,T] 上
        # 两套编号重叠）里，同一个集号在不同源下指的是【不同的集】——flush 正因如此才按
        # (番,集,源) 去重。这里按 (番,集) 分组的话，B 源那条已 sent 的"第 5 集"会把
        # A 源真正失败的"第 5 集"一起算进同一组，组里出现 HANDLED ⇒ 判定"该集已有着落" ⇒
        # A 源的 skipped 兄弟永远不会被复活，那一集永久卡死在唯一失败源上。
        amb_map = {a.id: ambiguous_range(a) for a in s.exec(
            select(Anime).where(Anime.id.in_(auto_ids)))}
        by_ep: dict = {}
        for r in rows:
            sts = by_ep.setdefault(dedup_key(amb_map.get(r.anime_id), r.anime_id, r.episode, r.source), set())
            sts.add(r.status)
            if r.status == "pending" and (r.retry_count or 0) > 0:
                sts.add("pending_failing")
            if _covered(r):
                sts.add("covered")
        # 目标集：首选那条已经不行了 —— 失败（error）、被人工排除（excluded），或取种失败正在退避重试
        # （pending 且 retry_count>0）—— 且该集没有着落（_covered：无 sent/downloading/stalled，也不是"该集已删"）。
        # stalled 也算有着落 → 不复活兄弟源：停滞的那条留人工处理，不自动换源（与 flush 阻断口径一致）。
        # (E-73) 以前任何 deleted 都挡：只删了重复份、留下那份后来死了的集，兄弟永远回不来。现在只挡"该集已删"。
        # (r38) 以前只认 error：首选被排除时兄弟永远回不来（该集永久漏掉）；首选取种失败时要等退避用完
        # （约 40 小时）落 error 才轮到兄弟。最坏的结果是同集多下一份，比漏集好。
        revive = {k for k, sts in by_ep.items()
                  if "skipped" in sts and ({"error", "excluded", "pending_failing"} & sts)
                  and "covered" not in sts}
        if not revive:
            return
        ids = [r.id for r in rows
               if r.status == "skipped" and dedup_key(amb_map.get(r.anime_id), r.anime_id, r.episode, r.source) in revive]
        changed = 0
        for tid in ids:                    # 只把真要改的那几行取成 ORM 实例
            t = s.get(AnimeTorrent, tid)
            if t is not None and t.status == "skipped":
                t.status = "pending"
                s.add(t)
                changed += 1
        if changed:
            s.commit()
            log.info("换源兜底：复活 %d 个被去重的 skipped 兄弟（该集首选源已失败/被排除/取种失败在重试）", changed)


async def qb_precheck() -> bool:
    """交付前探一次 qB：连得上返回 True。qB 未启用时恒 True（那是"不下载"，不是"故障"）。

    【这几处交付入口共用它】flush / 逐番补下 / 批量补下 / 补齐下发 / 只补这几集。一个 GET 的代价，换掉"整轮几十集
    逐个去源站取种、再逐个发给一个根本不在的 qB"。

    顺带发状态型通知：**只在"连上↔连不上"翻转的那一刻**各发一条。电平触发的话，
    qB 关机一夜就是几十条一模一样的推送（这条预检每轮都跑）。
    """
    if not config.QB_ENABLED:
        return True
    global _qb_down_rounds
    alive = await engine.qb.reachable()
    await notify_state("qb_down", not alive,
                       QB_DOWN_TEXT, QB_UP_TEXT)
    # 【只在翻转时记 WARNING】(r37) 以前每轮一行，断网 30 小时记了 213 次。之后每 12 轮记一行 INFO。
    if not alive:
        _qb_down_rounds += 1
        if _qb_down_rounds == 1:
            log.warning("qB 连不上，本轮不放行下载（种子留在待下，qB 恢复后自动继续）")
        elif _qb_down_rounds % 12 == 0:
            log.info("qB 仍然连不上，已连续 %d 轮不放行下载", _qb_down_rounds)
    else:
        if _qb_down_rounds >= 2:
            log.info("qB 恢复，继续放行下载（之前连续 %d 轮连不上）", _qb_down_rounds)
        _qb_down_rounds = 0
    return alive


_qb_down_rounds = 0     # qb_precheck 连续判"连不上"的轮数（只用来给日志降噪）


async def flush_ready_downloads(qb_alive: bool | None = None) -> int:
    """缓冲窗口 + 严格优先级：每轮跑一次。

    对『自动下载且已确认』的番，把待下种子按 (anime_id, 集) 归组——因为按番的真实身份
    分组，不同组不同写法的同一集会算作同一集，天然只留一份。每集首次被发现后满
    config.ANIME_DOWNLOAD_GRACE_MIN 分钟才放行，到点从该集所有种子挑优先级最高的下一份（错误的排后，
    留作降级）。特别篇(-1)/未知集(-2) 一律不放行（见 auto_downloadable_ep）。返回实际触发下载的数量。
    """
    # 交付前先探一次 qB：一个 GET 的代价，换掉"整轮几十集逐个去 nyaa 取种、再逐个发给一个根本
    # 不在的 qB"。qB 掉线时本轮一行不动，种子留在待下，等它回来自然继续。
    # （中途才挂掉的由 download_anime_torrent 的 defer_status 兜住，两处配合才没有重试风暴：
    #   掉线期间每轮只多花这一个 GET。）
    # qb_alive 由 poll_once 在本轮开头探过一次并传下来（见 process_item 的说明）——
    # 复用它，别在同一轮里对同一个 qB 探第二次。零散入口不传，照旧自己探。
    if not (qb_alive if qb_alive is not None else await qb_precheck()):
        return 0
    _revive_orphaned_skipped()   # 先把『首选源已失败、该集无其它下载』的 skipped 兄弟放回 pending，本轮即可换源
    grace = timedelta(minutes=max(0, config.ANIME_DOWNLOAD_GRACE_MIN))  # 负值会使门槛永假、废掉多源补齐，钳到 0
    now = datetime.now()
    chosen: list[int] = []
    with get_session() as s:
        auto = list(s.exec(
            select(Anime).where(*subscribed_where())
        ))
        auto_ids = {a.id for a in auto}
        pref_map = {a.id: a.pref_source for a in auto if a.pref_source}
        kw_map = {a.id: a.pref_keyword for a in auto if a.pref_keyword}
        if not auto_ids:
            return 0
        # 『该集有着落』阻断自动换源的集，统一用 _COVERED_SQL（E-73）：HAVE（sent/downloading/stalled）
        # 含 downloading（在下的交付，不必再挑同集别的）+ stalled（停滞异常，留人工、不自动换源）；
        # 再加"该集已删"（删的是最后一份＝这一集不要了）。只删了重复份的 deleted 不算，同集照常补。
        # 【只取两列】这里只要 (番, 集) 这个去重键。整行 ORM 装配是本函数最贵的一步，而 sent 是只增
        # 不减的终态、行数随挂机线性增长：仓库自测 9700 行时光装配就 150ms（13 条 SQL 本身才 7ms），
        # 这期间事件循环整个停摆（页面/qB 同步/剧场版扫描一起卡）。列投影后同样的活儿只剩几毫秒。
        # 歧义段（O<T 的番在 (O,T] 上两套编号重叠）按 (番,集,源) 去重，其余按 (番,集)——见 dedup_key。
        amb_map = {a.id: ambiguous_range(a) for a in auto}
        have_eps = {dedup_key(amb_map.get(aid), aid, ep, src)
                    for aid, ep, src in s.exec(select(
                        AnimeTorrent.anime_id, AnimeTorrent.episode, AnimeTorrent.source).where(
                        _COVERED_SQL)).all()}
        groups: dict = {}
        # 只自动放行 pending：error 不在这里无限重试（高优先级失败→本组还有 pending 低优先级自然降级；
        # 全 error 则本轮不重试，留给人工补下）。
        # retry_at 未到点的跳过——重试退避全靠这一条落地（人工补下不走这里，不受退避约束）
        #
        # 【列投影 + 番过滤下推，与上面 have_eps 那条同口径】本函数一轮有三条对 animetorrent
        # 的查询，早先只有两条做了投影，漏的偏偏是最大的这一条：它取整行 ORM、且把"这条属不属于
        # 订阅中的番"放在 Python 里逐行 `if t.anime_id not in auto_ids: continue`。
        # 上面那条注释担心的增长模型对这条同样成立——pending 会随"发现了但还没到放行条件"
        # （缓冲窗口内、锁定源不匹配、关键词不匹配、-1/-2 集）持续累积，而它们每轮都要被完整装配一遍。
        # 真库量过（1649 条种子、59 部订阅中）：这条 SQL 本身 8.68ms→3.16ms，
        # 取回行数 1092→790（少掉的 302 行属于没在订阅的番，原本白装配一遍再丢掉）。
        # ORM 整行装配的开销不在这个数里，那部分省得更多。
        # 循环体不用改：_PLAN_COLS 覆盖了这里用到的全部列（id/anime_id/status/episode/source/
        # raw_title/priority/created_at/retry_count/retry_at），engine.pick_order 也已经按
        # "喂进来的可能是 Row"写了 getattr 兜底。
        for t in s.exec(select(*_PLAN_COLS).where(
                AnimeTorrent.status == "pending",
                AnimeTorrent.anime_id.in_(auto_ids),
                AnimeTorrent.foreign_season == False,   # noqa: E712  『不属于本季』的永不自动下（E-77 C）
                or_(AnimeTorrent.retry_at.is_(None), AnimeTorrent.retry_at <= now))):
            lock = pref_map.get(t.anime_id)
            if lock and lock != (t.source or ""):
                continue  # 锁定源：这部番只收锁定组的种子；别的源这里不下（停更满 N 天的兜底另走 deliver_lock_fallback，E-74）
            kw = kw_map.get(t.anime_id)
            if kw and not _kw_match(kw, t.raw_title):
                continue  # 版本关键词：只收命中该版本的（硬锁、不兜底）
            if not auto_downloadable_ep(t.episode):
                continue   # 特别篇(-1)/未知集(-2) 不自动下，到详情页对准那条点『下载』（见 auto_downloadable_ep）
            groups.setdefault(dedup_key(amb_map.get(t.anime_id), t.anime_id, t.episode, t.source),
                              []).append(t)

    def _pick(ts, aid):
        # prefer_fresh=True：与标注侧（_download_candidates）、补下侧【同一个口径】。
        # 这里的 status 恒是 pending（上面的 SQL 就这么筛的），所以起作用的只有第二个键
        # "失败过的往后排"——而 pending 里确实有失败过的：暂时性失败会留在 pending 上
        # 排队重试（retry_at + retry_count），详情页把它标成『重试中·第N次』。
        # 不加这个键的话，同集里那条已经失败过 3 次的会因为优先级高而每轮都被再挑一次，
        # 健康的兄弟永远轮不到；而标注侧看到的『将下载』又是另一条——两边分家。
        return engine.pick_best(ts, pref_map.get(aid), prefer_fresh=True)

    for key, ts in groups.items():
        if key in have_eps:
            continue  # 这一集已有一份
        first_seen = min(t.created_at for t in ts)
        if now - first_seen < grace:
            continue  # 缓冲窗口未到，等偏好组
        chosen.append(_pick(ts, key[0]).id)  # key[0] 恒为 anime_id（见 dedup_key）

    n = 0
    for tid in chosen:
        if await download_anime_torrent(tid):
            n += 1
        # 单次取种上限 180 秒，积压几十集时整段没有别的"在动"信号，会被看守判成采集停摆
        health.touch()
    return n


# ---------------- 给 UI 的查询 ----------------

def overview() -> dict:
    """概览页所需的全部聚合数据，一次性算好；页面只负责渲染。"""
    with get_session() as s:
        animes = list(s.exec(select(Anime).options(_NO_SUMMARY).where(Anime.rejected.is_not(True))))  # 非拒绝（含待确认）
        rejected = s.exec(select(func.count()).select_from(Anime)
                          .where(Anime.rejected == True)).one()  # noqa: E712
        groups = list(s.exec(select(SourceGroup)))
        all_aq = list(s.exec(select(Anime.id, Anime.quarter)))  # 所有 TV 番(含待确认/忽略)的 id+季度
        # 种子维度全用 SQL 聚合（GROUP BY count / DISTINCT）：种子攒到几千条也不把整表拉进内存，
        # 只在库内算完返回几个数字——CPU/内存/DB 传输都轻。
        status = {st: c for st, c in s.exec(
            select(AnimeTorrent.status, func.count()).group_by(AnimeTorrent.status))}
        total_torrents = s.exec(select(func.count()).select_from(AnimeTorrent)).one()
        src_total = {src: c for src, c in s.exec(
            select(AnimeTorrent.source, func.count()).group_by(AnimeTorrent.source))}

    confirmed = [a for a in animes if a.confirmed]
    pending_c = [a for a in animes if not a.confirmed and a.bangumi_id]  # 待确认=已匹配未确认；未匹配的算『富集失败』

    # 各季度总番数（含待确认/待识别/已忽略）——供下面的 3 桶分解用
    total_by_q = Counter((q or "未知") for _, q in all_aq)
    aid_q = {aid: (q or "未知") for aid, q in all_aq}
    # 【按四位年排】季度键的年份只有两位，纯字符串比较下 '99D' > '26C'，
    # 1999 年的番会排到当季前面（仪表盘的季度分布条同样中招，不只是番剧列表）。
    qs = sorted((q for q in total_by_q if q != "未知"), key=quarter_sort_key, reverse=True)
    if "未知" in total_by_q:
        qs.append("未知")

    # 各季度番剧按流水线 3 桶：订阅(已确认)/审核(未确认待处理=待确认+待识别)/忽略(已拒绝)，互斥、和=该季总番数
    nonrej_ids = {a.id for a in animes}
    sub_by_q = Counter((a.quarter or "未知") for a in animes if a.confirmed)
    rev_by_q = Counter((a.quarter or "未知") for a in animes if not a.confirmed)
    ign_by_q = Counter(aid_q[aid] for aid, _ in all_aq if aid not in nonrej_ids)
    by_quarter_state = [(q, sub_by_q.get(q, 0), rev_by_q.get(q, 0), ign_by_q.get(q, 0)) for q in qs]

    # 各来源：种子数
    # 只回 (源, 种子数)：第三元『各源已下数』页面从没读过（环图只用前两元），白挂一条 GROUP BY
    by_source = sorted((((src or "?"), cnt) for src, cnt in src_total.items()),
                       key=lambda x: -x[1])

    split = pending_breakdown()   # 待下拆 将下载/备用/待确认/未知 等几类（全部分类见 pending_breakdown），算一次给 KPI 与状态区共用
    return {
        "kpi": {
            "gaps": len(episode_gaps(animes)),   # 缺集的番（判据见 missing_episodes；只判在追的）
            "tracking": len(confirmed), "fail": sum(1 for a in animes if not a.bangumi_id),
            "confirm": len(pending_c), "rejected": rejected,
            "done": status.get("sent", 0),
            "torrents": total_torrents,
        },
        # 八种应用侧 status 全列（含 deleted/excluded）：仪表盘『种子数』号称"各状态之和"，
        # 漏列任何一种都会让页面数字对不上——用户用了『已删除/已排除』后尤其明显。
        # 八状态【全集】取自 engine，别再手抄：仪表盘对用户承诺"种子数 = 各状态之和"，
        # 将来加第 9 个状态时漏改这里，页面数字就会静默对不上（且不报错）
        "status": {k: status.get(k, 0) for k in engine.ALL_STATUSES},
        "pending_split": split,
        "by_quarter_state": by_quarter_state,
        "by_source": by_source,
        "enriched": (sum(1 for a in animes if a.bangumi_id), len(animes)),
        "groups": [(g.name, g.site, g.policy, g.priority, g.enabled)
                   for g in sorted(groups, key=lambda g: -g.priority)],
        "config": {"qb": config.QB_ENABLED, "poll_on": config.ANIME_POLL_ENABLED,
                   "poll": config.ANIME_POLL_INTERVAL, "grace": config.ANIME_DOWNLOAD_GRACE_MIN,
                   # 采集轮末写的运行时键（R36 ux-5）：上一轮结束 / 上次至少一个源抓到 / 上一轮没抓到的源名
                   "poll_last": config.ANIME_POLL_LAST, "poll_ok_last": config.ANIME_POLL_OK_LAST,
                   "poll_failed": [x for x in (config.ANIME_POLL_FAILED or "").split("\n") if x]},
        "qb": engine.qb_summary(AnimeTorrent),
    }


# 列表/仪表盘取番时不带『简介』这一列（r37 #22）：它占 anime 行字节的 74%，而列表上一个字都不显示 ——
# 仪表盘每轮 1.7 MB → 0.8 MB。简介只有详情页用，那边走 get_anime 另取整行。
# 【拿到的行别去读 .summary】会话关了之后读延迟列会抛 DetachedInstanceError。
_NO_SUMMARY = defer(Anime.summary)


def list_all_anime() -> list[Anime]:
    """管理页统一视图：所有番（含待确认、已拒绝）；组内排序（状态垫底）交给页面。"""
    with get_session() as s:
        return list(s.exec(select(Anime).options(_NO_SUMMARY).order_by(Anime.quarter.desc(), Anime.id)))


def list_rejected_anime() -> list[Anime]:
    """已拒绝的番（『已忽略』页展示，可恢复）。"""
    with get_session() as s:
        return list(s.exec(
            select(Anime).options(_NO_SUMMARY).where(Anime.rejected == True)  # noqa: E712
            .order_by(Anime.quarter.desc(), Anime.id)
        ))


def todo_counts() -> dict:
    """标签栏上的小数字：{"confirm": 待确认几部, "fail": 待识别几部}。口径同 pending_confirm / list_unmatched_anime，一条聚合 SQL。"""
    with get_session() as s:
        rows = s.exec(select(Anime.bangumi_id.is_(None), Anime.confirmed, func.count()).where(
            Anime.rejected.is_not(True)).group_by(Anime.bangumi_id.is_(None), Anime.confirmed)).all()
    return {"confirm": sum(n for nobgm, conf, n in rows if not nobgm and not conf),
            "fail": sum(n for nobgm, _conf, n in rows if nobgm)}


def list_signature() -> tuple:
    """番剧表 / 已忽略两个列表"有没有变"的签名：番的显示字段 + 每部番各状态的种子数与最近入库时刻。
    两条聚合 SQL，切标签时比一下，没变就不重建那一百多张卡片。"""
    with get_session() as s:
        shows = s.exec(select(Anime.id, Anime.display_name, Anime.title, Anime.quarter, Anime.confirmed, Anime.rejected,
                              Anime.bangumi_id, Anime.pref_source, Anime.finished_at, Anime.total_episodes,
                              Anime.rating, Anime.cover_url, Anime.air_date, Anime.ep_start, Anime.ep_offset,
                              Anime.favorite)
                       .order_by(Anime.id)).all()
        # 集号的和：后台把全系列号折成季内号、或用户改了集号，条数和状态都没变，进度和缺集却变了
        rows = s.exec(select(AnimeTorrent.anime_id, AnimeTorrent.status, AnimeTorrent.foreign_season, func.count(),
                             func.max(AnimeTorrent.created_at), func.sum(AnimeTorrent.episode))
                      .group_by(AnimeTorrent.anime_id, AnimeTorrent.status, AnimeTorrent.foreign_season)).all()
    return tuple(map(tuple, shows)), frozenset(map(tuple, rows))


def last_arrivals() -> dict:
    """{番 id: 最近一次有新种子入库的时间戳}，番剧表按它把刚更新的排前面。"""
    with get_session() as s:
        return {aid: t.timestamp() for aid, t in s.exec(
            select(AnimeTorrent.anime_id, func.max(AnimeTorrent.created_at)).group_by(AnimeTorrent.anime_id)) if aid and t}


def pending_episode_counts(anime_ids) -> dict:
    """{番 id: 有几个不同的正集现在就能下}（待下 + 失败，按集数不按条数）。待确认卡片用：点了确认会补下几集。"""
    with get_session() as s:
        return dict(s.exec(select(AnimeTorrent.anime_id, func.count(func.distinct(AnimeTorrent.episode))).where(
            AnimeTorrent.anime_id.in_(list(anime_ids)), AnimeTorrent.episode >= 1,
            AnimeTorrent.foreign_season == False,   # noqa: E712
            AnimeTorrent.status.in_(DOWNLOADABLE_STATUSES)).group_by(AnimeTorrent.anime_id)).all())


def list_unmatched_anime() -> list[Anime]:
    """未匹配 bgm 的番（bangumi_id 为空、未拒绝）——供『待识别』页人工处理。"""
    with get_session() as s:
        return list(s.exec(
            select(Anime).options(_NO_SUMMARY).where(
                Anime.bangumi_id.is_(None), Anime.rejected.is_not(True))
            .order_by(Anime.created_at.desc())
        ))


def source_map() -> dict:
    """{番 id: [来源...]}，含所有有种子的番（管理页据此标『多源 N / 单源 1』）。"""
    from collections import defaultdict
    with get_session() as s:
        # DISTINCT 让库内先去重 (番,来源) 对，返回的行数只与『番×来源』有关，与种子总数无关
        pairs = list(s.exec(select(AnimeTorrent.anime_id, AnimeTorrent.source).distinct()))
    src: dict = defaultdict(set)
    for aid, source in pairs:
        if aid:
            src[aid].add(source)
    return {aid: sorted(v) for aid, v in src.items() if v}


def episode_progress(anime_ids) -> dict:
    """{番 id: (已下集数, 库里有种子的集数)} —— 列表上那个 `12/21` 就是它。

    【为什么按"集号"数而不是按"种子条数"数】同一集常有好几个源各一份种子，
    按条数数出来的比值没有意义（多源番天生就"下得多"）。用户要看的是"这部番的第几集到手了"。

    · 分子 = status ∈ HAVE_STATUSES（sent/downloading/stalled）的【不同正集号】个数。
      口径比 episode_coverage 松：那个还要求 qb_progress >= 1.0（"真下完"，完结判定用），
      而列表这里回答的是"这一集我发出去了没有"，在下的也该算——否则刚放行的一批会显示成没下。
    · 分母 = 该番种子覆盖到的不同正集号个数（含 pending/error/skipped/deleted；人工排除的（excluded）等几类不算，见 _counts_as_seen）。
      也就是"库里一共见过多少集"。分母大于分子 = 有集号还没到手，那正是要查的。

    小数集（11.5）与 -1/-2（特别篇/未知集）都不计：它们不参与"第几集"这个口径，
    与 episode_coverage、auto_downloadable_ep 一致。

    【为什么这个比值能查错】它把两类问题一眼摊开：
      · `7/21` —— 库里有 21 集的种子却只下了 7 集（锁定源锁太死、关键词没匹配上、卡在缓冲窗口）。
      · 比值远超 bgm 的总集数 —— 集号本身就不对（别的季的正片挂到了这条记录下面）。所以 tooltip 里
        要把 bgm 的总集数一起给出来。真库的 anime#6（bgm 记 12 集）原来显示 33/33；r39 起占了 1..12 槽位的
        第一季旧行按 _slot_impostor 不计，显示 24/24（13..36）。这种污染改由 suspect_wrong_binding 的
        『绑定看着不对』横幅和推送来报（它读全量行，不受这里的口径影响）。
    """
    return {aid: (len(have), len(seen)) for aid, (have, seen) in _episode_sets(anime_ids).items()}


def _counts_as_seen(win, ep, status, rel, foreign) -> bool:
    """这一行算不算"库里见过这一集"。_episode_sets（seen/have）与 _tail_anchors（缺集尾巴的锚点）只用它，
    保证 max(seen) 和锚点出自同一批行（两份口径一旦分家，锚点会对不上 max(seen) 那一集）。(r39 A8)
      · 正整数集号（小数集不计，理由同 episode_coverage）；
      · 不是人工排除的：排除了某集唯一的一份，这一集就该显示成缺（r38）；
      · 不是占槽的别季行（_slot_impostor，r39 A6）；
      · 不是用户标了『不属于本季』的行（foreign_season，E-77 C）—— 不论集号在不在 1..T 内都不算：
        它们是别的季的集，算进 seen 只会让本季的缺集提示被超界集号的闸（missing_episodes 的 over）压掉。
        只多报不少报（下齐判定走 episode_coverage，那边超界的别季行照旧计，理由见那里）。
    win 只读 total_episodes / air_date（Anime 或 _AnimeWin 都行）。"""
    return (isinstance(ep, (int, float)) and ep >= 1 and float(ep).is_integer()
            and status != "excluded" and not foreign and not _slot_impostor(win, _EpRow(ep, rel)))


class _EpisodeSets(dict):
    """_episode_sets 的返回值：{番 id: (已下, 见过)}，另带 folds = {番 id: (偏移 d, 总集数 T)} ——
    按季内号数的那几部。用到原始集号的调用方（完结标记、尾巴锚点）拿它折成同一口径，见 _fold_ep。"""

    def __init__(self):
        super().__init__()
        self.folds: dict = {}


def _fold_ep(ep, fold):
    """全系列号 → 季内号：fold=(d, T) 时只折 (d, d+T] 这一段（d ≥ T，与季内号 1..T 不相交），其余原样。
    (T, d] 里的号不折：那是别季的集或垃圾值，减了会变成 0 和负数。"""
    if fold and isinstance(ep, (int, float)) and fold[0] < ep <= fold[0] + fold[1]:
        return ep - fold[0]
    return ep


def _episode_sets(anime_ids) -> dict:
    """{番 id: (已下的正集号集合, 库里见过的正集号集合)}。episode_progress（列表上的比值）与
    episode_gaps（缺集提示）共用这一份，口径见 episode_progress 的 docstring 与 _counts_as_seen。

    【两套集号同时在下的番，全系列号折成季内号再数】判据就是 two_numberings 的 _best_offset（U1-1），偏移 d ≥ T，
    (d, d+T] 里的号一律减 d（ANi 的 13~23 → 1~11，与 Nix-Raws 的 1~11 是同一批集），见 _fold_ep。
    只改这里的统计口径，不碰去重键（下载照旧，锁哪个组由人定）。不折的话 missing_episodes 被"超出总集数"那道闸
    整部跳过、断更巡检把 22 个号当成"已收齐 12 集"——生产 #27 第二季的终集 10-02 落在停机里没收到，两处都一声不吭。
    算偏移时【已删（deleted）的行也收】：锁源时顺便清掉另一组的重复份之后，那一组一份已交付的都不剩，
    只看已交付就配不出偏移，折算失效、缺集又沉默。删掉的行发布时间照旧在，配对证据没变。"""
    ids = {i for i in anime_ids if i}
    if not ids:
        return _EpisodeSets()
    with get_session() as s:
        # 【join 一次取齐番侧窗口，不 distinct】_slot_impostor 要逐行看 release_time，带上它 distinct 也去不掉几行。
        # 外连接：种子挂在已不存在的番 id 上时照旧计数（窗口全空 → 不剔），与改之前一致。
        rows = list(s.exec(select(
            AnimeTorrent.anime_id, AnimeTorrent.episode, AnimeTorrent.status, AnimeTorrent.release_time,
            AnimeTorrent.foreign_season, Anime.total_episodes, Anime.air_date, AnimeTorrent.source)
            .join(Anime, Anime.id == AnimeTorrent.anime_id, isouter=True).where(
            AnimeTorrent.anime_id.in_(ids), AnimeTorrent.episode >= 1)))
    out = _EpisodeSets()
    two: dict = {}            # {番 id: (总集数, {源: {集号: 最早发布}})}：_best_offset 的输入，只收已交付/已删、有发布时间的行
    for aid, ep, status, rel, foreign, total, air, src in rows:
        if not (isinstance(ep, (int, float)) and float(ep).is_integer()):
            continue          # 小数集不计，理由同 episode_coverage
        have, seen = out.setdefault(aid, (set(), set()))
        if not _counts_as_seen(_AnimeWin(total, air), ep, status, rel, foreign):
            continue          # 人工排除的、占槽的别季行、标了不属于本季的不算"见过"，见 _counts_as_seen
        k = int(ep)
        seen.add(k)
        if status in HAVE_STATUSES:
            have.add(k)
        if (status in HAVE_STATUSES or status == "deleted") and rel is not None and total:
            d = two.setdefault(aid, (total, {}))[1].setdefault(src or "", {})
            if k not in d or rel < d[k]:
                d[k] = rel
    for aid, (total, by_src) in two.items():
        seen = out[aid][1]
        if not (min(seen) <= total < max(seen)):
            continue          # 没有超出总集数的号，或全是全系列号：不是两套混着来，省掉配对
        best = _best_offset(by_src, total)
        if best:
            out.folds[aid] = fold = (best[2], total)
            out[aid] = tuple({_fold_ep(k, fold) for k in x} for x in out[aid])
    return out


def expected_aired(a, today=None) -> int | None:
    """按 bgm 开播日、每周一集推算：到今天【至少】应该已经播到第几集。判不了返回 None。

    少算 ANIME_GAP_SLACK_WEEKS 周（默认 2）：休播一周、字幕组晚几天发，都不该被说成"缺集"。
    判不了的情形：没有总集数/开播日；有集号歧义段（两套编号混着，集号对不上"第几集"）。
    周更模型与 _cannot_have_aired_all 同一个。"""
    t = a.total_episodes or 0
    aired = _parse_date(a.air_date)
    if t <= 0 or aired is None or ambiguous_range(a) is not None:
        return None
    weeks = ((today or datetime.now().date()) - aired).days // 7
    return max(0, min(t, weeks + 1 - max(0, config.ANIME_GAP_SLACK_WEEKS)))


def _bracket_holes(src_eps: dict, seen) -> set:
    """绝对编号续作中间少的那几集：同一个组（同 source）发过 k−1 与 k+1，而库里任何组都没有第 k 集。
    src_eps：{组名: 这个组见过的正集号集合}，调用方按与 seen 同一个口径过滤好（正片、不是别季）。
    只认这一种最稳的形状（宁漏不误）：两侧不是同一个组、只有一侧、连缺两集都不算 —— 那些分不清是
    两套编号混着来还是真缺。"""
    out = set()
    for eps in src_eps.values():
        out |= {k + 1 for k in eps if k + 2 in eps and k + 1 not in seen}
    return out


def _episode_holes(wins: dict, sets: dict) -> dict:
    """{番 id: _bracket_holes 的结果}，给 episode_gaps 传进 missing_episodes 的 holes。
    只查绝对编号形状（max(seen) 超出总集数、min(seen) > 1、集号不连续）的番，没有就不发 SQL。
    行过滤用 _counts_as_seen，与 seen 出自同一批行。"""
    cand = {}
    for aid, a in wins.items():
        seen = sets.get(aid, (set(), set()))[1]
        if seen and max(seen) > (a.total_episodes or 0) and min(seen) > 1 and max(seen) - min(seen) + 1 != len(seen):
            cand[aid] = a
    if not cand:
        return {}
    with get_session() as s:
        rows = list(s.exec(select(AnimeTorrent.anime_id, AnimeTorrent.episode, AnimeTorrent.status,
                                  AnimeTorrent.release_time, AnimeTorrent.foreign_season, AnimeTorrent.source).where(
            AnimeTorrent.anime_id.in_(list(cand)), AnimeTorrent.episode >= 1)))
    by: dict = {}
    for aid, ep, status, rel, foreign, src in rows:
        if src and _counts_as_seen(cand[aid], ep, status, rel, foreign):
            by.setdefault(aid, {}).setdefault(src, set()).add(int(ep))
    out = {}
    for aid, src_eps in by.items():
        h = _bracket_holes(src_eps, sets[aid][1])
        if h:
            out[aid] = h
    return out


def continued_seasons(animes, sets: dict | None = None) -> dict:
    """分段放送的下一部分接着编号、落进了旧记录：{番 id: {"last": 本季范围内最后一集, "first": 接上来的第一集,
    "eps": [接上来的集号…], "weeks": 中间隔了几周, "missing": [接上来的这一段里没见过的集号…]}}。只读、只报不改。

    形状：bgm 把第二部分记成另一个条目，字幕组却沿着原来的号往下数、标题不写第几部分（真库先例：#113、#140 的前半季
    就是这样编的号）。别名命中旧记录，新集静默进来：集照常下，但目录、季度、评分、总集数都还是旧那一部的；
    更要紧的是缺集和断更都不再响 —— 超出总集数的集号被当成两套编号，"见过的集数 ≥ 总集数"又免了断更提醒。
    判据：总集数 T 已知；超出 T 的集号从 T+1 附近起（差不超过 ANIME_GAP_SLACK_WEEKS，开头漏收一两集也认；
    集号已按偏移 O 折成季内号的番，接上来的是 O+T+1——药屋第三季折成 1..12，下一部分是 61 起）；
    它们最早的发布日比 1..T 里最晚的那一集晚 ANIME_CONTINUE_GAP_WEEKS 周以上（0＝关）；而且 1..T 里最晚那一集
    确实是本季播的（不早于首播日）。两套编号混着来的番两边是同时在发的，间隔为负或几天
    （2026-12 生产副本 114 部在追的番：最大 7 天，零命中）。"""
    weeks = config.ANIME_CONTINUE_GAP_WEEKS
    if weeks <= 0:
        return {}
    if sets is None:
        sets = _episode_sets([a.id for a in animes])
    folds = getattr(sets, "folds", {})
    cand = {}
    for a in animes:
        seen, t = sets.get(a.id, (set(), set()))[1], last_ep(a)
        if t and seen and a.id not in folds and is_subscribed(a) and min(seen) <= t < max(seen):
            cand[a.id] = a
    if not cand:
        return {}
    with get_session() as s:
        rows = list(s.exec(select(AnimeTorrent.anime_id, AnimeTorrent.episode, AnimeTorrent.status,
                                  AnimeTorrent.release_time, AnimeTorrent.foreign_season).where(
            AnimeTorrent.anime_id.in_(list(cand)), AnimeTorrent.episode >= 1, AnimeTorrent.release_time.is_not(None))))
    first_at: dict = {}
    for aid, ep, st, rel, foreign in rows:
        if _counts_as_seen(cand[aid], ep, st, rel, foreign):
            d = first_at.setdefault(aid, {})
            d[int(ep)] = min(d.get(int(ep), rel), rel)
    out = {}
    for aid, at in first_at.items():
        a = cand[aid]
        t, end, aired = last_ep(a), _run_end(a), _parse_date(a.air_date)
        inn = {k: v for k, v in at.items() if k <= t}
        # 折过集号的番有两种接法：全系列号从 O+T+1 起，用季内号的组从 T+1 起
        for base, over in ((end, {k: v for k, v in at.items() if k > end}), (t, {k: v for k, v in at.items() if t < k <= end})):
            if over and min(over) <= base + 1 + max(0, config.ANIME_GAP_SLACK_WEEKS):
                break
        else:
            continue
        if not inn:
            continue
        last = max(inn, key=inn.get)
        gap = min(over.values()) - inn[last]
        if gap < timedelta(weeks=weeks) or (aired and inn[last].date() < aired):
            continue
        seen = sets[aid][1]
        out[aid] = {"last": last, "first": min(over), "eps": sorted(over), "weeks": gap.days // 7,
                    "missing": [k for k in range(base + 1, max(over)) if k not in seen]}
    return out


def suspect_continued_season() -> list[dict]:
    """仪表盘提示（core/alerts 的 cont 类）：continued_seasons 的命中加上番名与身份。"""
    with get_session() as s:
        animes = list(s.exec(select(Anime).options(_NO_SUMMARY).where(*subscribed_where())))
    hits = continued_seasons(animes)
    return [{"id": a.id, "born": a.created_at, "name": display_of(a), "total": a.total_episodes,
             "quarter": a.quarter or "", **hits[a.id]}
            for a in sorted(animes, key=lambda x: x.id) if a.id in hits]


class _AnimeView(NamedTuple):
    """missing_episodes 平移集号时用的番侧投影：只带它（与 expected_aired）读的几列，偏移已经扣掉。"""
    confirmed: bool
    rejected: bool
    total_episodes: int | None
    air_date: str | None
    ep_start: int | None = None
    ep_offset: int | None = None


def missing_episodes(a, seen, today=None, end_ep: int | None = None, tail_from: date | None = None,
                     holes=None) -> list:
    """追番中的番：按开播日推算【应已播出】、库里却【一条种子都没见过】的正集号（升序）；没有缺口返回 []。

    为什么需要它：列表上的『已下/可下』只数库里见过的集，从没进过库的集它看不见——
    采集停过一阵（ANi 的 RSS 只留最近约 9 天，停久了那几集就滚出去了）、锁定的源中途断更
    （ANi 发到第 7 集就不发了），比值照样是满的、蓝色的，看着一切正常。

    宁可漏报，不误报——这几种一律不判：
      · 不是追番中（待确认/已忽略的番本来就不下，报缺集是噪音）；
      · 推算不了（见 expected_aired）；
      · 库里一集正片都没见过：只有特别篇/没集号的种子（剧场版、WEB 这类单部作品就是这样），
        拿"缺第 1 集"说它是误报；
      · 集号对不上本季：有超出总集数的集号（别的季的正片挂进来，已有红色徽标；两种例外不在此列，见函数体：
        从第 1 集起只超出一两个的当 bgm 少记，r38；集号连续、不从 1 起的绝对编号续作另按个数判，r37 后续），
        或最小的集号比"应播集数"还大出余量以上（第二部分用绝对编号写 13、14 时，"缺第 1 集"是假的），
        或最大的集号比"此刻最多播到第几集"还大（一个组用季内号 2、另一个用绝对号 14 混着来，r37 #106）；
      · 长番：应播集数超过 ANIME_GAP_MAX_EPISODES（航海王 1191 集只收了最近几集，报"缺 1188 集"纯属噪音）。
    end_ep：某个组在第 N 集标了 [END]——bgm 的总集数偶尔多记一集（把特别篇算进去），以字幕组的完结标记为准。
    tail_from：见过的最大集号 hi 那一集【最早的发布日】(r39 A8，episode_gaps 经 _tail_anchors 取)。给了就把
    "hi 之后"的缺口按它重推：hi 之后最多播到 hi + (今天 − tail_from) 周 − 宽限，超出的不报。
    为什么：expected_aired 按 bgm 首播日每周一集推，番中途休播过几周、恢复后照常周更时，它会一直多推几集，
    每周报一条"缺下一集"的假缺口。锚在最后见到那一集的实际发布日上，休播造成的平移就扣掉了。
    普通分支、以及缺口都在末尾的绝对编号分支，按排期发布时与原公式等价（hi 发布于首播 +(hi−1) 周 → 上限恰为原值）；
    【绝对编号分支缺在开头时不等价】(r39 F9) 那个分支只能数个数、缺的一律算在末尾，而真缺的是开头（如本季第 1 集、
    绝对号 lo−1 因采集晚开没收到）时，hi 是按本季第 len(seen)+缺头集数 集的排期发的，上限比原值少缺头集数，
    季末那条缺集提示就晚报这么多周 —— 只会推迟/漏报、不会误报，有意不改。提前发布时取原值，所以只会更保守；
    只砍 hi 之后的尾巴，中间的洞照报。锚点用 release_time 不用 created_at：补齐/回填进来的旧集 created_at 是今天，
    用它会把真缺口压掉几周。休播超过宽限的那几周里（还没恢复）提示照样会出——分不清休播还是断更。
    holes：_bracket_holes 给的"同一个组前后两集都发了、中间这一集谁都没有"的集号。只用在绝对编号分支：
    集号除了这几个洞之外是连续的，才把洞报为缺集（真库 #8 见过 13~23、25，第 24 集 RSS 断档没进过库）。"""
    if a is None or not a.confirmed or a.rejected or not seen:
        return []
    off = _abs_off(a)
    if off and min(seen) > off:
        # 【bgm 记着本季从第 O+1 集起，库里也全是这套号】(R44) 平移成 1..T 按平常的番算，再平移回来。
        # 不平移的话 JOJO（2..12）会一直报"缺第 1 集"。库里有 ≤ O 的号（组用的是季内号）时不走这里：
        # 真库 #164 bgm 从 26 起、组写 1~8，按 26 起算会整季报缺。
        flat = _AnimeView(a.confirmed, a.rejected, a.total_episodes, a.air_date)
        return [k + off for k in missing_episodes(
            flat, {k - off for k in seen}, today, end_ep=end_ep - off if end_ep else None, tail_from=tail_from)]
    e = expected_aired(a, today)
    if not e or e > max(1, config.ANIME_GAP_MAX_EPISODES):
        return []
    slack = max(0, config.ANIME_GAP_SLACK_WEEKS)
    lo, hi = min(seen), max(seen)
    tail_max = (None if tail_from is None
                else hi + ((today or datetime.now().date()) - tail_from).days // 7 - slack)
    holes = {k for k in (holes or ()) if lo < k < hi and k not in seen}
    if hi > (a.total_episodes or 0) and lo > 1 and hi - lo + 1 == len(seen) + len(holes):
        # 【绝对编号】(r37 后续) ANi 等组的续作沿用全系列连续编号：Re:Zero 第四季后半 bgm 记 8 集，库里是 12~18。
        # 判不出"第几集"对应哪个号，只能数个数：集号连续、见过的集数比应播集数少 → 缺的算在末尾。
        # 真库上它正好漏了终集第 19 集（9 月底停机那半个月滚出了 RSS），而下面那道"集号超出总集数不判"的闸
        # 让它一声不吭。集号不连续（两套编号混着来）的照旧不判；字幕组打了 [END] 的以它为准。
        # 中间的洞只认 holes（同一个组前后两集都发了）；尾巴按 lo~hi 的跨度数，洞已经单独报了、不再算进尾巴。
        gap = sorted(k for k in holes if not end_ep or k <= end_ep)
        span = hi - lo + 1
        if span >= e or (end_ep and end_ep <= hi):
            return gap
        return gap + [k for k in range(hi + 1, hi + 1 + e - span) if tail_max is None or k <= tail_max]
    # 超出总集数的集号：多（≥ _OVER_EPS_MEANS_TWO_NUMBERINGS 个）是两套编号混着来，判不了；只有一两个、
    # 集号又从 1 开始的，是 bgm 少记了一集（12 集的番实际 13 集）—— 以前这里一律不判，第 13 集一进库，
    # 这部番前面缺的第 5 集也跟着不报了（r38）。
    over = sum(1 for k in seen if k > (a.total_episodes or 0))
    if ((over and not (lo == 1 and over < _OVER_EPS_MEANS_TWO_NUMBERINGS))
            or min(seen) > e + slack
            or max(seen) > e + slack + 1):
        return []
    if end_ep:
        e = min(e, end_ep)
    miss = [k for k in range(1, e + 1) if k not in seen]
    if over and len(miss) >= sum(1 for k in seen if k <= e):
        return []     # 缺的比见过的还多：更像两套编号混着来（第 13 集其实是下一季第 1 集），不是 bgm 少记
    # 尾巴截断放在上面那道"缺的比见过的多"之后：先截再比会让原本判不了的番冒出缺口，tail_from 只许让结果变少
    return [k for k in miss if tail_max is None or k <= hi or k <= tail_max]


def suspect_rerelease_collision() -> list[dict]:
    """在追的番：新来的种子（待下/跳过）与这一集【已下】的那份集号相同，发布却晚了 ANIME_RERELEASE_WEEKS 周以上。
    只读、只报不改。(r38)

    多半是新一季用季内编号、标题又不写第几季 —— 别名把它分到了旧那一季的记录上，同号的集已经下过，
    于是被『这一集已有』永远挡住，任何提醒都不响（集号没超出总集数，绑错季、超期忽略那几条判据都看不见它）。
    也可能只是很晚的重发版（BD 版之类），所以交给人看。0 周＝关。
    返回 [{id, born, name, eps, groups}]。"""
    weeks = config.ANIME_RERELEASE_WEEKS
    if weeks <= 0:
        return []
    with get_session() as s:
        animes = {a.id: a for a in s.exec(select(Anime).options(_NO_SUMMARY).where(*subscribed_where()))}
        if not animes:
            return []
        # 『不属于本季』的行（E-77 C）两侧都不取：它不占这一集（HAVE 侧），用户也已经认定它是别季的（待下侧再报一遍是噪音）
        rows = list(s.exec(select(AnimeTorrent.anime_id, AnimeTorrent.episode, AnimeTorrent.status,
                                  AnimeTorrent.release_time, AnimeTorrent.source).where(
            AnimeTorrent.anime_id.in_(list(animes)), AnimeTorrent.episode >= 1,
            AnimeTorrent.foreign_season == False)))   # noqa: E712
    first_have: dict = {}
    for aid, ep, st, rt, _ in rows:
        if st in HAVE_STATUSES and rt is not None:
            k = (aid, ep)
            if k not in first_have or rt < first_have[k]:
                first_have[k] = rt
    hits: dict = {}
    for aid, ep, st, rt, src in rows:
        h = first_have.get((aid, ep))
        if st in ("pending", "skipped") and rt is not None and h is not None and rt - h >= timedelta(weeks=weeks):
            g = hits.setdefault(aid, {"eps": set(), "groups": set(), "by": {}})
            e = int(ep) if float(ep).is_integer() else ep
            g["eps"].add(e)
            g["groups"].add(src or "?")
            g["by"].setdefault(src or "", set()).add(e)
    return [{"id": aid, "born": animes[aid].created_at, "name": display_of(animes[aid]),
             "eps": sorted(v["eps"]), "groups": sorted(v["groups"]),
             **_rer_lock_view(animes[aid].pref_source or "", v["by"])} for aid, v in sorted(hits.items())]


def _rer_lock_view(pref: str, by: dict) -> dict:
    """给提示文案用（不进指纹）：锁了源时，新来的集里【没有锁定组版本】的那几集 —— 标完旧行它们也不会自动下。
    {pref, off_lock: {组: [集号…]}}；没锁源或锁定组都有新版本时 off_lock 为空。"""
    lock_eps = by.get(pref, set()) if pref else set()
    off = {(k or "?"): sorted(x - lock_eps) for k, x in sorted(by.items()) if pref and k != pref and x - lock_eps}
    return {"pref": pref, "off_lock": off}


def suspect_ignored_airing(days: int | None = None) -> list[dict]:
    """『超期忽略』的番最近还在收新集（只读，不改任何东西）。(r37 后续)

    超期忽略是自动的（开播早于『开始使用日』），用户没亲手点过 —— 而它会静默吞掉两类该下的集：
      · 跨季连播的番：4 月开播、播到 9 月的两季番，整部被判超期，后半季一集都不下；
      · 别的季的集被分错了记录：标题里不写第几季、又用全系列绝对编号的组（百冬练习组&LoliHouse 的
        『Re:从零开始的异世界生活 - 85』）按别名落到了第一季那条超期忽略的记录上 —— 在追的第四季终集就这样没了。
    人工点的『已忽略』不算（那是用户的意思）。只看最近 days 天入库的正片。
    返回 [{id, born, name, bgm, confirmed, rejected, eps, total, impossible, sibling}]：
    impossible＝集号超出总集数、而且有一部【在追的】番与它共用番名（别名经全角半角归一后相同）—— 那才是"分错了记录"，
    sibling 是那部番的名字。只是集号超出总集数（bgm 少记了集数、番还在播：轻松熊、欺诈游戏）不算。"""
    import unicodedata

    def _k(t):
        return re.sub(r"\s+", "", unicodedata.normalize("NFKC", t or "")).lower()
    if days is None:
        days = config.ANIME_IGNORED_AIRING_DAYS
    since = datetime.now() - timedelta(days=days)
    with get_session() as s:
        animes = {a.id: a for a in s.exec(select(Anime).options(_NO_SUMMARY).where(
            Anime.rejected == True, Anime.confirmed == False))}   # noqa: E712
        if not animes:
            return []
        rows = list(s.exec(select(AnimeTorrent.anime_id, AnimeTorrent.episode).where(
            AnimeTorrent.anime_id.in_(set(animes)), AnimeTorrent.created_at >= since,
            AnimeTorrent.episode >= 1)))
        subs = {a.id: a for a in s.exec(select(Anime).options(_NO_SUMMARY).where(*subscribed_where()))}
        names: dict = {}
        for aid, t in s.exec(select(AnimeAlias.anime_id, AnimeAlias.title)):
            names.setdefault(aid, set()).add(_k(strip_season(t)))
    for aid, a in list(animes.items()) + list(subs.items()):
        names.setdefault(aid, set()).add(_k(strip_season(a.title)))
    eps: dict = {}
    for aid, ep in rows:
        if float(ep).is_integer():
            eps.setdefault(aid, set()).add(int(ep))
    out = []
    for aid in sorted(eps, key=lambda i: quarter_sort_key(animes[i].quarter or ""), reverse=True):
        a = animes[aid]
        over = bool(a.total_episodes and max(eps[aid]) > last_ep(a))
        sib = next((display_of(b) for bid, b in subs.items()
                    if over and (names.get(bid, set()) & names.get(aid, set())) - {""}), None)
        out.append({"id": aid, "born": a.created_at, "name": display_of(a), "bgm": a.bangumi_id,
                    "confirmed": a.confirmed, "rejected": a.rejected, "eps": sorted(eps[aid]),
                    "total": a.total_episodes or 0, "impossible": sib is not None, "sibling": sib})
    return out


# 字幕组在终集标题里打的完结标记：[END] / [Fin] / 【完】 / (END) …
_END_MARK_RE = re.compile(r"[\[【(（]\s*(?:END|Fin|完)\s*[\]】)）]", re.I)


def _end_marked_episodes(anime_ids, folds: dict | None = None) -> dict:
    """{番 id: 被打了完结标记的最小正集号}。不按 excluded /『不属于本季』过滤；同一部番多处标记只回最小的那个。
    调用方：episode_gaps（只查已判出缺口的番）、sweep_idle（只查断更候选）。
    folds：_episode_sets 的 folds —— 按季内号数的番，标记打在全系列号上（ANi『- 24 [END]』）时折成季内号再比。"""
    ids = {i for i in anime_ids if i}
    if not ids:
        return {}
    with get_session() as s:
        rows = list(s.exec(select(AnimeTorrent.anime_id, AnimeTorrent.episode, AnimeTorrent.raw_title).where(
            AnimeTorrent.anime_id.in_(ids), AnimeTorrent.episode >= 1,
            # 预筛先转小写：MySQL 上 raw_title 是 utf8mb4_bin、LIKE 分大小写，写死几种写法会把 [End]/[FIN] 漏在正则之前
            or_(func.lower(AnimeTorrent.raw_title).contains("end"), func.lower(AnimeTorrent.raw_title).contains("fin"),
                AnimeTorrent.raw_title.contains("完")))))
    out: dict = {}
    for aid, ep, raw in rows:
        if _END_MARK_RE.search(raw or "") and float(ep).is_integer():
            k = int(_fold_ep(int(ep), (folds or {}).get(aid)))
            out[aid] = min(out.get(aid, k), k)
    return out


def progress_and_gaps(animes) -> tuple[dict, dict]:
    """番剧表一次要的两样：(episode_progress, episode_gaps)，共用同一次分集统计（r37 #23：以前查两遍）。"""
    sets = _episode_sets([a.id for a in animes])
    prog = {aid: (len(have), len(seen)) for aid, (have, seen) in sets.items()}
    return prog, episode_gaps(animes, sets)


def _tail_anchors(wins: dict, his: dict, folds: dict | None = None) -> dict:
    """{番 id: 见过的最大集号那一集最早的发布日(date)}，给 missing_episodes 的 tail_from。(r39 A8)
    wins：{番 id: Anime（只读 total_episodes/air_date）}；his：{番 id: max(seen)}。一条 SQL。
    逐行用 _counts_as_seen 过滤 —— 与 _episode_sets 同一个谓词，max(seen) 与锚点才出自同一批行。
    那一集的行 release_time 全为空的番不在结果里（调用方就不传 tail_from，走原逻辑）。
    folds：按季内号数的番，hi 是季内号，库里那一集可能写的是全系列号 hi+d —— 两个号都查，折算后再比。"""
    ids = {i for i in his if i}
    if not ids:
        return {}
    folds = folds or {}
    want = {float(h) for h in his.values()} | {float(h + folds[a][0]) for a, h in his.items() if a in folds}
    with get_session() as s:
        rows = list(s.exec(select(AnimeTorrent.anime_id, AnimeTorrent.episode, AnimeTorrent.status,
                                  AnimeTorrent.release_time, AnimeTorrent.foreign_season).where(
            AnimeTorrent.anime_id.in_(ids), AnimeTorrent.episode.in_(sorted(want)))))
    out: dict = {}
    for aid, ep, status, rel, foreign in rows:
        if (rel is None or _fold_ep(ep, folds.get(aid)) != his.get(aid)
                or not _counts_as_seen(wins[aid], ep, status, rel, foreign)):
            continue
        d = rel.date()
        if aid not in out or d < out[aid]:
            out[aid] = d
    return out


def episode_gaps(animes, sets: dict | None = None) -> dict:
    """{番 id: 缺的正集号列表}，只含有缺口的番。判据见 missing_episodes；最多五条 SQL（绝对编号形状的番才多查一条中间的洞，见 _episode_holes；
    有超出总集数的集号时多查一条，见 continued_seasons）。
    sets：调用方已经取过的 _episode_sets 结果（progress_and_gaps 用），不给就自己取。"""
    if sets is None:
        sets = _episode_sets([a.id for a in animes])
    by_id = {a.id: a for a in animes}
    holes = _episode_holes(by_id, sets)
    out = {}
    for a in animes:
        miss = missing_episodes(a, sets.get(a.id, (set(), set()))[1], holes=holes.get(a.id))
        if miss:
            out[a.id] = miss
    ends: dict = {}
    folds = getattr(sets, "folds", {})
    if out:
        ends = _end_marked_episodes(out, folds)
        if ends:
            for aid, end in ends.items():
                miss = missing_episodes(by_id[aid], sets[aid][1], end_ep=end, holes=holes.get(aid))
                if miss:
                    out[aid] = miss
                else:
                    out.pop(aid)
    # 【缺口在 max(seen) 之后的，按那一集的实际发布日重推尾巴】(r39 A8) 休播过的番恢复周更后，按首播日推算会
    # 一直多报"缺下一集"。见 missing_episodes 的 tail_from。end_ep 要一起带上，否则 [END] 截断被覆盖掉。
    his = {aid: max(sets[aid][1]) for aid, miss in out.items() if max(miss) > max(sets[aid][1])}
    if his:
        anchors = _tail_anchors(by_id, his, folds)
        for aid, d in anchors.items():
            miss = missing_episodes(by_id[aid], sets[aid][1], end_ep=ends.get(aid), tail_from=d,
                                    holes=holes.get(aid))
            if miss:
                out[aid] = miss
            else:
                out.pop(aid)
    # 分段放送接着编号的那一段：超出总集数，上面的推算不管它。只报中间的洞（两头都见过才算缺），
    # 尾巴不推 —— 下一部分有几集这里不知道；整段断了由 sweep_idle 报
    for aid, c in continued_seasons(animes, sets).items():
        if c["missing"]:
            out[aid] = sorted({*out.get(aid, []), *c["missing"]})
    return out


def slot_held_gaps(gaps: dict) -> dict:
    """{番 id: 缺集里【槽位被别季旧行占着】的那几集(升序)}，只含有这类缺集的番。gaps＝episode_gaps 的结果。(r39 F8)

    A6 起占了 1..T 槽位的别季旧行（_slot_impostor）不算"见过"，本季那一集从没进过库就报缺集 —— 报是对的。
    但那条旧行多半已经 sent，下载闸 have_eps 照 R26『只报不改』仍认它是"这一集已有一份"：『自动补齐』拿回来的
    本季那一集被『同集已有』挡成待下、永远不下，补完它又算见过、缺集提示随即消失 —— 用户以为补好了，其实一集没下（漏集）。
    删掉旧行让出槽位也不行：E-73 按粗键判它是这一集最后一份，落成『该集已删』照样挡。所以这几集的提示（详情页横幅、
    列表 tooltip、sweep_gaps 推送）不能再引导去点补齐，要先把占槽的旧行标成『不属于本季』（或重绑）。
    只认真会挡住下载的那种占槽行（_COVERED_SQL：已有一份 / 该集已删）；占槽行还在待下/跳过时补齐照常有用，不算。
    用户标了『不属于本季』的占槽行（E-77 C）不挡下载 —— _COVERED_SQL 本身就不认它，这里随之不算。
    详情页横幅上的『标为不属于本季』按钮就是给这类缺集的出路（mark_slot_impostors_foreign）。
    按粗键 (番, 集) 看就够：有集号歧义段的番 episode_gaps 本来就不判（expected_aired 返回 None）。一条 SQL。"""
    want = {aid: set(eps) for aid, eps in gaps.items() if aid and eps}
    if not want:
        return {}
    with get_session() as s:
        rows = list(s.exec(select(
            AnimeTorrent.anime_id, AnimeTorrent.episode, AnimeTorrent.release_time,
            Anime.total_episodes, Anime.air_date)
            .join(Anime, Anime.id == AnimeTorrent.anime_id).where(
            AnimeTorrent.anime_id.in_(list(want)),
            AnimeTorrent.episode.in_(sorted({float(e) for eps in want.values() for e in eps})),
            _COVERED_SQL)))
    out: dict = {}
    for aid, ep, rel, total, air in rows:
        if int(ep) in want[aid] and _slot_impostor(_AnimeWin(total, air), _EpRow(ep, rel)):
            out.setdefault(aid, set()).add(int(ep))
    return {aid: sorted(v) for aid, v in out.items()}


def _season_folds(anime_ids) -> dict:
    """{番 id: (偏移 d, 总集数 T)}：两套集号都下过的番，锁源这一组判据先用 _fold_ep 折成季内号再比（与缺集统计同一份折算）。
    不折的话锁 ANi（13~24）、它漏了终集而 Nix-Raws 有第 12 集：12 < 24，既不算被锁挡住，又被缺集统计当成"见过" ——
    两边都不响，这一集悄悄没了。只用来判断"有没有着落 / 是不是被挡住"，去重键不动。"""
    return _episode_sets(anime_ids).folds


def _lock_hole(ep, lock_eps) -> bool:
    """锁定组【中间跳过】的集：它没有 ep，但 ep 前后两集以内都有它发的。前后都有，说明它与别的组用的是同一套
    编号 —— 就是跳了这一集（真实形状：喵萌发了 1~5、7~12，第 6 集一直没有）。(r38)
    两套编号并行的番（锁定组季内 1~12、别组绝对 13~24）碰不到这一条：别组的集号落不进锁定组的序列里。
    这里的 (1, 2) 与 locked_out_episodes 里的 `abs(k - le) > 2` 是同一道"同一套编号"的界，要改必须一起改；
    它驱动『只补这几集』的手动下载，调大会把另一套编号的集当成漏掉的、一点就同集两份。r39 生产副本上 1~5 无差别，
    所以有意保持常量（DECISIONS E-72）。"""
    return (ep not in lock_eps and any(ep - d in lock_eps for d in (1, 2))
            and any(ep + d in lock_eps for d in (1, 2)))


def _lock_blocks(ep, lock_eps, lock_max) -> bool:
    """这一集是不是被锁定源挡住的那一类：在锁定组最大集号之后，或是锁定组中间跳过的。
    四处共用（提醒 locked_out_episodes / 详情页标注 locked_out_torrent_ids / 仪表盘分档 pending_breakdown /
    『只补这几集』locked_out_candidates），口径必须一致；集号一律先过 _fold_ep（见 _season_folds）。"""
    return ep > lock_max or _lock_hole(ep, lock_eps)


def locked_out_episodes(animes, today=None, lag_days: int | None = None) -> dict:
    """锁定源落后：{番 id: {"eps": [集号…], "groups": [组名…], "lock_max": 锁定源最大集号, "since": 这些集里最早的首次入库时刻}}。(r37 #2)
    两套集号都下过的番（_season_folds）eps 是季内号，lock_max 仍是锁定组自己的号，另带 lock_ep＝它折成的季内号，见 lock_at_text。

    锁了下载源的番，锁定源停更/断更之后，别的组的后续集照常入库，却因为锁而一集都不下 ——
    缺集提示看不见它（库里有种子），断更提醒也不响（别的源一直在进），仪表盘还把它们算成『备用项』。
    真库：碧蓝航线锁喵萌，喵萌停在第 5 集，ANi 的 6~12 集被挡了两个多月。

    一集算"被挡住"要同时满足（宁可漏报，不误报）：
      · 番是追番中、锁了下载源；集是正集，且这一集一份都没下过（任何来源）；
      · 集号大于锁定源见过的最大集号（锁定源一直跟着发的番，别的组的旧集不算），或是锁定组中间跳过的集（_lock_hole）；
      · 首次入库的前后 ANIME_LOCK_SYNC_DAYS 天（默认 2）内锁定源没发过集号与它相差 > 2 的东西 —— 两个组用不同编号（季内号 / 绝对号）同步在发时，
        大号那边每一集出现时锁定源也在发，不算（只认锁定组发的是季内号、即不超过总集数的那种）；锁定源停了（碧蓝航线）或隔几周才发一集（相反的你和我：
        喵萌 07-26 发第 13 集、09-07 才发第 14 集，ANi 早已发完）才算；中间跳过的集不看这一条，已经折成季内号的番也不看
        （两套编号已经对上了，不用再猜）；
      · 首次入库已超过 ANIME_LOCK_LAG_DAYS 天（锁定源只是晚几天发的，不该报）。
    本函数只报。锁定组停更满 ANIME_LOCK_FALLBACK_DAYS 天、再过一串核对闸的集，由 deliver_lock_fallback 自动用别的组
    补一份（E-74，推翻了 E-29『锁定源是硬锁不兜底』）；其余仍由用户在详情页决定。
    lag_days=None 读 ANIME_LOCK_LAG_DAYS（提醒用）；兜底传它自己的天数 —— 关掉提醒不影响兜底，
    兜底天数 ≥ 提醒天数时兜底的集一定是提醒报过的集的子集。"""
    lag = max(0, config.ANIME_LOCK_LAG_DAYS if lag_days is None else lag_days)
    if lag <= 0:
        return {}
    locked = {a.id: a for a in animes if a.pref_source and is_subscribed(a)}
    if not locked:
        return {}
    now = today or datetime.now()
    sync = timedelta(days=config.ANIME_LOCK_SYNC_DAYS)
    with get_session() as s:
        # 『不属于本季』的行（E-77 C）整个不取：锁定组的别季行不算它发过的集（不抬高 lock_max），
        # 别的组的别季行也不是"被锁挡住的本季集"。foreign_season 照样投影 —— 下面的 _covered 读它。
        rows = list(s.exec(select(AnimeTorrent.anime_id, AnimeTorrent.episode, AnimeTorrent.source,
                                  AnimeTorrent.status, AnimeTorrent.created_at, AnimeTorrent.ep_dropped,
                                  AnimeTorrent.foreign_season).where(
            AnimeTorrent.anime_id.in_(set(locked)), AnimeTorrent.episode >= 1,
            AnimeTorrent.foreign_season == False)))   # noqa: E712
    by: dict = {}
    for r in rows:
        by.setdefault(r.anime_id, []).append(r)
    folds = _season_folds(by)
    out = {}
    for aid, rs in by.items():
        lock, fold = locked[aid].pref_source, folds.get(aid)
        mine = [r for r in rs if (r.source or "") == lock]
        lock_eps = {_fold_ep(r.episode, fold) for r in mine}
        lock_max = max(lock_eps, default=0)
        lock_rows = [(r.created_at, r.episode) for r in mine if r.created_at]
        have = {_fold_ep(r.episode, fold) for r in rs if _covered(r)}   # 含"该集已删"：用户删掉的集不报锁源缺集（E-73）
        first: dict = {}
        for r in rs:
            ep = _fold_ep(r.episode, fold)
            if ((r.source or "") == lock or ep in have or not _lock_blocks(ep, lock_eps, lock_max)
                    or not float(ep).is_integer() or r.created_at is None):
                continue
            k = int(ep)
            if k not in first or r.created_at < first[k][0]:
                first[k] = (r.created_at, set())
            first[k][1].add(r.source or "?")
        eps, groups, since = [], set(), None
        total = locked[aid].total_episodes or 0
        for k, (at, srcs) in sorted(first.items()):
            # 【两套编号同步在发 → 不算落后】只在那段时间锁定组发的集号与 k 差得远（> 2，季内号 vs 绝对号）时豁免。
            # 差 1~2 是同一套编号、锁定组只是晚了（r38：锁定组一贯晚 6 天，它的第 11 集与别组第 12 集
            # 前后脚入库，以前被当成"同步"，终集就永远不报）。中间跳过的集（k < 锁定组最大集号）不豁免。
            # 只认锁定组那一侧是季内号（le ≤ 总集数）的行：锁定组自己的集号已超出总集数，说明两边用的是
            # 同一套全系列编号、它只是落后 3 集以上（真库 #8：喵萌 09-07/09-14 发 14、15，ANi 的 22、23
            # 前后脚入库，以前被当成两套编号同步而漏报）。总集数未知时判不出哪边是季内号，照旧豁免（宁漏不误）。
            if k <= lock_max or fold:
                pass
            elif any(abs(at - lt) <= sync and abs(k - le) > 2 and (not total or le <= total)
                     for lt, le in lock_rows):
                continue
            if now - at < timedelta(days=lag):
                continue
            eps.append(k)
            groups |= srcs
            since = at if since is None else min(since, at)
        if eps:
            out[aid] = {"eps": eps, "groups": sorted(groups), "since": since,
                        "lock_max": int(max((r.episode for r in mine), default=0))}
            if fold:
                out[aid]["lock_ep"] = int(lock_max)
    return out


def lock_at_text(v: dict) -> str:
    """锁定组最新到哪一集的说法（v＝locked_out_episodes 的一项）。锁定组用全系列号时两个号都写出来：
    只写"停在第 23 集、别的组有第 12 集"会看不懂。"""
    k = v.get("lock_ep")
    return f"第 {v['lock_max']} 集" + (f"（本季第 {k} 集）" if k is not None and k != v["lock_max"] else "")


def keyword_blocked_episodes(animes, today=None, lag_days: int | None = None) -> dict:
    """版本关键词挡住新集：{番 id: [集号…]}。只报：不动下载判据，也不自动放宽关键词。

    pref_keyword 在 flush / 补下里是硬过滤、不兜底。字幕组中途改了标签写法（简日 → CHS）之后，后面的集
    一集都不会下，而缺集（有种子＝见过）、锁源落后（只看锁定组之外的行）、断更（一直有新种子）都看不见它。
    一集算"被关键词挡住"要同时满足（宁可漏报，不误报）：
      · 番在追、设了版本关键词；集号是正整数；
      · 这一集没有着落（_covered，含"该集已删"，看全部来源），也没有被排除过的行（任何来源：排除是用户对这一集
        做过的决定，与 lock_fallback_plan 的 handled 同口径）；
      · 锁了源时只看锁定组的行（别的组的行归锁源落后管）；『不属于本季』的行、占槽的别季旧行（_slot_impostor）
        不算 —— 后者与缺集提示的 _counts_as_seen 同一个谓词，否则同一集那边说"一条种子都没有"、这边说"有种子"；
      · 其中有待下（pending）行，但【任何状态】的行都没命中关键词 —— 命中的那条失败了是失败告警的事，
        这时说"没有一条命中"就是假话；
      · 不是两套编号同步在发：这一集的待下行发布前后 ANIME_LOCK_SYNC_DAYS 天内，没有集号差 > 2 的命中行
        （季内号 vs 绝对号：命中关键词的组其实在跟着发，用户一集没漏。界与 locked_out_episodes 同一道，改时一起改）。
        比的是发布时间（release_time，缺了才用入库时间）：中途才加的番一次采回整季历史，入库时间全挤在同一天；
      · 这些待下行里最早一条入库已满 lag 天（想要的版本可能只是晚几天到）。
    lag_days=None 读 ANIME_LOCK_LAG_DAYS（与锁源落后共用"等多久才提醒"，0=关）。"""
    lag = max(0, config.ANIME_LOCK_LAG_DAYS if lag_days is None else lag_days)
    if lag <= 0:
        return {}
    kw_animes = {a.id: a for a in animes if a.pref_keyword and is_subscribed(a)}
    if not kw_animes:
        return {}
    now = today or datetime.now()
    sync = timedelta(days=config.ANIME_LOCK_SYNC_DAYS)
    with get_session() as s:
        rows = list(s.exec(select(AnimeTorrent.anime_id, AnimeTorrent.episode, AnimeTorrent.source,
                                  AnimeTorrent.status, AnimeTorrent.created_at, AnimeTorrent.release_time,
                                  AnimeTorrent.ep_dropped, AnimeTorrent.foreign_season, AnimeTorrent.raw_title).where(
            AnimeTorrent.anime_id.in_(set(kw_animes)), AnimeTorrent.episode >= 1,
            AnimeTorrent.foreign_season == False)))   # noqa: E712
    by: dict = {}
    hits: dict = {}    # {番 id: [(发布时刻, 集号)…]} 锁定组（没锁就是全部）命中关键词的行，同步豁免用
    for r in rows:
        by.setdefault((r.anime_id, r.episode), []).append(r)
        a = kw_animes[r.anime_id]
        if ((not a.pref_source or (r.source or "") == a.pref_source) and not _slot_impostor(a, r)
                and _kw_match(a.pref_keyword, r.raw_title) and (r.release_time or r.created_at)):
            hits.setdefault(r.anime_id, []).append((r.release_time or r.created_at, r.episode))
    out: dict = {}
    for (aid, ep), rs in by.items():
        a = kw_animes[aid]
        if not float(ep).is_integer() or any(_covered(r) or r.status == "excluded" for r in rs):
            continue
        mine = [r for r in rs if (not a.pref_source or (r.source or "") == a.pref_source)
                and not _slot_impostor(a, r)]
        pend = [r for r in mine if r.status == "pending" and r.created_at]
        if not pend or any(_kw_match(a.pref_keyword, r.raw_title) for r in mine):
            continue
        at = min(r.release_time or r.created_at for r in pend)
        if any(abs(at - lt) <= sync and abs(ep - le) > 2 for lt, le in hits.get(aid, ())):
            continue
        if now - min(r.created_at for r in pend) >= timedelta(days=lag):
            out.setdefault(aid, []).append(int(ep))
    return {aid: sorted(v) for aid, v in out.items()}


# 进『待确认』的原因：键落库（Anime.confirm_reason），文案只在这里。{键: (短标签, 悬停说明)}
# 每个把番打回待确认的地方各写一个键；以后再加这样的入口，记得在这里配一条。
CONFIRM_REASONS = {
    "review": ("人工审核源发现", "发现它的源组策略是『人工审核』，按策略要你点头才下。"),
    "unmatched": ("当时没识别出 bgm", "自动源发现的，但入库时没认出是哪部番（进了待识别），后来才匹配上 bgm。"
                                     "后台重试认出来的会自动转『订阅中』；留在这里的，多半是你点『重新识别』认出来的，"
                                     "或绑定看着不对、绑到只有 1 集的条目、早于开始使用日、已经下过、另有一条番绑着同一个 bgm——"
                                     "核对 bgm 无误后点确认下载。"),
    "wrong_season": ("疑似绑错季", "种子的集号/发布时间与所绑 bgm 那一季对不上，多半认错了季——"
                                  "确认前先到详情页核对 bgm，不对就重新绑定。"),
    "bind": ("手动绑定了 bgm", "你手动绑定/换绑了 bgm，核对无误后点确认下载。"),
    "backfill": ("补齐入库了新种子", "『补齐该源/自动补齐』搜到了新种子，先过目再下；确认前后台暂停自动下新集。"),
    "released": ("超期忽略已解除", "改了『开始使用日』之后它不再算超期，从超期忽略放回来等你决定。"),
    "movie": ("像是剧场版", "bgm 说它是剧场版，或剧场版页也收了这部 / 这个种子。剧场版按规矩逐个版本人工下，所以没自动追。"
                            "要在番剧表里下就点确认下载（只有 1 集的会自动挑一份）；想放剧场版目录就去剧场版页下、这里忽略。"),
}


def confirm_reason_text(reason: str | None) -> tuple[str, str]:
    """待确认原因的（短标签, 悬停说明）。空/未知键 = 本列上线前就进了待确认。"""
    return CONFIRM_REASONS.get(reason or "", ("未记录", "这部番在开始记录原因之前就进了待确认，当时的原因没留下。"))


def _review_only_test(s):
    """返回一个判断：这批种子是不是每一条都【只可能】来自『人工审核』策略的源组。"只可能"＝同站点的人工审核源组
    白名单收它，而没有任何自动下载的源组收它（白名单匹配与采集同一个 kw_match；空白名单＝全收）。"""
    groups = [(g.site, g.policy, [x.strip() for x in (g.subgroups or "").split(",") if x.strip()])
              for g in s.exec(select(SourceGroup))]

    def _taken_by(t, policy) -> bool:
        return any(site == t.site and pol == policy
                   and (not subs or any(kw_match(x, t.source or "") for x in subs))
                   for site, pol, subs in groups)

    return lambda rows: bool(rows) and all(_taken_by(t, "review") and not _taken_by(t, "auto") for t in rows)


def backfill_confirm_reasons() -> int:
    """给『原因这一列上线前就进了待确认』的番（confirm_reason 为空）按现有数据推断原因。返回补上的部数。

    只认两种有把握的，推断不出的保持为空（页面照旧显示『未记录』）：
      · 绑定看着不对 → wrong_season。判据就是建番/合并时打这个原因用的那一个（_binding_looks_wrong_rows）；
      · 一集都没下过、且每条种子都只可能来自『人工审核』策略的源组（见 _review_only_test）→ review。
        下过集的不判：那是确认过又被打回来的（补齐/绑定），不是审核源新发现的。
    不需要"做过了"的标记：只碰原因为空的待确认番，推断不出的下次再看一眼结果也一样，重复跑无害。
    启动时由 core.worker.init_business_state 调用。"""
    with get_session() as s:
        cands = list(s.exec(select(Anime).where(
            Anime.confirmed == False, Anime.rejected.is_not(True),   # noqa: E712
            Anime.bangumi_id.is_not(None), Anime.confirm_reason.is_(None))))
        if not cands:
            return 0
        review_only = _review_only_test(s)
        n = 0
        for a in cands:
            rows = list(s.exec(select(AnimeTorrent).where(AnimeTorrent.anime_id == a.id)))
            if _binding_looks_wrong_rows(a, rows):
                a.confirm_reason = "wrong_season"
            elif (rows and not any(t.status in HANDLED_STATUSES for t in rows)
                  and review_only(rows)):
                a.confirm_reason = "review"
            else:
                continue
            s.add(a)
            n += 1
        if n:
            s.commit()
            log.info("待确认原因：给 %d 部早先就在待确认里的番补上了推断的原因", n)
    return n


def pending_confirm() -> list[Anime]:
    """待确认：已匹配 bgm 但未确认、未拒绝的番。未匹配的在『待识别』，绑定后才来这里。"""
    with get_session() as s:
        return list(s.exec(select(Anime).options(_NO_SUMMARY).where(
            Anime.confirmed == False, Anime.rejected.is_not(True),  # noqa: E712
            Anime.bangumi_id.is_not(None))))


def recent_anime_rows(limit: int = 50) -> list[dict]:
    """新入库列表：种子 + 番的规范名（比原始解析名可读）+ 原始种子标题（区分同集不同版本）。

    AnimeTorrent 表只含 TV 种子（剧场版/OVA 在 MovieTorrent），故无需再过滤。
    """
    with get_session() as s:
        ts = list(s.exec(select(AnimeTorrent).order_by(AnimeTorrent.created_at.desc()).limit(limit)))
        ids = {t.anime_id for t in ts if t.anime_id}
        shows = ({a.id: a for a in s.exec(select(Anime).options(_NO_SUMMARY).where(Anime.id.in_(ids)))}
                 if ids else {})
    names = {i: display_of(a) for i, a in shows.items()}
    lo = locked_out_torrent_ids(ts)
    dr = dropped_torrent_ids(ts)
    return [{
        "id": t.id,
        "anime_id": t.anime_id,
        "time": engine.torrent_time(t),
        "born": t.created_at,            # 入库时刻：列表按它排、按它分日期组（time 是发布时刻，跨源会倒挂）
        "cover": shows[t.anime_id].cover_url if t.anime_id in shows else None,
        "name": names.get(t.anime_id) or (t.anime_title or "?"),
        "episode": t.episode,
        "source": t.source,
        "status": t.status,
        "qb_state": t.qb_state,
        "qb_progress": t.qb_progress,
        "qb_synced_at": t.qb_synced_at,
        "qb_dlspeed": t.qb_dlspeed,
        "retry_at": t.retry_at,          # 仪表盘 live_status 要靠它说『重试中』而不是『备用项』（R36 logic-5）
        "locked_out": t.id in lo,        # 被锁定源挡住、这一集一份都没有 → 『锁源缺集』而不是『备用项』（r37 #2）
        "dropped": t.id in dr,           # 落在"该集已删"那一集上 → 『该集已删·不自动下』，不说『重试中』（r39 F14）
        "raw": t.raw_title or "",
    } for t in ts]


def dropped_torrent_ids(ts) -> set:
    """给定一批种子行，挑出落在"该集已删"那一集上的待下行 id（E-73）。与详情页 _dropped 同一判据：
    同一 dedup_key 组（歧义段带源）里有 deleted+ep_dropped 行、且一份都不在盘上（没有 HAVE 行）。
    后台任何自动路径都不再为这一集下别的版本，所以仪表盘不能再对它说『重试中』——那次重发永远不会发生。(r39 F14)
    只看正集待下行：-1/-2 在 live_status 里最先判（特别篇 / 未知集），走不到这一档。"""
    # HAVE 侧经 _COVERED_SQL 已不含『不属于本季』的行（E-77 C）；它们自己也不是"本季这一集"的待下行，不进候选
    cand = [t for t in ts if t.status == "pending" and t.anime_id and auto_downloadable_ep(t.episode)
            and not t.foreign_season]
    if not cand:
        return set()
    aids = {t.anime_id for t in cand}
    with get_session() as s:
        rows = list(s.exec(select(AnimeTorrent.anime_id, AnimeTorrent.episode, AnimeTorrent.source,
                                  AnimeTorrent.status).where(
            AnimeTorrent.anime_id.in_(aids), AnimeTorrent.episode.in_({t.episode for t in cand}),
            _COVERED_SQL)))
        if not any(r.status == "deleted" for r in rows):   # _COVERED_SQL 里的 deleted 全是 ep_dropped 的
            return set()
        amb = {a.id: ambiguous_range(a) for a in s.exec(
            select(Anime).options(_NO_SUMMARY).where(Anime.id.in_(aids)))}

    def _k(aid, ep, src):
        return dedup_key(amb.get(aid), aid, ep, src)
    gone = ({_k(r.anime_id, r.episode, r.source) for r in rows if r.status == "deleted"}
            - {_k(r.anime_id, r.episode, r.source) for r in rows if r.status in HAVE_STATUSES})
    return {t.id for t in cand if _k(t.anime_id, t.episode, t.source) in gone}


def locked_out_torrent_ids(ts) -> set:
    """给定一批种子行，挑出"被锁定源挡住"的那些 id：所属番已确认且锁了源、这条来自别的组、待下、
    集号在锁定源最大集号之后或是锁定组中间跳过的（_lock_blocks）、这一集一份都没下过；外加被版本关键词挡住的集上的
    待下行（keyword_blocked_episodes，锁了源时只算锁定组的行）。与 pending_breakdown 的『锁源缺集』同一判据。"""
    # 『不属于本季』的待下行（E-77 C）不是"被锁挡住的本季集"，不进候选（与 locked_out_episodes 同口径）
    cand = [t for t in ts if t.status == "pending" and t.anime_id and t.episode and t.episode >= 1
            and not t.foreign_season]
    if not cand:
        return set()
    with get_session() as s:
        locks = {aid: lock for aid, lock in s.exec(select(Anime.id, Anime.pref_source).where(
            Anime.id.in_({t.anime_id for t in cand}), Anime.confirmed == True,   # noqa: E712
            Anime.rejected.is_not(True), Anime.pref_source.is_not(None), Anime.pref_source != ""))}
        kw_animes = list(s.exec(select(Anime).options(_NO_SUMMARY).where(
            Anime.id.in_({t.anime_id for t in cand}), *subscribed_where(),
            Anime.pref_keyword.is_not(None), Anime.pref_keyword != "")))
        rows = list(s.exec(select(AnimeTorrent.anime_id, AnimeTorrent.episode, AnimeTorrent.source,
                                  AnimeTorrent.status, AnimeTorrent.ep_dropped, AnimeTorrent.foreign_season).where(
            AnimeTorrent.anime_id.in_(set(locks)), AnimeTorrent.episode >= 1,
            AnimeTorrent.foreign_season == False))) if locks else []   # noqa: E712  锁定组的别季行不算它发过的集（E-77 C）
    kwb = keyword_blocked_episodes(kw_animes)
    kw_lock = {a.id: a.pref_source for a in kw_animes}
    folds = _season_folds(locks)
    lock_eps: dict = {}
    have: dict = {}
    for r in rows:
        ep = _fold_ep(r.episode, folds.get(r.anime_id))
        if (r.source or "") == locks[r.anime_id]:
            lock_eps.setdefault(r.anime_id, set()).add(ep)
        if _covered(r):          # 含"该集已删"（E-73），与 pending_breakdown 同口径
            have.setdefault(r.anime_id, set()).add(ep)

    def _blocked(t) -> bool:
        ep, mine = _fold_ep(t.episode, folds.get(t.anime_id)), lock_eps.get(t.anime_id, set())
        return _lock_blocks(ep, mine, max(mine, default=0)) and ep not in have.get(t.anime_id, ())

    return {t.id for t in cand if (t.anime_id in locks and (t.source or "") != locks[t.anime_id] and _blocked(t))
            or (t.episode in kwb.get(t.anime_id, ())
                and (not kw_lock[t.anime_id] or (t.source or "") == kw_lock[t.anime_id]))}


def inflight_anime_rows(limit: int = 50) -> list[dict]:
    """仪表盘『正在下载』区：当前在下的 TV 种子（口径同 has_inflight），按完成度降序、接近下完的在上。"""
    with get_session() as s:
        ts = list(s.exec(
            select(AnimeTorrent).where(*engine._inflight_where(AnimeTorrent))
            .order_by(AnimeTorrent.qb_progress.desc(), AnimeTorrent.created_at.desc()).limit(limit)))
        ids = {t.anime_id for t in ts if t.anime_id}
        names = ({a.id: display_of(a) for a in
                  s.exec(select(Anime).where(Anime.id.in_(ids)))} if ids else {})
    return [{
        "id": t.id,
        "anime_id": t.anime_id,
        "name": names.get(t.anime_id) or (t.anime_title or "?"),
        "episode": t.episode,
        "status": t.status,
        "qb_state": t.qb_state,
        "qb_progress": t.qb_progress,
        "qb_synced_at": t.qb_synced_at,
        "qb_dlspeed": t.qb_dlspeed,
    } for t in ts]


def display_of(a) -> str:
    """番的展示名（中文规范名 → 内部标签）。

    与 pages/layout.name_of 同口径，但 core 层不能 import pages（那会成环，且 core 要能脱离 UI 跑）。
    本文件里原本有三处手抄的 `display_name or title`，一并收到这里。
    """
    return (getattr(a, "display_name", None) or getattr(a, "title", None) or "") if a else ""


# ==================== 完结检测 / 断更提醒（巡检，见 core.worker.run_sweep）====================

def episode_coverage(anime_ids) -> dict:
    """{番 id: 已到手的【正集整数集号】集合}。

    口径【比集去重闸更严】：status ∈ HAVE_STATUSES 且 qb_progress >= 1.0。
    集去重问的是"这一集要不要再下一份"，在下的也算有；而完结问的是"这部番是不是真的下完了"——
    sent 只表示【已交给 qB】，downloading/stalled 更是明摆着没下完。
    qb_progress >= 1.0 是本项目已有的"真下完"信号（归档条件用的就是它），
    且在两种跟踪模式下都成立（关跟踪时 settle_sent 直接写 1.0），不是新发明的口径。
    "该集已删"（deleted 且 ep_dropped，E-73）算到手（E-75 B）：那一集是用户看完删掉、明说不要了的，
    不算的话删掉看过的最后一集就会撤销完结、以后再也判不回来，还被推回断更巡检。
    只删了其中一份（ep_dropped=0）的 deleted 不算，那一集的到手与否看留下的那份。
    【该集已删只在 1..T 内算】(总集数未知时一条不算) 超界的已删行多是另一套编号（绝对编号）的旧行：
    清理掉那套编号后它们还留着 ep_dropped，算进来会让 _coverage_has_two_numberings 一直认为有两套编号，番永远判不了下齐。

    【为什么不用 dedup_key】歧义段的键带上了源，同一个集号会按源拆成多份，拿它计数会虚高、
    把没下完的番判成完结。这里要回答的是"第 k 集到手了没"，就该按集号去重。
    【为什么只取几列】sent 是只增不减的终态，跑一年的库里比 pending 多一两个数量级；
    取整行会把整张种子历史装配成 ORM 对象。
    【占槽的别季行不计】(r39 A6) 见 _slot_impostor：第一季的旧正片占满本季 1..T，会把才播 8 集的番判成下齐。
    只剔 1..T 内的，所以 is_finished 只可能从 True 变 False（撤销是安全方向）；超界行照旧计入，两套编号闸照常生效。
    【用户标了『不属于本季』的行同理】(E-77 C) 也只剔 1..T 内的：它们不占本季的集号，不该把本季凑成下齐；
    而超界的别季行剔掉会让 _coverage_has_two_numberings 少数几个超界集号，is_finished 可能从 False 翻成 True
    （开了停订就停掉一部还在播的番）—— 那是不安全的方向，所以照旧计入。代价只是"判不了下齐"，与两套编号同一处理。
    要逐行看 release_time，所以不再 distinct；番侧窗口 join 一次取齐（外连接，理由同 _episode_sets）。
    """
    ids = {i for i in anime_ids if i}
    if not ids:
        return {}
    with get_session() as s:
        rows = list(s.exec(select(AnimeTorrent.anime_id, AnimeTorrent.episode, AnimeTorrent.release_time,
                                  AnimeTorrent.foreign_season, Anime.total_episodes, Anime.air_date,
                                  AnimeTorrent.status, Anime.ep_start, Anime.ep_offset)
                           .join(Anime, Anime.id == AnimeTorrent.anime_id, isouter=True).where(
            AnimeTorrent.anime_id.in_(ids),
            or_(and_(AnimeTorrent.status.in_(HAVE_STATUSES), AnimeTorrent.qb_progress >= 1.0),
                and_(AnimeTorrent.status == "deleted", AnimeTorrent.ep_dropped == True)),  # noqa: E712
            AnimeTorrent.episode >= 1)))
    out: dict = {}
    for aid, ep, rel, foreign, total, air, st, start, offset in rows:
        # 小数集（11.5 插入话）不计：bgm 的 total_episodes 不含它，计进去会让 12 集番
        # "凑够 12 个集号"却其实缺一整集。整数判断放 Python 侧：SQLite 的 floor()
        # 要编译期开关才有，不可移植。
        if not (isinstance(ep, (int, float)) and float(ep).is_integer()):
            continue
        top = last_ep(_AnimeWin(total, air, start, offset))
        if foreign and ep <= top:
            continue          # 标了不属于本季、落在 1..T 内：不计（超界的照旧计，理由见上）
        if st == "deleted" and ep > top:
            continue          # 该集已删只在 1..T 内算到手（理由见上）
        if not _slot_impostor(_AnimeWin(total, air), _EpRow(ep, rel)):
            out.setdefault(aid, set()).add(int(ep))
    return out


def is_finished(a, covered: set) -> bool:
    """这部番是不是【已完整到手】。判据故意保守：宁可不判，绝不误判。

    · 总集数未知/为 0 → 不判（bgm 没给，无从谈起）
    · 用户点过『继续订阅』→ 不判（finish_optout）
    · 有【集号歧义段】(O<T，见 ambiguous_range) → 不判：那一段上绝对编号与季内编号取值域重叠，
      绝对源的第 O+k 集会在集号维度上冒充季内第 O+k 集，coverage 是【假的】，
      会把只下了半季的番判成完结。
    · **按周更推算还没播到最后一集** → 不判。理由见下面 `_cannot_have_aired_all`。
    · 其余：要求 1..T 每一集都在手（bgm 记着从第 O+1 集起、又折不成 1..T 的，要 O+1..O+T，见 _abs_off）。
      用"覆盖"而不是"计数 ≥ T"：计数会被小数集/特别篇/超界集号灌水。
    字幕组的号与 bgm 的首集号两边都对不上的番按这里判不了，另有一条只打标记的通路，见 _solo_run_finished。

    """
    if a is None or a.finish_optout:
        return False
    t = a.total_episodes or 0
    if t <= 0 or ambiguous_range(a) is not None or _cannot_have_aired_all(a):
        return False
    off = _abs_off(a)
    if off and all(k in covered for k in range(off + 1, off + t + 1)):
        return True       # 要排在下面那道闸前面：13..25 里只有 13 不超出总集数 13，那道闸会当成两套编号混着
    if _coverage_has_two_numberings(covered, t):
        return False
    return all(k in covered for k in range(1, t + 1))


def _solo_run_finished(animes) -> set:
    """下齐的第二条通路：{番 id}。给用全系列号的番（ANi 的 13~24、25~36）—— is_finished 只认 1..T，它们永远判不了。

    某一个组里，以它最大集号结尾、连续 T 个集号 d+1..d+T（d ≥ 1）全都下完了，而且第 d+1 集的发布日落在
    本季首播前 ANIME_FINISH_RUN_EARLY_DAYS 天到后 ANIME_FINISH_RUN_LATE_DAYS 天之间 —— 那就是本季的第 1 集，
    这一段就是整季。其余的闸（总集数、点过『继续订阅』、歧义段、按周更推算播完了）与 is_finished 相同。
    只看同一个组：两套编号混着来的番，每个组自己的号仍是连续的，不会互相冒充。
    该集已删（ep_dropped，E-73）算到手，与 episode_coverage 同口径；『不属于本季』的行不算。
    生产副本 165 部逐日回放（2026-07-26 起五个月）：命中 7 部，逐部核对无误，命中之后没有一部又来更大的集号。
    【只打标记，不停订】bgm 少记一集时会提前一集判中（is_finished 也有同样的风险，那边靠用户自己决定开不开停订）；
    所以『下齐后停止自动下新集』开着时整条不用 —— 已经靠它标上的，下一轮巡检撤掉、恢复订阅。"""
    if config.ANIME_FINISH_UNSUB:
        return set()
    want = {a.id: a for a in animes if a.total_episodes and not a.finish_optout and _parse_date(a.air_date)
            and ambiguous_range(a) is None and not _cannot_have_aired_all(a)}
    if not want:
        return set()
    with get_session() as s:
        rows = list(s.exec(select(AnimeTorrent.anime_id, AnimeTorrent.source, AnimeTorrent.episode, AnimeTorrent.status,
                                  AnimeTorrent.qb_progress, AnimeTorrent.ep_dropped, AnimeTorrent.release_time).where(
            AnimeTorrent.anime_id.in_(list(want)), AnimeTorrent.episode >= 1,
            AnimeTorrent.foreign_season == False)))   # noqa: E712
    top: dict = {}       # {(番 id, 组): 见过的最大集号}，任何状态都算：组里还有更大的号没下，就不是整季到手
    done: dict = {}      # {(番 id, 组): {下完的集号: 最早发布日}}
    for aid, src, ep, st, prog, dropped, rel in rows:
        if not float(ep).is_integer():
            continue
        key, k = (aid, src or ""), int(ep)
        top[key] = max(top.get(key, 0), k)
        if (st in HAVE_STATUSES and (prog or 0) >= 1.0) or (st == "deleted" and dropped):
            d = done.setdefault(key, {})
            day = rel.date() if rel is not None else None
            if k not in d or (day is not None and (d[k] is None or day < d[k])):
                d[k] = day
    early, late = timedelta(days=config.ANIME_FINISH_RUN_EARLY_DAYS), timedelta(days=config.ANIME_FINISH_RUN_LATE_DAYS)
    out = set()
    for (aid, src), hi in top.items():
        t, aired, got = want[aid].total_episodes, _parse_date(want[aid].air_date), done.get((aid, src), {})
        first = hi - t + 1
        if first < 2 or any(k not in got for k in range(first, hi + 1)) or got[first] is None:
            continue
        if aired - early <= got[first] <= aired + late:
            out.add(aid)
    return out


# 【多出几集算"bgm 少记"，几集算"两套编号"】1~2 集是前者，3 集起是后者。
# 真库实证（有超界集号的 5 部）：超界集数分别是 21 / 8 / 8 / 7 / 3 —— 全部 ≥ 3；
# 而项目自己那条 test_extra_episodes_beyond_total_are_fine 保护的场景（bgm 少记一集）是 1。
# 1~2 这一段在真库上是空的，所以 3 不是拍脑袋，是数据里那道缝。
# 【r39 复测：上面那句已被数据推翻】2026-10-29 生产副本：超出 1 集的 5 部、2 集的 #62/#106、3 集的 4 部
# （#114/#115/#140/#165）。取 2 会多算 #8/#106、取 4/5 会少算 #140、#121/#132。往上调会让 is_finished 在开了
# 停订时把两套编号混着的番判成下齐、停下新集（漏集）；正解是换判据（按集号连续性或发布时间分群），
# 属于行为变更、另行拍板。有意保持常量（DECISIONS E-72）。
_OVER_EPS_MEANS_TWO_NUMBERINGS = 3


def _coverage_has_two_numberings(covered, total: int) -> bool:
    """这份 coverage 里是不是同时躺着两套编号 —— 那样"1..T 全在手"就是假的。

    【为什么需要它：_cannot_have_aired_all 只是个定时器】那道闸问的是"这一季播完了没有"，
    答案会随时间变成"播完了"，于是它对一部【集号被污染】的番只提供到最后一集播出为止的保护。
    真库实测：anime#6 的闸 2026-09-20 到期、#60 是 09-21，之后同一份假 coverage
    会把两部都重新判成完结，而让 coverage 变假的那批种子一条都没动。
    第 19 轮的审计把这条揪了出来——"3 周定时器不是修复"。

    这一条不看时间，只看分布：超出总集数的集号有 ≥3 个、同时 1..T 里也有货，
    就说明库里并存着"季内编号"和"跨季绝对编号"两套，coverage 数出来的那个"齐"没有意义。

    【为什么不复用 episode_numbering_conflict】那个函数按【全部种子】算并且要查库，
    而这里要问的是"我马上要信的这份 coverage 干不干净"，还没到手的种子污染不了它；
    本函数是纯函数，sweep_finished 对每个候选各调一次（真库 59 个），不能带查询。
    """
    if total <= 0:
        return False
    over = [e for e in covered if e > total]
    return len(over) >= _OVER_EPS_MEANS_TWO_NUMBERINGS and any(1 <= e <= total for e in covered)


def _cannot_have_aired_all(a) -> bool:
    """按周更推算，这部番的最后一集【还没播】——那 coverage 说的"1..T 全在手"必然是假的。

    【为什么需要这一条：ambiguous_range 在最危险的时候恰好沉默】它要求 `a.ep_offset` 非空，
    也就是只在系统【已经学到 offset】时才说话。而两套编号并存最凶险的情形恰恰是 offset 没学到：
    那时一条都不折算、不按 (集号,源) 去重，库里生生躺着两套编号，coverage 更假，而它一声不吭。

    真库实证：2026-08-31 06:47 那一轮 sweep 把两部【2026 年 7 月新番】判成了完结——
    anime#6『超超超超超喜欢你的100个女朋友 第三季』(total=12, ep_offset=None, 手里 1..33 集)、
    anime#60『北斗神拳 拳王军杂兵们的挽歌 第二季』(total=12, 手里 1..20 集)。
    两部当时都只播了 8 周左右，1..12 里有一截是别的季的正片被归到了这条记录下面。

    【判据为什么用时间而不是"集号超界"】第一版写的是"coverage 里同时有 >T 和 ≤T 的集号就不判"，
    当场被本项目自己的用例否掉：`test_extra_episodes_beyond_total_are_fine` 记着
    "bgm 的总集数少记一集是真实存在的，多出来的集号不该拦"——那条用例是对的，
    而"超界几集才算两套编号"只能拍一个阈值。时间这条不用拍阈值：
    **一部 12 集的周更番，首播才过 8 周，它就是不可能已经播完。**
    全库回扫：这条判据挡下的正好是上面那两部，其余 57 个候选一个都没受影响（零误伤）。

    【已知代价，是有意接受的】非周更（一次性放出整季、双周更、跳周）的番会被推迟判定，
    最多推迟到"首播 + (T-1) 周"。这是 is_finished 自己 docstring 写的方向——
    "宁可不判，绝不误判"：晚判几周只是徽标晚出现，而误判会在开了
    ANIME_FINISH_UNSUB 时【停订一部还在更新的番】。
    周更这个模型不是这里新引入的，`_episode_cannot_belong`（E-28）用的是同一个。

    air_date 不明 → 不拦（保持原行为）。
    """
    d = _parse_date(a.air_date or "")
    t = a.total_episodes or 0
    if d is None or t <= 0:
        return False
    last_ep_at = datetime.combine(d, datetime.min.time()) + timedelta(weeks=t - 1)
    return datetime.now() < last_ep_at


_FINISH_BACKFILL_KEY = "_FINISH_BACKFILL_DONE"


# 巡检类功能第一次上线时，历史存量会被【一次性】全部判中——那不是"刚发生"的消息，
# 几十条推送只会把限流额度占满、把真正的新事件挤掉。每种巡检各记一条"回填做过了"，
# 走 meta 库（与 MOVIE_SCAN_LAST 同款）、跨重启有效。
_IDLE_BACKFILL_KEY = "_idle_backfilled"


def _scoped(key: str) -> str:
    """把"哪个业务库"拼进标记名。(R26) 理由见 `db.data_identity`。

    实现只此一份，在 `db.scoped_flag` —— 一次性回填的标记本模块有好几处（经 _backfilled）、
    core/engine 也有一处，而 `core/engine` 是本模块的**下层**（anime import engine），
    让它反过来 import anime 是层级倒置。共用的那半份住在 db 里，两层都够得着。
    """
    import db as _db
    return _db.scoped_flag(key)


def _backfilled(key: str) -> bool:
    from db import get_meta_session
    from db.models import Setting
    scoped = _scoped(key)
    try:
        with get_meta_session() as s:
            if s.get(Setting, scoped) is not None:
                return True
    except Exception:
        return True     # 读不到就当作"做过"——宁可少发一批通知，也别在库有问题时刷屏
    import db as _db
    return _db.adopt_legacy_flag(key)


def _mark_backfilled(key: str) -> None:
    from db import get_meta_session
    from db.models import Setting
    key = _scoped(key)
    try:
        with get_meta_session() as s:
            if s.get(Setting, key) is None:
                s.add(Setting(key=key, value="1"))
                s.commit()
    except Exception as e:
        log.warning("记录回填标记 %s 失败（下轮可能重复回填一次）：%s", key, e)


def _finish_backfilled() -> bool:
    return _backfilled(_FINISH_BACKFILL_KEY)


def _mark_finish_backfilled() -> None:
    _mark_backfilled(_FINISH_BACKFILL_KEY)


async def sweep_finished(only_ids=None) -> int:
    """维护 finished_at：集齐的打标记、不再集齐的【撤销】标记。返回本轮新判定的部数。

    only_ids：只判这几部（详情页『重新识别』后对那一部立刻判一次，见 _manual_enrich_inner）；
    默认 None＝全库，由巡检周期调用。两种调用走的是同一套判据、同一套先通知后落标记的流程。

    只打标记；是否据此停止自动下新集由 config.ANIME_FINISH_UNSUB 决定（默认关）。

    【必须能撤销，这是本函数最要紧的性质】判据（episode_coverage）是【瞬时量】——
    删了一集文件、某集被标 error、bgm 重识别后 total_episodes 变大，它都会跟着变；
    而 finished_at 若只增不减，就是拿一个会浮动的判据去写一个永久的结论：
    一次误判（bgm 少记一集是真实存在的）之后，UNSUB=on 时该番【永久停订】、
    UNSUB=off 时它也【永久退出断更巡检】，而用户不点那个按钮就永远好不了。
    所以每轮把两个方向都算一遍。finish_optout 的番两个方向都不碰（那是用户的显式意志）。
    """
    # 【闩要在任何早退之前读】(R36 体检 logic-2) `_finish_backfilled()` 顺带做旧全局键 `_FINISH_BACKFILL_DONE`
    # 的认领（db.adopt_legacy_flag：认到就改成带业务库身份的新名并删旧键）。以前它在两道早退之后
    # （没候选 / 没命中没撤销），于是"从来没有过命中"的库永远不认领 —— 旧键一直躺在 meta 里，等哪天
    # 切到另一个业务库、那边恰好有命中，就被那个库认走：一个从没回填过的库被当成回填过了，首批完结通知静默。
    # 兄弟路径 sweep_idle 的同款闩也是先读后判（见那里）。
    first_ever = not _finish_backfilled()
    if only_ids is not None:
        # 【单番/小批判定的两道闸】(r37 #17)
        #  · 周期巡检正在跑 → 整个跳过：两边同时判同一部会各推一条"已下齐"（巡检本来就会判到它）；
        #  · 首轮回填还没做过 → 只撤销、不判命中：否则在回填之前点『重新识别/刷新资料』，历史上早已
        #    下齐的番会被逐条推送（绕过首轮静默），还会替整库提前落下回填闩，真正的首轮回填反而不静默了。
        from core import worker          # 运行时再取：worker 顶层 import 了本模块
        if worker._sweep_lock.locked():
            return 0
    else:
        _sweep_last_season()
    with get_session() as s:
        # 【这里【绝不能】换成 subscribed_where()】看着像是同一个判据的手抄，其实不是：
        # subscribed_where 会在开了停订时附加 `finished_at IS NULL`，而本函数的候选集【必须】
        # 包含【已经标记过完结】的番——撤销那一半正是要在它们身上跑。换过去之后，
        # 已标记的番再也进不了候选，撤销静默死掉、FIN-LATCH 当场复活，而全部用例照绿。
        conds = [Anime.confirmed == True, Anime.rejected.is_not(True),   # noqa: E712
                 Anime.finish_optout.is_not(True)]
        if only_ids is not None:
            conds.append(Anime.id.in_(list(only_ids)))
        cands = list(s.exec(select(Anime).where(*conds)))
    if not cands:
        return 0
    cov = episode_coverage([a.id for a in cands])
    # 【关掉开关只停"判"，不停"撤"】ANIME_FINISH_ENABLED 关掉时若整个函数早退，已经标上的
    # finished_at 就被永久冻结在那儿——而消费侧（订阅闸、仪表盘、徽标）看的是另一个开关
    # ANIME_FINISH_UNSUB。于是"关掉完结判定"反而让一批番永久停订，且再也没有路径能解冻。
    # 撤销是清理动作，任何时候都该跑。
    # 判与撤用同一份结论：用全系列号的番只有 _solo_run_finished 认得，撤销那半不带上它就会标上又撤掉、来回反复
    whole = {a.id for a in cands if is_finished(a, cov.get(a.id, set()))}
    whole |= _solo_run_finished([a for a in cands if a.id not in whole])
    hits = ([a for a in cands if a.finished_at is None and a.id in whole]
            if config.ANIME_FINISH_ENABLED and not (only_ids is not None and first_ever) else [])
    stale = [a for a in cands if a.finished_at is not None and a.id not in whole]
    if not hits and not stale:
        return 0
    # 【首轮回填不推送】老库第一次跑到这里时，历史上早已完结的番会被一次性全部判定——
    # 那不是"刚刚完结"的消息，几十条推送只会把限流额度占满、把真正的新事件挤掉。
    # 判据必须是"本库【从来】没判过完结"，而不是"当前一部都没标记"：cands 排除了 finish_optout，
    # 用户对已完结的番点几次『继续订阅』就会让后者重新成立，于是下一批真的完结的番静默无声。
    # 用一条 setting 记"回填做过了"，一次性、跨重启有效。
    # 【闩要在"第一轮有命中"时就落下，不能只在回填那一轮落】原写法是
    # `backfill = len(hits) > 5 and not _finish_backfilled()`，而唯一的落闩点在
    # `if backfill:` 里面——于是闩的语义变成"本库出现过一轮 ≥6 命中"，
    # 而落闩那一轮恰恰就是被静默的那一轮。后果：一个从来没有过 ≥6 命中的库，
    # 闩永远不落；等到季末某一轮真有 6 部同时完结时，那一轮被当成"首轮回填"整批静默，
    # finished_at 照写、停订照生效，用户一条通知都收不到。
    # 兄弟路径 sweep_idle 的同款闩是【无条件】落库的（见那里）。
    backfill = first_ever and len(hits) > 5
    now = datetime.now()
    done, undone = [], []

    # ── 先把【撤销】那一半落库：它与通知无关，也不该被通知的成败拖住 ──
    with get_session() as s:
        for a in stale:
            row = s.get(Anime, a.id)
            if row is None or row.finished_at is None or row.finish_optout:
                continue
            row.finished_at = None
            # 【撤销时把断更提醒的时间戳推到现在】(r39 A9) 理由与 resubscribe 相同：这里撤销的是一部
            # 下齐过的番（删了一集 / 某集落 error / 冒出两套编号），它回到订阅态后照样不会有新种子。
            # 【有开播日的番不靠它】真正堵住假断更的是 sweep_idle 里"播完且集齐不报"的豁免：r39 F7 起它与
            # is_finished 同一个时间闸（首播 +(T−1) 周），判过下齐的番撤销后只要见过的集数仍 ≥ T（删掉/失败的行
            # 照算见过，人工排除的不算）就当场豁免。
            # 【没有开播日的番只是推迟】那条豁免对它永远不生效，这里的时间戳只把假断更从"最后一条种子 + IDLE_DAYS 天"
            # 推迟到"撤销时刻 + IDLE_DAYS 天"，到时照样会报一条 —— 留着它只为少报一次，不是修好了。
            # 代价（有意接受）：这等于把它当成"已经提醒过"，下界 floor 会对它生效 —— 对"已集齐、且已安静
            # 超过阈值×倍数天"的番弯折了 D-20『退出窗口前至少送达一次』的承诺；这类番本来就不该提醒。
            # _apply_bgm 改总集数清 finished_at、_merge_anime 的清除不推：那时番可能真的还在播，断更提醒要照常。
            row.idle_notified_at = now
            s.add(row)
            undone.append(a)
        s.commit()
    if hits and first_ever:
        _mark_finish_backfilled()   # 有命中的第一轮就落闩，与是否静默无关

    # ── 再逐部：先通知、后落标记（E-32 的解法，不用加列）──
    #
    # 【为什么改成这个顺序】原来是【整批】commit 完 finished_at 才逐部发通知，
    # 而候选过滤卡的正是 `finished_at is None` —— 于是通知丢了就是【永久丢】，下一轮不会重来。
    # R17 加的连续失败熔断把这条风险放大了：连挂 5 条就保证静默 300 秒，
    # 那 300 秒里判定的完结全部静默，而 finished_at 照落。
    #
    # 【为什么不加 finish_notified_at 那一列（E-32 的 A 案）】那要开一次 revision，
    # 而这里换个顺序就能拿到同样的性质：
    #   · 推送正常     → 通知成功 → 落标记。与原来一样。
    #   · 推送坏着     → 通知失败 → 【不落标记】→ 下一轮 sweep 重新判、重新通知。自愈。
    #   · 没订阅/没配 URL → notify_event 恒 False，但那不是"丢了"，是"本来就不发"→ 照常落标记。
    #     少了这一支就会变成：没配通知的用户，finished_at 永远写不进去、停订永远不生效。
    #   · 首轮回填     → 本来就不推送 → 照常落标记。
    #
    # 【代价，是有意接受的】推送坏着的那段时间里 finished_at 不落，于是
    # ANIME_FINISH_UNSUB 对这几部暂时不生效——它们会继续自动下新集。
    # 那是本项目一贯的安全方向（"宁可不判，绝不误判"）：多下几集 ≪ 停订一部还在更新的番。
    _cd = config.ALERT_REPEAT_DAYS * 86400
    for a in hits:
        if backfill:
            may_mark = True          # 首轮回填本来就不推送
        else:
            # 【按番去重 + 长冷却】finished_at 只挡得住"标记还在"的重复，挡不住【反复翻转】：
            # 删掉一集 → 巡检撤销标记 → 补下回来 → 再判完结，每翻一次就多一条"全 N 集已下齐"。
            # qB 里删种、临时 missingFiles、总集数被 bgm 改来改去，都会让它翻。
            ok = await notify_event(
                "finished", f"{display_of(a)} 全 {a.total_episodes} 集已下齐"
                            + ("，已停止自动下新集" if config.ANIME_FINISH_UNSUB else ""),
                key=str(a.id), cooldown=_cd)
            # 【False 有【四】种含义，必须分开 —— 我先只分了两种，第 20 轮的审计端到端跑出了第三种】
            #   ① 没送出去（推送坏了 / 熔断中 / 被限流丢弃）→ 不落标记，下一轮重来
            #   ② 未订阅 / 没配 NOTIFY_URL → 不是"丢了"，是本来就不发 → 照常落标记
            #      （少了它，没配通知的用户 finished_at 永远写不进去、停订永远不生效）
            #   ③ **被 7 天冷却挡下** → 说明上一次【已经通知过了】→ 照常落标记
            #      （少了它，一部番只要"判完结 → 抖一下被撤销 → 再判完结"，第二次就被冷却挡住，
            #        于是 finished_at **永远落不下来**、每一轮巡检都重判一次。实测复现过。）
            # 冷却判定放在【调用之后】是安全的：被冷却挡下时 event() 不会碰 _last_sent，
            # 而送出去了的话 ok 已经是 True、根本走不到这一支。
            may_mark = (ok or not notify_enabled("finished")
                        or notify_cooldown_active("finished", str(a.id), _cd))
            if not may_mark:
                log.info("已下齐通知没送出去（限流/熔断中/推送失败），本轮不落已下齐标记，"
                         "下一轮巡检会重新判、重新通知：%s", display_of(a))
                continue
        with get_session() as s:
            row = s.get(Anime, a.id)
            # 重取再确认：拿到候选之后可能 await 过一次通知，期间用户随时可能点『继续订阅』。
            if row is None or row.finished_at is not None or row.finish_optout:
                continue
            row.finished_at = now
            s.add(row)
            s.commit()
        done.append(a)

    if backfill:
        log.info("下齐判定：首轮回填 %d 部（不推送，避免把限流额度占满）", len(done))
    if undone:
        log.info("下齐判定：%d 部不再集齐，已撤销已下齐标记（删过文件/失败/总集数变了）", len(undone))
    if done:
        log.info("下齐判定：%d 部已下齐（%s）", len(done),
                 "已停订" if config.ANIME_FINISH_UNSUB else "仅标记")
    return len(done)


async def sweep_idle() -> int:
    """追番中的番长期没有新种子 → 提醒一次。返回本轮提醒的部数。

    这是发现"源失效 / 字幕组断更 / feed 地址改了"的唯一自动手段——那类故障不会报错，
    表现只是"好几天没更新了"，而那正是用户最晚才会察觉的一种。

    【已判完结的不提醒】它本来就该没有新种子了。
    【用 created_at 而不是 release_time】release_time 的时区基准按站分裂（每个源类自带 TZ），
    而 created_at 是我们自己入库的时刻，口径统一、且正是"多久没收到新东西"要问的。
    """
    days = config.ANIME_IDLE_DAYS
    if days <= 0:
        return 0
    # 【按最后一次成功采集的时刻算，不按现在】(r38) 采集暂停/断网期间本来就收不到新种子：暂停 20 天再打开，
    # 以前所有在追的番会一起报"14 天没有新种子"。
    now_eff = datetime.now()
    try:
        ok_last = datetime.fromisoformat(config.ANIME_POLL_OK_LAST) if config.ANIME_POLL_OK_LAST else None
    except ValueError:
        ok_last = None
    if ok_last and ok_last < now_eff:
        now_eff = ok_last
    cutoff = now_eff - timedelta(days=days)
    with get_session() as s:
        # 【同样不能换成 subscribed_where()】断更巡检要的是"还在追、且没完结"，
        # 而 subscribed_where 的完结那一半是【条件性】的（只在开了停订时才加）。
        # 换过去之后，关着停订开关时已完结的番会重新进入断更巡检、每 N 天报一次"这番没动静"。
        subs = list(s.exec(select(Anime).where(
            Anime.confirmed == True, Anime.rejected.is_not(True),   # noqa: E712
            # 【点过『继续订阅』的不提醒】那是一部用户已经知道情况的番（多半正是"完结了但
            # bgm 少记一集"），每 N 天提醒它断更纯属打扰，而且它永远不可能再被判完结、
            # 所以会一直复发。
            Anime.finish_optout.is_not(True),
            Anime.finished_at.is_(None))))
        # 【注意不要在这里早退】"一部在追的番都没有"恰恰是首轮回填最该跑的场景之一：
        # worker 里 sweep_finished 就在本函数【前面】跑且默认开着，升级当天所有"老且集齐"的番
        # 会先被打上 finished_at、当场掉出 subs——若在这里 return，回填对它们覆盖率是 0，
        # 而它们日后一旦被撤销完结标记回到订阅态，就会各报一条几百天前的假断更。实测踩过。
        latest = {aid: t for aid, t in s.exec(
            select(AnimeTorrent.anime_id, func.max(AnimeTorrent.created_at))
            .where(AnimeTorrent.anime_id.in_([a.id for a in subs]))
            .group_by(AnimeTorrent.anime_id))}
    # 【活跃度上界】"断更"说的是【最近才安静下来】的番。没有上界的话，库里躺着的几十部
    # 两年前的老番会永远满足条件，每 N 天原样重发一次，而真正刚出事的那部只贡献一个计数。
    # 用阈值的 ANIME_IDLE_WINDOW_X 倍（默认 4：14~56 天）而不是按 quarter 判：不依赖季度字段填得对不对。
    # 倍数最小 2（config._RANGE 钳住）：取 1 时下界等于 cutoff，提醒过一次的番再次断更也永远不提醒。
    #
    # 【代价，必须知道】这是个【窗口】不是【下限】：一部番一旦静默超过"阈值×倍数"就再也不提醒了。
    # 如果那段时间里通知一直没送出去（NOTIFY_URL 还没配、被限流吞掉、推送服务挂了），
    # 这部番就悄悄滑出了窗口，用户从头到尾不会收到任何消息。
    # 之所以仍然接受：断更提醒的定位是"及时发现源失效"，一个两个月前就断的番早已不是"及时"，
    # 而详情页与仪表盘一直看得到它的最后更新时间。设置页『断更提醒窗口』的说明写了这个窗口。
    floor = now_eff - timedelta(days=days * config.ANIME_IDLE_WINDOW_X)
    # 【下界只对"已经成功提醒过一次"的番生效】上面那段说的代价是真的：通知在那段时间里
    # 一直没送出去（NOTIFY_URL 还没配、被限流吞掉、推送服务挂了），番就悄悄滑出窗口、
    # 用户从头到尾收不到任何消息——而这正是"源失效"最容易发生的时候（新装、刚改配置）。
    # 豁免掉这种番的下界，等于把承诺从"窗口内提醒"改成"每部番退出前一定成功送达过一次"。
    # 存量老番靠下面的一次性回填挡住，不会在升级后灌一波。
    if not _backfilled(_IDLE_BACKFILL_KEY):
        # 【回填范围必须【大于】subs，不能复用上面那批】豁免判据作用在"所有番"上，
        # 而 subs 只含"在追且未完结"的。两者口径不一致时，被漏掉的番日后一旦回到订阅态
        # （qB 里删一集 → sweep_finished 撤销完结标记 / 恢复订阅 / 改总集数），
        # 就会带着 idle_notified_at=None 直接命中豁免，被当成"从没提醒过"报一条 800 天前的假断更。
        # 更要命的是时序：worker 里 sweep_finished 就跑在 sweep_idle 【前面】且默认开着，
        # 于是升级当天所有"老且集齐"的番先被打上 finished_at、当场掉出 subs——
        # 回填对它最想挡的那批番覆盖率正好是 0（实测 0/5）。所以这里【重新查一遍全表】。
        now0 = datetime.now()
        with get_session() as s:
            all_latest = {aid: t for aid, t in s.exec(
                select(AnimeTorrent.anime_id, func.max(AnimeTorrent.created_at))
                .group_by(AnimeTorrent.anime_id))}
            done_ids = [aid for aid, t in all_latest.items() if t is not None and t < floor]
            n = 0
            for aid in done_ids:
                row = s.get(Anime, aid)
                if row is not None and row.idle_notified_at is None:
                    row.idle_notified_at = now0
                    s.add(row)
                    n += 1
            s.commit()
        if n:
            log.info("断更巡检：首轮回填 %d 部早已静默的番（不推送；含已下齐/已忽略的）", n)
        _mark_backfilled(_IDLE_BACKFILL_KEY)
        _done = set(done_ids)
        for a in subs:
            if a.id in _done and a.idle_notified_at is None:
                a.idle_notified_at = now0   # 本轮内存副本同步，免得下面又选中它
    if not subs:
        return 0            # 回填已经做过了（若需要），到这里就没有可提醒的对象了
    # 只给"最后一条种子早于 cutoff"的番取分集统计（这条 SQL 随种子总数增长）：其余的番在下面循环的
    # 第一道 continue（last is None or last >= cutoff）就走了，根本读不到 sets。条件必须与那道 continue 逐字互补。
    sets = _episode_sets([a.id for a in subs
                          if latest.get(a.id) is not None and latest[a.id] < cutoff])
    # 分段放送接着编号的番，"见过的集数 ≥ 总集数"不等于播完了：下面那道豁免不给它
    cont = continued_seasons([a for a in subs if a.id in sets], sets)
    singles = [a.id for a in subs if engine.is_single_work(a.platform, a.total_episodes)]
    with get_session() as s:       # 单部作品里已经下完的：文件名没有集号（-2），"见过几集"数不到它
        single_done = set(s.exec(select(AnimeTorrent.anime_id).where(
            AnimeTorrent.anime_id.in_(singles), AnimeTorrent.status.in_(HAVE_STATUSES),
            AnimeTorrent.qb_progress >= 1.0).distinct())) if singles else set()
    stale = []
    for a in subs:
        last = latest.get(a.id)
        if last is None or last >= cutoff:
            continue          # 一条种子都没有的番不算"断更"——它是还没开播/没收到过，另一回事
        # 【早就播完、集数也收齐了的不算断更】(r38) 判不了"已下齐"的番（用绝对编号的续作、bgm 多记一集），
        # 以前季末都会被当成断更报出来；删掉看完的集撤销了已下齐之后也一样。
        # 【时间闸与 is_finished 同一个周更模型】(r39 F7) 即 not _cannot_have_aired_all：首播 +(T−1) 周最后一集已播。
        # 原来是首播 +(T+宽限) 周，比判下齐晚 1+宽限 周 —— 看完终集几天内删掉（撤销下齐）、或删了看过的集从没
        # 判过下齐，最后一条种子安静满 IDLE_DAYS 天时豁免还没生效，照样送一条假断更（探针：F+2 天删 → F+17 天报）。
        # 能被判过下齐、且见过的集数 ≥ T 的番，撤销后一律直接豁免。用 now_eff 不用 now：采集停着时不往前推。
        # 代价同 is_finished：bgm 少记一集、又关了下齐判定时，多出那集的源断了不再提醒 —— 下齐判定本来就同样会判它下齐。
        if a.id in single_done:
            continue          # 单部作品（剧场版/OVA 只有 1 集）已经下完：本来就不会再有新种子（真库 #97 每 3 小时报一次）
        aired = _parse_date(a.air_date)
        total = a.total_episodes or 0
        if (aired and total and a.id not in cont and len(sets.get(a.id, (set(), set()))[1]) >= total
                and aired + timedelta(weeks=total - 1) <= now_eff.date()):
            continue
        if last < floor and a.idle_notified_at is not None:
            continue          # 安静太久【且已经提醒过】：那不是"断更"是"早就完了"
        if a.idle_notified_at and a.idle_notified_at >= cutoff:
            continue          # 提醒过了且还没跨过一个完整的静默期，别每轮重发
        stale.append((a, last))
    if stale:
        # 【终集带完结标记的不算断更】字幕组在见过的最大集号上打了 [END] / [Fin] / 【完】：这部番是播完了，
        # 不是源断了（bgm 没给总集数、或用绝对编号时上面的豁免判不出来）。只认"标记打在最大集号上"：
        # 打在更早的集上（批量包、上一季的终集）说明后面还有集，照报。只对候选查一次。
        # 边界：_end_marked_episodes 回的是最小标记集号、且不滤已排除/不属于本季的行 —— 多处标记时等于没豁免，
        # 别季行带标记时偏漏报。被豁免的番不记 idle_notified_at（同上面"播完且集齐"那道豁免）。
        ends = _end_marked_episodes([a.id for a, _ in stale], getattr(sets, "folds", {}))
        stale = [(a, last) for a, last in stale
                 if ends.get(a.id) is None
                 or ends[a.id] != max(sets.get(a.id, (set(), set()))[1], default=None)]
    if not stale:
        return 0
    now = datetime.now()
    # 【按"最近才出事"排序再取前 3】注意是【降序 last】：last 越大＝最后一条种子越新＝
    # 刚安静下来。取静默最久的那几部正是反的——那些多半是早就完结的老番，
    # 而用户需要立刻知道的是"上周还在更、这周没了"的那一部。
    stale.sort(key=lambda x: x[1], reverse=True)
    head = "、".join(f"{display_of(a)}({(now - last).days}天)" for a, last in stale[:3])
    more = f" 等 {len(stale)} 部" if len(stale) > 3 else ""
    ok = await notify_event("idle", f"{days} 天没有新种子：{head}{more}。一般等它更新即可；"
                             "锁了源的番可以在详情页改回按优先级")
    if not ok:
        # 【没发出去就不记账】idle_notified_at 的唯一用途就是"这条已经说过了"。
        # 通知被限流/未订阅/没配 URL 而丢掉时还把它记上，等于把这批番的提醒永久吃掉一次
        # （下次要等满一个静默期）。而这个提醒本身就是靠它去重的，丢了补不回来。
        log.info("断更提醒未发出（未订阅/限流/未配 NOTIFY_URL），不记账，下轮再试")
        return 0
    with get_session() as s:
        for a, _ in stale:
            row = s.get(Anime, a.id)
            if row is not None:
                row.idle_notified_at = now
                s.add(row)
        s.commit()
    log.info("断更提醒：%d 部超过 %d 天没有新种子", len(stale), days)
    return len(stale)


# 上一轮【通知过】的『绑定看着不对』番 id 集合。只在内存里：它回答的是"这条消息我说过了没有"，
# 与 services.notify 的冷却同一性质（那边也是进程内的 _last_sent），重启后重新评估一遍是对的。
_wb_notified: set = set()


def _lag_worth_alert(animes) -> tuple[dict, dict, dict]:
    """推送和仪表盘报哪些锁定源落后的番 → (locked_out_episodes 里要报的那几部, 兜底计划, {番 id: 兜底被挡的原因})。
    被挡住满 ANIME_LOCK_LAG_EPS 集才报：字幕组晚一集是常态，报了就是误报。
    【只差一集也有要报的】不足这个数时靠停更兜底（E-74）补，但兜底不是都补得上：集号超出 bgm 记载、两套编号、
    没有这个版本…… 所以被挡满 ANIME_LOCK_FALLBACK_DAYS 天、兜底计划里又没有的，一集也报 —— 不然漏掉的终集
    只有点进那部番才看得见。等满这么多天，字幕组正常的晚几天早过去了。关了兜底（0 天）就没有这条例外。"""
    lagging = locked_out_episodes(animes)
    fb = config.ANIME_LOCK_FALLBACK_DAYS
    plan, blocked = lock_fallback_preview() if (fb > 0 and lagging) else ({}, {})
    old = datetime.now() - timedelta(days=fb)

    def _stuck(aid, v) -> bool:
        return fb > 0 and v["since"] <= old and not set(v["eps"]) <= set(plan.get(aid, {}).get("eps", ()))

    need = config.ANIME_LOCK_LAG_EPS
    return {k: v for k, v in lagging.items() if len(v["eps"]) >= need or _stuck(k, v)}, plan, blocked


async def sweep_lock_lag() -> int:
    """巡检：锁定源落后（判据见 locked_out_episodes）→ 推送 lock_lag。返回推出去几条。(r37 #2)
    同一部番、同一个"被挡到第几集"只推一次（冷却 7 天，进程内）；锁定源后面又被甩开一集就是新的一条。
    本身只报；停更满 ANIME_LOCK_FALLBACK_DAYS 天、核对无误的集由 deliver_lock_fallback 自动补（E-74），消息里说清楚。"""
    if not notify_enabled("lock_lag"):
        return 0
    with get_session() as s:
        animes = list(s.exec(select(Anime).where(Anime.pref_source.is_not(None), Anime.pref_source != "")))
    fb_days = config.ANIME_LOCK_FALLBACK_DAYS
    # 计划只为取 kw_missed（版本关键词是兜底的硬条件，没有这个版本的集不补、继续靠这条提醒）与被哪道闸挡住。在 await 之前算好
    lagging, fb_plan, fb_blocked = _lag_worth_alert(animes)
    n = 0
    for a in animes:
        v = lagging.get(a.id)
        if not v:
            continue
        if fb_days > 0:
            kw_miss = fb_plan.get(a.id, {}).get("kw_missed") or []
            why = fb_blocked.get(a.id)
            tail = ("。" + (lock_fallback_blocked_text(why) if why else f"满 {fb_days} 天且核对无误会自动用别的组补")
                    + "；如果锁定组其实发了（采集漏收），先点『自动补齐』"
                    + (f"（第 {ep_ranges(kw_miss)} 集别的组没有『{a.pref_keyword}』版本，不会自动补）" if kw_miss else "")
                    + "；也可以把下载源改回按优先级")
        else:
            tail = "。不点就一集都不会下；也可以把下载源改回按优先级"
        # 结论和主要做法放最前：手机通知只显示前两行
        msg = (f"{display_of(a)}：{len(v['eps'])} 集被锁挡住，去详情页点『只补这几集』。"
               f"锁定的『{a.pref_source}』没有第 {ep_ranges(v['eps'])} 集"
               f"（它最新到{lock_at_text(v)}），{'、'.join(v['groups'])} 有{tail}")
        if await notify_event("lock_lag", msg, key=f"{a.id}:{v['eps'][-1]}", cooldown=config.ALERT_REPEAT_DAYS * 86400):
            n += 1
    return n


def suspect_lock_lag() -> list[dict]:
    """仪表盘『锁定源落后』提示（core/alerts 的 lag 类）：判据就是 locked_out_episodes，取 sweep_lock_lag 同一批番。
    只读、只报不改。兜底被番级闸挡住时带上 lock_fallback_preview 给的原因（与推送、详情页横幅同一口径）。
    为什么推送之外还要这一条：推送地址没配时 lock_lag 一条也发不出去，仪表盘上只剩一个『锁源缺集』小标签，
    真库 #8 的 17~23、25 集就这样挡了三个半月没人知道。
    返回 [{id, born, name, lock, eps, groups, lock_max, lock_ep, since, why, kw, kw_missed}]；why=None＝兜底没被挡住（或兜底关着）；
    kw_missed＝别的组没有这个版本关键词、兜底不会补的集。"""
    with get_session() as s:
        animes = list(s.exec(select(Anime).options(_NO_SUMMARY).where(
            Anime.pref_source.is_not(None), Anime.pref_source != "")))
    lagging, plan, blocked = _lag_worth_alert(animes)
    return [{"id": a.id, "born": a.created_at, "name": display_of(a), "lock": a.pref_source,
             **lagging[a.id], "why": blocked.get(a.id), "kw": a.pref_keyword,
             "kw_missed": plan.get(a.id, {}).get("kw_missed") or []}
            for a in sorted(animes, key=lambda x: x.id) if a.id in lagging]


async def sweep_gaps() -> int:
    """巡检：在追的番出现缺集（判据见 missing_episodes / episode_gaps）→ 推送 gap。返回推出去几条。(r38)
    以前缺集只挂在仪表盘和番剧卡片上；无人值守时，这正是最该推到手机上的一类（采集停过、锁定源断更都会这样）。
    同一部番、同一组缺集只推一次（冷却 7 天，进程内）；又缺了别的集就是新的一条。
    被版本关键词挡住的集（keyword_blocked_episodes）也走这个事件，另推一条、单独记账。"""
    if not notify_enabled("gap"):
        return 0
    with get_session() as s:
        animes = list(s.exec(select(Anime).options(_NO_SUMMARY).where(*subscribed_where())))
    gaps = episode_gaps(animes)
    held = slot_held_gaps(gaps)    # (r39 F8) 槽位被别季旧行占着的缺集：补齐也下不了，不能再叫人去点补齐
    blocked = keyword_blocked_episodes(animes)
    n = 0
    for a in animes:
        miss = gaps.get(a.id)
        if not miss:
            continue
        h = held.get(a.id, [])
        free = [e for e in miss if e not in h]
        parts = []
        if free:
            parts.append(f"缺第 {ep_ranges(free)} 集 —— 按开播日早该播了，库里一条种子都没有"
                         "（采集停过一阵、或锁定的源断更都会这样）。去详情页点『自动补齐』")
        if h:
            parts.append(f"缺第 {ep_ranges(h)} 集 —— 这几集的槽位被别的季的旧种子占着，补齐也下不了。"
                         "去详情页点『把占槽的旧种子标为不属于本季』（文件不动），本季这几集就会照常下")
        msg = f"{display_of(a)}：" + "；".join(parts)
        if await notify_event("gap", msg, key=f"{a.id}:{','.join(str(e) for e in miss)}", cooldown=config.ALERT_REPEAT_DAYS * 86400):
            n += 1
    # 被版本关键词挡住的集（判据见 keyword_blocked_episodes）：库里有种子、不算缺集，但同样一集都不会下。
    # 键带 kw: 前缀，与上面的缺集键分开记账；挡住的集变了就是新的一条。
    for a in animes:
        kb = blocked.get(a.id)
        if not kb:
            continue
        who = f"锁定的『{a.pref_source}』发的" if a.pref_source else ""
        msg = (f"{display_of(a)}：{who}第 {ep_ranges(kb)} 集有种子，但没有一条命中你设的版本关键词『{a.pref_keyword}』，"
               f"已经 {config.ANIME_LOCK_LAG_DAYS} 天以上没下 —— 去详情页看看是不是字幕组改了标签写法")
        if await notify_event("gap", msg, key=f"{a.id}:kw:{','.join(str(e) for e in kb)}",
                              cooldown=config.ALERT_REPEAT_DAYS * 86400):
            n += 1
    return n


def _alert_names(status: str) -> list[tuple[str, str]]:
    """[(『番名 第N集』或片名, fail_reason)…]，番剧在前、各按 id 倒排：sweep_alerts 推送正文点名用，不参与去重键。
    【倒排】失败 / 停滞行留给人工、不会自己消失，而推送只在 id 集合换了才发 —— 换它的多半是新入库的那条。
    正排的话库里只要压着 3 条旧的，新出事的那一集永远落在"等 N 条"里。"""
    with get_session() as s:
        a_rows = s.exec(select(AnimeTorrent.anime_id, AnimeTorrent.episode, AnimeTorrent.fail_reason)
                        .where(AnimeTorrent.status == status).order_by(AnimeTorrent.id.desc())).all()
        m_rows = s.exec(select(MovieTorrent.movie_id, MovieTorrent.fail_reason)
                        .where(MovieTorrent.status == status).order_by(MovieTorrent.id.desc())).all()
        an = {a.id: display_of(a) for a in s.exec(select(Anime).options(_NO_SUMMARY).where(
            Anime.id.in_({r[0] for r in a_rows})))} if a_rows else {}
        mn = {m.id: display_of(m) for m in s.exec(select(Movie).where(
            Movie.id.in_({r[0] for r in m_rows})))} if m_rows else {}
    return ([(f"{an.get(aid) or '?'} {_ep_text(ep)}", why or "") for aid, ep, why in a_rows]
            + [(mn.get(mid) or "?", why or "") for mid, why in m_rows])


async def sweep_alerts() -> dict:
    """把"需要人工处理的积压"报一次：失败 / 停滞 / 待识别。返回各自的条数。

    【为什么放在巡检里而不是出错的当场】① 交付主链路是本项目最不该为旁枝功能增加风险的地方；
    ② 批量补下可能一次落好几条 error，逐条推送本身就是噪声；③ 这三件事的价值都在"积压到一定
    程度该去处理了"，而不在"某一条具体失败了"——详情页本来就能看到每一条的 fail_reason。

    去重用 (事件, 当前这批的【id 指纹】) 做 key + 6 小时冷却：这一批没换人就不重复打扰，
    换了立刻再说一次。**不能用条数**：3 → 2 → 3（处理掉一条、又新卡死一条）会撞回同一个 key，
    第三次静默 —— 而那正是最需要说的一次。理由写在 _fingerprint 里。

    【番剧与剧场版两边都要数】早先三条统计全部只 select_from(AnimeTorrent)/Anime，
    而剧场版侧有一模一样的三种积压（MovieTorrent 的 error/stalled 走的是同一套
    engine.sync_qb_status 状态机，未识别的剧场版同样堆在『待识别』tab 里）——
    于是"下载失败"这个事件对剧场版【永远不响】，用户唯一的发现途径是自己想起来去翻页面。
    这条巡检是全项目唯一会主动说"有事要你处理"的地方，两边不对称就等于剧场版没有告警。
    【合并成一条而不是各推各的】"失败了几条"这件事用户关心的是总量与去哪看，
    一条消息里把两边分别写清就够了。
    """
    six_h = config.ALERT_REPEAT_HOURS * 3600   # 设置项；四处（含 wrb 的四态记账）共用这一个值
    with get_session() as s:
        def _n(model, *where):
            return s.exec(select(func.count()).select_from(model).where(*where)).one()
        errs = _n(AnimeTorrent, AnimeTorrent.status == "error")
        stalls = _n(AnimeTorrent, AnimeTorrent.status == "stalled")
        backlog = _n(Anime, Anime.bangumi_id.is_(None), Anime.rejected.is_not(True))
        m_errs = _n(MovieTorrent, MovieTorrent.status == "error")
        m_stalls = _n(MovieTorrent, MovieTorrent.status == "stalled")
        m_backlog = _n(Movie, Movie.bangumi_id.is_(None), Movie.rejected.is_not(True))

        def _ids(model, status: str) -> list[int]:
            return sorted(s.exec(select(model.id).where(model.status == status)))
        err_ids = (_ids(AnimeTorrent, "error"), _ids(MovieTorrent, "error"))
        stall_ids = (_ids(AnimeTorrent, "stalled"), _ids(MovieTorrent, "stalled"))
    # 【已读过滤要落在这里，不只落在仪表盘上】(R35) core.alerts 的几类发现里只有这一类有推送通道。
    # 只让仪表盘认『知道了』的话，横幅没了而手机每 6 小时照旧响一次 —— 同一个决定只落一处，
    # 正是本项目反复栽的那个形状。过滤走 core.alerts（判据/身份/指纹只有那一份）。
    from core import alerts as _alerts           # 延迟导入：alerts 反过来 import 本模块
    mixed = _alerts.unread("mix")
    suspects = [w for w in suspect_wrong_binding()
                if not _alerts.is_acked(_alerts.ident_of_wrb(w), _alerts.fact_of_wrb(w))]

    def _fingerprint(pair) -> str:
        """去重键：这一批到底是【哪几条】，而不是【有几条】。(R21)

        原来 key 是 f"{n}+{m}"（条数），配 6 小时冷却。而 `notify.cooldown_active` 按
        (kind, key) 记账 —— 于是 3 → 2 → 3 这个序列（用户手工处理掉一条停滞种子，
        随后又新卡死一条）在 6 小时内会撞上同一个 key『3+0』的冷却，**第三次一条都不发**。
        而本函数的 docstring 明写"条数没变就不重复打扰，**变了立刻再说一次**"——
        后半句在这个形状下是假的。这条巡检又是全项目唯一会主动说"有事要你处理"的地方，
        用户此刻看到的仪表盘数字恰好还是他已经被通知过的那个 3，没有任何迹象说明里面换了人。

        用 id 集合的哈希：集合真的变了就一定换 key，条数原地兜圈子也不会撞上旧键。
        取前 12 位十六进制够用（这是个去重键，不是安全摘要）。
        """
        import hashlib
        raw = ";".join(",".join(map(str, side)) for side in pair)
        return hashlib.blake2b(raw.encode(), digest_size=6).hexdigest()

    def _two_sides(n_anime: int, n_movie: int, unit: str) -> str:
        """两边都有就写清各自多少，只有一边就别啰嗦。"""
        if n_anime and n_movie:
            return f"{n_anime + n_movie} {unit}（番剧 {n_anime}、剧场版 {n_movie}）"
        return f"{n_anime + n_movie} {unit}" + ("（剧场版）" if n_movie else "")

    def _some(names: list[str]) -> str:
        """点名前 3 条，多的只写总数：只有条数的话，用户分不清是哪部番、要不要现在去处理。
        先去重：同一集几个源都失败（换源逐个试、逐个落 error）时会把前 3 个位置占满，别的番被挤掉。"""
        uniq = list(dict.fromkeys(names))
        return "、".join(uniq[:3]) + (f" 等 {len(names)} 条" if len(uniq) > 3 else "")

    def _named_if_sending(n: int, kind: str, status: str, key: str) -> list[tuple[str, str]]:
        """只在这条真要发的时候读番名：冷却中 / 没订阅时每轮巡检都把全部失败行和番读一遍是白读。
        两条都在第一个 await 之前取：await 之后再开会话就成了跨 await 的工作单元（test_engine_lifecycle 的登记表）。"""
        if not n or not notify_enabled(kind) or notify_cooldown_active(kind, key, six_h):
            return []
        return _alert_names(status)
    err_named = _named_if_sending(errs + m_errs, "failed", "error", _fingerprint(err_ids))
    stall_named = _named_if_sending(stalls + m_stalls, "stalled", "stalled", _fingerprint(stall_ids))

    if errs or m_errs:
        # 【key 要含两边的数】只用总数的话，番剧 +1 / 剧场版 −1 会得到同一个 key，
        # 6 小时内这次变化就静默了。
        await notify_event("failed",
                           f"{_two_sides(errs, m_errs, '条种子交付失败')}：{_some([n for n, _ in err_named])}。"
                           "去仪表盘点『失败/异常』卡片看看",
                           key=_fingerprint(err_ids), cooldown=six_h)
    # 混进了别的作品（R45）：本番的集会因此静默漏掉，值得主动说。一部一个键，处理掉一部不会让剩下的重发；又混进新名字才算新事
    for f in mixed:
        await notify_event("backlog", f["text"], key=f["ident"] + f["fact"], cooldown=config.ALERT_REPEAT_DAYS * 86400)
    # 【绑定可疑：只报不改】(R26) 判据 `binding_looks_wrong` 全项目 4 个调用点全是
    # "不让番【进入】追番中"的闸，没有一处对已确认的番重算 —— 于是先确认、后收到矛盾种子的
    # 那些番永久停在错状态（真库上 anime#6 挂着 24 条别季正片仍在追番中）。
    # 与失败/停滞同一套指纹去重：这一批没换人就不重复打扰。
    # 【只在出现了"上一轮没通知过的那一条"时才发】(R35) 光按 id 集合换 key 是不够的：
    # 用户点一次『知道了』会让集合从 {6,12,30} 变成 {12,30} —— 那是一个从没发过的新 key，
    # 于是下一轮巡检**因为用户点了知道了而推一条新通知**（反向：取消已读会撞回刚发过的旧 key
    # 被冷却静默）。集合变【小】从来不是"有新事情要你处理"，只有新成员才是。
    # 这也正好把 _fingerprint 那段 docstring 的本意（"条数原地兜圈子也要说"）实现得更准：
    # {a,b,c} → {a,b} → {a,b,d} 里的 d 是新成员，照常发。
    global _wb_notified
    _wb_ids = {x["id"] for x in suspects}
    if suspects and (_wb_ids - _wb_notified):
        _wb_key = _fingerprint(([x["id"] for x in suspects], []))
        ok = await notify_event(
            "backlog",
            "有 %d 部番的 bgm 绑定看着不对（集号不可能属于所绑的那一季）：%s。"
            "去详情页核对绑定；那批种子确实是别的季的：%s" % (
                len(suspects), "、".join(f"#{x['id']}「{x['name']}」({x['bad']} 条)"
                                        for x in suspects[:4]), WRB_CLEANUP_HINT),
            key=_wb_key, cooldown=six_h)
        # 【没发出去就不记账】(R36 体检) `notify_event` 返回 False 有四种含义（没送出去 / 未订阅 /
        # 被冷却 / 被限流），只有"没送出去"与"被限流"该下一轮重来 —— 与同文件 sweep_finished 的
        # may_mark 同一口径。R35 第一版无条件记账，推送坏一次这条新告警就被永久吃掉。
        if ok or not notify_enabled("backlog") or notify_cooldown_active("backlog", _wb_key, six_h):
            _wb_notified = _wb_ids
        else:
            # 没送出去：新成员留着下轮再说，但已消失的成员要剪掉 —— 否则它消失又复活（R35 的『复活』）时
            # 还留在旧集合里、不算新成员，被静默。（核实意见）
            _wb_notified = _wb_notified & _wb_ids
    else:
        _wb_notified = _wb_ids          # 没有新成员：集合照旧同步（缩小时也要跟上，否则取消已读后不会再说）
    if stalls or m_stalls:
        # 【按停滞的来源分两句】qB 报错（engine.sync_qb_status 写的 fail_reason 前缀）多半是盘满 / 目录不可写，
        # 要去 qB 那边处理；说成"没源了"会让人去等、去换源。其余（长期无推进 / 从 qB 消失）说"长期无进度"。
        qb_err = [n for n, why in stall_named if why.startswith(engine.QB_ERROR_REASON)]
        idle = [n for n, why in stall_named if not why.startswith(engine.QB_ERROR_REASON)]
        parts = ([f"qB 报错（磁盘满 / 目录不可写？）：{_some(qb_err)}"] if qb_err else []) + (
            [f"长期无进度（qB 里可能没源了）：{_some(idle)}"] if idle else [])
        await notify_event("stalled",
                           f"{_two_sides(stalls, m_stalls, '条种子停滞')}：" + "；".join(parts)
                           + "。去仪表盘点『失败/异常』卡片，或进详情页对那一条点『下载』重试 / 删除",
                           key=_fingerprint(stall_ids), cooldown=six_h)
    # 待识别是状态型：积压【上穿】阈值时说一次，清空时再说一次。
    # ok 文案随实际条数生成：阈值下穿≠清零，6 部降到 4 部时说"已清空"是假话。
    total_backlog = backlog + m_backlog
    await notify_state("backlog", total_backlog >= max(1, config.NOTIFY_BACKLOG_MIN),
                       f"待识别已积压 {_two_sides(backlog, m_backlog, '部')}，去『待识别』页处理",
                       "待识别已清空" if total_backlog == 0 else f"待识别降到 {total_backlog} 部")
    return {"error": errs, "stalled": stalls, "backlog": backlog,
            "movie_error": m_errs, "movie_stalled": m_stalls, "movie_backlog": m_backlog,
            "wrong_binding": len(suspects)}


def resubscribe(anime_id: int) -> bool:
    """用户点『继续订阅』：清掉完结标记，并记下"别再自动判它完结"。

    没有 finish_optout 这一位的话，下一轮巡检会立刻把它再判一次完结 ——
    那个按钮就成了"点了没用"。
    """
    with get_session() as s:
        a = s.get(Anime, anime_id)
        if a is None:
            return False
        a.finished_at, a.finish_optout = None, True
        # 顺手把断更提醒的时间戳也推到现在：这部番多半正是"其实完结了、只是 bgm 少记一集"，
        # 点完『继续订阅』它仍然不会有新种子——不推的话下一个巡检周期就会送来一条断更提醒，
        # 用户刚做完一个操作立刻收到一条"这番没动静"，观感上像是操作失败了。
        a.idle_notified_at = datetime.now()
        s.add(a)
        s.commit()
    return True


def _finished_where():
    """『没有因完结而停订』的 SQL 判据。标注侧单独要它：那几条路径的 confirmed 闸在调用方
    （契约见 tests/test_plan_equivalence.py），只需补上完结这一半。"""
    return [Anime.finished_at.is_(None)] if config.ANIME_FINISH_UNSUB else []


def is_subscribed_row(a) -> bool:
    """『这一行没有因完结而停订』。同上，只管完结那一半。"""
    return not (config.ANIME_FINISH_UNSUB and getattr(a, "finished_at", None) is not None)


def subscribed_where():
    """『这部番会自动下新集』的 SQL 判据 —— **全项目唯一真源**。

    历史上这个判据被手抄在 6 处（flush / 即时下 / 换源兜底 / 批量补下 / 两处标注），
    而本文件里有三段注释各自警告过同一种病：标着『将下载』却永远不下。加一条新判据时
    只要漏改一处就会重现，所以统一到这里。用法：`select(Anime).where(*subscribed_where())`。

    组成：已确认 且 未忽略 且（开了停订时）未判完结。
    """
    conds = [Anime.confirmed == True, Anime.rejected.is_not(True)]  # noqa: E712
    if config.ANIME_FINISH_UNSUB:
        conds.append(Anime.finished_at.is_(None))
    return conds


def is_subscribed(a) -> bool:
    """subscribed_where 的内存版（拿到 Anime 实例时用）。两者必须同口径。"""
    if a is None or not a.confirmed or a.rejected:
        return False
    return not (config.ANIME_FINISH_UNSUB and a.finished_at is not None)


def confirmed_anime_ids(ids) -> set:
    """给定番 id 集合，返回其中【真的会自动下】的（已确认 且 未忽略 且（开了停订时）未判完结，即 subscribed_where）。

    新入库里未确认（待确认）番的待下不显示将下载/备用（那是假的、要点确认才会下），
    而显示『待确认』——故先筛出已确认的。已忽略(rejected)的同样排除：执行侧
    (flush/补下)都要求 `confirmed and not rejected`，只看 confirmed 会把已忽略番的
    待下标成『将下载』甚至『待确认』（可它根本没有确认入口），而它永远不会被下。"""
    ids = {i for i in ids if i}
    if not ids:
        return set()
    with get_session() as s:
        return set(s.exec(select(Anime.id).where(
            Anime.id.in_(ids), *subscribed_where())))


def auto_off_reasons(ids) -> dict:
    """给定番 id，返回 {id: 「为什么后台不会自动下它」}；会自动下的番不出现在结果里。

    值域：『已忽略』/『待确认』/『已下齐·停订』。判序是 **rejected → not confirmed → finished**：
    超期忽略是 (rejected=1, confirmed=0) 两位同时成立，必须先判 rejected 才与详情页
    `not cur.confirmed and not cur.rejected → cur.rejected → cur.finished_at` 那三档对齐。
    与 `pending_breakdown` 只在『已下齐·停订』这一档同源（那边的『已忽略番』一档另算：rejected 的番与孤儿行都归它）。

    【为什么需要它】`confirmed_anime_ids` 只回答"会不会下"，回答不了"为什么不下"。
    于是渲染侧只能把三种情况统统显示成『待确认』，并把用户指去『待确认』tab——
    而已忽略/已完结的番根本不在那个 tab 里，用户到那儿只会看到一个空列表。
    """
    ids = {i for i in ids if i}
    if not ids:
        return {}
    out = {}
    with get_session() as s:
        for aid, confirmed, rejected, finished in s.exec(select(
                Anime.id, Anime.confirmed, Anime.rejected, Anime.finished_at).where(
                Anime.id.in_(ids))):
            if rejected:
                out[aid] = "已忽略"
            elif not confirmed:
                out[aid] = "待确认"
            elif finished is not None and config.ANIME_FINISH_UNSUB:
                out[aid] = "已下齐·停订"
    return out


def get_anime(anime_id: int) -> Anime | None:
    with get_session() as s:
        return s.get(Anime, anime_id)


def episode_numbering_conflict(anime_id: int) -> list:
    """该番是否存在【疑似同集不同编号】——返回可疑的绝对编号集号列表（空=没问题）。

    判据：番的 bgm 总集数已知、且库里有集号【超过总集数】的种子，同时又存在集号在正常范围内的种子。
    这说明两个源用了不同编号体系（绝对 vs 季内），同一集会被当成两集各下一份到同一目录。
    能从双编号标题推出 ep_offset 的番已在入库时自动折算（存量行由 _refold_absolute_episodes 回折）；这里剩下的是推不出的、
    以及回折判据覆盖不到的残留，交给人工判断（详情页提示），绝不按发布时间瞎配对——补番/跳周/合集都会误判成同集而漏下。
    """
    with get_session() as s:
        a = s.get(Anime, anime_id)
        if a is None or not a.total_episodes:
            return []
        # 【不能因为"已知 offset"就短路返回】早先这里写着 `or a.ep_offset is not None: return []`，
        # 理由是"能推出 offset 的番已在入库时自动折算，走不到这里"——那个断言只对【新入库】的行成立。
        # 学到 offset 之前入库的绝对编号行不会自动变，于是"学到 offset"这件事本身
        # 反而把人工兜底提示永久关掉了。现在存量行会被 _refold_absolute_episodes 回折，
        # 而这里继续按【实际集号分布】判，才兜得住回折判据覆盖不到的残留。
        # 『不属于本季』的行（E-77 C）不算：用户已经认定它们是别的季的集，不是本番的另一套编号
        eps = {t.episode for t in s.exec(
            select(AnimeTorrent).where(AnimeTorrent.anime_id == anime_id,
                                       AnimeTorrent.foreign_season == False))   # noqa: E712
               if t.episode and t.episode >= 1 and float(t.episode).is_integer()}   # 13.5 这种插入话不是另一套编号
    off = _abs_off(a)
    # 接着上一季编号的番（见 _abs_off）：库里没有 ≤ O 的号时，O+1..O+T 就是它的正常范围，只有再往上才算超出
    top = last_ep(a) if off and min(eps, default=0) > off else a.total_episodes
    over = sorted(e for e in eps if e > top)
    within = [e for e in eps if e <= top]
    return over if (over and within) else []


def episode_ranges_by_source(anime_id: int) -> list[tuple]:
    """每个源各覆盖了哪些集号：[(源名, 最小集, 最大集, 集数), ...]，按最小集排序。

    `episode_numbering_conflict` 只能回答"存不存在可疑"，回答不了"到底是不是两套编号"——
    真库实测它 8 次命中里只有 2 次是真的（详情见下）。而这一份【逐源的集号区间】
    人一眼就能判断：

        ANi 13–19 / Nix-Raws 1–7   → 区间完全错开，两套编号并存，同一集会各下一份
        ANi 1–33                    → 一个源从 1 连续数到 33，只是跨季累计编号，不重复

    之所以不把这个判断写成代码里的判据：试过四种（集号是否超总集数 / 有没有源横跨总集数 /
    两源区间是否相交 / 同期发布集号是否差得多），每一种在真库上都有可观的误报——
    这与 `_foldable` 的 docstring 记载的结论一致（"按源取证"经对抗验证后被否决）。
    与其给一个 6/8 情况下说假话的断言，不如把事实摆出来让人判断。
    """
    with get_session() as s:
        # 与 episode_numbering_conflict 同口径：『不属于本季』的行（E-77 C）不算（这一份就是给那条横幅当证据的）
        rows = s.exec(select(AnimeTorrent.source, AnimeTorrent.episode).where(
            AnimeTorrent.anime_id == anime_id, AnimeTorrent.episode >= 1,
            AnimeTorrent.foreign_season == False)).all()   # noqa: E712
    by: dict = {}
    for src, ep in rows:
        by.setdefault(src or "?", set()).add(ep)
    return sorted(((src, min(v), max(v), len(v)) for src, v in by.items()),
                  key=lambda x: (x[1], x[0]))


def two_numberings(anime_ids=None) -> dict:
    """在追、没锁源的番里，【已经各下了一份】的两套集号：{anime_id: {abs_src, abs_eps, in_src, in_eps, offset, pairs}}。
    只读、只报不改；横幅上给『只下 X』让人自己锁源。anime_ids=None 查全部在追的番。

    【为什么能写成判据了】episode_ranges_by_source 的 docstring 记着四种判据在真库上都有误报，
    它们看的是"全部种子的集号分布"。这里只认三件事同时成立（U1-1，2026-11-19 生产副本回放 5 中 5、零误报）：
      ① 只看已交付（sent/downloading/stalled）、非别季、整数集号、有发布时间的行 —— "同时在下"本身就是证据；
      ② 一个组的这些集【全部】超出总集数 T、另一个组【全部】在 1..T 内（一个源从 1 连续数过 T 的不算两组）；
      ③ 存在一个偏移 d ≥ T，使至少 ANIME_TWO_NUMBERING_PAIRS 集满足"季内组的第 k 集与绝对组的第 k+d 集
         发布时间相差不超过 ANIME_TWO_NUMBERING_DAYS 天"。
    d ≥ T 与 D1 同口径（O ≥ T 时两套取值域才不相交）：字幕组同号落后几周的偏移远小于 T，挡在这里；
    O < T 的歧义段（如杀手旅店第二季 O=13/T=15）有意不报：学到了 ep_offset 的番，那一段本来就按源各下一份。
    【没学到 ep_offset 的不成立】去重仍按 (番, 集号)：真库 #106 就是，ANi 的 14、15（本季第 1、2 集）占住了键，
    这时锁成用季内号的组，它真正的第 14、15 集不会下 —— 这种番要锁就锁用全系列号的那个组。
    上一季的旧集整批补发，发布时间对不上绝对组的周更，挡在 ③。"""
    with get_session() as s:
        q = select(Anime.id, Anime.total_episodes).where(
            *subscribed_where(), Anime.total_episodes > 0,
            or_(Anime.pref_source.is_(None), Anime.pref_source == ""))
        if anime_ids is not None:
            q = q.where(Anime.id.in_(list(anime_ids)))
        tot = dict(s.exec(q).all())
        if not tot:
            return {}
        rows = s.exec(select(AnimeTorrent.anime_id, AnimeTorrent.source, AnimeTorrent.episode,
                             AnimeTorrent.release_time).where(
            AnimeTorrent.anime_id.in_(list(tot)), AnimeTorrent.episode >= 1,
            AnimeTorrent.status.in_(HAVE_STATUSES), AnimeTorrent.release_time.is_not(None),
            AnimeTorrent.foreign_season == False)).all()   # noqa: E712
    by: dict = {}
    for aid, src, ep, rt in rows:
        if not float(ep).is_integer():
            continue
        d = by.setdefault(aid, {}).setdefault(src or "", {})
        e = int(ep)
        if e not in d or rt < d[e]:
            d[e] = rt
    out: dict = {}
    for aid, srcs in by.items():
        best = _best_offset(srcs, tot[aid])
        if best:
            a_src, b_src, off, n, _ = best
            out[aid] = {"abs_src": a_src, "abs_eps": sorted(srcs[a_src]), "in_src": b_src,
                        "in_eps": sorted(srcs[b_src]), "offset": off, "pairs": n}
    return out


def _best_offset(rows_by_src: dict, t: int) -> tuple | None:
    """two_numberings 判据的②③两条：{源: {整数集号: 最早发布时间}} 与总集数 t →
    (全系列组, 季内组, 偏移 d, 对上的集数, 有没有把握)，算不出返回 None。
    输入只该含①那一类行（已交付、非别季、整数集号、有发布时间）—— 由调用方筛。
    【不看锁源】锁源过滤只在 two_numberings 里（它只报没锁的番）；清理与单条删除的文案恰恰要在锁了之后还能算出配对。

    【同一对组里挑哪个偏移】(2026-12) 周更番两组发布有固定时差 L：正确偏移 d 的配对差 ≈ L，d+1 的配对差 ≈ 7 天 − L。
    L 在 0~7 天之间时两者都落在 ANIME_TWO_NUMBERING_DAYS（默认 7）窗口里，只比"对上几集"就是看首尾谁多出一集 ——
    生产 #27：ANi 补进第 24 集后 d=13 对上 11 集、d=12 只有 10 集，横幅、清理配对、缺集折算全按错的偏移走。
    所以同一对组里：① 先挑配对时间差的中位数最小的那一档 —— 与最小值相差不超过 ANIME_TWO_NUMBERING_TIE_DAYS 天的
    都算同一档；② 同档里起点对齐的优先（全系列组最小号 − 季内组最小号；两组都从本季第 1 集发起时它就是答案）；
    ③ 再取中位数小的、对上多的、偏移小的。起点对齐只能当裁决不能当首要条件：全系列组漏了本季第 1 集时，
    对齐出来的恰好是 d+1，会把"留 14 删 1"这种错配默认勾上，删掉唯一的第 1 集。
    同档不止一个偏移（时差接近半周，两种对法都说得通，如真库 #140）→ 没把握：偏移照给，清理那边整批默认不勾。
    不同组对之间照旧比对上的集数（同数取先遇到的）。"""
    win = timedelta(days=config.ANIME_TWO_NUMBERING_DAYS)
    tie = timedelta(days=config.ANIME_TWO_NUMBERING_TIE_DAYS)
    need = config.ANIME_TWO_NUMBERING_PAIRS
    best = None
    for a_src, ea in rows_by_src.items():
        if not ea or min(ea) <= t:
            continue
        for b_src, eb in rows_by_src.items():
            if b_src == a_src or not eb or max(eb) > t:
                continue
            start = min(ea) - min(eb)
            cands = []            # (配对时间差中位数, 对上的集数, 偏移)
            for off in sorted({x - y for x in ea for y in eb if x - y >= t}):
                diffs = sorted(abs(ea[k + off] - tk) for k, tk in eb.items()
                               if k + off in ea and abs(ea[k + off] - tk) <= win)
                if len(diffs) >= need:
                    cands.append((diffs[len(diffs) // 2], len(diffs), off))
            if not cands:
                continue
            low = min(cands)[0]
            near = [c for c in cands if c[0] - low <= tie]
            _, n, off = min(near, key=lambda c: (c[2] != start, c[0], -c[1], c[2]))
            if best is None or n > best[3]:
                best = (a_src, b_src, off, n, len(near) == 1)
    return best


def suspect_two_numberings() -> list[dict]:
    """仪表盘横幅用：two_numberings 的命中加上番名与身份。返回 [{id, born, name, **命中}]。"""
    hits = two_numberings()
    if not hits:
        return []
    with get_session() as s:
        animes = {a.id: a for a in s.exec(select(Anime).options(_NO_SUMMARY).where(Anime.id.in_(list(hits))))}
    return [{"id": aid, "born": animes[aid].created_at, "name": display_of(animes[aid]), **h}
            for aid, h in sorted(hits.items()) if aid in animes]


# ==== 清理下错的文件：两套集号的重复份 / 已标『不属于本季』的别季文件 ====
# 只给人点的入口用（详情页横幅、『只下 X』确认框）。判据宁严勿宽：漏删只多占盘，删错是这一集盘上一份不剩。
# 预览（只读、不碰 qB）→ 探测（一次 qB 查大小与留下那份的真实状态）→ 执行（新会话里逐条复核、只缩小不扩大）。
# ep_dropped 一律由删除内核里现有的 _mark_user_deleted 写，这里不另写一份（E-73 不变）。

# 『绑定看着不对』那批种子的处置顺序（仪表盘提示与巡检推送共用一句）：先标再删。没标就删，是同集最后一份时要在三选一里
# 选对（选了不要了就写 ep_dropped，本季这一集被挡住），整部番删文件更是一律写；标完再删，别季行 _is_last_copy 恒 False，本季不受影响。
WRB_CLEANUP_HINT = ("先标『不属于本季』（或重绑）；标完到详情页点『看清单并清理』删文件，就不会影响本季。"
                    "没标就删的话，删时选了『这一集不要了』（或整部番删文件），本季这一集就会被挡住。")
_CLEANUP_DROP_STATUSES = ("sent", "stalled")     # downloading 是交付中的占位，两边都不碰
_CLEANUP_NO_KEEPER = "另一套编号里没有这一集，删了就一份不剩"
_CLEANUP_ONLY_COPY = "只有这一份"
_CLEANUP_KEEPER_UNSURE = "留下那份在 qB 里查不到或没下完，没法确认文件还在，这一份先不删"
_CLEANUP_PAIR_UNSURE = "两套编号差一集也对得上，配对没把握，核对过再勾"
_CLEANUP_DROP_GONE = "要删的这份 qB 里已经没有了，这里删不到文件，这一份先不删"


def _int_ep(ep) -> int | None:
    return int(ep) if ep is not None and ep >= 1 and float(ep).is_integer() else None


def _raw_ep(a, t) -> int | None:
    """这一行在标题里写的整数集号。平常就是 episode 列；按偏移归一过的番（_foldable）把折过的行还原成全系列号 ——
    清理清单按"两套号各一份"配对、给人看的也是文件名上的那个号，折过之后两份落在同一个集号上，不还原就认不出来了。"""
    e = _int_ep(t.episode)
    if e is not None and _foldable(a) and not t.episode_manual and _orig_episode(t.raw_title) == e + a.ep_offset:
        return e + a.ep_offset
    return e


def _two_offset(a, rows) -> tuple | None:
    """这部番两套集号的 (全系列组, 季内组, d, 有没有把握)：与 two_numberings 同一份输入筛选、同一个 _best_offset，但不看锁源。"""
    if a is None or not a.total_episodes:
        return None
    by: dict = {}
    for t in rows:
        e = _raw_ep(a, t)
        if e is None or t.status not in HAVE_STATUSES or t.foreign_season or t.release_time is None:
            continue
        d = by.setdefault(t.source or "", {})
        if e not in d or t.release_time < d[e]:
            d[e] = t.release_time
    best = _best_offset(by, a.total_episodes)
    if best and _foldable(a):       # 偏移是确凿的（bgm 首集号 / 双编号标题），不用从发布时间里猜
        return best[0], best[1], a.ep_offset, True
    return (*best[:3], best[4]) if best else None


def _two_keepers(a, rows, keep_src: str) -> dict:
    """留下那份的候选：{集号: 行}。只认已下完（sent）、本季、未归档的 —— stalled / error / 已归档的文件在不在说不准，
    拿它当"还剩一份"的依据就可能删掉最后一份。同集号多条取发布最早的一条（与配对用的发布时间同口径）。"""
    out: dict = {}
    far = datetime.max
    for t in rows:
        e = _raw_ep(a, t)
        if (e is None or (t.source or "") != keep_src or t.status != "sent" or t.foreign_season
                or t.archived_at is not None):
            continue
        if e not in out or (t.release_time or far) < (out[e].release_time or far):
            out[e] = t
    return out


def _movie_hash_owners(s, hashes) -> dict:
    """{info_hash: 剧场版名}：剧场版那边同一个种子还有任一行没删没排除。比 engine.hash_owned_elsewhere（只认已下）更严 ——
    对面 pending 的话，它以后下的就是盘上这同一个文件，这边删了它就只剩一个空记录（D13）。"""
    hashes = [h for h in hashes if h]
    if not hashes:
        return {}
    return {h: (title or "?") for h, title in s.exec(
        select(MovieTorrent.info_hash, func.coalesce(Movie.display_name, Movie.title))
        .join(Movie, Movie.id == MovieTorrent.movie_id, isouter=True)
        .where(MovieTorrent.info_hash.in_(hashes),
               MovieTorrent.status.not_in(("deleted", "excluded")))).all()}


def _cleanup_item(a, t, keeper=None, keep_src=None, checked=False, note=None) -> dict:
    return {"drop_id": t.id, "drop_hash": t.info_hash, "drop_ep": _raw_ep(a, t) or t.episode,
            "drop_src": t.source or "", "drop_title": t.raw_title or "", "drop_path": t.save_path or "",
            "drop_archived": t.archived_at is not None,
            "keep_id": keeper.id if keeper else None, "keep_hash": keeper.info_hash if keeper else None,
            "keep_ep": _raw_ep(a, keeper) if keeper else None, "keep_src": keep_src if keeper else None,
            "checked": checked, "note": note, "size": None, "locked": False}


def _cleanup_plan(s, a, rows, kind: str, keep_src: str | None) -> dict:
    """cleanup_preview 的判据本体（调用方给会话、番、该番全部行）。cleanup_execute 在新会话里复核用的也是它。"""
    out = {"items": [], "skipped": [], "warn": [], "offset": None}
    if a is None:
        return out
    owners = _movie_hash_owners(s, [t.info_hash for t in rows if t.status in _CLEANUP_DROP_STATUSES])

    def _gate(t) -> bool:
        if t.info_hash in owners:
            out["skipped"].append({"row_id": t.id, "ep": _int_ep(t.episode) or t.episode, "src": t.source or "",
                                   "reason": f"剧场版《{owners[t.info_hash]}》用的是同一个种子，删了那边就没文件了"})
            return False
        return True

    if kind == "foreign":
        for t in sorted(rows, key=lambda x: (x.episode or 0, x.id)):
            if t.foreign_season and t.status in _CLEANUP_DROP_STATUSES and _gate(t):
                out["items"].append(_cleanup_item(a, t))
        return out
    if kind != "two":
        raise ValueError(kind)
    pair = _two_offset(a, rows)
    if pair is None:
        return out
    abs_src, in_src, d, sure = pair
    out["offset"] = d
    keep = keep_src if keep_src is not None else (a.pref_source or "")
    if keep not in (abs_src, in_src):
        out["warn"].append("先选只下哪个组")
        return out
    drop_src = in_src if keep == abs_src else abs_src
    drop_in = drop_src == in_src
    total = a.total_episodes
    keepers = _two_keepers(a, rows, keep)
    win = timedelta(days=config.ANIME_TWO_NUMBERING_DAYS)
    paired: set = set()
    for t in sorted(rows, key=lambda x: (x.episode or 0, x.id)):
        e = _raw_ep(a, t)
        if (e is None or (t.source or "") != drop_src or t.status not in _CLEANUP_DROP_STATUSES
                or t.foreign_season or (e > total if drop_in else e <= total)):
            continue
        if not _gate(t):
            continue
        k = keepers.get(e + d if drop_in else e - d)
        if k is None:
            out["skipped"].append({"row_id": t.id, "ep": e, "src": drop_src, "reason": _CLEANUP_NO_KEEPER})
            continue
        paired.add(k.id)
        if t.release_time is None or k.release_time is None:
            ok, note = False, "发布时间不全，可能不是同一集，默认不勾"
        else:
            gap = abs(t.release_time - k.release_time)
            ok = gap <= win
            note = None if ok else f"两份发布相差 {round(gap.total_seconds() / 86400)} 天，可能不是同一集，默认不勾"
            if ok and not sure:
                ok, note = False, _CLEANUP_PAIR_UNSURE
        out["items"].append(_cleanup_item(a, t, k, keep, ok, note))
    # 留下那组里配不上对的：只有这一份，确认框「不删」区里列出来，让人看到哪些集不会动
    for t in sorted(rows, key=lambda x: (x.episode or 0, x.id)):
        e = _raw_ep(a, t)
        if (e is not None and (t.source or "") == keep and t.status in _CLEANUP_DROP_STATUSES and not t.foreign_season
                and (e > total if drop_in else e <= total) and t.id not in paired):
            out["skipped"].append({"row_id": t.id, "ep": e, "src": keep, "reason": _CLEANUP_ONLY_COPY})
    return out


def cleanup_preview(anime_id: int, kind: str, keep_src: str | None = None) -> dict:
    """要清理的文件清单（只读、同步、不碰 qB）。kind="two"：两套集号里『{另一组}』多出来的那份（每一份右边带留下的那份）；
    kind="foreign"：已标『不属于本季』、还在盘上的别季文件（一律默认不勾 —— 那是别季正片，删了不可逆）。
    keep_src 缺省取锁定组；没锁源又没给 → items 空、warn『先选只下哪个组』。
    返回 {items, skipped, warn, offset}，item / skip 的字段见 _cleanup_item 与 _cleanup_plan。"""
    with get_session() as s:
        a = s.get(Anime, anime_id)
        rows = list(s.exec(select(AnimeTorrent).where(AnimeTorrent.anime_id == anime_id))) if a else []
        return _cleanup_plan(s, a, rows, kind, keep_src)


def _cleanup_keeper_ok(info: dict, it: dict) -> str | None:
    """留下那份在 qB 里确实下完、没报错、文件路径和要删的那份不重叠 —— 都满足才敢删另一份，返回 None。
    不满足时返回卡在哪一边："drop"（要删的那份 qB 里没有 / 没有文件路径，比不了重叠）或 "keep"（留下那份核不过），
    两种给人的原因不同：前者是删不到，后者是不敢删。"""
    k = info.get((it.get("keep_hash") or "").lower())
    dr = info.get((it.get("drop_hash") or "").lower())
    dp = _norm_path((dr or {}).get("content_path") or "")
    if not dp:
        return "drop"
    if not k or (k.get("progress") or 0) < 1 or k.get("state") in ("error", "missingFiles"):
        return "keep"
    kp = _norm_path(k.get("content_path") or "")
    if not kp or kp == dp or kp.startswith(dp + "/") or dp.startswith(kp + "/"):
        return "keep"
    return None


async def cleanup_probe(items: list) -> dict:
    """确认框打开后填大小、核实留下那份（只读，一次 qB）。返回 {qb, items, warn}；items 是新的副本，不改入参。
    qB 连不上：qb=False、大小留空、warn 一句，页面据此禁用删除按钮。"""
    out = [dict(it) for it in items]
    hashes = sorted({h.lower() for it in out for h in (it.get("drop_hash"), it.get("keep_hash")) if h})
    info = await engine.qb.torrents_info(hashes) if hashes else {}
    if info is None:
        return {"qb": False, "items": out, "warn": ["qB 连不上，现在删不了"]}
    for it in out:
        dr = info.get((it.get("drop_hash") or "").lower())
        it["drop_in_qb"] = dr is not None
        it["size"] = dr.get("size") if dr else None
        why = _cleanup_keeper_ok(info, it) if it.get("keep_id") is not None else None
        if why:
            it.update(checked=False, locked=True, note=_CLEANUP_DROP_GONE if why == "drop" else _CLEANUP_KEEPER_UNSURE)
    return {"qb": True, "items": out, "warn": []}


_CLEANUP_LOCK = asyncio.Lock()


async def cleanup_execute(anime_id: int, kind: str, picks) -> dict:
    """删掉勾选的那几份。picks: [(drop_id, drop_hash, keep_id|None, keep_hash|None), …]（预览里给的原样传回）。
    返回 {deleted: [id], gone: [(id, 路径)], skipped: [(id, 原因)], failed: [(id, 原因)], bytes}。
    页面入口：整段登记在途（读主键 → await qB → 按主键写），理由见 engine.in_flight。"""
    # 串行：两个标签页先后执行（一边留 ANi、另一边改锁后留 Nix）时，后一次的第①步复核要看到前一次写下的结果，
    # 否则两边都以为对方那份还在，同一集两套编号都被删掉
    async with _CLEANUP_LOCK:
        with engine.in_flight("清理重复/别季文件"):
            return await _cleanup_execute_inner(anime_id, kind, picks)


async def _cleanup_execute_inner(anime_id: int, kind: str, picks) -> dict:
    res = {"deleted": [], "gone": [], "skipped": [], "failed": [], "bytes": 0}
    changed = "预览后状态变了"
    # ① 只缩小不扩大：在新会话里按预览同一份判据重算，传进来的每一对必须原样出现在重算结果里
    #    （状态、hash、别季标记、所属番、配对关系、留下那份未归档、剧场版共种子闸都在判据里）
    ok: list = []
    with get_session() as s:
        a = s.get(Anime, anime_id)
        rows = list(s.exec(select(AnimeTorrent).where(AnimeTorrent.anime_id == anime_id))) if a else []
        by_id = {t.id: t for t in rows}
        plans: dict = {}
        for p in picks:
            drop_id, drop_hash, keep_id, keep_hash = (list(p) + [None] * 4)[:4]
            if (kind == "foreign") != (keep_id is None) or kind not in ("two", "foreign"):
                res["skipped"].append((drop_id, changed))
                continue
            keep_src = None
            if kind == "two":
                # 留下的必须是此刻锁定的组（D4：没锁源不清理；『只下 X』框是先锁再删）
                k = by_id.get(keep_id)
                if k is None or (k.source or "") != (a.pref_source or "") or not a.pref_source:
                    res["skipped"].append((drop_id, changed))
                    continue
                keep_src = k.source or ""
            if keep_src not in plans:
                plans[keep_src] = {it["drop_id"]: it for it in _cleanup_plan(s, a, rows, kind, keep_src)["items"]}
            it = plans[keep_src].get(drop_id)
            if (it is None or it["drop_hash"] != drop_hash or it["keep_id"] != keep_id
                    or it["keep_hash"] != keep_hash):
                res["skipped"].append((drop_id, changed))
                continue
            ok.append(it)
    if not ok:
        return res
    # ② 一次 qB：连不上就一行不写
    hashes = sorted({h.lower() for it in ok for h in (it["drop_hash"], it["keep_hash"]) if h})
    info = await engine.qb.torrents_info(hashes)
    if info is None:
        res["failed"] += [(it["drop_id"], "qB 连不上") for it in ok]
        return res
    for it in ok:
        tag = (f"tid={it['drop_id']}「{it['drop_src']} 第{_ep_log(it['drop_ep'])}集」"
               + (f" 留 tid={it['keep_id']}「{it['keep_src']} 第{it['keep_ep']}集」" if it["keep_id"] else ""))
        # ③ 留下那份再核一次（qB 里下完、没报错、文件不重叠）
        why = _cleanup_keeper_ok(info, it) if it["keep_id"] is not None else None
        if why:
            res["skipped"].append((it["drop_id"], "要删的这份 qB 里已经没有了，删不到文件" if why == "drop"
                                   else "留下那份在 qB 里查不到或没下完"))
            log.info("清理(%s) 删 %s 结果=skipped（%s）", kind, tag, "要删的那份不在 qB" if why == "drop" else "留下那份核不过")
            continue
        # ④ 逐条走单集删除的内核（downloading / 归档 / qB 里早没了 / qB 失败 各分支都在那里）
        r = await _delete_anime_torrent_inner(it["drop_id"])
        dq = info.get(it["drop_hash"].lower())
        if r is True and (it["drop_archived"] or dq is None):
            res["gone"].append((it["drop_id"], _gone_path(it)))
            outcome = "gone"
        elif r is True:
            res["deleted"].append(it["drop_id"])
            res["bytes"] += int((dq or {}).get("size") or 0)
            outcome = "deleted"
        elif r == "gone":
            res["gone"].append((it["drop_id"], _gone_path(it)))
            outcome = "gone"
        else:
            res["failed"].append((it["drop_id"], "qB 没删成，可以再点一次"))
            outcome = "failed"
        log.info("清理(%s) 删 %s 结果=%s", kind, tag, outcome)
    return res


def _gone_path(it: dict) -> str:
    """qB 里早就没有的那份：文件可能还在盘上，给人一个能去找的路径（目录没记录时只给种子名）。"""
    return f"{it['drop_path'].rstrip('/')}/{it['drop_title']}" if it["drop_path"] else it["drop_title"]


def alias_keeper(torrent_id: int) -> dict | None:
    """单条 🗑 换文案用（只读，不查 qB、不要求锁源）：这一行若是两套集号里的一份，另一套编号里对得上的那份
    {keep_id, keep_src, keep_ep, ep（这一行自己的集号）}；算不出偏移、不在配对区、没有对得上的、或两份发布相差超出时间窗时 None。
    只改说法，不改标记：删它照旧按 _is_last_copy 写 ep_dropped（E-73）。"""
    with get_session() as s:
        t = s.get(AnimeTorrent, torrent_id)
        a = s.get(Anime, t.anime_id) if t is not None and t.anime_id else None
        if a is None or t.foreign_season or _int_ep(t.episode) is None or _foldable(a):
            return None          # 归一过的番两份同号，走"同集还有别的一份"（dup），不用换说法
        rows = list(s.exec(select(AnimeTorrent).where(AnimeTorrent.anime_id == a.id)))
    pair = _two_offset(a, rows)
    if pair is None:
        return None
    abs_src, in_src, d, sure = pair
    if not sure:
        return None          # 差一集也对得上：不敢说"另一套编号里还有一份"
    src, e = t.source or "", _int_ep(t.episode)
    if src == in_src and e <= a.total_episodes:
        keep, target = abs_src, e + d
    elif src == abs_src and e > a.total_episodes:
        keep, target = in_src, e - d
    else:
        return None
    k = _two_keepers(a, rows, keep).get(target)
    if (k is None or t.release_time is None or k.release_time is None
            or abs(t.release_time - k.release_time) > timedelta(days=config.ANIME_TWO_NUMBERING_DAYS)):
        return None
    return {"keep_id": k.id, "keep_src": keep, "keep_ep": target, "ep": e}


def locked_freed_candidates(anime_id: int, tids) -> dict:
    """锁了源的番，把 tids 标成『不属于本季』之后：被让出来的集号里，没有任何一份有着落、而待下的又没有锁定组版本的
    —— 这几集标完不会自动下（flush 只下锁定组），又不进锁源缺集（集号不大于锁定组最新集、也不是空洞）、不进缺集
    （见过待下的）：无提示的漏集。返回 {集号: [{id, source, title}…]}（按自动下载挑版本的同一个排序，第一条是默认勾选项）；
    没锁源或每集都会自己下 → {}。看着像别季旧集（foreign_season_suspect）的不当候选：默认勾上它就是把前一季又下一遍。"""
    tids = set(tids or ())
    with get_session() as s:
        a = s.get(Anime, anime_id)
        if a is None or not a.pref_source or not tids:
            return {}
        rows = list(s.exec(select(AnimeTorrent).where(AnimeTorrent.anime_id == anime_id)))
    lock = a.pref_source
    freed = {t.episode for t in rows if t.id in tids and t.episode is not None and t.episode >= 1}
    out: dict = {}
    for e in sorted(freed):
        rest = [t for t in rows if t.episode == e and t.id not in tids]
        if any(_covered(t) for t in rest):
            continue
        dl = [t for t in rest if t.status in ("pending", "error", "skipped") and not t.foreign_season]
        if not dl or any((t.source or "") == lock for t in dl):
            continue
        cands = [t for t in dl if not foreign_season_suspect(a, t)]
        if cands:
            out[e] = [{"id": t.id, "source": t.source or "", "title": t.raw_title or ""}
                      for t in engine.pick_order(cands, None, prefer_fresh=True)]
    return out


def list_episodes(anime_id: int) -> list[AnimeTorrent]:
    """某番剧的全部种子（按集数、再按入库时间倒序），供详细页展示分集/来源。"""
    with get_session() as s:
        return list(s.exec(
            select(AnimeTorrent).where(AnimeTorrent.anime_id == anime_id)
            .order_by(AnimeTorrent.episode, AnimeTorrent.created_at.desc())
        ))




def downloaded_counts(anime_ids) -> dict:
    """一次 SQL 取多部番【删得掉的】文件数 {anime_id: n}——供 UI 决定要不要显示『删除文件』、
    以及确认框里报几个。

    含 stalled：半成品文件在盘、delete_anime_files 也会删它（deleted 文件已删，不计）。
    【不含 downloading】：那是交付中的占位，qB 里还没有这个 hash，删除路径会跳过它
    （见 delete_anime_torrent）。口径必须与删除路径逐字一致——否则确认框说"删 3 个"、
    实际只删掉 2 个，或者对一条 downloading 点删除得到『没删成』的假错误提示。

    【只有批量这一份】给列表页用：『已忽略』面板要为每部番决定显不显示『删除文件』，
    逐番各查一次等于每番开一个 session 打一条 SQL（N+1），而这个面板会被任意操作
    整体重建。单番版 `downloaded_count` 曾经存在、后来没人调了，R35 删。
    """
    ids = list(anime_ids)
    if not ids:
        return {}
    with get_session() as s:
        rows = s.exec(select(AnimeTorrent.anime_id, func.count()).where(
            AnimeTorrent.anime_id.in_(ids),
            AnimeTorrent.status.in_(HAVE_STATUSES),
            AnimeTorrent.status != "downloading",
        ).group_by(AnimeTorrent.anime_id)).all()
    return {aid: n for aid, n in rows}


# ---------------- 给 UI 的操作 ----------------

def confirm_anime(anime_id: int, pref_source: str | None = None) -> None:
    """确认下载该番；pref_source 语义是【三态】，别退回二态：

      · None（默认）＝不动现有锁定源。详情页的『确认下载』不带这个参数，
        而补齐/绑定 bgm 都会把番打回待确认、UI 明确指引用户回来点确认——
        以前默认值是 ""、这里无条件 `pref_source or None`，等于按指引走一遍正常流程
        就把用户显式设过的锁定源静默清空，此后按全局优先级挑源（最高优先级组会通吃）。
      · ""   ＝显式解锁，恢复多源兜底。
      · 非空 ＝锁定只下这个组；它停更满 ANIME_LOCK_FALLBACK_DAYS 天、核对无误的缺集才由
        deliver_lock_fallback 用别的组补一份（E-74），其余缺集不兜底。
    """
    with get_session() as s:
        a = s.get(Anime, anime_id)
        if a is not None:
            a.confirmed = True
            if pref_source is not None:
                a.pref_source = pref_source or None
            # 像剧场版的番被人点了确认：原因记成 movie，deliver_single_works 认它当"人看过了"，
            # 不然卡片上原因是别的（人工审核源发现 / 当时没识别出 / 绑定…）时下一轮又被打回待确认。
            # 只对像剧场版的写：普通番写上 movie，以后被打回待确认时卡片会说它"像是剧场版"。
            # 没绑 bgm 的疑似别季不改：_rearm_enrich_on_new_episode 只认 wrong_season 才不重试，
            # 改成 movie 后台就会再识别、可能又绑回那个错的条目；没绑 bgm 也进不了 deliver_single_works，留着无碍。
            if _movie_like(s, a) and not (a.confirm_reason == "wrong_season" and a.bangumi_id is None):
                a.confirm_reason = "movie"
            s.add(a)
            s.commit()


def set_pref_source(anime_id: int, source: str) -> None:
    """设/改某番的锁定下载源（空=按优先级多源兜底；非空=锁定只下这个组，锁定组停更满
    ANIME_LOCK_FALLBACK_DAYS 天、核对无误的缺集才用别的组补，见 deliver_lock_fallback / E-74）。详情页用。"""
    with get_session() as s:
        a = s.get(Anime, anime_id)
        if a is not None:
            a.pref_source = source or None
            s.add(a)
            _set_aside_last_season(s, a)     # 锁定的组不凭"比别的组早"认旧集，先前这么标上的要撤
            s.commit()


def set_pref_keyword(anime_id: int, keyword: str) -> None:
    """设/改某番的版本关键词（空=不限；非空=只下 raw_title 命中该词的版本，与锁定源叠加）。详情页用。"""
    with get_session() as s:
        a = s.get(Anime, anime_id)
        if a is not None:
            a.pref_keyword = (keyword or "").strip() or None
            s.add(a)
            s.commit()


def set_quarter(anime_id: int, quarter: str) -> bool:
    """手动改某番的归档季度（内部键如 26A；bgm 三级兜底之外的最终人工纠错）。

    校验格式（两位年 + A/B/C/D）；成功返回 True。改后由调用方触发 relocate_anime 移动已下文件。
    """
    q = (quarter or "").strip().upper()
    if not re.fullmatch(r"\d{2}[A-D]", q):
        return False
    with get_session() as s:
        a = s.get(Anime, anime_id)
        if a is None:
            return False
        a.quarter = q
        s.add(a)
        s.commit()
    return True


def reject_anime(anime_id: int) -> None:
    """拒绝某个番：打上 rejected（移出主列表进『已忽略』页）、不下载，积压待下种子标记跳过。"""
    with get_session() as s:
        a = s.get(Anime, anime_id)
        if a is None:
            return
        a.rejected = True
        a.confirmed = True   # 人工拒绝置 confirmed=True → 与『超期忽略(confirmed=False)』区分，改开始日不会掀翻它
        s.add(a)
        for t in s.exec(select(AnimeTorrent).where(
            AnimeTorrent.anime_id == anime_id,
            AnimeTorrent.status.in_(DOWNLOADABLE_STATUSES),
        )):
            t.status = "skipped"
            s.add(t)
        s.commit()


def _block_key(title: str) -> str:
    """屏蔽名单的比较键。名单按逗号分隔存（config 的 list 型），番名自带的半角逗号先换成全角。"""
    return canonical_alias(title).replace(",", "，").casefold()


_block_logged: set[str] = set()      # 同一个番名每轮都会再来，只记第一次


def _name_blocked(title: str, season: int) -> bool:
    """这个番名在『不再收的番名』里吗？整个番名相同才算，不做"含有"：填错一个短词会把整个组静默挡掉（E-58）。
    名单里写成『番名 S2』的只挡第 2 季（番名解析时季号已经剥掉，不带上它会把同名的别的季一起挡掉）；不写季号的每一季都挡。"""
    key = _block_key(f"{title} S{season}")
    if not {key, _block_key(title)} & {_block_key(n) for n in config.ANIME_BLOCKED_NAMES}:
        return False
    if key not in _block_logged:
        _block_logged.add(key)
        log.info("『%s』(S%s) 在『不再收的番名』里，它的种子一律跳过（设置页可改）", title, season)
    return True


def record_names(anime_id: int) -> list[str]:
    """这部番收种子用过的全部番名（对照 + 种子行），写成『番名 S1』。删除记录时要一起屏蔽的就是它们。"""
    with get_session() as s:
        pairs = [*s.exec(select(AnimeAlias.title, AnimeAlias.season).where(AnimeAlias.anime_id == anime_id)),
                 *s.exec(select(AnimeTorrent.anime_title, AnimeTorrent.season).where(
                     AnimeTorrent.anime_id == anime_id).distinct())]
    out: dict[str, str] = {}
    for title, season in pairs:
        if title:
            name = f"{title} S{season}".replace(",", "，")
            out.setdefault(_block_key(name), name)
    return list(out.values())


def delete_anime_record(anime_id: int) -> str | None:
    """把一部已忽略的番连同番名对照、种子记录整个删掉，番名加进『不再收的番名』。返回 None＝删好了，否则是不能删的原因。

    不屏蔽就等于没删：种子还挂在 RSS 里（nyaa 约一周到一个月），下一轮采集会当成新番重新建出来，自动源的还会直接下。
    只删记录、不动文件：还有交给过 qB 的种子就不删，否则那些文件从此没人管。"""
    with get_session() as s:
        a = s.get(Anime, anime_id)
        if a is None:
            return "这部番已经不在了"
        if not a.rejected:
            return "只能删已忽略的番，先点『忽略本番』"
        rows = s.exec(select(AnimeTorrent).where(AnimeTorrent.anime_id == anime_id)).all()
        have = sum(1 for t in rows if t.status in HAVE_STATUSES)
        if have:
            return f"还有 {have} 条种子交给过 qB，先在下面把它们删掉（🗑），再来删记录"
        old = list(config.ANIME_BLOCKED_NAMES)
        known = {_block_key(n) for n in old}
        new = [n for n in record_names(anime_id) if _block_key(n) not in known]
        if new:      # 先屏蔽再删：反过来的话，两步之间跑一轮采集就又建出来了
            config.set_many({"ANIME_BLOCKED_NAMES": ",".join(old + new)})
        for x in (*rows, *s.exec(select(AnimeAlias).where(AnimeAlias.anime_id == anime_id)).all(), a):
            s.delete(x)
        name = display_of(a)
        s.commit()
    log.info("已删除『%s』(#%s) 的记录：%d 条种子；不再收：%s", name, anime_id, len(rows), "、".join(new) or "（原来就在名单里）")
    return None


def restore_anime(anime_id: int) -> None:
    """从『拒绝』一步恢复到『追番中』（确认+下载），并把拒绝时跳过的待下种子放回 pending。

    不再绕经『待确认』——恢复即意味着『我又要了』；skipped→pending 与 reject 对称，让补下能拿到货。
    已有一份的集、"该集已删"的集（E-73）不放回。
    """
    with get_session() as s:
        a = s.get(Anime, anime_id)
        if a is None:
            return
        a.rejected = False
        a.confirmed = True   # 恢复=确认，confirmed=True → 改开始日不会再把它判超期忽略（超期忽略需 confirmed=False）
        if _movie_like(s, a) and not (a.confirm_reason == "wrong_season" and a.bangumi_id is None):
            a.confirm_reason = "movie"   # 同 confirm_anime：人点过了，deliver_single_works 别再打回待确认（疑似别季的例外也同）
        s.add(a)
        all_rows = list(s.exec(select(AnimeTorrent).where(AnimeTorrent.anime_id == anime_id)))
        # 【键必须是 dedup_key，不能是裸 episode】这是 dedup_key 的第六条消费路径——
        # 歧义段（O<T 的番在 (O,T] 上两套编号重叠）里，A 源用绝对号发的『13』与 B 源用季内号
        # 发的『13』不是同一集。按裸集号算的话，A 源那条已下的『13』会把 B 源真正的第 13 集
        # 一起挡在外面：那条 skipped 永远不复活，而 flush（只挑 pending）、批量补下、
        # 换源兜底（要组里有 error，而 reject 把 error 也压成了 skipped）三条路都不碰它 ⇒
        # 那一集永久收不到，页面却弹绿色「已恢复到『订阅中』，补下 N 集」。
        # 兄弟路径 _revive_orphaned_skipped 已经改过，这条当时没跟上。
        amb = ambiguous_range(a)
        have_eps = {dedup_key(amb, 0, t.episode, t.source)[1:]
                    for t in all_rows if _covered(t)}
        for t in all_rows:
            # 只放回『该集没有着落』的 skipped（集去重留下的旧版本）：已有一份的不放；用户删掉了最后一份的
            # （"该集已删"，E-73）其集已进 have_eps 而被排除——免得恢复订阅时把用户不要的那一集又下回来。
            # 只删了重复份的 deleted 不挡（E-73 起放宽）：那一集用户没说不要。
            if (t.status == "skipped"
                    and dedup_key(amb, 0, t.episode, t.source)[1:] not in have_eps):
                t.status = "pending"
                s.add(t)
        s.commit()


def _merge_anime(s, loser_id: int, keeper_id: int) -> None:
    """把 loser 番的对照/种子/订阅状态并到 keeper，删除 loser（保持一个 bgm_id 唯一一部番）。

    keeper 恒为当前操作的番（可能是刚绑定的『待确认』残条），loser 可能才是已确认/已下的主番；
    故合并前先把订阅状态迁过来，别随 loser 一起删掉——否则番会静默从『追番中』掉回『待确认』停更。
    """
    if loser_id == keeper_id:
        return
    keeper = s.get(Anime, keeper_id)
    loser = s.get(Anime, loser_id)
    if keeper is not None and loser is not None:
        # 迁订阅态，别随 loser 删掉致停更/复活：追不追=confirmed 且未 rejected，按两方『活跃』并集；
        # 都不活跃时保留『拒绝优先于待确认』；pref_source 空则补。
        active = (keeper.confirmed and not keeper.rejected) or (loser.confirmed and not loser.rejected)
        # 【两边都要查】这道闸跑在种子搬家【之前】（重指 anime_id 的循环在几十行之后），
        # 而 bind_anime_bgm 的身份守卫里 keeper 恒是【当前正在操作的那条】——
        # 常常是刚绑定、还没有种子的残条，攒着可疑种子的反而是 loser。
        # 只查 keeper 的话，这道闸在最常见的那条路径上完全看不见证据（实测：keeper 无种子、
        # loser 挂着 ep=78/2026-08 的可疑种子，合并后照样升成追番中）。
        if active and (binding_looks_wrong(s, keeper) or binding_looks_wrong(s, loser)):
            # 【绑定看着不对时，union-active 不能生效】这是决定订阅态的【第四处】。
            # union-active 本身是对的（它防的是"番静默从追番中掉回待确认、从此停更"），
            # 但合并时它会把刚被降级的番悄悄升回『追番中』——而降级的意思正是
            # "这个 bgm 绑定多半错了，等人看一眼"，没人看过就不该恢复自动下载。
            # 落『待确认』而不是『已忽略』：前者在列表里看得见、一键就能确认，后者是静默的。
            keeper.confirmed, keeper.rejected = False, False
            keeper.confirm_reason = "wrong_season"
        elif active:
            keeper.confirmed, keeper.rejected = True, False
        else:
            keeper.confirmed = keeper.confirmed or loser.confirmed
            keeper.rejected = keeper.rejected or loser.rejected
        # 【合并时必须随 loser 迁过来的订阅控制字段清单】——以后再加同类字段（锁源/锁版本/
        # 单番开关之类）务必同步加到这里。pref_keyword 之前就是漏在这儿的：keeper 恒是刚绑定的
        # 『待确认』残条、loser 才是带关键词的主番，loser 随即被删，于是用户设的『版本』硬锁
        # （繁日/简日/1080p）被静默清空，下一轮 flush 立刻按无关键词口径挑版本，
        # 把用户明确排除过的版本投给 qB，详情页那个输入框也变空、无任何提示。
        if not keeper.pref_source and loser.pref_source:
            keeper.pref_source = loser.pref_source
        if not keeper.pref_keyword and loser.pref_keyword:
            keeper.pref_keyword = loser.pref_keyword
        # ep_offset 同样必须跟过来。它不是"偏好"而是【学来的事实】：某源用绝对编号（'- 16(88)'）时
        # 靠它把绝对号折回季内集号。loser 才是收过种子、学到 offset 的那一部；随 loser 一起删掉的话，
        # 同一集会以"绝对号 88"和"季内号 16"两个不同的去重键并存 —— 集去重当场失效，两份下进同一目录，
        # 而且 ambiguous_range() 的歧义段判定也一并退化（它同样要 ep_offset）。
        if keeper.ep_offset is None and loser.ep_offset:
            keeper.ep_offset = loser.ep_offset
        # finish_optout 是【用户的显式意志】（"别再自动判它完结"），任一方点过就该保留——
        # 否则用户点完『继续订阅』，再做一次绑定/重新识别就被静默撤销，下一轮巡检立刻重判。
        keeper.finish_optout = bool(keeper.finish_optout or loser.finish_optout)
        keeper.favorite = bool(keeper.favorite or loser.favorite)      # 收藏同理
        # finished_at 反过来：合并会改变种子构成，旧结论作废，清掉让巡检重算（它现在支持撤销了）。
        keeper.finished_at = None
        # 季度：keeper 尚未落盘而 loser 已有在下/已下文件时采用 loser 的季度，
        # 免得合并后新集去了 keeper 的（可能不同）季度目录，与已落盘的旧集散在两处。
        if loser.quarter and not _has_handled_torrents(s, keeper_id) and _has_handled_torrents(s, loser_id):
            keeper.quarter = loser.quarter
        s.add(keeper)
    for al in s.exec(select(AnimeAlias).where(AnimeAlias.anime_id == loser_id)):
        al.anime_id = keeper_id
        s.add(al)
    for t in s.exec(select(AnimeTorrent).where(AnimeTorrent.anime_id == loser_id)):
        t.anime_id = keeper_id
        s.add(t)
    if loser is not None:
        s.delete(loser)
    # 种子行改挂 keeper 之后再回折一次：迁过来的那批可能是按绝对编号入的库（loser 学到 offset
    # 之前收下的），而回折要同时有 ep_offset 和 total_episodes——两个值上面都已按"空则补"迁过来。
    if keeper is not None and _foldable(keeper):
        _refold_absolute_episodes(s, keeper)
    # 【"该集已删"标记按并番后的身份重算】(E-73) 两边各自删过最后一份的集，并过来以后对面可能有货
    # （I7 番裂两条在生产上真发生过）：搬进来的 True 会盖住 keeper 那份，keeper 的 True 也会盖住搬进来的那份。
    _clear_stale_dropped(s, keeper_id)
    s.commit()


def _name_key(t) -> tuple:
    """这条种子的番名对照键 (番名, 季)，与 _resolve_anime 登记对照用的同一个。"""
    return alias_key(t.anime_title), t.season


def names_in(anime_id: int) -> list[dict]:
    """收在这部番里的每个 (番名, 季)：{key, torrents, have(盘上几份), eps(正集号), groups}，种子多的在前。
    对照表里有、还没来过种子的也列（torrents=0）：拆番时要能一起带走，否则下一条种子又回到这里。"""
    with get_session() as s:
        out = {(al.title, al.season): {"key": (al.title, al.season), "torrents": 0, "have": 0,
                                       "eps": set(), "groups": set()}
               for al in s.exec(select(AnimeAlias).where(AnimeAlias.anime_id == anime_id))}
        for t in s.exec(select(AnimeTorrent).where(AnimeTorrent.anime_id == anime_id)):
            k = _name_key(t)
            d = out.setdefault(k, {"key": k, "torrents": 0, "have": 0, "eps": set(), "groups": set()})
            d["torrents"] += 1
            d["have"] += t.status in HAVE_STATUSES
            if t.episode is not None and t.episode >= 1:
                d["eps"].add(int(t.episode) if float(t.episode).is_integer() else t.episode)
            if t.source:
                d["groups"].add(t.source)
    for d in out.values():
        d["eps"], d["groups"] = sorted(d["eps"]), sorted(d["groups"])
    return sorted(out.values(), key=lambda d: -d["torrents"])


def split_anime(anime_id: int, keys) -> dict | None:
    """把并错进来的番名拆成另一部番（_merge_anime 的反向）。keys：names_in 给的 key。
    返回 {id(新番), title, moved(搬走几条), freed(本番几条跳过的放回待下)}；没选、选了全部、番不存在时返回 None。(R44)

    【为什么要有】识别错一次就登记了对照，那个番名以后的每一集都落进这部番，跟本番同集号的被当成"已有别的版本"跳过。
    真库 #123『朱色假面』收着特摄『假面骑士MY-TH』，本番第 2~8 集一集没下；改绑救不了（整部番一起换绑），以前只能改库。
    新番停在『待识别』等人绑定：重试次数记满，后台不会马上再认一遍、认回原来那部；来了新集号照常再问一次
    （全部来自人工审核源的，认出来之后仍要人点头，同新建的番）。
    补齐收进来的种子没登记过番名对照，这里一并登记上，否则它下一集又回到原来那部。
    盘上的文件不动：绑定 bgm 之后页面会问要不要搬到新番的目录。"""
    keys = set(keys)
    with get_session() as s:
        a = s.get(Anime, anime_id)
        if a is None:
            return None
        aliases = list(s.exec(select(AnimeAlias).where(AnimeAlias.anime_id == anime_id)))
        rows = list(s.exec(select(AnimeTorrent).where(AnimeTorrent.anime_id == anime_id)))
        mine = {(al.title, al.season) for al in aliases} | {_name_key(t) for t in rows}
        go = keys & mine
        if not go or go == mine:
            return None
        moved = [t for t in rows if _name_key(t) in go]
        title, season = max(go, key=lambda k: sum(_name_key(t) == k for t in moved))
        b = Anime(title=title, season=season, quarter=a.quarter, confirmed=False,
                  confirm_reason="review" if _review_only_test(s)(moved) else "unmatched",
                  enrich_tries=max(1, config.REENRICH_MAX_TRIES))
        s.add(b)
        s.flush()
        known = {(al.title, al.season): al for al in aliases}
        for k in go:
            al = known.get(k)
            if al is None and s.exec(select(AnimeAlias.id).where(AnimeAlias.title == k[0], AnimeAlias.season == k[1])).first():
                continue        # 这个番名后来已经登记给了别的番：以后的种子本来就归那边，只搬这里的旧种子
            al = al or AnimeAlias(title=k[0], season=k[1])
            al.anime_id = b.id
            s.add(al)
        held = {t.episode for t in moved}       # 本番让出来的集号：要在下面还原成原号之前记
        for t in moved:
            e = _raw_ep(a, t)       # 折过的集号是按本番的偏移折的，对另一部番不成立
            if e is not None:
                t.episode = float(e)
            t.anime_id, t.foreign_season, t.foreign_auto = b.id, False, False
            s.add(t)
        a.finished_at = None        # 种子构成变了，旧结论作废，巡检重算（同 _merge_anime）
        s.add(a)
        s.flush()
        freed = _release_freed_slots(s, a, {e for e in held if e is not None and e >= 1})
        _release_freed_slots(s, b, {t.episode for t in moved if t.episode is not None and t.episode >= 1})
        s.commit()
        out = {"id": b.id, "title": display_of(b), "moved": len(moved), "freed": freed}
        log.info("拆番：%s 里的 %s 拆成 #%s（%d 条种子；本番 %d 条跳过的放回待下）", display_of(a),
                 "、".join(f"{t}(第{n}季)" for t, n in sorted(go)), b.id, len(moved), freed)
    return out


def _has_handled_torrents(s, anime_id: int) -> bool:
    """该番是否已下过（在下/已下/停滞/曾删）——有则季度已落盘/曾落盘，不该被重识别改（避免散目录）。

    用 HANDLED_STATUSES（sent/downloading/stalled/deleted）：deleted=删过也算季度已定；
    stalled=半成品仍在盘（save_path 按旧季度写过），更该锁季度——否则重识别把季度冲掉、停滞文件遗留旧目录、新集散两处。
    """
    return s.exec(select(AnimeTorrent).where(
        AnimeTorrent.anime_id == anime_id,
        AnimeTorrent.status.in_(HANDLED_STATUSES),
    )).first() is not None


async def enrich_anime(anime_id: int, freeze_empty_path: bool = False,
                       keep_binding: bool = False, report: dict | None = None) -> bool:
    """富集某番剧：用它已有的名字 + 最近一条种子回退，重取 bgm 元数据并覆盖。

    report：传进来的 dict 会写上 applied＝这次调用自己落了 bgm 结果（await 期间别人改了绑定、本次让路的不算）。
    返回值分不出这两种——让路时返回的是"现在有没有 bgm"。

    keep_binding=True：【已经绑上 bgm 的番只刷元数据，不重新匹配】——按 subject id 直取，
    不再走按名字投票的那条路。给【批量】入口用（设置页的『重新识别 当季/半年/全部』）。
    还没绑上的番不受影响，照常尝试识别（那一半只可能变好）。

    【为什么批量入口必须这样】第 19 轮在真库上量过：已有绑定的正确率是 **96/98 = 98.0%**，
    而把自动路径在今天重跑一遍的绑定错误率是 **4.3%**（99 部里错 4 部）——
    也就是说点一次『识别全部』，是拿 98% 去换 95.7%。
    失败模式是系统性的、不是偶然：`_date_ok` 用"集数倒推首播日"当主判据，对用全系列绝对编号的
    续季必然指到上一季的首播窗口，于是正确的 subject 被日期闸判否、同系列的另一部被判对
    （真库 #86/#60/#6/#100 全是这一条）；而 `_name_not_contradicted` 只要一个 2-gram 重合，
    "北斗"两个字就够让完全不同的作品通过。
    详情页那个【单番】的『重新识别』不带这个参数——那是用户对着一部番说"我要你重算"。

    freeze_empty_path=True 给【不会 relocate 的调用方】用（后台 retry_unmatched、批量重新识别）。
    apply_bgm_meta 的 keep_path 只冻结**已经有值**的路径字段——空值照样会被填上，而
    「空 → 有值」同样会改归档目录：一部还没识别出 bgm 就被人工点下过的番，
    jp_name 是空的、文件落在 <根>/<季度>/<种子解析名>/，后台识别成功后 jp_name 被填上，
    新集就去了日文原名的目录，已下的集留在旧目录，同一部番裂成两个文件夹、全程无提示。
    带 relocate 的入口（详情页/列表页的单番按钮）不需要它——那两条会把文件一起搬过去。

    【为什么不像 movies._upsert_movie 那样无条件冻】剧场版的后台与人工是两个不同函数，
    这边三个入口共用本函数。无条件冻会把详情页那条唯一的补救路径一起冻死：
    用户点『重新识别』想把目录修正过来，结果名字根本不变、relocate 判 new==old 直接早退。
    """
    with get_session() as s:
        a = s.get(Anime, anime_id)
        if a is None:
            return False
        recent = list(s.exec(
            select(AnimeTorrent).where(AnimeTorrent.anime_id == anime_id)
            .order_by(AnimeTorrent.created_at.desc()).limit(5)))
        # 日期基准优先挑有正常集号的那条（特别篇/未知集推不出首播日）
        t = next((x for x in recent if x.episode and 1 <= x.episode <= 30), recent[0] if recent else None)
        # 【搜索名只取自种子，不拿已绑条目的名字去搜】(R45) 以前把 display_name / jp_name 排在最前面，而它们就是上一次绑定
        # 给的名字：绑错的番点『重新识别』，搜的是错的那部的名字，搜出来当然还是它。没有种子可依时才退回去用。
        names = [a.title] if a.title else []
        # 【再并上种子标题里的搜索名】(r38) 没认出来的番只剩 a.title —— 那是洗过的番名（空格、季标记都剥了），
        # 而 ANi 用的是台湾译名：『赤河恋影』在 bgm 上叫『天是红河岸』，只用它搜一辈子都搜不到，
        # 标题里现成的罗马音『Sora wa Akai Kawa no Hotori』一搜就中（真库 #166，5 次自动重试全用完了）。
        for x in recent[:3]:
            for nm in candidate_names(x.raw_title or ""):
                if nm not in names:
                    names.append(nm)
        info_hash = t.info_hash if t else None
        release_time = t.release_time if t else None
        episode = t.episode if t else None
        bgm_before = a.bangumi_id      # 见下面 await 之后的那道 compare-and-set
        bound = [a.display_name, a.jp_name, *(a.aka or "").split("\n")]
        fits = _alike(names, bound)    # 要在并上绑定自己的名字之前比，否则恒真
        if not recent:
            names = [n for n in (a.display_name, a.jp_name, *names) if n]
        aired, wants = _parse_date(a.air_date), next((n for n in map(season_from_name, names) if n), 1)
        odd = (binding_looks_wrong(s, a)
               or bool(aired and release_time and episode and 1 <= episode <= 30        # 首播日对不上，差了一年以上
                       and abs((release_time - timedelta(weeks=int(episode) - 1)).date() - aired).days > 365))

    if keep_binding and bgm_before:
        # 已经绑上了：按 subject id 直取元数据，完全不碰"这部番是哪个 subject"这个判断。
        info = await enrich.fetch_by_id(bgm_before)
        if not info:
            log.info("刷新元数据失败（bgm 取不到 subject %s），保持原样：%s", bgm_before, names[:1])
            return True          # 绑定还在、只是这次没刷上，不是"没识别出来"
    else:
        info = await enrich.resolve(names, release_time, episode, info_hash)
        if info and wants > 1 and wants not in map(season_from_name, bound):       # 标题写了第几季，现在绑的不是、新答案是
            odd = odd or wants in map(season_from_name, (info.get("aka") or "").split("\n"))
        if (info and bgm_before and info["bangumi_id"] != bgm_before and fits
                and (info.get("by_name_only") or not odd)):
            # 【名字和现在绑的对得上，就不轻易换到同系列的另一季】种子里的名字常不写第几季，只凭名字搜出来的多半是第一季
            # （真库 #150 药屋第三季的第 60 集，会被换成 2023 年的第一季）；分割放送的两部分各有各的种子，看手上这条
            # 是哪部分就换成哪部分（#98）。现在的绑定看着不对、并且新答案有放送日或 Mikan 作证，才换：
            # 分割放送的两部分隔不到一年、都写着同一季，不会被 odd 误伤；真绑错季的（第二季绑成第一季）要换得过来
            info = None
        if not info and bgm_before:       # 没认出别的：绑定不动，只刷新资料
            info = await enrich.fetch_by_id(bgm_before)
    with get_session() as s:
        a = s.get(Anime, anime_id)
        if a is None:
            return False
        # 【await 期间别人改了 bangumi_id 就让路】enrich.resolve 的整体预算是 120 秒
        # （services/enrich.py 的 _RESOLVE_BUDGET），这是全项目最长的一个 await 窗口之一。
        # 原来这里只重取了一次 a，挡住的是"番在 await 期间被删了"，没挡"绑定在 await 期间变了"——
        # 而 apply_bgm_meta 对 bangumi_id 是【无条件覆写】的（keep_path 只冻结 jp_name/display_name）。
        #
        # 于是这条时序会静默吃掉用户的人工决定：后台 retry_unmatched 选中一部『待识别』番
        # （bangumi_id IS NULL）→ 进 enrich 等 bgm 最长 120 秒 → 这期间用户在详情页按界面指引
        # 点『绑定 bgm』填了正确的 subject id → 后台回来用自己那次自动匹配的结果整个盖回去。
        # 更大的触发面是设置页的『批量重新识别』(reenrich_scope)：它一次收齐几十个 id 再逐个跑，
        # 窗口是几十个 120 秒之和。
        #
        # 判据用 compare-and-set 而不是"有值就不覆盖"：详情页的『重新识别』本来就是"我要你重算"，
        # 它读到的 bgm_before 与回来时相同，照常覆写；只有【第三方在这段窗口里改过】才让路。
        if a.bangumi_id != bgm_before:
            log.info("重新识别期间该番的 bgm 绑定已被改动（%s → %s），本次结果作废、以后者为准：%s",
                     bgm_before, a.bangumi_id, display_of(a))
            return a.bangumi_id is not None
        # 无已下集就采用 bgm 季度（纠正种子解析得来的错季度）；有已下集才保留，避免散目录
        handled = _has_handled_torrents(s, anime_id)
        # season 也在快照里：_apply_bgm 会从【刚被填上、还没还原】的新名字反推季号并留下来
        # （它跑在 apply_bgm_meta 之后、下面的还原之前），而 build_save_path 的入参正是
        # (quarter, 名字, season)。漏了它，开着 ANIME_SEASON_SUBFOLDER 时新集会落进
        # Season 3 而已下的集留在 Season 1 —— 同一部番裂成两个目录，而这两条链路都不 relocate。
        snap = ({k: getattr(a, k) for k in ("quarter", "jp_name", "display_name", "season")}
                if (freeze_empty_path and handled) else None)
        _apply_bgm(a, info, keep_path=handled)
        if snap is not None:
            for k, v in snap.items():
                setattr(a, k, v)      # 连"原本为空"的也还原，见本函数 docstring
        s.add(a)
        s.commit()
        if report is not None:
            report["applied"] = bool(info)
        # 【身份守卫：只报不合】(E-18，2026-09-01 拍板 + R20 收口)
        # `_merge_anime` 的最后一步是 `s.delete(loser)`，没有撤销入口。
        # 合并【只应发生在"用户明确绑定、并且看过回显"之后】——那条路是 bind_anime_bgm，
        # 它的调用点全部经 layout.require_bind_confirm（先摆出"你要绑的是《X》"、再摆出"会删掉哪条"）。
        #
        # 本函数的入口没有一个满足那个前提：
        #   · retry_unmatched / reenrich_scope / refresh_meta_due —— 后台，没有人在看；
        #   · 详情页与『待识别』列表的『重新识别』—— 虽然是人点的，但它在 resolve 之前
        #     【根本不知道会绑到哪个 subject】，没法预先回显；用户按下去的意思是
        #     "帮这一部重算一次"，不是"把另一条记录删掉"。
        # 第 20 轮的审计端到端复现过：详情页点一次『重新识别』，另一条番整行消失、零提示。
        #
        # 留下的两条同 bgm_id 记录由 suspect_duplicate_anime 报到仪表盘，
        # 用户到详情页走绑定那条路合并（那条带回显）。
        dup_note = None
        if a.bangumi_id is not None:
            dup = list(s.exec(select(Anime).where(
                Anime.bangumi_id == a.bangumi_id, Anime.id != a.id)))
            if dup:
                names = "、".join(f"#{o.id}「{display_of(o)}」" for o in dup)
                log.warning("识别把 %s 绑到了 bgm %s，而 %s 已经占着这个 bgm —— "
                            "本路径不合并、不删行（合并只在『绑定 bgm』那条带回显的路上做），"
                            "请到仪表盘按提示人工核对",
                            f"#{a.id}「{display_of(a)}」", a.bangumi_id, names)
                dup_note = (f"{display_of(a)} 与 {names} 绑到了同一个 bgm，"
                            "识别没有合并（合并会删记录）。去仪表盘核对一下", f"dup:{a.bangumi_id}")    # 通知在会话外发：推送最长要等 NOTIFY_TIMEOUT，会话跨 await 开着会在 MySQL 上白占一条连接
    if dup_note is not None:
        await notify_event("backlog", dup_note[0], key=dup_note[1], cooldown=24 * 3600)
    return bool(info)


def bind_preview(anime_id: int, bgm_id: int) -> dict:
    """『绑定 bgm』按下去【之前】会发生什么——供 UI 回显。只读，不改任何数据。

    回显的重点不是"元数据会变成什么"（那是可逆的、也看得见），而是这两件【不可逆】的事：

      ① **另一条番会被删掉**。bind_anime_bgm 末尾有身份守卫：该 bgm_id 已被别的番占用时
         调 _merge_anime 把它并过来，而 _merge_anime 的最后一步是 `s.delete(loser)`。
         对用户来说这是"我只是想改个 ID"，结果一条【追番中、已经下过几集】的番记录没了。
      ② **两边的集号体系可能不兼容**，合并后同一集会以两个去重键并存，各下一份到同一目录。
         真实例子（本项目实测）：Re:Zero 的 LoliHouse 用全系列绝对编号 78/79/80，
         ANi 用季内编号 12/13/14，两组是同一批集；合并后 3 集内容产生 6 个去重键。
         对方已经学到偏移、能折算的（见 _foldable）没有这个问题，按折完的集号比。

    返回 {"merge": [每条将被并入的番...], "warn": [人话告警...]}；merge 为空表示不会触发合并。
    """
    out: dict = {"merge": [], "warn": []}
    with get_session() as s:
        me = s.get(Anime, anime_id)
        if me is None:
            return out
        others = list(s.exec(select(Anime).where(
            Anime.bangumi_id == bgm_id, Anime.id != anime_id)))
        if not others:
            return out

        def _eps(aid: int) -> list:
            return sorted({t.episode for t in s.exec(
                select(AnimeTorrent).where(AnimeTorrent.anime_id == aid))
                if isinstance(t.episode, (int, float)) and t.episode >= 1})

        my_eps = _eps(anime_id)
        for o in others:
            rows = list(s.exec(select(AnimeTorrent).where(AnimeTorrent.anime_id == o.id)))
            o_eps = _eps(o.id)
            if _foldable(o):       # 对方已按偏移归一：并过去之后本番的全系列号也会折成季内号，按折完的比
                my_eps = sorted({_fold_ep(e, (o.ep_offset, o.total_episodes)) for e in my_eps})
            out["merge"].append({
                "id": o.id,
                "name": display_of(o),
                "state": ("追番中" if (o.confirmed and not o.rejected)
                          else "已忽略" if o.rejected else "待确认"),
                "torrents": len(rows),
                "handled": sum(1 for t in rows if t.status in HANDLED_STATUSES),
                "aliases": len(list(s.exec(select(AnimeAlias).where(AnimeAlias.anime_id == o.id)))),
                "episodes": o_eps,
            })
            # 【集号区间不重叠】= 两边多半在用不同的编号体系（季内 vs 全系列绝对）。
            # 判据故意保守：只在两边【都有】正片集号、且【一个交集都没有】时才告警——
            # 有交集说明至少共用同一套编号，合并是安全的。
            if my_eps and o_eps and not (set(my_eps) & set(o_eps)):
                keys = len(set(my_eps) | set(o_eps))
                out["warn"].append(
                    f"本番集号 {_ep_span(my_eps)}，对方集号 {_ep_span(o_eps)}，两边【没有一集重合】。"
                    f"若它们其实是同一批集的不同编号写法（如全系列绝对编号 vs 季内编号），"
                    f"合并后会产生 {keys} 个去重键，每集各下一份到同一个目录。")
    return out


def _ep_span(eps: list) -> str:
    """集号列表 → 人话区间。'12–14（3 集）' / '7（1 集）'。"""
    if not eps:
        return "无"
    fmt = lambda e: str(int(e)) if float(e).is_integer() else str(e)   # noqa: E731
    if len(eps) == 1:
        return f"{fmt(eps[0])}（1 集）"
    return f"{fmt(eps[0])}–{fmt(eps[-1])}（{len(eps)} 集）"


async def bind_anime_bgm(anime_id: int, bgm_id: int, report: dict | None = None) -> bool:
    """页面入口：整段登记在途（从第一次读主键到最后一次写回），理由见 `engine.in_flight`。(R33)"""
    with engine.in_flight("绑定 bgm"):
        return await _bind_anime_bgm_inner(anime_id, bgm_id, report=report)


async def _bind_anime_bgm_inner(anime_id: int, bgm_id: int, report: dict | None = None) -> bool:
    """把某番手动绑定到指定 bgm subject id：取元数据覆盖 + 身份合并。返回是否成功。

    自动匹配失败（罗马音/冷门名搜不到）时的人工兜底：用户给准确的 bgm id，直接取权威元数据。
    """
    info = await enrich.fetch_by_id(bgm_id)
    if not info:
        return False
    with get_session() as s:
        a = s.get(Anime, anime_id)
        if a is None:
            return False
        a.confirmed = False  # 绑定后进『待确认』，等人工确认下载
        a.confirm_reason = "bind"
        # 【显式绑定要能真的纠正名字与季度】原本是 keep_path=_has_handled_torrents(...)，理由写的是
        # "有已下集才保留，避免散目录"。但那个判据太宽：番一旦下过任何一集（连 deleted 都算）就再也
        # 改不动番名/季度，只有 bangumi_id 被换成新番的——身份与名字/目录长期互相矛盾，而这是【全项目
        # 唯一的人工纠名入口】。
        # 现在只对【真的搬不动】的情形冻结：本函数的两个调用点（详情页『绑定 bgm』、列表页待识别的
        # 『绑定』）成功后都会调 maybe_relocate_anime 把已下的集搬到新目录，散目录本该由它兜住——
        # 唯独【已归档】的行搬不了（不在 qB，relocate 显式排除），那种情况改名就是制造无法补救的散目录。
        # 自动路径 enrich_anime 的冻结保持原样（那是后台自作主张，更不该动目录）。
        # 【冻结这件事要能传出去】(R22) 有"盘上有文件但已归档"的版本时，keep_path 会把
        # display_name / jp_name / quarter 全冻住 —— 冻结本身是对的（已归档的行不在 qB，
        # relocate 移不动它们，改名就是制造程序侧补救不了的散目录），
        # 但整条链没有任何一处把这件事告诉用户：页面无条件弹绿色的『已绑定并识别 ✓』，
        # 而紧接着的 relocate 因为路径压根没变直接 return，连"有 N 个版本已归档"那句都到不了。
        # 用户明明是来纠正认错的片名的，绑定报成功，片名却还是错的。
        _frozen = engine.has_unmovable_files(s, AnimeTorrent, AnimeTorrent.anime_id, anime_id)
        if report is not None:
            report["frozen"] = _frozen
        _apply_bgm(a, info, keep_path=_frozen)
        s.add(a)
        s.commit()
        # 身份守卫：该 bgm_id 已被别的番占用 → 合并过来，杜绝一部番裂成两条
        for other in list(s.exec(select(Anime).where(
                Anime.bangumi_id == bgm_id, Anime.id != a.id))):
            _merge_anime(s, other.id, a.id)
        # 显式绑定以用户意图为准：若并入的旧番曾被忽略、致 keeper 继承了 rejected，纠回『待确认』，
        # 别让"用户主动绑定识别"的番静默掉进已忽略、从此停更。
        a = s.get(Anime, a.id)
        if a is not None and a.rejected:
            a.rejected, a.confirmed = False, False
            s.add(a)
            s.commit()
    return True


async def reenrich_scope(seasons: int | None = None) -> int:
    """按季度范围重新识别。**整轮持 `_enrich_lock`** —— 它是第五条跨 await 持业务库主键的线，
    `engine.maintenance_blockers()` 靠这把锁看见它（理由写在 `_enrich_lock` 处）。

    锁加在这一层而不是两个调用方（后台协程 + 页面按钮）：调用方漏拿一个，
    闸就有一个盲区，而那正是本项目第①号形状。
    """
    async with _enrich_lock:
        return await _reenrich_scope_inner(seasons)


async def _reenrich_scope_inner(seasons: int | None = None) -> int:
    """按季度范围重新识别（bgm）：seasons=1 当季 / 2 近半年 / 4 近1年 / None 全部。返回命中数。
    当季＝此刻在播的那一季（airing_quarter）；换季的月份里已经收到的下一季新番（归档规则算出的那一季）也一起刷。

    【它做两件事，但都不改已有的绑定】
      · 已经绑上 bgm 的 → 只按 subject id 刷元数据（封面/评分/总集数/放送日/简介）。
      · 还没绑上的     → 照常尝试识别一次。
    也就是说这个按钮【不会】把一部已经绑对的番改绑到别处，也就不会触发身份守卫的合并删行。
    理由与实测数字见 enrich_anime 的 docstring（真库：已有绑定 98% 对，重跑一遍错 4.3%）。
    要改某一部的绑定，去它的详情页——那里是对着一部番说"我要你重算"，并且有绑定回显。
    """
    quarters = None
    if seasons:
        now = datetime.now()
        quarters, q = {quarter_of(now)}, airing_quarter(now)
        for _ in range(seasons):
            quarters.add(q)
            q = engine.prev_quarter(q)
    with get_session() as s:
        # 跳过已忽略的番：批量重识别不该 reenrich 忽略番——加这条过滤时，它拿到 bgm_id 会触发身份合并、
        # union-active 会把『已忽略』静默复活成『追番中』（E-18 起识别路径只报不合，不再走到合并）。
        # 要刷新某忽略番元数据可进其详情页单独点『重新识别』。
        base = select(Anime.id).where(Anime.rejected.is_not(True))
        if quarters is None:
            ids = list(s.exec(base))
        else:
            ids = list(s.exec(base.where(Anime.quarter.in_(quarters))))
    hit_ids = set()
    for aid in ids:
        try:
            # freeze_empty_path：本入口是【批量】的，页面上不问"要不要搬迁"（几十部番逐个弹框
            # 不现实），所以它与后台 retry_unmatched 同类——不能让它改已下番的归档目录。
            # keep_binding=True：已绑上的只刷元数据、不重新匹配（理由见 enrich_anime 的 docstring）。
            # 没绑上的照常尝试识别——这个入口的另一半用途就是"把之前没认出来的再试试"。
            # judge_finish=False：下齐判定等整批刷完统一判一次（r37 #17），别一部一判。
            if await manual_enrich(aid, freeze_empty_path=True, keep_binding=True, judge_finish=False):
                hit_ids.add(aid)
        except Exception as e:
            log.warning("重新识别失败 anime=%s: %s", aid, e)
    if hit_ids:
        try:
            await sweep_finished(hit_ids)
        except Exception:
            log.exception("批量重新识别后判已下齐失败（不影响识别结果，等下一轮巡检）")
    log.info("重新识别（范围=%s）完成：%d/%d 命中", seasons or "全部", len(hit_ids), len(ids))
    return len(hit_ids)


async def manual_enrich(anime_id: int, freeze_empty_path: bool = False,
                        keep_binding: bool = False, judge_finish: bool = True) -> bool:
    """页面入口：整段登记在途（从第一次读主键到最后一次写回），理由见 `engine.in_flight`。(R33)"""
    with engine.in_flight("重新识别"):
        return await _manual_enrich_inner(anime_id, freeze_empty_path=freeze_empty_path,
                                          keep_binding=keep_binding, judge_finish=judge_finish)


async def _manual_enrich_inner(anime_id: int, freeze_empty_path: bool = False,
                               keep_binding: bool = False, judge_finish: bool = True) -> bool:
    """**人工触发的一次重新识别**——所有『重试识别 / 重新识别』按钮都该走这里。

    比 enrich_anime 多做一件事：清零 enrich_tries。这一步不是可选的：
    后台重试池的闸是 `enrich_tries < REENRICH_MAX_TRIES`，一部试满 5 次的番已经掉出池子，
    用户点了『重试识别』若不清零，它就只是【当场试一次】，此后只有来了新集号才会再自动试一次——
    而用户的本意恰恰是"我看它一直没识别出来，帮它再试试"。

    【为什么要有这个函数】三个入口曾各写各的：详情页清、『待识别』tab 不清、批量重识别清。
    同一个按钮名在两个页面上行为不同，而差别只有在几小时后"它怎么还没识别出来"时才显形。
    """
    reset_enrich_tries(anime_id)
    ok = await enrich_anime(anime_id, freeze_empty_path=freeze_empty_path,
                            keep_binding=keep_binding)
    if ok and judge_finish:
        # 【识别完立刻对这一部判一次完结】bgm 改了总集数（如 12→11）时，_apply_bgm 只会【撤销】旧的完结标记，
        # 补判要等 3 小时一轮的巡检——用户刚点完『重新识别』，看到的是集都下齐了却没有『已完结』。
        # 只判这一部、不扫全库；判不出来或出错都不影响识别本身的结果，巡检周期照常兜底。
        try:
            await sweep_finished({anime_id})
        except Exception:
            log.exception("重新识别后判已下齐失败（不影响识别结果，等下一轮巡检）：anime=%s", anime_id)
    return ok


_RETRY_NAMES_KEY = "_UNMATCHED_RETRY_R38"


def retry_unmatched_once_after_upgrade() -> int:
    """升级后只做一次：把『待识别、自动重试次数已用完』的番的次数清零，让后台用新的搜索名再试一遍。(r38)
    重新识别现在会把种子标题里的罗马音/原名一起拿去搜（见 enrich_anime），以前试满 5 次没认出来的番
    （真库 #166 赤河恋影）多半一试就中。认出来之后照后台重试的规矩走（见 _promote_after_retry）：绑定看着不对的不会自动升追番。"""
    if _backfilled(_RETRY_NAMES_KEY):
        return 0
    n = 0
    with get_session() as s:
        for a in s.exec(select(Anime).where(Anime.bangumi_id.is_(None), Anime.rejected.is_not(True),
                                            Anime.enrich_tries >= max(1, config.REENRICH_MAX_TRIES))):
            a.enrich_tries = 0
            s.add(a)
            n += 1
        s.commit()
    _mark_backfilled(_RETRY_NAMES_KEY)
    if n:
        log.info("待识别：%d 部试满次数的番重新排进后台重试（搜索名补上了种子标题里的罗马音/原名）", n)
    return n


def reset_enrich_tries(anime_id: int) -> None:
    """清零某番的 bgm 后台重试计数（manual_enrich 调用；单独用请三思，见那里的说明）。"""
    with get_session() as s:
        a = s.get(Anime, anime_id)
        if a is not None and a.enrich_tries:
            a.enrich_tries = 0
            s.add(a)
            s.commit()


async def retry_unmatched() -> int:
    """延迟重识别。**整轮持 `_enrich_lock`** —— 它是第五条跨 await 持业务库主键的线，
    `engine.maintenance_blockers()` 靠这把锁看见它（理由写在 `_enrich_lock` 处）。

    锁加在这一层而不是两个调用方（后台协程 + 页面按钮）：调用方漏拿一个，
    闸就有一个盲区，而那正是本项目第①号形状。
    """
    async with _enrich_lock:
        return await _retry_unmatched_inner()


async def _retry_unmatched_inner() -> int:
    """后台延迟重试(指数退避)：对『待识别』(bangumi_id 空、未拒) 且未满次数上限的番，按『失败等待翻倍』重跑 bgm。

    每番下次到点 = max(上次尝试, 建番时) + min(BASE * 2^已试次数, MAX)；到点才试。每试记 enrich_tries += 1、
    刷新 last_enrich_at，满 REENRICH_MAX_TRIES 就停；之后每来一个新集号放回一次（见 _rearm_enrich_on_new_episode），
    手动重识别清零重来。enrich_anime 绕开
    alias 短路、真查 bgm；命中即落 bgm_id → 从『待识别』升『待确认』，auto 源建的再按自动升确认的同一组条件
    当场转『订阅中』（见 _promote_after_retry）。返回命中数。
    """
    cap = max(1, config.REENRICH_MAX_TRIES)
    base = max(1, config.REENRICH_RETRY_BASE) * 60          # 配置单位=分钟 → 秒
    maxd = max(base, config.REENRICH_RETRY_MAX * 60)
    now = datetime.now()
    due: list[int] = []
    with get_session() as s:
        for a in s.exec(select(Anime).where(
                Anime.bangumi_id.is_(None), Anime.rejected.is_not(True),
                Anime.enrich_tries < cap).order_by(Anime.enrich_tries)):
            delay = min(base * (2 ** (a.enrich_tries or 0)), maxd)  # 失败一次等待翻倍，封顶 MAX
            ref = a.last_enrich_at or a.created_at
            if (now - ref).total_seconds() >= delay:
                due.append(a.id)
                if len(due) >= 50:      # 单轮上限，防一次性狂打 bgm
                    break
    n = 0
    tried: list[int] = []
    reached = 0        # 本轮真正【问到了 bgm】的部数（问到了但没搜到也算）
    for aid in due:
        with get_session() as s:
            a = s.get(Anime, aid)
            # 名单是轮首定的，前面每一部都可能等上 120 秒：轮到它时人可能已经绑定 / 重新识别 / 忽略了它。
            # 不在池子里了就别碰——按名字重识别会盖掉人工绑定，人点出来的结果也会被下面当成后台命中升走。
            if a is None or a.bangumi_id is not None or a.rejected:
                continue
            a.enrich_tries = (a.enrich_tries or 0) + 1
            a.last_enrich_at = datetime.now()
            s.add(a)
            s.commit()
            tried.append(aid)
        before = enrich.net_failures()
        try:
            # freeze_empty_path：后台重试没有 UI、不会 relocate，绝不能改已下番的归档目录
            rep: dict = {}
            if await enrich_anime(aid, freeze_empty_path=True, report=rep):
                n += 1
                # 只升自己这次落的：await 期间人点『重新识别』先落了 bgm 时，enrich_anime 让路但仍返回真
                if rep.get("applied"):
                    _promote_after_retry(aid)
        except Exception as e:
            log.warning("延迟重识别失败 anime=%s: %s", aid, e)
        if enrich.net_failures() == before:
            reached += 1     # 这一部的请求都发出去也收到了回应，只是没搜到
    # 【bgm 整体不可达时把这一轮的次数退回去】退避阶梯一共只有 REENRICH_MAX_TRIES 次、
    # 总跨度约 15 小时——正好能被 bgm 的一次限流窗口或一次机房故障吃光，之后这批番就永久停在
    # 『待识别』，只能人工一部部救。而"根本没问成"与"问了但搜不到"在信息量上完全不同。
    #
    # 【判据必须是"一部都没问成"，不能是"一部都没命中"】候选池里常驻的恰恰是 bgm 搜不到的番，
    # "没命中"是【稳态】而不是故障——按那个判据退款等于把退避阶梯整个废掉：
    # enrich_tries 永远回到 0、每个检查节拍都重打一遍 bgm，REENRICH_MAX_TRIES 永不兑现。
    # 所以看的是连接层失败计数（services.enrich.net_failures）：只有【每一部都没问成】才退。
    consumed = len(tried)
    if consumed >= 3 and reached == 0:
        with get_session() as s:
            for aid in tried:
                a = s.get(Anime, aid)
                if a is not None and a.enrich_tries:
                    a.enrich_tries -= 1
                    s.add(a)
            s.commit()
        log.warning("延迟重识别：%d 部到点却一部都没问成 bgm（连接层全失败），本轮不消耗重试次数", consumed)
    if due:
        log.info("延迟重识别：%d 到点，命中 %d", len(due), n)
    return n


def _promote_after_retry(anime_id: int) -> None:
    """后台重试识别出 bgm 之后：auto 源建的番（confirm_reason == "unmatched"）按 _auto_promote 的同一组条件转追番。

    不这样做，命中后番停在『待确认』，要等同一个 auto 源再来一条新种子才升——周更番的第 1 集因此晚约一周。
    人工审核源建的（review）照策略要人点头，不升。
    只在后台这条路做：人点的『重新识别』『绑定 bgm』界面明说"回到待确认，去点确认下载"，照那句话办。
    比 _auto_promote 多三道闸，都是"此刻证据不够、交给人"：
      · 另一条番占着同一个 bgm：enrich_anime 在这种情形只报不合（合并会删记录），两条都会继续收种子；
        这时再自动开下，同一部番可能两边各下一份、归档到两个目录。这道闸只管重试这一刻——
        process_item 那条升确认没有它，下一条 auto 源种子进来仍会按 _auto_promote 升。
      · 绑到只有 1 集的条目：binding_looks_wrong 要库里有第二个正集号才看得出"单集条目收了多集"，
        周更番被重试认出来时多半只有第 1 集，同名的特别篇 / 先行版 / OVA 在这一刻验不出来；
        升了之后第 1 集一下完就判『已下齐』。等第 2 集进来由 process_item 那条判。
        像剧场版的照样交给 _auto_promote，把原因改成 movie。
      · 一条种子都没有：没有集号、发布时间、hash 可校验，是最容易认错的一类。"""
    with get_session() as s:
        a = s.get(Anime, anime_id)
        if a is None or a.bangumi_id is None or a.confirmed or a.confirm_reason != "unmatched":
            return
        if s.exec(select(Anime.id).where(Anime.bangumi_id == a.bangumi_id,
                                         Anime.id != a.id)).first() is not None:
            return
        if a.total_episodes == 1 and not _movie_like(s, a):
            return
        if s.exec(select(AnimeTorrent.id).where(AnimeTorrent.anime_id == a.id)).first() is None:
            return
        _auto_promote(s, a)
        if a.confirmed:
            log.info("延迟重识别认出了 %s（bgm %s），自动源发现的番，转『订阅中』开始自动下", display_of(a), a.bangumi_id)


def _download_candidates(rows: list, pref: str | None = None, have_eps: set | None = None,
                         amb: tuple | None = None) -> list[list]:
    """从一部番的待下种子里挑要下的：按集号分组，每集给出一串【按该先试哪个排好序】的候选。
    have_eps 里的集（已在下/已下）跳过。只挑【正集】，理由见 auto_downloadable_ep。
    amb=ambiguous_range(番)：歧义段按 (集号,源) 分组与去重，与 flush 同口径（见 dedup_key）。
    调用方传进来的 have_eps 必须用同一个键算，否则两侧对不上。

    【返回的是候选列表的列表，不是"每集一条"】。早先每集只返回优先级最高的那一条，于是同集
    的最高优先级种子一旦是坏的（源下架/磁链失效），补下每次都挑它、每次都失败，健康的兄弟永远
    轮不到，该集永久停滞。执行侧（补下）按这个顺序逐条试到成功为止；标注侧（计划/徽标）取 [0]。
    排序里已把"失败过的往后排"压在最前（见 engine.pick_order 的 prefer_fresh）。

    【三条路径现在同口径】标注(计划) / 补下 / 后台 flush 都用同一套 prefer_fresh 排序。
    以前不是：_PLAN_COLS 的列投影里没有 retry_count，于是 prefer_fresh 的第二个键在标注侧
    恒为 0、退化成两键，而补下侧是四键——同一集，详情页标『将下载』的那条与点补下真正去试的
    那条可以不是同一条。D-08 把 retry_count 补进投影、并让 flush 也开 prefer_fresh，
    【两半必须一起做】：只补列不改 flush，就变成标注与后台自动下载分家，那才是真的回归。
    """
    have = have_eps or set()
    by_ep: dict = {}
    for t in rows:
        if not auto_downloadable_ep(t.episode):
            continue
        # 『不属于本季』的行（E-77 C）不是本季的候选：补下 / 计划 / 锁源缺集『只补这几集』都不挑它。
        # getattr：真实调用方喂的是整行 ORM 或 _PLAN_COLS 投影（都带这一列）；兜底只给只造了几列的用例替身
        # （同 engine.pick_order 对 retry_count 的写法）。漏了也只是标注偏一条，交付里的非 force 总闸照样挡下。
        if getattr(t, "foreign_season", False):
            continue
        k = dedup_key(amb, 0, t.episode, t.source)[1:]   # 单番内不必带 anime_id
        if k in have:
            continue
        by_ep.setdefault(k, []).append(t)
    return [engine.pick_order(ts, pref, prefer_fresh=True) for ts in by_ep.values()]


async def download_pending_for_anime(anime_id: int) -> int:
    """页面入口：整段登记在途，理由见 `engine.in_flight`。(R33 对抗审计补：出 await 前读的种子 id，出 await 后逐个交给交付)"""
    with engine.in_flight("补下该番"):
        return await _download_pending_for_anime_inner(anime_id)


async def _download_pending_for_anime_inner(anime_id: int) -> int:
    """把某番剧下 status=pending/error 的种子补下（人工确认后放行）。返回触发的下载数。

    加番剧级授权闸门：只对『已确认且未拒绝』的番补下。
    只补【正集】、每集一份（见 _download_candidates / auto_downloadable_ep）：特别篇与未知集要人工
    对准那一条点『下载』，这个批量按钮不碰它们。
    """
    with get_session() as s:
        a = s.get(Anime, anime_id)
        if not is_subscribed(a):
            return 0
        pref, kw = a.pref_source, a.pref_keyword
        all_rows = list(s.exec(select(AnimeTorrent).where(AnimeTorrent.anime_id == anime_id)))
    amb = ambiguous_range(a)     # 歧义段按 (集号,源) 去重，与 flush 同口径（见 dedup_key）
    have_eps = {dedup_key(amb, 0, t.episode, t.source)[1:] for t in all_rows
                if _covered(t)}  # 已有一份(含 downloading/stalled)或该集已删(E-73)；只删了重复份的不算
    pending = [t for t in all_rows if t.status in DOWNLOADABLE_STATUSES]
    if pref:  # 锁定源：只补锁定组的待下集（停更满 N 天的兜底另走 deliver_lock_fallback，E-74）
        pending = [t for t in pending if pref == (t.source or "")]
    if kw:     # 版本关键词：再过滤到命中该版本的（繁日/简日/画质…；硬锁、不兜底）
        pending = [t for t in pending if _kw_match(kw, t.raw_title)]
    if not await qb_precheck():   # 与 flush 同款预检，理由见 qb_precheck
        return 0
    n = 0
    for cands in _download_candidates(pending, pref, have_eps, amb):
        for t in cands:          # 逐条试到成功为止：最高优先级那份坏了还有同集的其它源兜底
            ok = await download_anime_torrent(t.id)
            if ok:
                n += 1
                break
            if ok is None:
                return n         # 系统性失败（qB 掉线/路径配错）：当场收手。
                                 # 换个 hash 再试只会两份都进 qB，或把该集候选全烧成 error。
    return n


# 算下载计划只用得到这几列，故用【列投影】而不是取整行 ORM 对象。
# 仪表盘每刷新一次就要为【全部已确认番】算一遍计划：取整行会把整张种子表实例化成 SQLModel 对象，
# 实测 9700 条种子时光 ORM 装配就吃掉 150ms（13 条 SQL 本身只要 7ms），而对象里除这几列外一个都用不到。
# Row 支持属性访问，所以 _download_candidates / pick_order 里仍旧是 t.episode、t.priority 这样用，无需改动。
# 【下游要用新字段时，必须同步加到这里】——漏了会在运行时抛 AttributeError。
# ep_dropped(E-73)：download_plan 用 _covered 判"该集已删"要它。
# foreign_season(E-77 C)：_covered 与 _download_candidates 都读它（不属于本季的不占位、也不当候选）。
_PLAN_COLS = (AnimeTorrent.id, AnimeTorrent.anime_id, AnimeTorrent.status, AnimeTorrent.episode,
              AnimeTorrent.source, AnimeTorrent.raw_title, AnimeTorrent.priority,
              AnimeTorrent.created_at, AnimeTorrent.retry_count, AnimeTorrent.retry_at,
              AnimeTorrent.ep_dropped, AnimeTorrent.foreign_season)


def _retry_ready(t, now) -> bool:
    """这条 pending 现在【到点】了吗——退避排队中的不算候选。

    **flush 与标注侧必须用同一个判据**，否则同一集里"两条都失败重试过、退避时间不同"时
    （_retry 同时写 status=pending 与 retry_at，所以 pending 且 retry_count>0 必然带 retry_at），
    详情页/新入库把 A 标『将下载』而后台实际下 B ——正是 _download_candidates 的 docstring
    声称已经消灭的那种失效形状。
    补下口径（for_backfill）【刻意不用】它：人工点补下不受退避约束，与 download_pending_for_anime 一致。
    """
    at = getattr(t, "retry_at", None)
    return at is None or at <= now


def _plan_statuses(for_backfill: bool) -> tuple:
    """算计划时【真正会被用到】的状态：候选（待下/含失败）+ 有着落（已有一份 / 该集已删，用来跳过该集）。
    deleted 要取回来（E-73）：其中 ep_dropped 的那些让该集"有着落"，由 _covered 在内存里分辨。
    其余状态（skipped/excluded、非补下口径下的 error）取回来也是当场丢掉，
    不如在 SQL 里就滤掉——库里积压的 skipped 往往比在下的还多。与下面 download_plan 在内存里的筛选（候选状态 / _covered）完全等价。"""
    return tuple(set(DOWNLOADABLE_STATUSES if for_backfill else ("pending",)) | set(HAVE_STATUSES) | {"deleted"})


def download_plan(anime_id: int, for_backfill: bool = False) -> set[int]:
    """这部番会被挑中下载的种子 id 集合，只算不下。供详情页/仪表盘标注。

    【两种口径，别混用】——混用正是过去把『将下载』标到不会下的那条上的原因：
    · for_backfill=False（默认）＝『后台自动会下哪条』：候选只含 pending，与
      flush_ready_downloads 一致（它有意不自动重试 error，见那里注释）。若把 error 也算候选，
      高优先级的 error 会顶掉同集真正会被自动下的 pending，页面标注就与实际相反。
    · for_backfill=True ＝『点补下会挑哪条』：候选含 pending+error（补下确实重试失败的），
      只用于给 error 行判『失败·可补下』还是『失败』。

    两者走同一套挑选（锁定源/版本关键词过滤 + 跳过已有一份的集 + 只算正集、每集一份）。
    """
    with get_session() as s:
        a = s.get(Anime, anime_id)
        # 已忽略(rejected)的番一条都不会被下——执行侧(flush / 补下)都要求
        # `confirmed and not rejected`。这里若只看 confirmed，就会把它的待下标成
        # 『将下载』而实际点下载返回 0 集（页面撒谎）。
        if a is None or a.rejected or not is_subscribed_row(a):
            return set()
        pref, kw = a.pref_source, a.pref_keyword
        all_rows = list(s.exec(select(*_PLAN_COLS).where(
            AnimeTorrent.anime_id == anime_id,
            AnimeTorrent.status.in_(_plan_statuses(for_backfill)))))
    amb = ambiguous_range(a)     # 同 download_pending_for_anime：标注口径必须与执行口径一致
    have_eps = {dedup_key(amb, 0, t.episode, t.source)[1:] for t in all_rows
                if _covered(t)}  # 已有一份(含 downloading/stalled)或该集已删(E-73)；只删了重复份的不算
    _now = datetime.now()
    pending = [t for t in all_rows
               if t.status in (DOWNLOADABLE_STATUSES if for_backfill else ("pending",))
               and (for_backfill or _retry_ready(t, _now))]   # 与 flush 同口径，见 _retry_ready
    if pref:
        pending = [t for t in pending if pref == (t.source or "")]
    if kw:
        pending = [t for t in pending if _kw_match(kw, t.raw_title)]
    return {c[0].id for c in _download_candidates(pending, pref, have_eps, amb)}


def download_plans_for_ids(anime_ids) -> tuple[set[int], set[int]]:
    """一次算出【两种口径】的计划：(自动会下的, 补下会挑的)。

    页面上这两个集合恒是成对使用的（pending 行看前者、error 行看后者），
    而它们只差"候选里含不含 error"——分别调两次 download_plan_for_ids 会把
    番元数据、种子行、"已有一份"的键全部重算一遍。合成一次就省掉一半。
    """
    both = _plans_for_ids(anime_ids, (False, True))
    return both[False], both[True]


def download_plan_for_ids(anime_ids, for_backfill: bool = False) -> set[int]:
    """批量版 download_plan（口径同上：默认只算 pending＝后台自动会下的，for_backfill 才含 error）。
    给定一组番 id，返回它们会被挑中的种子 id 并集（供新入库一次性标将下载/备用）。
    与 download_all_pending 同一挑选口径（锁定源过滤 + 跳过已下/在下集 + 只算正集、每集一份），只算不下。
    把逐番 N 次查询压成【3 次】：番元数据一条、候选种子一条、"已有一份"的去重键一条
    （后两条【刻意分开】，理由见 _plans_for_ids 里的注释）。等价于对每个 id 调 download_plan 求并。"""
    return _plans_for_ids(anime_ids, (for_backfill,))[for_backfill]


def _plans_for_ids(anime_ids, modes: tuple) -> dict:
    """download_plan_for_ids / download_plans_for_ids 的共同实现：一次取数，算出 modes 里每种口径的计划。
    modes 是一串 for_backfill 取值（(False,) / (True,) / (False, True)）。返回 {for_backfill: 计划集合}。"""
    empty = {m: set() for m in modes}
    ids = {i for i in anime_ids if i}
    if not ids:
        return empty
    with get_session() as s:
        animes = list(s.exec(select(Anime).where(  # 排除已忽略/已完结停订：与执行侧同判据，见 download_plan
            Anime.id.in_(ids), Anime.rejected.is_not(True), *_finished_where())))
        pref_map = {a.id: a.pref_source for a in animes}
        kw_map = {a.id: a.pref_keyword for a in animes}
        amb_map = {a.id: ambiguous_range(a) for a in animes}   # 歧义段口径，与逐番版一致
        ids = set(pref_map)      # 只保留过滤后仍在的番——否则被排除的番，其种子仍会被下面计划进去
        if not ids:
            return empty
        # 【两条查询，不是一条】候选半边要 _PLAN_COLS 的全部列（要排序、要过滤、要拿 id），
        # 而"已有一份"半边只用来算去重键，只需要 3 列 —— 而它恰恰是数据量的大头：
        # sent 是只增不减的终态，跑一年的库里它比 pending 多一两个数量级。
        # 一条查询把两边一起取回来，等于每次刷新仪表盘都把整张种子历史用 _PLAN_COLS 的全部列实例化进内存。
        # 实测 18000 行库：合并取回 174ms，拆开 + distinct 后 115ms。
        # 【不要试图把 have 判据下推成 NOT EXISTS】原注释写着"还能再降到个位数（留作下一步）"，
        # 实测【比现状慢】：24.8ms → 35.4ms（20k 种子库，且已额外建了理想覆盖索引并确认走了它）。
        # 留着那句话会诱导下一轮做一次负优化。
        # 取所有口径用到的候选状态的并集，各口径再在内存里按自己的判据筛。
        cand_statuses = tuple(set().union(*(
            set(DOWNLOADABLE_STATUSES if m else ("pending",)) for m in modes)))
        rows = list(s.exec(select(*_PLAN_COLS).where(
            AnimeTorrent.anime_id.in_(ids), AnimeTorrent.status.in_(cand_statuses))))
        have_rows = list(s.exec(select(
            AnimeTorrent.anime_id, AnimeTorrent.episode, AnimeTorrent.source).where(
            AnimeTorrent.anime_id.in_(ids),
            _COVERED_SQL).distinct()))
    _plan_now = datetime.now()
    by_anime: dict = {}
    have_by_anime: dict = {}
    for t in rows:
        by_anime.setdefault(t.anime_id, []).append(t)
    for aid_, ep_, src_ in have_rows:     # 已有一份(含 downloading/stalled)或该集已删(E-73)；只删了重复份的不算
        have_by_anime.setdefault(aid_, set()).add(dedup_key(amb_map.get(aid_), 0, ep_, src_)[1:])
    out = {m: set() for m in modes}
    for aid, all_cands in by_anime.items():
        lock, kw = pref_map.get(aid), kw_map.get(aid)
        if lock:
            all_cands = [t for t in all_cands if lock == (t.source or "")]
        if kw:
            all_cands = [t for t in all_cands if _kw_match(kw, t.raw_title)]
        for m in modes:
            keep = DOWNLOADABLE_STATUSES if m else ("pending",)
            cands = [t for t in all_cands
                     if t.status in keep and (m or _retry_ready(t, _plan_now))]  # 见 _retry_ready
            out[m] |= {c[0].id for c in _download_candidates(cands, lock, have_by_anime.get(aid),
                                                             amb_map.get(aid))}
    return out


def pending_breakdown() -> dict:
    """把『待下』(pending)拆成 将下载/备用/待确认/未知集/特别篇，供仪表盘种子状态区看清那一大坨到底是什么。
    · 未知集 = 集号没解析出来(-2)、又不是单部作品——需人工补集号或排除。【最先判】不论番确不确认，
              与 unknown_episode_rows（点开的列表）同口径，卡片数=列表条数。
    · 特别篇 = 特别篇(-1) 与 单部作品名下的 -2（判据见 engine.is_special_ep）——同样后台不自动下，
              但不用处理（要就到详情页对准那一条点『下载』），所以与未知集分开，只作提示、不进待办。
              两类都【最先判】：否则会掉进『备用项』，而那张卡的说明是『同集已有更优版本』，纯属误导。
    · 将下载 = 已确认番·本集首选（download_plan 会挑中，会自动下；只有正集会被标）
    · 备用   = 已确认番·同集已有更优版本，或该集已人工删除（E-73，不会自动下），或标了『不属于本季』（E-77 C，
              不会自动下）
    · 已忽略番 = 番已忽略（rejected）或已不存在（孤儿）的残留：以前归『备用项』，真库占了那一档的约四分之一，
              而那张卡说的是"同集已有更优版本"，对它们不成立
    · 待确认 = 番还没确认（要点确认才下）；集号 -2 的已归入『未知』，不重复计
    · 已下齐·停订 = 番已按 bgm 总集数下齐且开了停订（不会自动下）——【必须单列】，否则它们会掉进『备用项』，
              而那张卡的说明是"同集已有更优版本"，纯属误导。
    · 锁源缺集 = 已确认番锁了下载源，这条来自别的组、集号在锁定源最大集号之后、这一集一份都没下过 ——
              不是"有更优版本"，而是被锁挡住、一份都不会下（r37 #2：碧蓝航线 6~12 集以前就叫『备用项』）。
              也收被版本关键词挡住的集（keyword_blocked_episodes，锁了源时只算锁定组的行）：同样一份都不会下。
    八者之和 = 待下总数。复用批量 download_plan_for_ids，仅几条查询、只在仪表盘打开时算。"""
    with get_session() as s:
        conf = {aid: (c, fin, lock) for aid, c, fin, lock in s.exec(
            select(Anime.id, Anime.confirmed, Anime.finished_at, Anime.pref_source)
            .where(Anime.rejected.is_not(True)))}
        pend = list(s.exec(select(AnimeTorrent.id, AnimeTorrent.anime_id, AnimeTorrent.episode,
                                  AnimeTorrent.source, AnimeTorrent.foreign_season).where(
            AnimeTorrent.status == "pending")))
        locked_ids = {aid for aid, (c, _, lock) in conf.items() if c and lock}
        # 锁定组的『不属于本季』行（E-77 C）不算它发过的集，与 locked_out_episodes / locked_out_torrent_ids 同口径
        lrows = list(s.exec(select(AnimeTorrent.anime_id, AnimeTorrent.episode, AnimeTorrent.source,
                                   AnimeTorrent.status, AnimeTorrent.ep_dropped, AnimeTorrent.foreign_season).where(
            AnimeTorrent.anime_id.in_(locked_ids), AnimeTorrent.episode >= 1,
            AnimeTorrent.foreign_season == False))) if locked_ids else []   # noqa: E712
        kw_animes = list(s.exec(select(Anime).options(_NO_SUMMARY).where(
            *subscribed_where(), Anime.pref_keyword.is_not(None), Anime.pref_keyword != "")))
    kwb = keyword_blocked_episodes(kw_animes)
    folds = _season_folds(locked_ids)
    lock_eps: dict = {}
    have: dict = {}
    for r in lrows:
        ep = _fold_ep(r.episode, folds.get(r.anime_id))
        if (r.source or "") == conf[r.anime_id][2]:
            lock_eps.setdefault(r.anime_id, set()).add(ep)
        if _covered(r):          # 含"该集已删"（E-73）：用户删掉的集不算锁源缺集，落『备用项』
            have.setdefault(r.anime_id, set()).add(ep)
    lock_max = {aid: max(v) for aid, v in lock_eps.items()}
    plan = download_plan_for_ids({aid for aid, (c, _, _) in conf.items() if c})
    sw = single_work_ids()
    will = backup = unconfirmed = unknown = special = finished = locked = ignored = 0
    unsub = config.ANIME_FINISH_UNSUB
    for tid, aid, ep, src, foreign in pend:
        row = conf.get(aid)
        c = row[0] if row else None
        if not auto_downloadable_ep(ep):   # 特别篇/未知集最先判：不论番确不确认，后台都不自动下。
            if engine.is_special_ep(ep, aid in sw):
                special += 1
            else:                # 与点开的列表(unknown_episode_rows)同一个判据，卡片数=列表条数。
                unknown += 1
        elif row is None:        # 番已拒绝/孤儿 → 不会自动下
            ignored += 1
        elif not c:              # 番未确认
            unconfirmed += 1
        elif unsub and row[1] is not None:   # 已完结且开了停订
            finished += 1
        elif tid in plan:        # 已确认·本集首选（只有正集进得了 plan）
            will += 1
        elif ((row[2] and not foreign and (src or "") != row[2]
               and _lock_blocks(_fold_ep(ep, folds.get(aid)), lock_eps.get(aid, set()), lock_max.get(aid, 0))
               and _fold_ep(ep, folds.get(aid)) not in have.get(aid, ()))
              or (not foreign and ep in kwb.get(aid, ()) and (not row[2] or (src or "") == row[2]))):
            locked += 1          # 已确认·被锁定源 / 版本关键词挡住、这一集一份都没有（『不属于本季』的不算，落『备用项』）
        else:                    # 已确认·非首选（同集有更优）
            backup += 1
    return {"will": will, "backup": backup, "unconfirmed": unconfirmed,
            "unknown": unknown, "special": special, "finished": finished, "locked": locked,
            "ignored": ignored}


def ep_ranges(eps) -> str:
    """集号列表 → 『1、8～12』（连续的并成区间）。与 pages.layout.ep_ranges_text 同一写法，core 里要用。"""
    out, run = [], []
    for e in sorted(int(x) for x in eps):
        if run and e == run[-1] + 1:
            run.append(e)
            continue
        if run:
            out.append(str(run[0]) if len(run) == 1 else f"{run[0]}～{run[-1]}")
        run = [e]
    if run:
        out.append(str(run[0]) if len(run) == 1 else f"{run[0]}～{run[-1]}")
    return "、".join(out)


def gap_rows() -> list[dict]:
    """仪表盘『缺集』卡点开的列表：每部缺集的番一行（形状与 _torrent_rows 一致，raw 放说明），新季度在前。
    以前缺集只标在番剧卡片和详情页上，一部部点开才看得到 —— r37 那次的缺集清单是靠脚本算出来的。"""
    with get_session() as s:
        animes = list(s.exec(select(Anime).options(_NO_SUMMARY).where(
            Anime.confirmed == True, Anime.rejected.is_not(True))))   # noqa: E712
    gaps = episode_gaps(animes)
    rows = [{"id": a.id, "anime_id": a.id, "name": display_of(a), "cover": a.cover_url, "episode": None,
             "raw": f"缺第 {ep_ranges(gaps[a.id])} 集"
                    + (f"；锁定『{a.pref_source}』" if a.pref_source else "")
                    + f"；{engine.quarter_label(a.quarter)}",
             "quarter": a.quarter or ""}   # 番剧表顶部季度小结点开时按季度筛
            for a in animes if a.id in gaps]
    order = {a.id: quarter_sort_key(a.quarter or "") for a in animes}
    return sorted(rows, key=lambda r: order[r["anime_id"]], reverse=True)


def locked_out_rows() -> list[dict]:
    """仪表盘『锁源缺集』点开的列表：每部锁定源落后的番一行（形状与 _torrent_rows 一致，raw 放说明）。
    列的是 locked_out_candidates 有货的番（不看提醒的时间判据：这里回答的是"被锁挡住的有哪些"）。
    另外每部被版本关键词挡住的番也列一行（keyword_blocked_episodes，与卡片上的数同一判据）：卡片数里含这些行，
    点开却找不到是哪部番，这张卡就成了死胡同。"""
    with get_session() as s:
        animes = [a for a in s.exec(select(Anime).where(
            Anime.pref_source.is_not(None), Anime.pref_source != "",
            Anime.confirmed == True, Anime.rejected.is_not(True)))]   # noqa: E712
        kw_animes = list(s.exec(select(Anime).options(_NO_SUMMARY).where(
            *subscribed_where(), Anime.pref_keyword.is_not(None), Anime.pref_keyword != "")))
    out = []
    for a in animes:
        plan = locked_out_candidates(a.id)
        if not plan:
            continue
        eps = sorted(int(e) if float(e).is_integer() else e for e in plan)
        groups = sorted({t.source or "?" for ts in plan.values() for t in ts})
        out.append({"id": a.id, "anime_id": a.id, "name": display_of(a), "cover": a.cover_url, "episode": None,
                    "raw": f"锁定『{a.pref_source}』；{'、'.join(groups)} 有 {len(eps)} 集被挡住"
                           f"（第 {eps[0]}~{eps[-1]} 集之间）"})
    kwb = keyword_blocked_episodes(kw_animes)
    for a in kw_animes:
        if a.id in kwb:
            out.append({"id": a.id, "anime_id": a.id, "name": display_of(a), "cover": a.cover_url, "episode": None,
                        "raw": f"版本关键词『{a.pref_keyword}』；第 {ep_ranges(kwb[a.id])} 集有种子，但没有一条命中"})
    return out


def _torrent_rows(*where) -> list[dict]:
    """按条件取 TV 种子并解析番名，供 KPI 卡点开的列表弹窗（未知集/失败等）复用。"""
    with get_session() as s:
        ts = list(s.exec(select(AnimeTorrent).where(*where)
                         .order_by(AnimeTorrent.created_at.desc())))
        ids = {t.anime_id for t in ts if t.anime_id}
        names = ({a.id: (display_of(a), a.cover_url) for a in
                  s.exec(select(Anime).where(Anime.id.in_(ids)))} if ids else {})
    return [{
        "id": t.id,
        "anime_id": t.anime_id,
        "name": names.get(t.anime_id, ("",))[0] or (t.anime_title or "?"),
        "cover": names.get(t.anime_id, ("", None))[1],
        "episode": t.episode,
        "raw": t.raw_title or "",
        # 失败/异常清单要凭可见文字分清同一部番的两行（失败还是停滞、为什么）；fail_reason 入库前已脱敏
        "status": t.status,
        "fail_reason": t.fail_reason or "",
    } for t in ts]


def single_work_ids() -> set:
    """bgm 判为单部作品的番 id（判据见 engine.is_single_work）。全表百来行，整表扫一次、Python 里判，
    别在 SQL 里抄一份判据。"""
    with get_session() as s:
        return {aid for aid, p, n in s.exec(select(Anime.id, Anime.platform, Anime.total_episodes))
                if engine.is_single_work(p, n)}


def _neg_episode_rows(special: bool) -> list[dict]:
    """待下里后台不自动下的 -1/-2，按 engine.is_special_ep 分成『特别篇』(special=True) 与『未知集』两份。
    口径必须与 pending_breakdown 的 special/unknown 两个桶一致 —— 小计数 == 点开的列表条数的唯一依据。"""
    sw = single_work_ids()
    return [r for r in _torrent_rows(AnimeTorrent.status == "pending", AnimeTorrent.episode < 0)
            if engine.is_special_ep(r["episode"], r["anime_id"] in sw) == special]


def unknown_episode_rows() -> list[dict]:
    """真『未知集』：集号没解析出来、又不按特别篇算——KPI『未知集』点开手动处理。"""
    return _neg_episode_rows(special=False)


def special_episode_rows() -> list[dict]:
    """『特别篇』：特别篇(-1) 与单部作品名下的 -2——状态区『特别篇』小计点开，方便找到再手动下。"""
    return _neg_episode_rows(special=True)


def failed_rows() -> list[dict]:
    """status∈{error, stalled}（下载失败过 / 长期停滞的异常）的种子，供 KPI『失败』点开查看 / 进详情处理。"""
    return _torrent_rows(AnimeTorrent.status.in_(["error", "stalled"]))


def _terminal_torrent_rows(status: str) -> list[dict]:
    """某终态(deleted/excluded)的种子行（番名/集号/原名），供『已忽略』页底部折叠展示。"""
    with get_session() as s:
        ts = list(s.exec(select(AnimeTorrent).where(AnimeTorrent.status == status)
                         .order_by(AnimeTorrent.created_at.desc())))
        ids = {t.anime_id for t in ts if t.anime_id}
        names = ({a.id: display_of(a) for a in
                  s.exec(select(Anime).where(Anime.id.in_(ids)))} if ids else {})
    return [{"id": t.id, "anime_id": t.anime_id,
             "name": names.get(t.anime_id) or (t.anime_title or "?"),
             "episode": t.episode, "raw": t.raw_title or ""} for t in ts]


def deleted_torrent_rows() -> list[dict]:
    """已删除(deleted)的种子——『已删除种子』折叠 + 重新下载找回（deleted 是删文件的终态、不自动重下）。"""
    return _terminal_torrent_rows("deleted")


def excluded_torrent_rows() -> list[dict]:
    """已排除(excluded)的种子——『已排除种子』折叠 + 恢复放回待下（excluded 是主动排除的待下终态）。"""
    return _terminal_torrent_rows("excluded")


def set_torrent_episode(torrent_id: int, episode: float) -> bool:
    """手动改一条种子的集号——把 -2 未知集 / 误判集号救回正常集，让它进正常下载+去重流程。
    只动未下载的(pending/error)；改完仍是待下，由 flush / 补下本番按新集号处理。返回是否改了。
    【真改了值才打 episode_manual】(r39 I10) 打了标，集号展开/回折和截断修复就永远跳过这一行。
    改集号对话框默认填的是当前值，用户不改直接确定（空确认）时什么都不写：否则一行被旧规则误折成 1 的
    '- 13' 会因一次空确认被锁死在 1，bgm 把总集数改正后也展开不回 13，和真第 1 集撞键漏掉第 13 集。"""
    with get_session() as s:
        t = s.get(AnimeTorrent, torrent_id)
        if t is None or t.status not in DOWNLOADABLE_STATUSES:
            return False
        if t.episode != episode:
            t.episode = episode
            t.episode_manual = True
            s.add(t)
            s.commit()
    return True


def exclude_torrent(torrent_id: int) -> bool:
    """排除一条不想要的待下种子（实现见 engine.exclude_torrent，两条线共用）。
    flush/补下永不再挑、restore 不复活、RSS 再遇到同 hash 也不重收；可用 unexclude_torrent 撤销。"""
    return engine.exclude_torrent(AnimeTorrent, torrent_id)


def unexclude_torrent(torrent_id: int) -> bool:
    """取消排除：放回 pending，重新参与下载/去重。返回是否放回了。"""
    return engine.unexclude_torrent(AnimeTorrent, torrent_id)


# ---------------- 『不属于本季』（E-77 方案 C，foreign_season）----------------
# 续季下面挂着前一季的旧正片（#6 第三季挂了第一季的 '- 01..24'），占住本季 1..T 的集号：集去重把它们算"这一集已有"，
# 本季真正的那几集永远下不下来；删掉又会被 E-73 判成"该集已删"照样挡。标成『不属于本季』之后这一行对本番的集号逻辑
# "不存在"（_covered / _is_last_copy / 巡检 / 绑定可疑都不认它），文件和行都在。
# 【由用户点按钮产生】下面两个函数只给详情页调 —— 判错了就是把本季正片当成别季的、让同一集再下一份（不致命），但"自动化替
# 用户认定哪批是别季的"正是本项目最忌讳的误判。唯一的例外是 _set_aside_last_season（R44）：字幕组把上一季的旧集补发了进来，
# 不标的话本季那一集会被它挡掉（漏集）。它标的另记 foreign_auto，用户点『撤销』的不会再被它标上。

def _foreign_markable(a, t) -> bool:
    """『把占槽的旧种子标为不属于本季』会标的行：占槽别季行（_slot_impostor）、还没标、不在交付中。
    mark_slot_impostors_foreign 与详情页横幅按钮上报的条数共用这一个判据，两边数出来的必须是同一批。"""
    return not t.foreign_season and t.status != "downloading" and _slot_impostor(a, t)


def foreign_season_suspect(a, t) -> bool:
    """详情页给不给这一条『不属于本季』按钮：看着像别季的正集才给（按钮只是入口，标不标由人定）。

    · 占槽别季行（_slot_impostor）；或
    · 解析出的季号与本番不同，【并且】发布早于本季首播减 ANIME_BACKFILL_PREAIR_DAYS 天（与补齐"开播前这么多天
      以前的当成前几季"同一个口径）。只看季号不够：很多组发续作不写季号、标题解析成第 1 季，生产 #6 就有本季播出期间
      发布、季号解析成 1 的本季正片 —— 给它们按钮只会招来误点（标错了就是本季那一集再下一份）。"""
    if t.episode is None or t.episode < 1:
        return False
    if _slot_impostor(a, t):
        return True
    d = _parse_date(a.air_date or "")
    if not (d and t.release_time and t.season and a.season and t.season != a.season):
        return False
    return t.release_time.date() < d - timedelta(days=max(0, config.ANIME_BACKFILL_PREAIR_DAYS))


def _release_freed_slots(s, a, eps) -> int:
    """刚标成『不属于本季』的行让出了 eps 这几个集号：这几集因此没有着落了的，把被同集闸压成 skipped 的兄弟放回待下。
    返回放回的条数。调用方负责 commit。

    【为什么必须做】(#6 的真实形状) 本季的第 9~12 集早就入了库，却被即时同集闸当场落成 skipped（槽位上有第一季的 sent）。
    flush / 补下 / 计划只挑 pending（补下还挑 error），换源兜底只在组里有失败行时才复活 skipped —— 不放回的话，
    标完"本季那一集会照常自动下载"就是一句假话，漏集照旧。
    【只放回真没着落的】判据就是 _covered（标完的别季行已经不算），分组键 dedup_key，与 restore_anime 同口径：
    同集还有别的本季份（已下 / 在下 / 停滞 / 该集已删）的不放；放回的也只是候选，每集照旧只下一份。
    skipped 只有两个来源：即时同集闸、忽略本番（reject_anime）。已忽略的番不放回 —— 那是用户自己压下去的，
    恢复订阅（restore_anime，同一判据）时自然会放回来。
    【认得出是别季的不放回，哪怕还没标】逐条按钮只标了一行时，同一集里别的组发的前一季旧集多半也躺在 skipped 里；
    放回去的话 flush 可能正好挑中它，把前一季的内容又下进本季这个槽位（错内容占槽 = 本季那一集照样下不来）。"""
    if a is None or a.rejected or not eps:
        return 0
    rows = list(s.exec(select(AnimeTorrent).where(
        AnimeTorrent.anime_id == a.id, AnimeTorrent.episode.in_(sorted({float(e) for e in eps})))))
    amb = ambiguous_range(a)
    have = {dedup_key(amb, 0, t.episode, t.source)[1:] for t in rows if _covered(t)}
    n = 0
    for t in rows:
        if (t.status == "skipped" and not t.foreign_season and not _slot_impostor(a, t)
                and dedup_key(amb, 0, t.episode, t.source)[1:] not in have):
            t.status = "pending"
            s.add(t)
            n += 1
    return n


def foreign_suspect_siblings(torrent_id: int) -> list[dict]:
    """逐条『不属于本季』的确认框用：同番同集（粗键）里【另外】那些看着也像别季（foreign_season_suspect）、还没标、
    不在交付中的行，按 id 排；每条给 id / raw_title / status / release_time。行不存在、无番、集号 < 1 时返回 []。
    只标点的那一条的话，槽位一让出来，它们里待下的就是 flush 的候选，别季的旧集会被下进本季这个集号。
    【只列给人看】标不标由人在确认框里定：这个判据只管出不出按钮，本季正片也可能满足它（bgm 首播日记晚 / 先行配信、
    组不写季号），所以这里和 set_foreign_season 都不许自己按判据去标。"""
    with get_session() as s:
        t = s.get(AnimeTorrent, torrent_id)
        a = s.get(Anime, t.anime_id) if t is not None and t.anime_id else None
        if a is None or not (isinstance(t.episode, (int, float)) and t.episode >= 1):
            return []
        return [{"id": o.id, "raw_title": o.raw_title, "status": o.status, "release_time": o.release_time}
                for o in s.exec(select(AnimeTorrent).where(
                    AnimeTorrent.anime_id == t.anime_id, AnimeTorrent.episode == t.episode,
                    AnimeTorrent.id != t.id, AnimeTorrent.foreign_season == False,   # noqa: E712
                    AnimeTorrent.status != "downloading").order_by(AnimeTorrent.id))
                if foreign_season_suspect(a, o)]


def foreign_suspect_leftovers(anime_id: int) -> list[dict]:
    """批量按钮的确认框用：批量会让出的那几集（_foreign_markable 的行所在的集）里，批量判据（_slot_impostor）认不出、
    只有逐条判据（foreign_season_suspect）认得出的行（还没标、不在交付中）。形状同 foreign_suspect_siblings。
    批量标完后它们里待下的同样是 flush 的候选；同样只列给人看，标不标由人定。"""
    with get_session() as s:
        a = s.get(Anime, anime_id)
        if a is None:
            return []
        rows = list(s.exec(select(AnimeTorrent).where(AnimeTorrent.anime_id == anime_id).order_by(AnimeTorrent.id)))
        eps = {t.episode for t in rows if _foreign_markable(a, t)}
        return [{"id": t.id, "raw_title": t.raw_title, "status": t.status, "release_time": t.release_time}
                for t in rows if t.episode in eps and not t.foreign_season and t.status != "downloading"
                and not _slot_impostor(a, t) and foreign_season_suspect(a, t)]


def set_foreign_season(torrent_id: int, flag: bool, also=()) -> bool:
    """详情页那一条的『不属于本季』（flag=True）/『撤销』（flag=False）。返回是否改了（已经是这个值返回 False）。

    · 只许标正集（episode ≥ 1）：特别篇 / 未知集本来就不占集号、不自动下，标了没有意义。
      撤销不看集号 —— 标完之后待下行的集号还能改（set_torrent_episode），别让它撤不回来。
    · 交付中（downloading）的不动：占位协程回写时不该撞上标记翻转，等它落定再点。
    · also（只在标上时用）：用户在确认框里看过标题、选了"一起标"的同集兄弟（foreign_suspect_siblings 列出来的 id）。
      只认给的 id，并当场再核一次：存在、不是自己、同番同集、还没标、不在交付中；不合的静默跳过。点的那一条没绑番时
      also 整个不生效（与 foreign_suspect_siblings 无番返回 [] 同口径：两条孤儿行 anime_id 相同不等于同一部）。
      与点的那一条同一个事务、全标完再放回 skipped —— 页面逐条调的话，中途失败正好留下"槽位让出、别季旧行待下"的形状。
      不给 also 就是『只标这一条』：core 不按判据自己去找兄弟（本季正片也可能满足那个判据）。
    · 标上时顺手放回本季这一集被压成 skipped 的兄弟（_release_freed_slots），本季那一集才会真的照常自动下。
    · 撤销只翻回这一列（两个例外见下）：它重新占位，本季那一集若还没下，下一轮起又会被它挡住（标记期间下到的那份留着，不删）。
      ep_dropped 在标记期间没被动过（_clear_stale_dropped 跳过别季行），撤销时原样留着；【例外】同集已另有一份本季的
      （标记期间下到的）时，这一行的"该集已删"不再恢复 —— 否则那份日后死了（落 error / 被清回待下），_covered 仍把
      这一集算有着落，再也补不回来。只动这一行，不对整部番跑 _clear_stale_dropped：那会把同集用户亲手删出来的
      本季"该集已删"一起清掉（同集有一条已标别季的 sent 时，撤销让它重新算一份）。
      【例外】被撤销的行是 skipped、且同组（dedup_key）没有着落时放回待下：它多半是本季正片被一起标错了，当初被即时同集闸
      压成 skipped，撤销后若原样留着，没有任何自动路径会再下它（巡检又算"见过"不报缺集），这一集就静默漏了。
      只放回这一行，不放回同集别的 skipped（那里可能有没标的近旧别季行）；已忽略的番不放。"""
    flag = bool(flag)
    with get_session() as s:
        t = s.get(AnimeTorrent, torrent_id)
        if t is None or t.status == "downloading" or bool(t.foreign_season) == flag:
            return False
        if flag and not (isinstance(t.episode, (int, float)) and t.episode >= 1):
            return False
        t.foreign_season, t.foreign_auto = flag, False
        if not flag and _orig_episode(t.raw_title) == t.episode:
            t.episode_manual = True     # 用户认定它就是本季这一集：后台别再把它认成上一季的（_set_aside_last_season）
        s.add(t)
        freed = extra = 0
        if flag:
            for o in (s.get(AnimeTorrent, i) for i in also):
                if (o is not None and t.anime_id and o.id != t.id and o.anime_id == t.anime_id
                        and o.episode == t.episode and not o.foreign_season and o.status != "downloading"):
                    o.foreign_season = True
                    s.add(o)
                    extra += 1
            s.flush()
            freed = _release_freed_slots(s, s.get(Anime, t.anime_id) if t.anime_id else None, {t.episode})
        elif t.status == "deleted" and t.ep_dropped and not _is_last_copy(s, t):
            t.ep_dropped = False
        elif t.status == "skipped":
            a = s.get(Anime, t.anime_id) if t.anime_id else None
            if a is not None and not a.rejected:
                amb = ambiguous_range(a)
                k = dedup_key(amb, 0, t.episode, t.source)[1:]
                if not any(_covered(o) and dedup_key(amb, 0, o.episode, o.source)[1:] == k
                           for o in s.exec(select(AnimeTorrent).where(
                               AnimeTorrent.anime_id == t.anime_id, AnimeTorrent.episode == t.episode,
                               AnimeTorrent.id != t.id))):
                    t.status = "pending"   # 撤销=『它是本季的』：这一集没着落时它得能被自动下，否则静默卡在 skipped
        s.commit()
        log.info("%s『不属于本季』- #%s %s%s%s", "标为" if flag else "撤销", torrent_id, t.raw_title,
                 f"（同集另外 {extra} 条一起标了）" if extra else "",
                 f"（本季同集 {freed} 条跳过的放回待下）" if freed else "")
    return True


def mark_slot_impostors_foreign(anime_id: int, also=()) -> int:
    """详情页『把占槽的 N 条旧种子标为不属于本季』：该番所有 _foreign_markable 的行一次标上。返回标了几条（含 also 里
    追加的；幂等：再点一次是 0）。只标 _slot_impostor 认得出的那一类（集号在 1..T 内、发布比本季首播早 T+26 周以上）
    —— 判据宁严勿宽，认不出的（比如没有发布时间的）留给逐条的按钮由人去点。标完同 set_foreign_season 放回让出的
    那几集的 skipped 兄弟。
    also：用户在确认框里看过标题、选了"一起标"的那几条（foreign_suspect_leftovers 列出来的 id）。只认给的 id，而且只认
    批量让出的那几集里、还没标、不在交付中的；core 不按宽判据自己去找。没有占槽行可标时 also 也不单独生效。"""
    with get_session() as s:
        a = s.get(Anime, anime_id)
        if a is None:
            return 0
        rows = list(s.exec(select(AnimeTorrent).where(AnimeTorrent.anime_id == anime_id)))
        marked = [t for t in rows if _foreign_markable(a, t)]
        if not marked:
            return 0
        eps, want, got = {t.episode for t in marked}, set(also), {t.id for t in marked}
        marked += [t for t in rows if t.id in want and t.id not in got and t.episode in eps
                   and not t.foreign_season and t.status != "downloading"]
        for t in marked:
            t.foreign_season = True
            s.add(t)
        s.flush()
        freed = _release_freed_slots(s, a, {t.episode for t in marked})
        s.commit()
        log.info("把 %d 条占槽的旧种子标为『不属于本季』- %s（第 %s 集%s）", len(marked), display_of(a),
                 ep_ranges({t.episode for t in marked}), f"；本季同集 {freed} 条跳过的放回待下" if freed else "")
    return len(marked)


# ---------------- 修正版替换（同一个组重发的 v2、v3…）----------------
# 【为什么要有它】集去重是"一集只下一份"：v1 下过之后，同组的 v2 进来只会被当成备用项、永远不下
# （真库：学生会也有洞 第 4 集，ANi 发了 V2，被判成 skipped）。字幕组重发修正版是因为 v1 有错（时间轴、错字、
# 压制花屏），用户要的是 v2。做法是【先下好新版，再删旧版】：新版在 qB 里下完之前旧版一直留着，任何一步失败都不会
# 让这一集变成"一份都没有"——漏集不可逆，多一份可以再删。
# 只认【同一个组】的更高版本：别的组发的 v2 是它自己 v1 的修正，跟我们下的那份无关，照旧只是备用项。
_TAG_RE = re.compile(r"\[([^\[\]]+)\]|【([^【】]+)】")
_EPV_TAG_RE = re.compile(r"(?i)^\s*(\d+(\.\d+)?)?\s*(v\d)?\s*(end|完)?\s*$")


def _variant_tags(raw: str) -> set:
    """同组同集有好几个版本（简体内嵌 / 繁体内嵌 / 简繁内封…）时，用标题里的方括号标签挑和旧版最像的那份。
    去掉第一个（组名）和集号/版本号这类标签，小写。"""
    tags = [a or b for a, b in _TAG_RE.findall(raw or "")]
    # 先把空白折成单个空格再匹配：_EPV_TAG_RE 四段相邻的 \s* 对"一长串空白 + 一个不匹配字符"是 ~n⁴ 回溯
    # （500 个全角空格单次 21 秒，而这里每轮采集都对躺在库里的 v2 再算一遍）。折完没有连续空白可瓜分，
    # 结果不变（\s 与 str.split() 认的空白是同一组）。只能折、不能删：删掉会把 [1 2]、[0 5v2] 也当成集号剔掉。
    return {t.strip().lower() for t in tags[1:] if not _EPV_TAG_RE.match(" ".join(t.split()))}


async def deliver_single_works(qb_alive: bool | None = None) -> int:
    """在追的【单部作品】（bgm 总共 1 集、类型不是 TV：WEB/OVA/剧场版…）一份都还没下时，挑一份下。返回交付数。(r38)

    【为什么要有它】这类作品的种子通常不写集号（『[组] 缎带英雄 [WebRip 1080p]』），解析成未知集 -2，
    按规矩"特别篇/未知集不自动下"—— 于是一部在追的作品永远一份都不会下（真库：缎带英雄，3 个版本全在待下）。
    只认没标集号的（-2）；人工『设为特别篇』（-1）的不动。已有一份、或用户删掉了最后一份（"该集已删"，E-73）
    就不再下：删了最后一份就是不要了；只删了重复份的不算，留下那份死了照常再挑一份。
    挑法与正集同口径：锁定源只看锁定的组、版本关键词硬过滤、优先级 → 版本号 → 入库时间，过了缓冲窗口才下。
    开关：ANIME_SINGLE_WORK_AUTO。

    【像剧场版的先问人】(见 _movie_like) 一份都没下过、又不是用户在『待确认·像是剧场版』上亲手确认过的
    （confirm_reason 不是 movie）—— 不下，打回待确认、原因写"像是剧场版"。用户点了确认下载 / 恢复订阅之后
    （confirm_anime / restore_anime 对像剧场版的番把原因写成 movie，movie 就是"人看过了"的记号；
    不管卡片上原来是什么原因），下一轮照常挑一份下。
    剧场版那边已经下过的同一个种子不再从这边下（文件已经在了，再交一次只会两条都显示已交付、文件只有一份）。"""
    if not config.ANIME_SINGLE_WORK_AUTO or not config.QB_ENABLED or qb_alive is False:
        return 0
    grace = timedelta(minutes=max(0, config.ANIME_DOWNLOAD_GRACE_MIN))
    now = datetime.now()
    picks: list[tuple[int, str]] = []
    with get_session() as s:
        works = [a for a in s.exec(select(Anime).where(*subscribed_where(), Anime.total_episodes == 1))
                 if (a.platform or "") not in ("", "TV")]
        if not works:
            return 0
        rows = list(s.exec(select(AnimeTorrent).where(AnimeTorrent.anime_id.in_([a.id for a in works]))))
        movie_have = set(s.exec(select(MovieTorrent.info_hash).where(
            MovieTorrent.info_hash.in_([t.info_hash for t in rows]),
            MovieTorrent.status.in_(HANDLED_STATUSES))))
        for a in works:
            rs = [t for t in rows if t.anime_id == a.id]
            # 【必须是 _covered，不是 HANDLED】(E-73) -2 集不经即时同集闸（auto_downloadable_ep(-2)=False），
            # 这里是单部作品唯一的守卫。HANDLED 会让"删了重复份、留下那份 0% 落 error"的作品永远一份都不再下。
            if any(_covered(t) for t in rs):
                continue                  # 已经有一份（或用户删掉了最后一份＝不要了）
            if a.confirm_reason != "movie" and _movie_like(s, a):
                a.confirmed, a.rejected = False, False
                a.confirm_reason = "movie"
                s.add(a)
                s.commit()
                log.info("单部作品像是剧场版，没下、打回待确认等你决定 - %s", display_of(a))
                continue
            cands = [t for t in rs if t.status == "pending" and t.episode == -2 and t.info_hash not in movie_have
                     and not t.foreign_season   # 『不属于本季』只能标在正集上，这里只是与别的入口同口径（E-77 C）
                     and t.created_at and t.created_at <= now - grace and _retry_ready(t, now)]
            if a.pref_source:
                cands = [t for t in cands if (t.source or "") == a.pref_source]
            if a.pref_keyword:
                cands = [t for t in cands if _kw_match(a.pref_keyword, t.raw_title)]
            if cands:
                best = engine.pick_order(cands, a.pref_source, prefer_fresh=True)[0]
                picks.append((best.id, best.raw_title))
    n = 0
    for tid, raw in picks:
        ok = await download_anime_torrent(tid)
        health.touch()                    # 理由同 flush_ready_downloads：慢取种期间别被判成采集停摆
        if ok:
            n += 1
            log.info("单部作品：一份都还没下，自动下这一份 - %s", raw)
        elif ok is None:
            break                         # 系统性失败（qB 掉线/路径配错）：当场收手
    return n


# ==== 锁定源停更兜底（E-74）====
# 锁了下载源的番，锁定组停更之后别的组的后续集一集都不下（E-29 的硬锁），以前只靠 lock_lag 提醒、等人来点。
# r39 起：锁定组满 ANIME_LOCK_FALLBACK_DAYS 天没新东西、一串核对闸全过的集，用别的组补一份并在那一行记 lock_fallback（B 步）；
# 锁定组以后补发了同一集，再用 force 下它的版本（A 步）。于是误触发、采集漏收、错内容占住集号这三类误判都只是"多下一份"。
# 【兜底那份永不自动删】锁定组的"第 k 集"万一是别的内容，删了就是漏集；不要了到详情页删（那一行有『兜底』徽标）。
# 挂在 worker.poll_once 的 deliver_single_works 之后（_poll_lock 内，与 flush 串行）。单部作品 / 剧场版不在范围内：
# lock_max≥1 加 k≤T 自然排除了单部作品，MovieTorrent 没有锁定源。

def _gaps_overlap(gaps: list, since: datetime, now: datetime) -> bool:
    """有没有一段 RSS 断档与 [since, now] 相交。记坏了的（缺字段 / 解析不了）一律当相交：判不了就不兜底。"""
    for g in gaps:
        try:
            if datetime.fromisoformat(g["to"]) >= since and datetime.fromisoformat(g["from"]) <= now:
                return True
        except (KeyError, TypeError, ValueError):
            return True
    return False


def _lock_same_schedule(rel: dict, lock: str, grp: str, win: timedelta) -> bool:
    """发布时间一致闸：锁定组与 grp 共有的每一集，grp 的【每一行】都与锁定组最早那份相差不超过 win；缺发布时间就不要。
    rel = {(组名, 集号): [release_time…]}（只含正片）。挡串季重发与两套编号（第一季 1~12 在第二季播出期间重发、
    绝对号对季内号），顺带挡掉『慢但还在发』的锁定组。
    【按 grp 的每一行比，不是只比两边最早那份】同组既跟着发本季、又重发了前一季同号集时，最早那份是本季的、照样过闸，
    而重发的旧季后几集会被当成本季后续集兜底下了 —— 锁定组永不补发时那就是漏集。按每一行比，这种组整个不要。"""
    for (src, ep), lts in rel.items():
        gts = rel.get((grp, ep))
        if src != lock or gts is None:
            continue
        lts = [x for x in lts if x is not None]
        if not lts or any(x is None for x in gts):
            return False
        l0 = min(lts)
        if any(abs(x - l0) > win for x in gts):
            return False
    return True


def _lock_monotonic(rel: dict, grp: str, k, lock_max, rt) -> bool:
    """发布时间单调闸：grp 的这一行（第 k 集，发布时间 rt）不早于同组『锚集』里最晚那份。
    k 在锁定组最新一集之后时，锚集就是 lock_max；锁定组中间跳过的集，锚集是这个组比 k 小的最大集。没有锚、没有发布时间都不要。
    挡 #8（挂着第一季 6~12）、#6（挂着第一季 24 集）这种旧季行被当成本季第 k 集。"""
    if rt is None:
        return False
    anchor = lock_max if k > lock_max else max((ep for (src, ep) in rel if src == grp and ep < k), default=None)
    ts = [x for x in rel.get((grp, anchor), ()) if x is not None]
    return bool(ts) and rt >= max(ts)


LOCK_FB_GAP_WHY = "有未确认的 RSS 断档"
LOCK_FB_FAILING_WHY = "有源在连续抓取失败，分不清锁定组是停更还是没抓到"


def lock_fallback_blocked_text(why: str) -> str:
    """锁定源落后提醒（推送与详情页同一句）里"兜底被哪道闸挡住"那半句。断档那道闸只有横幅的『知道了』能解开
    （记录不过期），不说出来用户不知道该点哪里。"""
    return f"自动兜底被挡住了：{why}" + (
        "，到页面顶部的断档横幅点『知道了』之后才会兜底" if why == LOCK_FB_GAP_WHY else "")


def lock_fallback_preview() -> tuple[dict, dict]:
    """提醒文案（sweep_lock_lag 的推送、详情页锁源落后横幅）用：(完整的 lock_fallback_plan, {番 id: 被挡原因})。
    "有源连续失败"那道整轮闸在这里叠加，不传进 lock_fallback_plan：传进去计划整个为空，kw_missed
    （"别的组没有某某版本，不会自动补"这条不会自己过去的原因）跟着丢了。只给本来会补集（eps 非空）的番记这条；
    只有 kw_missed 的番本来就不兜底。worker 另外认"本轮有源没抓到"，那是一轮内的瞬态，这里拿不到、不报。"""
    blocked: dict = {}
    plan = lock_fallback_plan(blocked=blocked)
    if health.failing_sources():
        for aid, p in plan.items():
            if p["eps"]:
                blocked[aid] = LOCK_FB_FAILING_WHY
    return plan, blocked


def lock_fallback_plan(today=None, extra_gaps=None, sources_failing: bool = False,
                       blocked: dict | None = None) -> dict:
    """B 步（纯计算，不写库）：这一轮该用别的组兜底哪些集。
    blocked：传一个 dict 进来就顺带填 {番 id: 原因短语}——锁定源落后（够格提醒的，或已满 N 天的）的番里，
    被下面 2) 的番级闸挡住的、和落后的集全都超出总集数的都记，不论锁定组是否已停更满 N 天：详情页横幅满
    ANIME_LOCK_LAG_DAYS 天就出现，那时不说"补不了"，写的就是一句不会兑现的『会自动补一份』。
    只是"锁定组停更还没满 N 天"的不记（那是还没到时候）。整轮闸 0) 不在这里记，
    见 lock_fallback_preview。只给提醒文案用，放行结果与不传时逐项相同。
    返回 {番 id: {"name", "lock", "kw", "days", "eps": {集号: [(种子 id, 组名)…按该先试哪个排好]}, "kw_missed": [集号…]}}；
    eps 可以为空（只有 kw_missed —— sweep_lock_lag 的消息要说『没有某某版本』）。全部闸都过才进 eps：
      0) ANIME_LOCK_FALLBACK_DAYS=N>0（QB 开关与 qb_alive 由 deliver_lock_fallback 判）；sources_failing 为假
         （worker 传：本轮有源没抓到、或有源连续失败到阈值 —— 那段时间既没有断档记录也没有锁定组新行，
         分不清是锁定组停更还是没抓到，整轮不兜底，r39 F29）；
      1) 候选集来自 locked_out_episodes(…, lag_days=N)：追番中、锁了源、正整数集、这一集没有着落、被锁挡住、
         两套编号同步豁免、别的组首次入库已满 N 天；
      2) 番级：bgm 总集数 T 已知（未知时 episode_numbering_conflict 恒为空，编号闸等于没有）；没有集号歧义段；
         episode_numbering_conflict 为空；binding_looks_wrong 为假；锁定组发过正片（lock_max≥1，否则没有编号参照）；
         锁定组所有行（任何集号、任何状态）里最新的入库时间已满 N 天；
         FEED_GAPS（加上本轮刚发现、还没落库的 extra_gaps）里没有与［锁定组最新入库, 现在］相交的断档 —— 有就可能是漏收，只报不改；
      3) 集级：k≤T；auto_downloadable_ep；这一集任何来源都没有 excluded 行、也不是"该集已删"（deleted 且 ep_dropped）——
         用户处理过的集不替他做主；只删了重复份的 deleted 不算（与 _covered 同口径，r39 F18）；
      4) 候选行：非锁定组（且组名已知）、pending、_retry_ready；该组发过 lock_max（编号同源，挡 #27 ANi 13~19 对 Nix 1~7）；
         发布时间单调（_lock_monotonic）；发布时间一致（_lock_same_schedule）；
      5) 版本关键词是硬条件：一个都不命中就不兜底，记进 kw_missed、继续提醒（界面一直承诺"缺此版本的集不兜底"；
         只设关键词不锁源的番也从来不下不命中的版本，锁源＋关键词不能反而更宽）；
      6) engine.pick_order(候选, None, prefer_fresh=True)：只对这几集『改回按优先级』。"""
    n_days = config.ANIME_LOCK_FALLBACK_DAYS
    if n_days <= 0 or sources_failing:
        return {}
    now = today or datetime.now()
    win = timedelta(days=n_days)
    with get_session() as s:
        animes = list(s.exec(select(Anime).options(_NO_SUMMARY).where(
            *subscribed_where(), Anime.pref_source.is_not(None), Anime.pref_source != "")))
    lagging = locked_out_episodes(animes, now, lag_days=n_days)
    seen_lag = lagging if blocked is None else {**locked_out_episodes(animes, now), **lagging}
    kept = []
    for a in animes:
        if a.id not in seen_lag:
            continue
        why = ("bgm 总集数未知" if not a.total_episodes else
               "这部番两套编号混着，分不清是哪一集" if "lock_ep" in seen_lag[a.id] else
               "有集号歧义段" if ambiguous_range(a) is not None else
               "集号超出 bgm 记载" if episode_numbering_conflict(a.id) else None)
        if why is None:
            kept.append(a)
        elif blocked is not None:
            blocked[a.id] = why
    animes = kept
    if not animes:
        return {}
    with get_session() as s:
        # 『不属于本季』的行（E-77 C）整个不取：不当候选、不算锁定组发过的集（lock_at / rel）、
        # 不当发布时间单调 / 一致两道闸的证据、也不算"绑定看着不对"的证据（与 locked_out_episodes 同口径）
        rows = list(s.exec(select(AnimeTorrent).where(AnimeTorrent.anime_id.in_([a.id for a in animes]),
                                                      AnimeTorrent.foreign_season == False)))   # noqa: E712
    gaps = list(health.gaps()) + list(extra_gaps or [])
    by: dict = {}
    for r in rows:
        by.setdefault(r.anime_id, []).append(r)
    out = {}
    for a in animes:
        rs, lock, kw = by.get(a.id, []), a.pref_source, a.pref_keyword or ""
        lock_max = seen_lag[a.id]["lock_max"]
        lock_at = max((r.created_at for r in rs if (r.source or "") == lock and r.created_at), default=None)
        why = ("锁定组还没发过正片，没有集号可对照" if lock_max < 1 else
               "绑定可疑（有集号不可能属于所绑的那一季）" if _binding_looks_wrong_rows(a, rs) else
               "集号超出 bgm 记载" if min(seen_lag[a.id]["eps"]) > last_ep(a) else
               LOCK_FB_GAP_WHY if lock_at is not None and _gaps_overlap(gaps, lock_at, now) else None)
        if why is not None and blocked is not None:
            blocked[a.id] = why
        if why is not None or a.id not in lagging or lock_at is None or now - lock_at < win:
            continue
        rel: dict = {}
        for r in rs:
            if r.episode >= 1:
                rel.setdefault((r.source or "", r.episode), []).append(r.release_time)
        # 【与 _covered 同口径】(r39 F18，E-73) 排除过、或删成"该集已删"的集不替用户做主；只删了重复份的 deleted
        # 不算处理过 —— flush / 锁源缺集统计都认它没有着落（照常推 lock_lag 提醒），兜底却永远不补，两条判据会打架。
        handled = {r.episode for r in rs if r.status == "excluded" or (r.status == "deleted" and r.ep_dropped)}
        eps, kw_missed = {}, []
        for k in lagging[a.id]["eps"]:
            if k > last_ep(a) or not auto_downloadable_ep(k) or k in handled:
                continue
            cands = [r for r in rs if r.episode == k and r.source and r.source != lock and r.status == "pending"
                     and _retry_ready(r, now) and (r.source, lock_max) in rel
                     and _lock_monotonic(rel, r.source, k, lock_max, r.release_time)
                     and _lock_same_schedule(rel, lock, r.source, win)]
            if kw and cands:
                cands = [r for r in cands if _kw_match(kw, r.raw_title)]
                if not cands:
                    kw_missed.append(k)
                    continue
            if cands:
                eps[k] = [(r.id, r.source) for r in engine.pick_order(cands, None, prefer_fresh=True)]
        if eps or kw_missed:
            out[a.id] = {"name": display_of(a), "lock": lock, "kw": kw, "days": (now - lock_at).days,
                         "eps": eps, "kw_missed": kw_missed}
    return out


def _lock_catchup_plan(now=None) -> dict:
    """A 步（纯计算）：兜底过的集，锁定组后来补发了 → 该用 force 下它的版本了。每轮先于 B 步跑。
    返回 {番 id: {"name", "lock", "kw", "eps": {集号: [锁定组种子 id…按该先试哪个排好]}, "fb": {集号: [兜底那份的组名…]}}}。
    范围：订阅中、锁了源、没有集号歧义段的番。条件全满足才下：
      · 第 k 集有一条带 lock_fallback 的 HAVE 行，且没有锁定组的 HAVE 行；
      · 锁定组在第 k 集没有 deleted / excluded 行（用户删过、排除过它的版本，不替他做主）；
      · 锁定组在第 k 集有 pending / skipped 行（即时下载会被兜底那份的同集闸落成 skipped，flush 因 have 跳过 pending），
        _retry_ready，设了版本关键词的必须命中；
      · 这些行最早入库已满 ANIME_DOWNLOAD_GRACE_MIN（等简/繁几个版本都到齐再挑，同 flush）。
    【不看 ANIME_LOCK_FALLBACK_DAYS】关掉兜底之后，已经兜底过的集照样换回锁定组的版本 —— 那本来就是锁的意思。"""
    now = now or datetime.now()
    grace = timedelta(minutes=max(0, config.ANIME_DOWNLOAD_GRACE_MIN))
    with get_session() as s:
        # 『不属于本季』的行（E-77 C）两头都不取：标成别季的兜底那份不再算"这一集是兜底来的"（本季那一集
        # 没有着落，锁定组的版本由 flush 照常下，用不着 force）；锁定组的别季行也不是候选、不挡 A 步
        fb = list(s.exec(select(AnimeTorrent.anime_id, AnimeTorrent.episode, AnimeTorrent.source).where(
            AnimeTorrent.lock_fallback == True, AnimeTorrent.status.in_(HAVE_STATUSES),   # noqa: E712
            AnimeTorrent.foreign_season == False)))   # noqa: E712
        if not fb:
            return {}
        animes = {a.id: a for a in s.exec(select(Anime).options(_NO_SUMMARY).where(
            *subscribed_where(), Anime.id.in_({r.anime_id for r in fb}),
            Anime.pref_source.is_not(None), Anime.pref_source != "")) if ambiguous_range(a) is None}
        if not animes:
            return {}
        rows = list(s.exec(select(AnimeTorrent).where(
            AnimeTorrent.anime_id.in_(list(animes)), AnimeTorrent.foreign_season == False,   # noqa: E712
            AnimeTorrent.episode.in_({r.episode for r in fb if r.anime_id in animes}))))
    fb_src: dict = {}
    for r in fb:
        if r.anime_id in animes:
            fb_src.setdefault((r.anime_id, r.episode), set()).add(r.source or "?")
    out = {}
    for (aid, k), srcs in sorted(fb_src.items()):
        a = animes[aid]
        lock, kw = a.pref_source, a.pref_keyword or ""
        mine = [r for r in rows if r.anime_id == aid and r.episode == k and (r.source or "") == lock]
        if any(r.status in HAVE_STATUSES or r.status in MANUAL_TERMINAL_STATUSES for r in mine):
            continue
        cands = [r for r in mine if r.status in ("pending", "skipped") and _retry_ready(r, now)
                 and (not kw or _kw_match(kw, r.raw_title))]
        if not cands or now - min((r.created_at for r in cands if r.created_at), default=now) < grace:
            continue
        p = out.setdefault(aid, {"name": display_of(a), "lock": lock, "kw": kw, "eps": {}, "fb": {}})
        p["eps"][k] = [r.id for r in engine.pick_order(cands, lock, prefer_fresh=True)]
        p["fb"][k] = sorted(srcs)
    return out


def _lock_fallback_ok(tid: int, lock: str, kw: str, *, catchup: bool, fb_days: int = 0) -> bool:
    """交付前按主键当场再核一次。计划是在 await 之前一次定好的，而每次交付最长 180 秒，这期间用户可能改了锁 / 关键词 /
    兜底天数、删了或排除了这一条、或已经手动下了锁定组的版本（r38 待拍板 D4 的同款问题，这条新路径不留这个口子）。
    catchup=True（A 步）：走 force、越过同集闸，所以核得更细 —— 这一条仍是锁定组的 pending/skipped，
    这一集仍没有锁定组的 HAVE / deleted / excluded 行，兜底那份（lock_fallback 且 HAVE）还在，这一集也没被删成"该集已删"
    （r39 F27：前一集交付期间用户删了这一集的兜底那份＝删了最后一份；force 照下会经 clear_ep_dropped 把"不要了"整个清掉）。
    catchup=False（B 步）：这一条仍是别的组的 pending，兜底天数没变。"""
    with get_session() as s:
        t = s.get(AnimeTorrent, tid)
        a = s.get(Anime, t.anime_id) if t is not None else None
        if t is None or not is_subscribed(a) or (a.pref_source or "") != lock or (a.pref_keyword or "") != kw:
            return False
        if t.foreign_season:
            return False          # 交付期间被标成『不属于本季』（E-77 C）：两步都不下它（A 步走 force，交付里的总闸挡不住）
        if not catchup:
            return (t.status == "pending" and (t.source or "") != lock
                    and fb_days > 0 and config.ANIME_LOCK_FALLBACK_DAYS == fb_days)
        if t.status not in ("pending", "skipped") or (t.source or "") != lock:
            return False
        # 下面三问都不认『不属于本季』的行（E-77 C），与 _lock_catchup_plan 同口径
        if s.exec(select(AnimeTorrent.id).where(
                AnimeTorrent.anime_id == t.anime_id, AnimeTorrent.episode == t.episode, AnimeTorrent.source == lock,
                AnimeTorrent.foreign_season == False,   # noqa: E712
                AnimeTorrent.status.in_(HAVE_STATUSES + MANUAL_TERMINAL_STATUSES))).first() is not None:
            return False
        # A 步的范围没有集号歧义段（_lock_catchup_plan 已排除），按 (番, 集) 判就是 dedup_key 那一组
        same_ep = (AnimeTorrent.anime_id == t.anime_id, AnimeTorrent.episode == t.episode,
                   AnimeTorrent.foreign_season == False)   # noqa: E712
        if s.exec(select(AnimeTorrent.id).where(
                *same_ep, AnimeTorrent.status == "deleted", AnimeTorrent.ep_dropped == True)).first() is not None:   # noqa: E712
            return False
        return s.exec(select(AnimeTorrent.id).where(
            *same_ep, AnimeTorrent.lock_fallback == True,   # noqa: E712
            AnimeTorrent.status.in_(HAVE_STATUSES))).first() is not None


def _mark_lock_fallback(tid: int) -> None:
    """兜底交付成功后按 id 记 lock_fallback（A 步据此认出"这一集是兜底来的"）。只写这一列，不碰状态。"""
    with get_session() as s:
        t = s.get(AnimeTorrent, tid)
        if t is not None:
            t.lock_fallback = True
            s.add(t)
            s.commit()


async def deliver_lock_fallback(qb_alive: bool | None = None, new_gaps: list | None = None,
                                sources_failing: bool = False) -> int:
    """锁定源停更兜底的一轮（E-74）：先 A 步（_lock_catchup_plan，force 下锁定组补发的版本），再 B 步
    （lock_fallback_plan，不用 force，同集闸照旧）。返回交付数。
    new_gaps：本轮采集刚发现、还没写进 FEED_GAPS 的断档（worker 在轮末才落库）。不传进来的话，采集停摆后恢复的那一轮
    （#10：停摆两周、RSS 早滚没了）断档闸还看不见它，兜底会正好在那一轮触发。
    sources_failing：本轮有源没抓到 / 有源连续失败（worker 判）→ 跳过 B 步，A 步照跑（r39 F29，见 lock_fallback_plan 的 0）。
    任何一次交付返回 None（qB 掉线 / 下载目录配错）整轮停手。番名、组名、天数都在 await 之前算好；
    await 之后只按主键重读（_lock_fallback_ok）和写标记（_mark_lock_fallback），登记在 _STRADDLERS（lock:_poll_lock）。"""
    if not config.QB_ENABLED or qb_alive is False:
        return 0
    n = 0
    for p in _lock_catchup_plan().values():
        got, ok = [], False
        for k, ids in p["eps"].items():
            ok = False
            for tid in ids:
                if not _lock_fallback_ok(tid, p["lock"], p["kw"], catchup=True):
                    continue
                ok = await download_anime_torrent(tid, force=True)
                health.touch()           # 理由同 flush_ready_downloads：慢取种期间别被判成采集停摆
                if ok or ok is None:
                    break
            if ok:
                got.append(k)
            elif ok is None:
                break
        if got:
            n += len(got)
            fb = sorted({g for k in got for g in p["fb"][k]})
            # 换锁之后新锁定组的这一集可能早就在库里，不一定是刚发的，所以措辞只说『已下它的版本』
            log.info("锁定源兜底：%s 第 %s 集已下锁定的 %s 的版本（之前由 %s 兜底的那份保留）",
                     p["name"], ep_ranges(got), p["lock"], "、".join(fb))
            await notify_event("lock_fallback", f"{p['name']}：第 {ep_ranges(got)} 集已下锁定的『{p['lock']}』的版本，"
                               f"之前由 {'、'.join(fb)} 兜底的那份还在（不要了到详情页删）")
        if ok is None:
            return n                     # 系统性失败（qB 掉线/路径配错）：整轮收手，B 步也不跑
    fb_days = config.ANIME_LOCK_FALLBACK_DAYS
    for p in lock_fallback_plan(extra_gaps=new_gaps, sources_failing=sources_failing).values():
        got, ok = {}, False
        for k, cands in p["eps"].items():
            ok = False
            for tid, grp in cands:
                if not _lock_fallback_ok(tid, p["lock"], p["kw"], catchup=False, fb_days=fb_days):
                    continue
                # 兜底下的就是别的组：越过锁定源是本意，订阅/锁/关键词已由 _lock_fallback_ok 当场核过，
                # 不再走交付里的放行前复核（r39 D4，那道会因锁定源不等把它挡掉）
                ok = await download_anime_torrent(tid, prefs_gate=False)
                health.touch()           # 同上
                if ok:
                    _mark_lock_fallback(tid)   # 只在交付成功之后写：失败的那条不算兜底，A 步也不该认它
                    got[k] = grp
                if ok or ok is None:
                    break
            if ok is None:
                break
        if got:
            n += len(got)
            groups = "、".join(sorted(set(got.values())))
            log.info("锁定源兜底：%s 锁定的 %s 已 %d 天没新东西，第 %s 集改用 %s 补了一份",
                     p["name"], p["lock"], p["days"], ep_ranges(list(got)), groups)
            msg = (f"{p['name']}：锁定的『{p['lock']}』已 {p['days']} 天没新东西，第 {ep_ranges(list(got))} 集改用 "
                   f"{groups} 各补一份。锁定组以后发了这几集会再自动下它的版本（多一份，兜底那份可到详情页删）。"
                   "锁定组补发之前删兜底那份，这一集就一份都没有了；删时选了『这一集不要了』，它的版本也不会再自动下")
            if p["kw_missed"]:
                msg += f"；第 {ep_ranges(p['kw_missed'])} 集别的组没有『{p['kw']}』版本，没补（继续提醒）"
            await notify_event("lock_fallback", msg)
        if ok is None:
            return n
    return n


async def replace_versions(qb_alive: bool | None = None) -> tuple[int, int]:
    """修正版替换的一轮：先把该下的新版交给 qB，再把新版已下完的那些集的旧版删掉。返回 (交付数, 删旧数)。
    挂在采集轮里（_poll_lock 内），排在放行下载之后。开关：ANIME_REPLACE_VERSIONS。"""
    if not config.ANIME_REPLACE_VERSIONS or not config.QB_ENABLED or qb_alive is False:
        return 0, 0
    return await _deliver_new_versions(), await _retire_old_versions()


async def _deliver_new_versions() -> int:
    """同组发了更高版本、这一集下过该组的旧版 → 把新版交给 qB（force：越过"一集只下一份"）。
    跟放行下载同一个缓冲窗口：同组往往同时发简繁好几个版本，等齐了再挑。"""
    grace = timedelta(minutes=max(0, config.ANIME_DOWNLOAD_GRACE_MIN))
    now = datetime.now()
    picks: list[tuple[int, str]] = []
    with get_session() as s:
        auto = {a.id: a for a in s.exec(select(Anime).where(*subscribed_where()))}
        if not auto:
            return 0
        # 『不属于本季』的行（E-77 C）两头都不认：别季的 v2 不自动下（这里走 force，交付里的总闸挡不住），
        # 别季的旧版也不当成"我们那份"去替换 —— 别季的内容不替用户做主
        # 【先按列投影筛出 v2+，再只把命中的那几行取成整行】skipped 是只增不减的终态，而 v2+ 极少：
        # 整行 ORM 装配的开销随 skipped 行数线性增长，稳态下却一条都留不下。
        # 投影必须带 retry_at：_retry_ready 用 getattr 兜底，漏了这列会把退避排队中的 v2 一律当成到点。
        cand_ids = [r.id for r in s.exec(select(
            AnimeTorrent.id, AnimeTorrent.episode, AnimeTorrent.raw_title, AnimeTorrent.retry_at).where(
            AnimeTorrent.anime_id.in_(list(auto)), AnimeTorrent.status.in_(("pending", "skipped")),
            AnimeTorrent.foreign_season == False,   # noqa: E712
            AnimeTorrent.created_at <= now - grace))
            if auto_downloadable_ep(r.episode) and parse_version(r.raw_title) >= 2
            and _retry_ready(r, now)]           # 取种失败在退避排队的不抢跑（同 flush）
        if not cand_ids:
            return 0
        _full = {t.id: t for t in s.exec(select(AnimeTorrent).where(AnimeTorrent.id.in_(cand_ids)))}
        cands = [_full[i] for i in cand_ids if i in _full]     # 按上面投影查询的顺序遍历
        keys = {(t.anime_id, t.episode) for t in cands}
        have: dict = {}
        for t in s.exec(select(AnimeTorrent).where(
                AnimeTorrent.anime_id.in_({k[0] for k in keys}), AnimeTorrent.status.in_(HAVE_STATUSES),
                AnimeTorrent.foreign_season == False)):   # noqa: E712
            if (t.anime_id, t.episode) in keys:
                have.setdefault((t.anime_id, t.episode, t.source), []).append(t)
        groups: dict = {}
        for t in cands:
            a = auto[t.anime_id]
            if a.pref_source and t.source != a.pref_source:
                continue                      # 锁了源：只认锁定的组
            if a.pref_keyword and not _kw_match(a.pref_keyword, t.raw_title):
                continue
            mine = have.get((t.anime_id, t.episode, t.source), [])
            v = parse_version(t.raw_title)
            if any(parse_version(h.raw_title) >= v for h in mine):
                continue                      # 已经有同版或更新的了（比如简体版的 v2 已下，繁体版的 v2 不再要）
            olds = [h for h in mine if h.archived_at is None and _replaceable(h, t)]
            if not olds:
                # 没下过该组的旧版（或旧版已归档、qB 里删不掉），或这一份是另一种版本（旧版简体、这是繁体），
                # 或季号/番名对不上、发布时间差太远（见 _replaceable）：不是对我们那份的修正，照旧当备用项
                continue
            groups.setdefault((t.anime_id, t.episode, t.source), []).append((t, olds))
        for key, items in groups.items():
            ref = _variant_tags(max(items[0][1], key=lambda h: parse_version(h.raw_title)).raw_title)
            best = max(items, key=lambda it: (parse_version(it[0].raw_title),
                                              len(_variant_tags(it[0].raw_title) & ref), -it[0].id))[0]
            picks.append((best.id, best.raw_title))
    n = 0
    for tid, raw in picks:
        # 选片在 await 之前一次定好；前一条取种最长 180 秒，这期间用户可能排除了这条 v2、或删掉了这一集仅剩的旧版
        # （该集已删）。force 照下的话，后者还会经 clear_ep_dropped 把"不要了"清掉。按主键当场再核一次（r39 F21）。
        if not _version_pick_ok(tid):
            continue
        # force 越过同集闸，但仍按番此刻的订阅/锁定/关键词复核(r39 D4)：窗口期里被忽略的番不再交付
        ok = await download_anime_torrent(tid, force=True, prefs_gate=True)
        health.touch()                    # 理由同 flush_ready_downloads：慢取种期间别被判成采集停摆
        if ok:
            n += 1
            log.info("修正版：交付新版（下完后删旧版）- %s", raw)
    return n


def _version_pick_ok(tid: int) -> bool:
    """修正版交付前按主键同步重读（r39 F21，同 _lock_fallback_ok 的做法）：这条 v2 仍是 pending/skipped；同组同集仍有
    能被它替换（_replaceable、版本更低）的旧版处于 HAVE 且未归档；这一集（dedup_key 那一组）没有被删成"该集已删"。
    订阅 / 锁定 / 关键词由交付里的 prefs_gate=True 复核，这里不重复。"""
    with get_session() as s:
        t = s.get(AnimeTorrent, tid)
        if t is None or t.status not in ("pending", "skipped") or t.foreign_season:
            return False      # foreign：窗口期里被标成『不属于本季』（E-77 C），同 _deliver_new_versions 不下它
        v = parse_version(t.raw_title)
        if not any(parse_version(o.raw_title) < v and _replaceable(o, t) for o in s.exec(select(AnimeTorrent).where(
                AnimeTorrent.anime_id == t.anime_id, AnimeTorrent.episode == t.episode,
                AnimeTorrent.source == t.source, AnimeTorrent.id != t.id,
                AnimeTorrent.foreign_season == False,   # noqa: E712  别季的旧版不算（E-77 C）
                AnimeTorrent.status.in_(HAVE_STATUSES), AnimeTorrent.archived_at.is_(None)))):
            return False
        amb = ambiguous_range(s.get(Anime, t.anime_id)) if t.anime_id else None
        return s.exec(select(AnimeTorrent.id).where(
            AnimeTorrent.anime_id == t.anime_id, AnimeTorrent.episode == t.episode,
            AnimeTorrent.status == "deleted", AnimeTorrent.ep_dropped == True,   # noqa: E712
            AnimeTorrent.foreign_season == False,   # noqa: E712
            *([AnimeTorrent.source == (t.source or "")] if (
                amb and amb[0] < t.episode <= amb[1]) else []),   # 分组同 dedup_key（同 download_anime_torrent 的 _dropped_any）
        )).first() is None


async def _retire_old_versions() -> int:
    """新版已下完的集：删掉同组的旧版（种子＋文件），旧行记成 deleted 并写明被哪一版替换。
    新旧两版是同一个文件（qB 原地覆盖）时只删种子、不删文件——否则删掉的就是新版。"""
    jobs: list[tuple[int, str, int, list[tuple[int, str, str | None]]]] = []
    with get_session() as s:
        # 『不属于本季』的行（E-77 C）两头都不认：别季的新版不拿来顶掉本季那份，别季的旧版也不自动删
        # 【先按列投影筛出 v2+，再只把命中的那几行取成整行】sent 是只增不减的终态：整行装配全部已下完的行
        # 只为了逐行 parse_version（几乎全是 1），开销随挂机线性增长。
        # 【只要"同组同集还有一份没归档的已下/停滞"的那些】EXISTS 与下面逐条查 olds 共用 _old_where，
        # 两边同口径：EXISTS 写窄了，该删的旧版就一直留着。没有这样一份的新版，olds 必为空、不产生任何 job；
        # 旧版一被删（deleted）这一对就从结果里消失，所以逐条查 olds 的 SQL 条数跟着"还没替换完的修正版"走，
        # 不跟着历史累计的 v2 条数走。
        # 兜底那份（lock_fallback）也不当旧版删（E-74『兜底那份永不自动删』）：删了它 A 步就认不出这一集是兜底来的，
        # 锁定组日后补发也不再自动下。
        def _old_where(o, aid, ep, src, nid):
            return (o.anime_id == aid, o.episode == ep, o.source == src, o.id != nid,
                    o.foreign_season == False, o.lock_fallback == False,   # noqa: E712
                    o.status.in_(("sent", "stalled")),       # 交付中的（downloading）不碰
                    o.archived_at.is_(None))
        _o = aliased(AnimeTorrent)
        _has_old = select(_o.id).where(*_old_where(
            _o, AnimeTorrent.anime_id, AnimeTorrent.episode, AnimeTorrent.source, AnimeTorrent.id)).exists()
        new_ids = [r.id for r in s.exec(select(
            AnimeTorrent.id, AnimeTorrent.episode, AnimeTorrent.raw_title).where(
            AnimeTorrent.status == "sent", AnimeTorrent.qb_progress >= 1.0 - 1e-9,
            AnimeTorrent.foreign_season == False, _has_old))   # noqa: E712
            if parse_version(r.raw_title) >= 2 and auto_downloadable_ep(r.episode)]
        if not new_ids:
            return 0
        _full = {t.id: t for t in s.exec(select(AnimeTorrent).where(AnimeTorrent.id.in_(new_ids)))}
        news = [_full[i] for i in new_ids if i in _full]       # 按上面投影查询的顺序遍历
        for t in news:
            v = parse_version(t.raw_title)
            olds = [(o.id, o.info_hash, o.content_path) for o in s.exec(select(AnimeTorrent).where(
                *_old_where(AnimeTorrent, t.anime_id, t.episode, t.source, t.id)))
                if parse_version(o.raw_title) < v and _replaceable(o, t)]
            if olds:
                jobs.append((t.id, t.info_hash, v, olds))
    if not jobs:
        return 0
    info = await engine.qb.torrents_info([h for _, nh, _, olds in jobs for h in [nh] + [o[1] for o in olds]])
    if info is None:
        return 0                              # 连不上 qB：下轮再来
    n = 0
    for new_id, new_hash, v, olds in jobs:
        nd = info.get(new_hash) or {}
        new_cp = nd.get("content_path")
        # 【新版下完没有，以 qB 此刻的回报为准，不看库里的进度】关掉『读取 qB 实时状态』时，交付当场库里就记成
        # 100%（settle_sent），同一轮里旧版会被连文件删掉，而新版也许是个死种 —— 这一集就一份都没有了。
        # 要求：qB 里有它、进度满、处于做种/已停止（不是校验/搬移这类过渡态）、有文件路径。不满足就下轮再看。
        st = nd.get("state", "") or ""
        if not (nd and float(nd.get("progress", 0) or 0) >= 1.0 - 1e-9
                and st in engine._QB_SEEDING and st not in engine._QB_TRANSIENT and new_cp):
            continue
        for old_id, old_hash, old_cp in olds:
            # 【每删一条旧版之前重读新版】torrents_info 与前几条 qb.delete 的 await 期间，用户可能删了这条新版
            # 或把它标成别季 —— 照删旧版，这一集就一份都不剩了。新版不再是本季的已下就整个 job 收手。
            with get_session() as s:
                nt = s.get(AnimeTorrent, new_id)
                if nt is None or nt.status != "sent" or nt.foreign_season:
                    break
            d = info.get(old_hash)
            cp = (d or {}).get("content_path") or old_cp
            # 同一个文件（qB 原地覆盖）、路径不明时只删种子不删文件
            owned = engine.hash_owned_elsewhere(old_hash, MovieTorrent)
            same_file = not cp or _norm_path(new_cp) == _norm_path(cp)
            # 剧场版那边也持有这个 hash 时 qB 里一下都不碰：两张表同 hash 在 qB 里是同一个种子，摘掉就打断 / 停掉
            # 剧场版那边（与单集删除、整部删除遇到 hash_owned_elsewhere 同口径），只落旧行。
            if d is not None and not owned and not await engine.qb.delete([old_hash], delete_files=not same_file):
                continue                      # 删失败：旧行不动，下轮再试
            with get_session() as s:
                o = s.get(AnimeTorrent, old_id)
                if o is None or o.status not in HAVE_STATUSES:
                    continue
                # 【不置 ep_dropped】(E-73) 这是程序替换旧版、不是用户不要这一集：同组新版此刻就在盘上。
                # 新版以后死了（被清回待下 / 落 error），这一集还得能被自动补回来。
                o.status, o.qb_state = "deleted", ""
                # 【qB 里已经没有旧版时别乱指路】(r39 Q2d) 这时什么都没删。旧版路径不明、或与新版同一个文件
                # （qB 原地覆盖），叫人"手动删旧文件"删掉的就是新版 —— 这一集一份都不剩。只有确知旧版另有一个文件才指给他。
                # 剧场版那边持有同一个 hash 时也一样（r39 F22）：qB 按 hash 只存一份，那个"旧文件"多半就是剧场版那份。
                if d is not None:
                    gone = "；剧场版那边还持有同一个种子，qB 里没动（种子和文件都在）" if owned else ""
                elif owned:
                    gone = "；qB 里已经没有这条，未删任何文件（剧场版那边还持有同一个种子，文件可能是它在用，别手动删）"
                elif old_cp and _norm_path(old_cp) != _norm_path(new_cp):
                    gone = f"；qB 里已经没有这条，旧文件 {old_cp} 如果还在可手动删"
                else:
                    gone = "；qB 里已经没有这条，未删任何文件（可能与新版是同一个文件，别手动删）"
                # [:300]：列是 VARCHAR(300)（db/dialect.py），带上旧文件路径可能超长，MySQL 严格模式会整条写失败
                o.fail_reason = (f"已被 v{v} 替换（#{new_id}）" + gone
                                 + ("；与新版同一个文件，只删了种子" if d is not None and same_file and not owned else ""))[:300]
                s.add(o)
                s.commit()
            n += 1
            # d is None 时没调 qb.delete（r39 F23）：别按 same_file 写"只删种子 / 连文件"，与 fail_reason 对不上
            log.info("修正版：已删除旧版 #%s（被 v%d #%s 替换%s）", old_id, v, new_id,
                     "，qB 里已没有、未删任何东西" if d is None else "，剧场版那边还持有、qB 里没动" if owned
                     else "，只删种子" if same_file else "，连文件")
    return n


def _replaceable(old, new) -> bool:
    """new（同组更高版本）能不能当成 old 的修正版、替换掉它 —— 交付新版（_deliver_new_versions）与
    删旧版（_retire_old_versions）共用这一个判据，两边口径不许分家。(r39 I6) 下面四条全满足才算：
      · 方括号标签（去掉组名、集号、版本号后）【严格相等】。配音、简繁这类"多一个或少一个标签"都算另一个版本：
        旧版是字幕版、组发了『[中文配音]… [V2]』，以前按"一边包含另一边"判成同一种，会下配音版再把字幕版连文件删掉；
        反过来旧版是配音版、来了普通 V2 也一样。生产上 7 种 v2 写法全被 _EPV_TAG_RE 剔掉，合法的同变体对标签全部相等。
      · 季号相等、入库归一过的番名相等：挡跨季同集号、两部同期作品被映射到同一个番（别名碰撞）——
        ANi 这类组番名不在方括号里，标签判不出来，发布时间也只差几天。
      · 两边都有发布时间，且相差不超过 ANIME_REPLACE_MAX_GAP_DAYS 天：别季同集号挂错番时相隔一季左右。
        取绝对值：nyaa 存 UTC、mikan 存北京墙钟，有 8 小时基准差，远小于门槛。
    拿不准就不替换（不自动下这个 v2、旧版不动；人工下的 v2 也不会顶掉旧版）—— 删错了这一集就没了。"""
    if _variant_tags(old.raw_title) != _variant_tags(new.raw_title):
        return False
    if old.season != new.season or (old.anime_title or "") != (new.anime_title or ""):
        return False
    if old.release_time is None or new.release_time is None:
        return False
    return abs(new.release_time - old.release_time) <= timedelta(days=config.ANIME_REPLACE_MAX_GAP_DAYS)


def _norm_path(p: str) -> str:
    return (p or "").replace("\\", "/").rstrip("/").lower()


async def download_all_pending() -> int:
    """页面入口：整段登记在途（从第一次读主键到最后一次写回），理由见 `engine.in_flight`。(R33)"""
    with engine.in_flight("补下全部待下"):
        return await _download_all_pending_inner()


async def _download_all_pending_inner() -> int:
    """补下所有『已订阅且已确认』番剧的待下/失败种子。返回触发数。

    只补【正集】、每集一份（特别篇/未知集不在其列，见 auto_downloadable_ep）。
    """
    if not await qb_precheck():   # 预检理由同 flush_ready_downloads
        return 0
    with get_session() as s:
        auto = list(s.exec(select(Anime).where(  # noqa: E712
            *subscribed_where())))
        amb_map = {a.id: ambiguous_range(a) for a in auto}   # 歧义段口径，与逐番版一致
        pref_map = {a.id: a.pref_source for a in auto}
        kw_map = {a.id: a.pref_keyword for a in auto}
        auto_ids = set(pref_map)
        rows = list(s.exec(select(AnimeTorrent).where(AnimeTorrent.anime_id.in_(auto_ids)))) if auto_ids else []
    by_anime: dict = {}
    have_by_anime: dict = {}
    for t in rows:
        if t.status in DOWNLOADABLE_STATUSES:
            by_anime.setdefault(t.anime_id, []).append(t)
        elif _covered(t):   # 已有一份(含 downloading/stalled)或该集已删(E-73)；只删了重复份的不算
            have_by_anime.setdefault(t.anime_id, set()).add(
                dedup_key(amb_map.get(t.anime_id), 0, t.episode, t.source)[1:])
    n = 0
    for aid, pending in by_anime.items():
        lock = pref_map.get(aid)
        if lock:  # 锁定源：只补锁定组
            pending = [t for t in pending if lock == (t.source or "")]
        kw = kw_map.get(aid)
        if kw:  # 版本关键词：再过滤到命中该版本的
            pending = [t for t in pending if _kw_match(kw, t.raw_title)]
        for cands in _download_candidates(pending, lock, have_by_anime.get(aid), amb_map.get(aid)):
            for t in cands:      # 同 download_pending_for_anime：逐条试到成功为止
                ok = await download_anime_torrent(t.id)
                if ok:
                    n += 1
                    break
                if ok is None:
                    return n     # 系统性失败：整个批量收手，理由同 download_pending_for_anime
    return n


def _norm_name(s: str) -> str:
    """归一化番名做集合比对：去所有空白 + 小写（罗马音大小写不敏感）。"""
    return re.sub(r"\s+", "", (s or "")).lower()


async def backfill_source(anime_id: int, name_filter: bool = False,
                          group: str | None = None, site: str | None = None) -> dict:
    """页面入口：整段登记在途（从第一次读主键到最后一次写回），理由见 `engine.in_flight`。(R33)"""
    with engine.in_flight("补齐该源"):
        return await _backfill_source_inner(anime_id, name_filter=name_filter, group=group, site=site)


def _names_close(a: set, b: set) -> bool:
    """两组归一化番名是否"像同一部"：有一个互相包含（≥3 字）即算。只给补齐里【别的组】的结果用 ——
    那些标题本来就各写各的（译名、加不加季号），逐字相等太严，一条都对不上。
    r39 生产副本：下限取 2 时不同番之间多出 7 对误配（挑定组补齐会把别的番的种子挂进来直接下、占住集号），
    取 3~6 结果相同 —— 3 是平台下沿，有意保持常量（DECISIONS E-72）。"""
    return any((x in y or y in x) and min(len(x), len(y)) >= 3 for x in a for y in b)


async def _backfill_source_inner(anime_id: int, name_filter: bool = False,
                                 group: str | None = None, site: str | None = None,
                                 only_eps: dict | None = None) -> dict:
    """『补齐该源』/『自动补齐』：去 nyaa/Mikan 按名搜『该源』的种子，把漏收的补进这部番。

    该源 = 锁定源(pref_source)；没锁则取该番最高优先级的源。搜到的按 hash 去重、【季号过滤】（挡 S1/S2 混淆），
    name_filter=True(『自动补齐』按钮) 再加【番名近似过滤】挡同名衍生作；新的入库 pending 且把番置 confirmed=False（复用待确认
    审核，不自动下——交给用户点『确认下载』）。已忽略(rejected)的番不改订阅态。

    【搜索不再按源组白名单过滤】(r37 #10) 以前别的组的结果在解析阶段就被白名单丢掉，界面只说"没有新种子可补"
    —— 尼古喵喵锁 ANi、ANi 停在第 7 集，而 NEST 等组都发到了第 12 集，用户无从得知。现在目标组照旧入库，
    其他组只统计不入库：返回 others = [{group, site, eps, sample}]（只列本番还没下过的正集），页面据此让用户挑。

    group + site：用户从 others 里挑定了一个组 → 只搜那个站，把该组【本番还没下过的正集】入库并直接各下一份
    （每集一份，优先命中本番『版本』关键词的那条）；不把番打回待确认 —— 这是用户点名要的，不必再审一遍。

    【『自动补齐』对在追的番直接下】(r37 后续) name_filter=True 且番正在追（已确认、未忽略、没下齐停订）时，
    补到的正集【不打回待确认】，直接各下一份（锁定源/版本关键词照常生效）。打回待确认的初衷是"宽松补齐会把
    同名的别的作品搜进来（攻壳机动队搜进 SAC_2045），要人过目"—— 而『自动补齐』本来就多一道番名过滤；
    真库上补 8 部番，每部都要"补齐 → 待确认 → 确认下载"点两遍。宽松的『补齐该源』保持原样。

    返回 {found, kept, ingested, sites, others, too_old, no_time[, downloaded][, to_confirm][, direct]}。
    no_time：自动补齐因为没有发布时间（判断不了是不是本季的）而没收的目标组条数。

    only_eps（只给后台 autofill_gaps 用）：{集号: (最早, 最晚) 发布日期}。给了就在上面全部过滤之后再挡一遍，
    只收：归一后的集号是其中的正整数集、发布日期落在［最早, 最晚）里（没有发布时间的一律不收）；入库这一刻番仍在追；
    只收目标组本身（组名精确相等，不按子串）、锁了源的只收锁定组；设了版本关键词的只收命中的（锁定源 / 关键词取入库这一刻的）。
    挡下的不入库，条数记进返回值 gated；"番名 集号"补搜只搜 only_eps 里的集。
    后几条是因为入库就算"见过这一集"、缺集提示随之消失 —— 收进来却不会被下（或把番打回待确认）的那份会把缺集藏起来。"""
    from sources import SEARCH_URL, SOURCES

    with get_session() as s:
        a = s.get(Anime, anime_id)
        if a is None:
            return {"found": 0, "kept": 0, "ingested": 0, "sites": [], "others": [], "error": "番不存在"}
        rows = list(s.exec(select(AnimeTorrent).where(AnimeTorrent.anime_id == anime_id)))
        pref, quarter, kw = a.pref_source, a.quarter, a.pref_keyword
        jp, dn, title, bgm_season = a.jp_name, a.display_name, a.title, a.season

    # 目标源(组名)+站点：锁定源→只补该源；没锁→补最高优先级的源（Mikan 群组同优先级即并列全取）
    tors = [(t.source, t.site, t.priority or 0) for t in rows if t.source]
    if pref:
        targets = [(src, site_) for src, site_, _ in tors if pref == (src or "")]
        target_pri = max((pr for src, _, pr in tors if pref == (src or "")), default=0)
    else:
        maxpri = max((pr for _, _, pr in tors), default=0)
        targets = [(src, site_) for src, site_, pr in tors if pr == maxpri]
        target_pri = maxpri
    # 搜索名：【先用该源自己的种子标题提取】(search_query_names：剥集号、全括号命名走块级兜底)——补齐要找的
    # 正是这个组的发布，用它自己的写法最容易命中；bgm 规范名(jp/dn)常带罗马数字/日文副标题，在种子站往往
    # 一条都搜不到，故退到后面做保底。取该源最近 3 条种子（同组各集名字基本一样，去重后就一两个；多取一点
    # 是为了兜住组中途改名）。挑定别的组时也用这同一批词 —— others 就是用它们搜出来的。
    tset = set(targets)
    src_rows = sorted((t for t in rows if (t.source, t.site) in tset),
                      key=lambda t: t.created_at, reverse=True)
    names: list[str] = []
    for t in src_rows[:3]:
        for n in search_query_names(t.raw_title):
            if n not in names:
                names.append(n)
    for n in (jp, dn):                    # bgm 规范名（先日/中，再罗马音）殿后保底
        if n and n not in names:
            names.append(n)
    if group:
        # 【补进来的种子要带上该源本来的优先级】库里没出现过的组没有优先级，落 0
        target_pri = max((pr for src, _, pr in tors if src == group), default=0)
        targets = [(group, site)]
    # 【补进来的种子要带上该源本来的优先级】否则一律落 priority=0：pick_best 按优先级降序挑，
    # 补齐回来的高优先级源（如 ANi=100）会输给库里任何一条已有的低优先级待下，
    # 于是"补齐该源"补是补到了，真正被下的还是别人——功能等于白做。
    site_groups: dict = {}
    for src, site_ in targets:
        site_groups.setdefault(site_, set()).add(src)
    if not site_groups:
        return {"found": 0, "kept": 0, "ingested": 0, "sites": [], "others": [],
                "error": "该番还没有任何来源，无法判断去哪搜"}
    # 季号过滤基准：用本番种子【实际解析出的季号】而非 bgm 纠正后的 a.season——否则锁定源的续季番若种子标题
    # 无季标记(解析成 season=1)，会与 a.season=2 全对不上而假阴、补齐永远搜不到。
    # 【再并上 a.season】反过来的情形同样假阴：库里那个组写『剑圣II』（解析成第 1 季），别的组老老实实写
    # 『第二季』（第 2 季）—— 乡下大叔剑圣 2 的猎户压制部就这样被当成别的季整组丢掉。
    existing_seasons = {t.season for t in rows} | ({bgm_season} if bgm_season else set())
    queries = [n for n in names if len(n.replace(" ", "")) >= 2][:5]   # 限 5 个查询(×站点数=请求数)，别打太多
    if not queries:
        return {"found": 0, "kept": 0, "ingested": 0, "sites": [], "others": [], "error": "没有可搜索的番名"}

    # 抓取：按站构造搜索源，复用 RssSource._parse（合集过滤/hash 校验）。【不传白名单】，目标组在下面分拣。
    # 普通补齐两个站都搜（别的组的结果要统计）；挑定了组就只搜它所在的站。
    # 各 (site × 查询名) 并发抓，墙钟=最慢一次而非累加，避免最坏 ~10×30s 串行阻塞几分钟。
    # 【查表而不是 if/elif】以前这里是本文件的"唯一分站处"，漏改的后果是静默 return []：
    # 详情页点『补齐』永远返回 0 条，日志里一个字都没有。
    async def _fetch_one(site_, q):
        cls, search = SOURCES.get(site_), SEARCH_URL.get(site_)
        if cls is None or search is None:
            log.warning("补齐：站点 %s 没有搜索入口，跳过", site_)
            return []
        try:
            src_obj = cls("补齐", search(q), priority=target_pri, subgroups=[], title_filter=[])
            return await src_obj.fetch()
        except Exception as e:
            log.warning("补齐搜索失败 site=%s q=%s: %s", site_, q, e)
            return []

    search_sites = list(site_groups) if group else list(SEARCH_URL)
    tasks = [_fetch_one(site_, q) for site_ in search_sites for q in queries]
    found: dict = {}
    for items in await asyncio.gather(*tasks):
        for it in items:
            found.setdefault(it.info_hash, it)
    # 【已知缺的集再按"名字 + 集号"补搜一轮】nyaa 的 RSS 搜索只回最近 75 条：一季 12 集 × 十来个组 ×
    # 每组好几个版本，早几周的集早被挤出第一页（无自觉圣女第 8 集带中文字幕的那个版本就这样一直搜不到）。
    # 【不看第一轮有没有搜到这一集】第一轮里可能只搜到了这一集的生肉/英文字幕版，真正要的版本还在后面几页。
    # 最多补 ANIME_BACKFILL_EXTRA_EPS 集（默认 4，0=不补搜）、只用前两个搜索名，免得请求数翻几倍。
    # 占槽的别季行（_slot_impostor，r39 A6）不算见过：第三季的 9..12 被第一季旧行占着时也要补搜。只会多搜几集，不改入库判据。
    # 标了『不属于本季』的（E-77 C）同样不算见过（与 _counts_as_seen 同口径）。
    seen_rows = [t for t in rows if t.episode and t.episode >= 1 and float(t.episode).is_integer()
                 and not t.foreign_season and not _slot_impostor(a, t)]
    seen_eps = {int(t.episode) for t in seen_rows}
    src_eps: dict = {}       # 绝对编号续作中间的洞（_bracket_holes），与缺集提示同一个形状
    for t in seen_rows:
        if t.source:
            src_eps.setdefault(t.source, set()).add(int(t.episode))
    # 后台补缺（only_eps）只补搜它要的那几集：别的缺集搜到了也一定被条目闸挡掉，额度会挤掉排在后面的真缺集
    extra = (sorted(only_eps) if only_eps is not None
             else missing_episodes(a, seen_eps, holes=_bracket_holes(src_eps, seen_eps)))[:config.ANIME_BACKFILL_EXTRA_EPS]
    if extra:
        # 集号按偏移折过的番，标题里写的可能是全系列号（第 8 集写成 20）：两个号都搜
        nums = [n for e in extra for n in ((e, e + a.ep_offset) if _foldable(a) else (e,))]
        more = [_fetch_one(site_, f"{q} {n:02d}") for site_ in search_sites for q in queries[:2] for n in nums]
        for items in await asyncio.gather(*more):
            for it in items:
                found.setdefault(it.info_hash, it)

    def _is_target(it) -> bool:
        return any(kw_match(g, it.source or "") for g in site_groups.get(it.site, ()))

    # 过滤：季号一致（挡 S1/S2 混淆）+ name_filter 番名近似（挡同名衍生作/恶搞）
    ref_names = ({_norm_name(x) for x in (jp, dn, title) if x}
                 | {_norm_name(t.anime_title) for t in rows if t.anime_title})
    # 判"别的组的结果像不像同一部"时，再并上本番现有种子标题里提取的搜索名（含罗马音）：
    # 只写罗马音的组（Erai-raws『Mujikaku Seijo wa Kyou mo …』）与 bgm 的日文/中文名、库里解析出的中文名
    # 一个都对不上，以前整组被当成别的作品丢掉 —— 无自觉圣女第 8 集只有它带中文字幕（Nix-Raws 跳过了这一集）。
    ref_close = ref_names | {_norm_name(n) for n in names}
    ref_all = [*(a.aka or "").split("\n"), jp, dn, title, *names, *{t.anime_title for t in rows}]
    # 【"这一集已有"按 dedup_key 算，与 flush / 计划 / 即时同集闸同口径】(r39 D8) 以前是裸集号：歧义段
    # （O<T 的番在 (O,T] 上两套编号重叠）里 ANi 的绝对号『13』会把 NEST 真正的第 13 集当成已下丢掉，others 里也看不到。
    # a 是 await 之前的快照，只读 ep_offset/total_episodes。歧义番(O<T)一条都不折，故 it.episode 的原始号不会错位。
    # 有着落含"该集已删"（E-73）：用户不要的集，补齐也不该再列/再下。
    amb = ambiguous_range(a)
    have_keys = {dedup_key(amb, 0, t.episode, t.source)[1:] for t in rows if _covered(t)}
    # 【挡前几季的同号集】(r38) 站内搜索把这个系列各季的发布一起搜回来，而不少组（ANi）各季都用同一个
    # 标题、不写第几季 —— 季号过滤对它们形同虚设。真库：100 个女朋友第三季补齐时把 2023 年第一季、
    # 2025 年第二季的 24 集全收进来并下进了第三季目录；更糟的是第一季的『- 05』占住了第 5 集，
    # 第三季真正的第 5 集来了也会被『这一集已有』挡掉。发布时间早于本季开播日 N 天的不收
    # （只在补齐这里挡：RSS 收到的都是新发布，不受影响；Netflix 那种先播后上电视的也只影响补齐）。
    # 『发布远远晚于本季播出窗口』那一头（绑错季）沿用 _episode_cannot_belong。
    aired = _parse_date(a.air_date)
    early_days = max(0, config.ANIME_BACKFILL_PREAIR_DAYS)
    early_cut = (aired - timedelta(days=early_days)) if (aired and early_days) else None

    def _wrong_season(it) -> bool:
        rt = getattr(it, "release_time", None)
        if early_cut and rt and rt.date() < early_cut:
            return True
        return _episode_cannot_belong(a, it)

    def _missing(it) -> bool:
        return dedup_key(amb, 0, it.episode, it.source or "")[1:] not in have_keys

    kept, other_hits = [], {}
    too_old = no_time = unlike = 0
    for it in found.values():
        if it.season not in existing_seasons:
            continue
        if _wrong_season(it):
            too_old += 1
            continue
        res = {_norm_name(it.anime_title)} | {_norm_name(x) for x in (it.search_names or [])}
        if _is_target(it):
            if not _alike([it.anime_title, *(it.search_names or [])], ref_all):
                unlike += 1       # 站内搜索是按词匹配的，搜回来的常有八竿子打不着的作品；收进来就混在一起了（R45）
                continue
            if group and not _names_close(res, ref_close):
                continue          # 挑定的组本来就没在本番出现过，名字也得像，别把同组别的番挂进来
            if name_filter and not (ref_names & res):
                continue
            if group and not (auto_downloadable_ep(it.episode) and _missing(it)):
                continue          # 挑定的组只要本番还没下过的正集
            if name_filter and not group and early_cut and getattr(it, "release_time", None) is None:
                # 【自动补齐不收没有发布时间的】(r39 DEC1x) _wrong_season 在没时间时只能放过，而自动补齐对在追的番
                # 直接下 —— 前几季的同号集一旦先下，本季真正那一集来了会被同集闸永久挡住（r38 记过）。
                # 判不了就不收，交给宽松的『补齐该源』（转待确认人工过目）。与订阅态脱钩：抓取期间番被确认也不影响。
                # PREAIR_DAYS=0 或番没有 air_date（early_cut 为空）时用户本就没开时间判据，不挡。挑定组同类风险只报不改。
                no_time += 1
                continue
            kept.append(it)
        elif (auto_downloadable_ep(it.episode) and _missing(it)
              and _names_close(res, ref_close)):
            g = other_hits.setdefault((it.source or "?", it.site), {"eps": set(), "sample": it.raw_title})
            g["eps"].add(int(it.episode) if float(it.episode).is_integer() else it.episode)
    others = sorted(({"group": g, "site": st, "eps": sorted(v["eps"]), "sample": v["sample"]}
                     for (g, st), v in other_hits.items()),
                    key=lambda x: (-len(x["eps"]), x["group"]))[:8]

    # 入库：hash 去重、anime_id 直挂、不登 alias、status=pending
    ingested = 0
    to_confirm = False
    new_ids: list[int] = []
    with get_session() as s:
        a_now = s.get(Anime, anime_id)   # 重取：await 抓取期间该番可能被合并/删除，别把种子插到悬空 anime_id 上
        if a_now is None:
            return {"found": len(found), "kept": len(kept), "ingested": 0, "others": others,
                    "sites": list(site_groups), "error": "该番已被合并或删除，补齐取消"}
        stolen = gated = 0
        if only_eps is not None:
            # 锁定源 / 版本关键词按入库这一刻的：抓取那几十秒里用户改了，按旧偏好收进来的那份交付时会被放行前复核挡下、
            # 留在待下永远不下，缺集提示却已消失。下面的交付（lock=pref、kw）随之用同一份
            pref, kw = a_now.pref_source, a_now.pref_keyword
        for it in kept:
            if s.exec(select(AnimeTorrent).where(AnimeTorrent.info_hash == it.info_hash)).first():
                continue
            # 【绝不抢别的番的种子】站内搜索是词级 AND，同一字幕组的续作/剧场版/衍生作很容易一起命中，
            # 而这里是拿 anime_id 硬挂入库、不查对照表。一旦挂错，这条 hash 就被本番占死：真正属于
            # 它的那部番之后走 process_item 会在 hash 去重处静默 return False，永远收不到它。
            # 对照表已明确指向【另一部番】的条目一律跳过。这与两个补齐按钮的松紧无关（那是"要不要再做
            # 番名近似"的取舍），纯粹是归属正确性，两边都该守。
            owner = s.exec(select(AnimeAlias).where(       # 同 process_item：键要按列长截断
                AnimeAlias.title == alias_key(it.anime_title),
                AnimeAlias.season == it.season)).first()
            if owner is not None and owner.anime_id != anime_id:
                stolen += 1
                continue
            if only_eps is not None:
                # 归一后的集号：没有 episode_abs 时 _learn_and_normalize_episode 只折算、不学 offset（学要 episode_abs），
                # 先看一眼不动库；有 episode_abs 时它返回的就是原集号 —— 被挡下的条目不该改本番的 ep_offset
                ep = it.episode if it.episode_abs else _learn_and_normalize_episode(s, a_now, it)
                k = int(ep) if isinstance(ep, (int, float)) and ep >= 1 and float(ep).is_integer() else None
                rt, win = getattr(it, "release_time", None), only_eps.get(k)
                # 目标组按精确相等认：_is_target 是子串匹配，没锁源时库里是 ANi 就会把 Kanimiso 当成目标组
                if (win is None or rt is None or not (win[0] <= rt.date() < win[1]) or not is_subscribed(a_now)
                        or (it.source or "") not in site_groups.get(it.site, ())
                        or (pref and (it.source or "") != pref) or (kw and not _kw_match(kw, it.raw_title))):
                    gated += 1
                    continue
            if _set_aside_last_season(s, a_now, it):
                s.commit()
                too_old += 1
                continue
            row = AnimeTorrent(
                info_hash=it.info_hash, anime_id=anime_id, source=it.source, site=it.site,
                anime_title=it.anime_title, raw_title=it.raw_title, season=it.season,
                # 与 process_item 同口径做跨源集号归一，否则补齐进来的绝对编号种子会绕过它
                episode=_learn_and_normalize_episode(s, a_now, it), quarter=quarter or it.quarter,
                download_url=it.download_url, release_time=it.release_time,
                priority=it.priority, status="pending")
            s.add(row)
            try:
                s.commit()
                ingested += 1
                new_ids.append(row.id)
                _warn_unknown_episode(it)   # 补齐是第二个入库口，不走 process_item
            except IntegrityError:
                s.rollback()
        direct = bool(name_filter and not group and is_subscribed(a_now))
        if ingested and not group and not direct and not a_now.rejected:   # 有新货且未忽略(实时态) → 转待确认，复用审核流、别自动下
            if a_now.confirmed:   # 本来就在待确认的不覆写：原先那个原因（如疑似绑错季）仍然成立、更要紧
                a_now.confirm_reason = "backfill"
            a_now.confirmed = False
            s.add(a_now)
            s.commit()
            to_confirm = True
    out = {"found": len(found), "kept": len(kept), "ingested": ingested, "stolen": stolen,
           "sites": list(site_groups), "to_confirm": to_confirm, "others": others, "direct": direct,
           "too_old": too_old, "no_time": no_time, "unlike": unlike}
    if only_eps is not None:
        out["gated"] = gated
    if group:
        out["downloaded"] = await _download_new_rows(anime_id, new_ids, kw)
    elif direct and new_ids:
        # 锁了源就只下锁定组的那份：目标组按子串认（锁『喵萌奶茶屋』时『喵萌奶茶屋&LoliHouse』也会被收进来），
        # 而后台放行用的是精确相等 —— 联合发布那份一旦先下，锁定组真正的那一集就被『这一集已有』永久挡住
        out["downloaded"] = await _download_new_rows(anime_id, new_ids, kw, strict_kw=True, lock=pref)
    log.info("补齐 anime=%s 番名过滤=%s%s：搜到 %d（站 %s）→ 留 %d → 入库 %d%s%s%s%s%s%s",
             anime_id, name_filter, f" 指定组={group}@{site}" if group else "",
             len(found), list(site_groups), len(kept), ingested,
             f"（另跳过 {stolen} 条：对照表显示属于别的番）" if stolen else "",
             f"（另跳过 {unlike} 条：名字和本番不像，是搜到的别的作品）" if unlike else "",
             f"（另跳过 {too_old} 条：发布时间不在本季的播出期，多半是前几季的同号集）" if too_old else "",
             f"（另跳过 {no_time} 条：没有发布时间、判断不了是不是本季的，自动补齐不收）" if no_time else "",
             f"（另跳过 {gated} 条：不是缺的那几集、发布时间对不上、或不是锁定组/版本）" if gated else "",
             f"；下发 {out['downloaded']} 集" if "downloaded" in out else "")
    return out


async def _download_new_rows(anime_id: int, row_ids: list, kw: str | None = None,
                             strict_kw: bool = False, lock: str | None = None) -> int:
    """把刚入库的这几条按集各下一份（同集多个版本时先试命中『版本』关键词的）。返回交付成功的集数。
    只下【正集】、且只下本番此刻还没有一份的集（别把同集的别的版本挨个试一遍、落一串"跳过重复集"）；
    走非 force 的交付，集去重闸照常生效。strict_kw：版本关键词当硬过滤（与后台自动下同口径，『自动补齐』用）；
    否则只当偏好（用户挑定了一个组时，那个组可能没有这个版本）。lock：只下这个组的（精确相等，同后台放行）。"""
    if not row_ids or not await qb_precheck():
        return 0
    with get_session() as s:
        rows = list(s.exec(select(AnimeTorrent).where(AnimeTorrent.id.in_(row_ids))))
        # 【按 dedup_key 判"已有"、分组】(r39 D8) 与 flush / 即时同集闸同口径：歧义段里不同源的同号集是不同的两集，
        # 各下一份（挑定组时子串同时收进『X』和『X&LoliHouse』的，歧义段也会各下一份，与 flush 一致）。
        # 有着落含"该集已删"（E-73）。
        amb = ambiguous_range(s.get(Anime, anime_id))
        have = {dedup_key(amb, 0, ep, src)[1:] for ep, src in s.exec(select(
            AnimeTorrent.episode, AnimeTorrent.source).where(
            AnimeTorrent.anime_id == anime_id, _COVERED_SQL))}
    by_ep: dict = {}
    for t in rows:
        k = dedup_key(amb, 0, t.episode, t.source)[1:]
        # 刚入库的行不会带『不属于本季』；剔掉它只为与别的自动入口同口径（E-77 C，交付里的非 force 总闸照样会挡）
        if not auto_downloadable_ep(t.episode) or k in have or t.foreign_season:
            continue
        if strict_kw and kw and not _kw_match(kw, t.raw_title):
            continue
        if lock and (t.source or "") != lock:
            continue
        by_ep.setdefault(k, []).append(t)
    n = 0
    for ep in sorted(by_ep):         # 键是 (集号,) 或歧义段的 (集号, 源)：仍按集号从小到大
        # 先试命中『版本』关键词的，再先试含 ANIME_BACKFILL_PREFER（默认 1080）的（Erai-raws 这类组同一集
        # 发 1080p/720p/480p 好几个版本，按入库顺序挑会挑到 480p）；留空=不偏好、按入库顺序
        prefer = config.ANIME_BACKFILL_PREFER
        cands = sorted(by_ep[ep], key=lambda t: (not (kw and _kw_match(kw, t.raw_title)),
                                                 not _kw_match(prefer, t.raw_title), t.id))
        for t in cands:
            # 放行前复核(r39 D4)：自动补齐(strict_kw)与后台同口径要复核；用户挑定了组的是有意越过锁定/关键词/订阅，不复核
            ok = await download_anime_torrent(t.id, prefs_gate=strict_kw)
            if ok:
                n += 1
                break
            if ok is None:
                return n         # 系统性失败（qB 掉线/路径配错）：当场收手，理由见 _download_candidates
    return n


# 番 id → 上次后台自动补缺集的时刻。每次 autofill_gaps 开头剔掉满 24 小时的，所以最多是"24 小时内试过的番"那么多条。
_autofill_tried: dict[int, datetime] = {}


async def autofill_gaps(max_anime: int = 3) -> dict:
    """巡检：在追的番缺集出现满 ANIME_GAP_AUTOFILL_DAYS 天，后台照『自动补齐』去搜原来那个组，只补缺的那几集。
    返回 {"tried": [番 id…], "filled": {番 id: [补回的集号…]}[, "blocked": 原因]}。

    对象：episode_gaps 减去 slot_held_gaps（槽位被别季旧行占着的，补回来也被同集闸挡住、反而让缺集提示消失）。
    全局闸：采集总开关关着（暂停期间 flush / 修正版 / 锁源兜底都随采集停了，源健康信号也还是暂停前的旧值）；
    有源在连续失败、或上一轮有源没抓到（缺集可能只是还没抓到）—— 本轮一部都不补。
    番级闸全过才补，任一判不准就整部不碰、只留缺集提醒（与 lock_fallback_plan 的番级闸同一套）：
    总集数已知；没有集号歧义段；有 air_date；episode_numbering_conflict 为空；binding_looks_wrong 为假；
    锁了源的，还要锁定组已发到最后一集（最大集号 ≥ 总集数）、别的组没有被锁挡住的集（locked_out_candidates 为空）、
    且 FEED_GAPS 里没有与［锁定组最新入库, 现在］相交的断档 —— 补回来的锁定组旧集入库时间是今天，会让锁源兜底的
    『锁定组停更满 N 天』重新起算、把静默期里的断档挪出窗口（兜底被推迟、断档闸被后台自己放开）；还会被
    locked_out_episodes 当成"锁定组这几天也在发"，把之后 ANIME_LOCK_SYNC_DAYS 天内别组新到的、锁定组最大集号之后的集
    当成两套编号同步而永久豁免（锁定组若就此停更，那一集不提醒也不兜底）。锁定组已发到最后一集时没有这样的集
    （豁免只作用于大于锁定组最大集号的集，兜底只管不超过总集数的集）。这类番交给锁源兜底和人。
    集级（全过才补这一集）：集号不超过总集数（绝对编号分支把缺集数在末尾，超出的号多半是下一季的集）；
    这一集没有被用户排除过的行（用户处理过的集不替他做主，同锁源兜底）；库里见过的集里有带发布时间的；
    应播日 = air_date + 7(k−1) 天，今天距它满 ANIME_GAP_SLACK_WEEKS 周 + ANIME_GAP_AUTOFILL_DAYS 天。
    发布日窗口（only_eps[k] = [最早, 最晚)）：est = 离 k 最近的已见集 n 的最早发布日 + 7(k−n) 天；
    最早 = max(应播日, est) − ANIME_BACKFILL_PREAIR_DAYS 天，最晚 = min(应播日, est) + 总集数 周。
    只按 air_date 推会被别季的 air_date（绑到前一季的条目、bgm 记的是先行上映日）带偏，前一季同号集"时间正好对得上"；
    拿库里相邻集的实际发布日校准，两者差得远时窗口自然变空、这一集不补。最晚那头挡后一季同号集：同标题的下一季
    最早也要等本季播完，它的第 k 集不会早于应播日 + 总集数 周。其余条目闸见 _backfill_source_inner 的 only_eps。
    开播前余量在这里封顶到 7×总集数−1 天：调得再大，最早那头也不会退到前一季同号集的发布日。
    同一部番 24 小时内只试一次（搜不到的不会每轮巡检都去打一遍种子站）；一次最多 max_anime 部，缺得多的先补。
    补回了才推一条（事件同缺集 gap）；没补到不推，原有的缺集提醒照旧。
    副作用：补回的旧集入库时间是今天，sweep_idle 按最新入库时间判断更，断更提醒从这天重新起算
    （订阅地址失效这类"不报错只是没新集"的故障下会被推迟；每补回一集前后各有缺集 / 自动补回的推送，不是静默）。"""
    days = config.ANIME_GAP_AUTOFILL_DAYS
    out: dict = {"tried": [], "filled": {}}
    if days <= 0:
        return out
    if not config.ANIME_POLL_ENABLED:
        out["blocked"] = "采集已暂停"
    elif health.failing_sources() or (config.ANIME_POLL_FAILED or "").strip():
        out["blocked"] = "有订阅源抓取失败"
    if out.get("blocked"):
        log.info("缺集自动补：%s，本轮不补", out["blocked"])
        return out
    now = datetime.now()
    for aid, at in list(_autofill_tried.items()):
        if now - at >= timedelta(hours=24):
            _autofill_tried.pop(aid, None)
    wait = max(0, config.ANIME_GAP_SLACK_WEEKS) * 7 + days
    with engine.in_flight("后台缺集自动补"):
        with get_session() as s:
            animes = list(s.exec(select(Anime).options(_NO_SUMMARY).where(*subscribed_where())))
        gaps = episode_gaps(animes)
        held = slot_held_gaps(gaps)
        by_id = {a.id: a for a in animes}
        rel: dict = {}       # {番 id: {集号: 这一集最早的发布日}}，只取算"见过"的行（_counts_as_seen 同口径）
        handled: dict = {}   # {番 id: {用户排除过的集号}}
        if gaps:
            with get_session() as s:
                rows = list(s.exec(select(AnimeTorrent.anime_id, AnimeTorrent.episode, AnimeTorrent.status,
                                          AnimeTorrent.release_time, AnimeTorrent.foreign_season).where(
                    AnimeTorrent.anime_id.in_(list(gaps)), AnimeTorrent.episode >= 1)))
            for aid, ep, st, rt, foreign in rows:
                if not float(ep).is_integer():
                    continue
                if st == "excluded":
                    handled.setdefault(aid, set()).add(int(ep))
                if rt is not None and _counts_as_seen(by_id[aid], ep, st, rt, foreign):
                    d = rel.setdefault(aid, {})
                    d[int(ep)] = min(d.get(int(ep), rt.date()), rt.date())
        plan = []
        for a in animes:
            aired = _parse_date(a.air_date)
            if (a.id in _autofill_tried or a.id not in gaps or not a.total_episodes or aired is None
                    or ambiguous_range(a) is not None):
                continue
            seen_rel = rel.get(a.id, {})
            # 余量不超过一季的长度：前一季同号集比应播日早约 总集数 周，余量再大窗口就会把它收进来
            early = timedelta(days=min(max(0, config.ANIME_BACKFILL_PREAIR_DAYS), 7 * a.total_episodes - 1))
            only = {}
            for k in gaps[a.id]:
                due = aired + timedelta(days=7 * (k - 1 - _abs_off(a)))
                near = min(seen_rel, key=lambda n: (abs(n - k), n), default=None)
                if (k > last_ep(a) or k in held.get(a.id, ()) or k in handled.get(a.id, ())
                        or near is None or (now.date() - due).days < wait):
                    continue
                est = seen_rel[near] + timedelta(days=7 * (k - near))
                lo, hi = max(due, est) - early, min(due, est) + timedelta(weeks=a.total_episodes)
                if lo < hi:
                    only[k] = (lo, hi)
            if only:
                plan.append((a, only))
        plan.sort(key=lambda p: (-len(p[1]), p[0].id))
        for a, only in plan:
            if len(out["tried"]) >= max_anime:
                break
            if episode_numbering_conflict(a.id):
                continue
            with get_session() as s:
                if binding_looks_wrong(s, a):
                    continue
                lock_at, lock_max = s.exec(select(func.max(AnimeTorrent.created_at),
                                                  func.max(AnimeTorrent.episode)).where(
                    AnimeTorrent.anime_id == a.id, AnimeTorrent.source == a.pref_source,
                    AnimeTorrent.foreign_season == False)).one() if a.pref_source else (None, None)   # noqa: E712
            # 锁定组还没发到最后一集：locked_out_episodes 的『两套编号同步在发』豁免按锁定组行的入库时间判，补回来的
            # 旧集入库时间是今天，之后 ANIME_LOCK_SYNC_DAYS 天内别组首次入库的、锁定组最大集号之后的集会被永久豁免（不提醒、不兜底）
            if a.pref_source and ((lock_max or 0) < last_ep(a) or locked_out_candidates(a.id)
                                  or (lock_at and _gaps_overlap(health.gaps(), lock_at, now))):
                continue
            _autofill_tried[a.id] = datetime.now()
            out["tried"].append(a.id)
            res = await _backfill_source_inner(a.id, name_filter=True, only_eps=only)
            got = []
            if res.get("downloaded"):
                with get_session() as s:
                    got = sorted({int(e) for e in s.exec(select(AnimeTorrent.episode).where(
                        AnimeTorrent.anime_id == a.id, AnimeTorrent.episode.in_([float(k) for k in only]),
                        AnimeTorrent.status.in_(HAVE_STATUSES), AnimeTorrent.foreign_season == False))})   # noqa: E712
            log.info("缺集自动补：《%s》搜第 %s 集 → %s", display_of(a), ep_ranges(sorted(only)),
                     f"补回第 {ep_ranges(got)} 集" if got else "没补到（缺集提醒照旧）")
            if got:
                out["filled"][a.id] = got
                await notify_event("gap", f"《{display_of(a)}》自动补回了第 {ep_ranges(got)} 集",
                                   key=f"{a.id}:auto:{','.join(str(e) for e in got)}",
                                   cooldown=config.ALERT_REPEAT_DAYS * 86400)
    return out


async def download_locked_out(anime_id: int) -> int:
    """页面入口（详情页『只补这几集』）：整段登记在途，理由见 `engine.in_flight`。"""
    with engine.in_flight("补锁源缺集"):
        return await _download_locked_out_inner(anime_id)


def locked_out_candidates(anime_id: int) -> dict:
    """锁定源之后（或锁定组中间跳过的）、别的组已有而本番一份都没下过的正集：{集号: [按该先试哪个排好的候选行…]}。
    『只补这几集』就下它们，不看 locked_out_episodes 的时间判据（那是"要不要提醒"，这里是用户已经决定要补）。
    两套集号都下过的番按季内号归集（_season_folds）：同一集的 12 与 24 是一项，不会各下一份。"""
    with get_session() as s:
        a = s.get(Anime, anime_id)
        if a is None or not a.pref_source:
            return {}
        lock = a.pref_source
        rows = list(s.exec(select(AnimeTorrent).where(AnimeTorrent.anime_id == anime_id)))
    amb = ambiguous_range(a)
    # 锁定组的『不属于本季』行（E-77 C）不算它发过的集，与 locked_out_episodes 同口径；候选里的别季行由 _download_candidates 剔掉
    fold = _season_folds([anime_id]).get(anime_id)
    lock_eps = {_fold_ep(t.episode, fold) for t in rows if (t.source or "") == lock and t.episode and t.episode > 0
                and not t.foreign_season}
    lock_max = max(lock_eps, default=0)
    have = {dedup_key(amb, 0, t.episode, t.source)[1:] for t in rows if _covered(t)}   # 含该集已删(E-73)
    folded_have = {_fold_ep(t.episode, fold) for t in rows if _covered(t)} if fold else set()
    cands = [t for t in rows if t.status in DOWNLOADABLE_STATUSES and (t.source or "") != lock
             and t.episode is not None and t.episode > 0
             and _lock_blocks(_fold_ep(t.episode, fold), lock_eps, lock_max)
             and _fold_ep(t.episode, fold) not in folded_have]
    out: dict = {}
    for ts in _download_candidates(cands, None, have, amb):
        if ts:
            out.setdefault(_fold_ep(ts[0].episode, fold), []).extend(ts)
    return dict(sorted(out.items()))


async def _download_locked_out_inner(anime_id: int) -> int:
    """锁定源落后时，不改锁、只把锁定源之后那几集用别的组各下一份。返回交付成功的集数。(r37 #2)"""
    plan = locked_out_candidates(anime_id)
    if not plan or not await qb_precheck():
        return 0
    n = 0
    for ts in plan.values():
        for t in ts:
            ok = await download_anime_torrent(t.id, prefs_gate=False)   # 有意越过锁定源，不做放行前复核(r39 D4)
            if ok:
                n += 1
                break
            if ok is None:
                return n
    return n


async def sync_qb_status(manual: bool = False) -> int | None:
    """从 qB 同步 TV 种子实时态（剧场版走 movies.sync_qb_status）。"""
    return await engine.sync_qb_status(AnimeTorrent, manual=manual)


def anime_save_path(anime_id: int) -> str | None:
    """该番当前的归档目录（build_save_path 结果：[子目录]/[季度]/番名/[Season N]）；算不出返回 None。

    与 download_anime_torrent 同走 _anime_path_parts(a, t)，但 t 不同：这里是【最新种子行】，下载入口是
    【正在交付的那一条】。已识别的番两者一致（季度/名字全取自 Anime）；**未识别的番**回退到各自种子的解析名，
    不同来源的种子可能算出不同目录 —— 显示/relocate 目标与实际落地在这一类上并不严格一致（B2 的承诺
    只对已识别的番成立；要不要让下载也按最新行算，见 DECISIONS E-62）。
    """
    with get_session() as s:
        a = s.get(Anime, anime_id)
        if a is None:
            return None
        t = s.exec(select(AnimeTorrent).where(AnimeTorrent.anime_id == anime_id)
                   .order_by(AnimeTorrent.created_at.desc())).first()   # 最新种子行，供缺元数据时回退，同下载口径
        quarter, folder, season = _anime_path_parts(a, t)
    return engine.build_save_path(quarter, folder, season=season,
                                  sub_dir=config.ANIME_DOWN_PATH)


def _placed_anime_rows(s) -> list:
    """盘上有文件、且记着落点的行 [(anime_id, save_path, episode)]：HAVE、未归档、save_path 非空。
    选行口径同 engine.rows_in_wrong_dir。目录分裂的快照与计数共用这一句——两边选的行必须是同一批。
    episode 给计数按集去重用（同一集两个版本只算一集）。"""
    return list(s.exec(select(AnimeTorrent.anime_id, AnimeTorrent.save_path, AnimeTorrent.episode).where(
        AnimeTorrent.status.in_(HAVE_STATUSES), AnimeTorrent.archived_at.is_(None),
        AnimeTorrent.save_path != "")))


def anime_path_snapshot() -> dict:
    """改设置【之前】按旧规则算的归档目录 {anime_id: 路径或 None}，只取盘上有在位文件的番。(r39 U7)

    给 anime_split_count 当基准：要报的是【这次改动造成的】分裂，旧目录只能在 set_many 之前算。
    先在一个 session 里取齐 id、关掉，再逐个调 anime_save_path（它自己开 session）——不嵌套。
    生产副本上约 73ms，所以设置页只在路径相关的键【确实会变】时才调。
    """
    with get_session() as s:
        ids = {aid for aid, _, _ in _placed_anime_rows(s)}
    return {aid: anime_save_path(aid) for aid in ids}


def anime_split_count(before: dict) -> tuple[int, int, int]:
    """这次改设置让多少已下文件和之后的新集分到两个目录：(番数, 集数, 其中在追的番数)。(r39 U7)

    只数【这次改动造成的】行：改之前在位（same_dir(save_path, 旧目录)）、改之后不在位（新目录不同）。
    改之前就不在位的行（rows_in_wrong_dir 文档里的 #96 那种）不算——不是这次改的，『改回原值即可』对它不成立。
    比较走 same_dir：DOWN_PATH 只是换了分隔符/大小写的写法（E:\\ ↔ E:/）物理目录没变，不能报。
    新旧任一侧算不出目录（None）的番整部跳过，before 里没有的番（快照之后才有文件）也跳过：宁可漏报。
    集数按 (番, 集号) 去重：文案写的是『M 集』，同一集两个版本按行计会把数报大(r39 F36)。
    特别篇(-1)/未知(-2) 的集号不标识具体哪一集（两条 -1 往往是两个不同的特别篇、两条 -2 是两个合集），
    按集号去重会把不同内容并成一条，所以这两类逐条计。
    在追用 confirmed_anime_ids（subscribed_where，is_subscribed 的 SQL 版，两者同口径）。
    """
    with get_session() as s:
        rows = [(aid, sp, ep) for aid, sp, ep in _placed_anime_rows(s) if before.get(aid)]
    after = {aid: anime_save_path(aid) for aid in {aid for aid, _, _ in rows}}
    split = [(aid, ep) for aid, sp, ep in rows
             if after[aid] and engine.same_dir(sp, before[aid]) and not engine.same_dir(sp, after[aid])]
    ids = {aid for aid, _ in split}
    n_eps = len({k for k in split if k[1] >= 0}) + sum(1 for _, ep in split if ep < 0)
    return len(ids), n_eps, len(confirmed_anime_ids(ids))


async def relocate_anime(anime_id: int, old_path: str | None = None) -> dict:
    """把该番已下/在下/停滞的种子移到当前归档目录（改季度/重绑后调用；调用方应已落新 a.quarter/名/季号）。
    实现见 engine.relocate（两条线共用）。返回 {new_path, old_path, moved, redownload, redownload_dirs,
    stalled_dirs, untracked, in_place, failed, stalled_kept, special_kept, foreign_kept, delivering, fail_code?, error?}，
    各键含义以 engine.relocate 的 docstring 为准。
    页面入口：整段登记在途，理由见 `engine.in_flight`（跨 await 的那段在 engine.relocate 里：
    读 (id, hash) → await setLocation → 按 id 写 save_path）。(R33 对抗审计补)"""
    with engine.in_flight("移动归档目录"):
        return await engine.relocate(AnimeTorrent, AnimeTorrent.anime_id, anime_id,
                                     anime_save_path(anime_id), old_path, noun="集")


async def delete_anime_torrent(torrent_id: int, drop: bool = True) -> bool | str:
    """页面入口：整段登记在途，理由见 `engine.in_flight`。(R33 对抗审计补：读主键 → await qb.delete → 按主键写 deleted)"""
    with engine.in_flight("删除单集文件"):
        return await _delete_anime_torrent_inner(torrent_id, drop)


async def _delete_anime_torrent_inner(torrent_id: int, drop: bool = True) -> bool | str:
    """删除单条种子在 qB 里的文件（走 qB 接口），标记为 deleted。详情页按集删用。

    deleted 是用户主动删除的终态，被删的这一条不会自己回来（区别于集去重落选、可复活的 skipped）。
    【删 = 这一集不要了】(E-73) 四个落 deleted 的分支都走 _mark_user_deleted：删的若是同集最后一份，
    置 ep_dropped，任何自动路径都不再为这一集下别的版本；同集还留着别的份时只删这一份
    （留下那份以后死了，后台照常补）。drop=False 时不置（E-81：用户在确认框里选了换一份 / 以后自动补，
    见 _mark_user_deleted）；默认 True 给 cleanup 等不经三选一的入口。页面确认框用 delete_options 预先说清是哪一种。
    若同一 hash 剧场版管线还在用，则只脱手本行、不删 qB/文件，免得毁了对面。

    已归档(archived_at)的：种子早已从 qB 移除，qB 代删不到文件 → 只落 deleted 终态，
    硬盘文件留在 save_path 由用户自行清理（UI 在确认框里把该路径显示出来）。
    """
    with get_session() as s:
        t = s.get(AnimeTorrent, torrent_id)
        # 【交付中(downloading)的行不能删】它只是"已挑中、正在 fetch+add"的瞬时占位，qB 里还没有这个 hash：
        # qb.delete 打在不存在的 hash 上照样回 200（qB 的语义），于是这行被标 deleted、
        # 而交付协程稍后无条件写回 sent + save_path，删除被静默撤销、文件照常落盘；
        # 更糟的时序里会停在 deleted 而种子仍在 qB 下载——脱离 TRACKED 后 sync 再也不看它，
        # 文件在盘上却没有任何 UI 入口能删。与 relocate(engine.py:delivering)、
        # sync_qb_status 对交付中占位行的处理同口径：交付协程独占该行，旁人让路。
        if t is None or t.status not in HAVE_STATUSES or t.status == "downloading":
            return False  # stalled 也允许删；downloading 是交付中的占位，见上
        h = t.info_hash
        if t.archived_at is not None:      # 已归档：不在 qB，删不到文件，只改状态
            _mark_user_deleted(s, t, drop)
            s.commit()
            log.info("删除已归档条目（仅标记，文件留在 %s）- torrent=%s", t.save_path or "?", torrent_id)
            return True
    if engine.hash_owned_elsewhere(h, MovieTorrent):
        _user_delete_row(torrent_id, drop)  # 剧场版侧还持有同一种子 → 只脱手，不删文件
        return True
    # 【先问 qB 在不在】(r38) qB 对不认识的 hash 也回成功：种子早被人在 qB 里手动移除（没标归档）时，
    # 以前这里说"已删除该集文件"，盘上的文件其实没动。不在了就只改状态，返回 "gone" 让页面如实说。
    info = await engine.qb.torrents_info([h])
    if info is None:
        return False
    if h not in info:
        _user_delete_row(torrent_id, drop)
        log.info("删除（单集）- torrent=%s 已不在 qB 里，只标记已删，文件没动", torrent_id)
        return "gone"
    if not await engine.qb.delete([h], delete_files=True):
        return False
    _user_delete_row(torrent_id, drop)   # 用户主动删除：终态（区别于集去重的 skipped）；最后一份则该集已删（E-73）
    log.info("删除文件（单集）- torrent=%s", torrent_id)
    return True


# ==== 单集删除三选一（E-81，扩展 E-73）====
# 删的是这一集最后一份时，由用户在确认框里选：换一份（马上下选中的那条）/ 以后自动补（不置 ep_dropped）/
# 这一集不要了（置 ep_dropped，即 E-73 原义）。默认项不置 ep_dropped（漏集致命、多下不致命），也不会多删任何一行。
_SWAP_STATUSES = ("pending", "error", "skipped")   # 换一份的候选：还没下过、用户也没排除/删过的


def _swap_group(s, t):
    """t 同番同集、同 dedup_key 组（歧义段带源）的其它行 + 该番。只读。"""
    a = s.get(Anime, t.anime_id) if t.anime_id else None
    if a is None:
        return None, []
    amb = ambiguous_range(a)
    key = dedup_key(amb, 0, t.episode, t.source)
    rows = [r for r in s.exec(select(AnimeTorrent).where(
        AnimeTorrent.anime_id == t.anime_id, AnimeTorrent.episode == t.episode, AnimeTorrent.id != t.id))
        if dedup_key(amb, 0, r.episode, r.source) == key]
    return a, rows


def delete_options(torrent_id: int) -> dict | None:
    """单集删除确认框要的全部事实（只读，不查 qB）。行不存在、不在 HAVE、或正在交付（downloading）时 None。

    kind：foreign（标了不属于本季）/ special（普通番的特别篇、未知集）/ dup（同集还有别的一份，_is_last_copy 为假）
    / last（这一集仅剩的一份，只有它给三选一）。页面按 kind 分支，别按已渲染的行自己数（与 delete_drops_episode 同理）。
    cands：同组可换的候选（pending/error/skipped，去掉别季和看着像别季的 foreign_season_suspect），按"锁定组在前、其余组在后，组内同后台挑选口径"排，
    有关键词时命中的再往前；不排除同组（用户换版本两种都有），打 same_src 标签。
    auto_next：选"以后自动补"后，下一轮后台会挑哪条（与 flush 同口径：订阅中、锁源精确相等、关键词、到点）；
    单部作品一律 None（它走 deliver_single_works，另有开关）。
    options / default：swap（有候选且没归档）、keep（没有 swap 或后台不会自动补）、drop（一直有）；
    默认 alias→drop（内容在另一套编号里还留着，默认补会再下一份重复）、判过下齐（finished）→drop、有 swap→swap、否则 keep。
    lock_blocked：锁了源、而锁定组没发过这一集（_lock_blocks），选 keep 后它会进锁源缺集提醒 / 停更兜底。"""
    with get_session() as s:
        t = s.get(AnimeTorrent, torrent_id)
        if t is None or t.status not in HAVE_STATUSES or t.status == "downloading":
            return None
        a = s.get(Anime, t.anime_id) if t.anime_id else None
        single = bool(a) and engine.is_single_work(a.platform, a.total_episodes)
        # 判过下齐、这一集在 1..T 内：不置 ep_dropped 的删法会让 episode_coverage 少这一集，下一轮 sweep_finished 撤销下齐
        # （finish_optout 的番它不碰，所以不算）
        fin = (bool(a) and a.finished_at is not None and not a.finish_optout
               and t.episode is not None and 1 <= t.episode <= last_ep(a))
        out = {"archived": t.archived_at is not None, "lock": (a.pref_source if a else "") or "",
               "kw": (a.pref_keyword if a else "") or "", "src": t.source or "", "fallback": bool(t.lock_fallback),
               "single": single, "sub": is_subscribed(a), "alias": None, "cands": [], "auto_next": None,
               "options": [], "default": None, "finished": fin, "lock_blocked": False}
        if t.foreign_season:
            return {**out, "kind": "foreign"}
        if t.episode is not None and t.episode < 0 and not single:
            return {**out, "kind": "special"}
        if not _is_last_copy(s, t):
            return {**out, "kind": "dup"}
        a, grp = _swap_group(s, t)
        lock = out["lock"]
        if lock and t.episode is not None and t.episode > 0:
            # 与 locked_out_episodes 同口径：锁定组非别季行的集号（含这条被删的行，删了它 lock_eps 也照算）
            fold = _season_folds([t.anime_id]).get(t.anime_id)
            lock_eps = {_fold_ep(e, fold) for e in s.exec(select(AnimeTorrent.episode).where(
                AnimeTorrent.anime_id == t.anime_id, AnimeTorrent.source == lock, AnimeTorrent.episode >= 1,
                AnimeTorrent.foreign_season == False)).all()}   # noqa: E712
            out["lock_blocked"] = _lock_blocks(_fold_ep(t.episode, fold), lock_eps, max(lock_eps, default=0))
    kw = out["kw"]
    # 看着像别季的旧集不当候选：换上它、或让后台自动补上它，本季这一集照样是错内容
    rows = [r for r in grp if r.status in _SWAP_STATUSES and not r.foreign_season and not foreign_season_suspect(a, r)]
    # 不能直接 pick_order(rows, lock)：带 pref 时它只返回锁定组那几条，别组的候选就丢了
    order = (engine.pick_order([r for r in rows if lock and (r.source or "") == lock], None, prefer_fresh=True)
             + engine.pick_order([r for r in rows if not (lock and (r.source or "") == lock)], None, prefer_fresh=True))
    if kw:
        order.sort(key=lambda r: not _kw_match(kw, r.raw_title))
    now = datetime.now()
    nxt = None
    if out["sub"] and not single and auto_downloadable_ep(t.episode):
        nxt = next((r for r in order
                    if ((r.status == "pending" and _retry_ready(r, now)) or r.status == "skipped")
                    and (not lock or (r.source or "") == lock) and (not kw or _kw_match(kw, r.raw_title))), None)
    out["cands"] = [{"id": r.id, "source": r.source or "", "title": r.raw_title or "", "status": r.status,
                     "retry_count": r.retry_count or 0, "same_src": (r.source or "") == (t.source or ""),
                     "lock_src": bool(lock) and (r.source or "") == lock,
                     "kw_ok": not kw or _kw_match(kw, r.raw_title)} for r in order]
    out["auto_next"] = {"id": nxt.id, "source": nxt.source or "", "title": nxt.raw_title or ""} if nxt else None
    out["alias"] = alias_keeper(torrent_id)
    swap = bool(order) and not out["archived"]
    out["options"] = (["swap"] if swap else []) + (["keep"] if not swap or nxt is None else []) + ["drop"]
    # 判过下齐：默认不置 ep_dropped 的话会撤销下齐，那是用户多半没想到的副作用，默认改成不要了
    out["default"] = "drop" if out["alias"] or fin else "swap" if swap else "keep"
    return {**out, "kind": "last"}


async def delete_and_replace(torrent_id: int, pick_id: int) -> dict:
    """页面入口（删除确认框选『换一份』）：整段登记在途，理由见 `engine.in_flight`；
    换源下载那步本身另登记 delivering（嵌套写法同 download_locked_out）。"""
    with engine.in_flight("删除并换一份"):
        return await _delete_and_replace_inner(torrent_id, pick_id)


async def _delete_and_replace_inner(torrent_id: int, pick_id: int) -> dict:
    """先删（不置 ep_dropped）后下。返回 {deleted: False|True|"gone", picked: "skip"|"stale"|True|False|None, reason}。

    【先删后下】同组 v2 文件名相同时，先下后删会让删旧种子连新文件一起删掉（_retire_old_versions 为此专设 same_file 闸）；
    删不成（qB 没连上）就整个收手，不下新的。删成了下失败：这一集没置 ep_dropped，同组 skipped 已放回待下，不会悄悄漏。
    两次 await 之间 flush 可能已经补上一份 / 选中的那条状态变了 → _replace_pick_ok 判 stale，不再下第二份。"""
    r = await _delete_anime_torrent_inner(torrent_id, drop=False)
    if not r:
        return {"deleted": False, "picked": "skip", "reason": ""}
    if not _replace_pick_ok(torrent_id, pick_id):
        return {"deleted": r, "picked": "stale", "reason": ""}
    ok = await download_anime_torrent(pick_id, force=True)   # 用户指定的这一条：越过锁定源 / 关键词，同在那一行点『下载』
    reason = ""
    if not ok:
        with get_session() as s:
            p = s.get(AnimeTorrent, pick_id)
            reason = (p.fail_reason if p else "") or ""
    return {"deleted": r, "picked": ok, "reason": reason}


def _replace_pick_ok(torrent_id: int, pick_id: int) -> bool:
    """删完之后（await 之后按主键重读）选中的那条还该不该下：存在、与被删行同番同 dedup_key 组、不是别季、
    状态仍是 pending/error/skipped（不是交付中、没被别的路径下掉），
    且这一组此刻没有 _covered 行（flush 刚好抢先补上了就不再下第二份）。页面传来的 id 不可信，这里全部复核。"""
    with get_session() as s:
        t = s.get(AnimeTorrent, torrent_id)
        p = s.get(AnimeTorrent, pick_id)
        if t is None or p is None or p.id == t.id or p.foreign_season or p.status not in _SWAP_STATUSES:
            return False
        _, grp = _swap_group(s, t)
        if all(r.id != p.id for r in grp):
            return False
        return not any(_covered(r) for r in grp)


async def delete_anime_files(anime_id: int) -> dict:
    """页面入口：整段登记在途（从第一次读主键到最后一次写回），理由见 `engine.in_flight`。(R33)"""
    with engine.in_flight("删除整部番的文件"):
        return await _delete_anime_files_inner(anime_id)


async def _delete_anime_files_inner(anime_id: int) -> dict:
    """删除该番在 qB 里的已下/在下种子及其硬盘文件（走 qB 正规接口，非裸删文件系统）。

    显式、独立于『拒绝』的动作，需 UI 二次确认。成功后把这些种子标记为 deleted（终态）；删掉后同集一份不剩的
    置『该集已删』(ep_dropped，E-73)：恢复订阅、换源兜底、补下都不再为这些集下别的版本。
    与剧场版共享 hash 的只脱手不删文件。

    返回 {total, deleted, left, paths}：total＝标成 deleted 的条数；deleted＝真删了文件的；
    left＝【已经不在 qB 里】、文件删不到的（已归档的，以及被人在 qB 里手动移除的），paths＝它们所在目录。
    【先问 qB 再删】(r38) qB 对不认识的 hash 也回成功：生产上 988 条已交付里有 713 条早已从 qB 里移除、却没标归档，
    以前一律算"已删除 N 个文件"，盘上的文件其实一个没动。qB 连不上返回 None。
    """
    with get_session() as s:
        rows = list(s.exec(select(AnimeTorrent).where(
            AnimeTorrent.anime_id == anime_id,
            AnimeTorrent.status.in_(HAVE_STATUSES),   # 含停滞异常，一并清
            AnimeTorrent.status != "downloading",      # 交付中的占位行让路（理由见 delete_anime_torrent）
        )))
        pairs = [(t.id, t.info_hash, t.save_path, t.archived_at is not None) for t in rows]
    if not pairs:
        return {"total": 0, "deleted": 0, "left": 0, "paths": []}
    live = [h for _, h, _, arch in pairs if not arch and h]
    info = await engine.qb.torrents_info(live) if live else {}
    if info is None:
        return None
    in_qb = [h for h in live if h in info]
    # 只对【还在 qB 里】且未被剧场版共享的 hash 真删文件
    exclusive = [h for h in in_qb if not engine.hash_owned_elsewhere(h, MovieTorrent)]
    if exclusive and not await engine.qb.delete(exclusive, delete_files=True):
        return None
    left_paths = sorted({p for _, h, p, arch in pairs if (arch or h not in info) and p})
    left = sum(1 for _, h, _, arch in pairs if arch or h not in info)
    with get_session() as s:
        # 【先整批置 deleted，再逐行判"最后一份"】(E-73) 逐行边置边判的话，同集两份都在这批里时
        # 先处理的那份会看见另一份还是 sent → 判成"不是最后一份"，这一集就没被标成已删。
        # 判据按这个写回会话里此刻的库状态算，不用 await 之前的快照（交付中的同集行此时可能已经落定）。
        # await 之后不复核状态就写 deleted 是既有问题，不在本项修。
        marked = []
        for tid, *_ in pairs:
            t = s.get(AnimeTorrent, tid)
            if t is not None:
                t.status = "deleted"  # 用户主动删除，终态（区别集去重的 skipped）
                s.add(t)
                marked.append(t)
        s.flush()
        for t in marked:
            t.ep_dropped = _is_last_copy(s, t)
            s.add(t)
        s.commit()
    log.info("删除文件 - anime=%s 共 %d 个种子（独占 %d 个删文件；%d 个已不在 qB 里只标状态，文件留 %s）",
             anime_id, len(pairs), len(exclusive), left, "/".join(left_paths) or "下载目录")
    return {"total": len(pairs), "deleted": len(exclusive), "left": left, "paths": left_paths}


# ---------------- 源组（字幕组）管理 ----------------

def list_source_groups(enabled_only: bool = False) -> list[SourceGroup]:
    with get_session() as s:
        q = select(SourceGroup)
        if enabled_only:
            q = q.where(SourceGroup.enabled == True)  # noqa: E712
        return list(s.exec(q.order_by(SourceGroup.priority.desc(), SourceGroup.id)))


def has_confirmed_anime() -> bool:
    """库里有没有任何 confirmed 的番（设置页判"是不是首次使用"用）。

    人工拒绝的也算（模型约定人工拒绝必是 confirmed=True）：库里有过人工决定＝这是在用的库。
    """
    with get_session() as s:
        return s.exec(select(Anime.id).where(Anime.confirmed == True).limit(1)).first() is not None  # noqa: E712


def add_source_group(name, site, feed, policy, priority, enabled=True,
                     subgroups="", title_filter="") -> bool:
    """新增源组。写不进去返回 False（调用方据此提示）——不捕获的话异常会逃到 NiceGUI 的事件
    处理器里只落日志，用户侧完全静默，看上去就是『点了没反应』。

    捕获 DatabaseError 而不只是 IntegrityError：撞唯一约束（重名）是 IntegrityError，而 MySQL 侧
    把超长字符串写进 VARCHAR(191) 抛的是【DataError】（同为 DatabaseError 的兄弟类）。只接前者的话，
    用户粘一条很长的 feed URL / 一大串字幕组白名单，在 SQLite 上能存、切到 MySQL 就静默失败。
    """
    with get_session() as s:
        s.add(SourceGroup(name=name, site=site, feed=feed, policy=policy,
                          priority=int(priority), enabled=enabled, subgroups=subgroups,
                          title_filter=title_filter))
        try:
            s.commit()
        except DatabaseError as e:
            s.rollback()
            log.warning("新增源组失败 name=%s: %s", name, str(e).splitlines()[0][:160])
            return False
    return True


def update_source_group(gid: int, **fields) -> bool:
    """改源组。写不进去返回 False，捕获范围与理由同 add_source_group。
    改成功了记一行『旧值 → 新值』（r37 审计：关键词何时被改成 `&LoliHouse` 事后无从查起）。"""
    with get_session() as s:
        g = s.get(SourceGroup, gid)
        if g is None:
            return False
        changed = []
        for k, v in fields.items():
            old = getattr(g, k)
            if old != v:
                changed.append(f"{k}: {_loggable(old)} → {_loggable(v)}")
            setattr(g, k, v)
        name = g.name
        s.add(g)
        try:
            s.commit()
        except DatabaseError as e:
            s.rollback()
            log.warning("保存源组失败 gid=%s: %s", gid, str(e).splitlines()[0][:160])
            return False
    if changed:
        log.info("源组『%s』已修改：%s", name, "；".join(changed))
    return True


def _loggable(v) -> str:
    """源组字段值写进日志的样子：Mikan『我的番组』的 token 在 query 里，要脱敏。"""
    return fetch.redact(v) if "token=" in str(v).lower() else repr(v)


def delete_source_group(gid: int) -> None:
    with get_session() as s:
        g = s.get(SourceGroup, gid)
        if g is not None:
            s.delete(g)
            s.commit()


_SOURCES_SEEDED_KEY = "_SOURCES_SEEDED"


def seed_source_groups() -> None:
    """首启种入现有的 ANi(全下) + Mikan(待确认)，保持原行为，也给个可编辑的起点。

    【每个库只种一次】(r38) 以前判据是"源组表是空的"：用户在订阅源页把源组删光（就是不想再采了），
    下次重启/重连/切库时 ANi（自动下载、优先级 100）又被悄悄种回来、开始整个 feed 自动下。"""
    if _backfilled(_SOURCES_SEEDED_KEY):
        return
    with get_session() as s:
        if s.exec(select(SourceGroup)).first() is not None:
            _mark_backfilled(_SOURCES_SEEDED_KEY)     # 已经有源组的老库：落闩，以后删光了也不再种
            return
        s.add(SourceGroup(name="ANi", site="nyaa", feed=config.ANI_RSS_URL,
                          policy="auto", priority=100, enabled=True))
        s.add(SourceGroup(name="Mikan", site="mikan", feed=config.MIKAN_RSS_URL,
                          policy="review", priority=10, enabled=config.MIKAN_ENABLED,
                          subgroups="LoliHouse"))   # 默认给 Mikan 白名单 LoliHouse 字幕组
        s.commit()
    _mark_backfilled(_SOURCES_SEEDED_KEY)
