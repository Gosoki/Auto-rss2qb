"""Bangumi 富集（P3）——bgm 是番剧身份/季度/规范名的权威。

匹配（拿 bgm subject id）优先级：
  ① 用标题里的候选名（日文原名/罗马音/中文简繁）搜 bgm，被越多名字一致命中越可信；
     用『集数倒推的首播日』校验放送日，挡掉同名老番/别的作品。
  ② 都没命中才退回 Mikan-hash 桥（hash→Mikan剧集页→bgm）当兜底——Mikan 只是下载源+兜底。
  例外(R39)：日期闸关着（集号越出 1..30 / 没有发布时间）时名字投票没有任何时间约束，
     改成【先】问桥、问不到再投票，理由与生产数据见 resolve 里的注释。
拿到 bgm id 后，name_cn=规范名、date=真实放送日→季度、id=跨源去重身份，全出自 bgm。
全程尽力而为，拿不到返回 None，绝不阻断主下载链路。
"""
import asyncio
import json
import logging
import re
from contextvars import ContextVar
from collections import Counter
from datetime import datetime, timedelta

import httpx

import config
from services import fetch
from sources.names import name_score
from sources.parse import movie_quarter_of, quarter_of, season_from_name

log = logging.getLogger("autorss")


# 单次尝试的总时长上限（秒）。比 ENRICH_TIMEOUT（逐块超时，默认十几秒）宽松得多，
# 只用来兜住"涓流响应把识别协程挂到天荒地老"这一种情形，正常请求碰不到它。
_ATTEMPT_TIMEOUT = 90
# resolve() 的【整体】预算（秒）与候选名上限。理由见 resolve 里的注释：
# 它串在采集主链路上，单番拖久了会连累整轮采集与下载放行。
# 120 秒对"搜 3 个名字 + 取一次详情 + 取一次声优"绰绰有余（正常一次 1~3 秒）。
_RESOLVE_BUDGET = 120
# 【截断前先按繁简去重】candidate_names 会为中文名额外产出一个 t2s 简体孪生，两者紧挨着排在
# 最前面。直接切前 3 个的话，3 个槽位实际只装得下约 2 个【不同】的名字，日文原名必然被切掉。
# 用真实标题实测过 2900 条：截断本身不改变最终 bangumi_id（bgm 的 name_cn 就是简体，
# 繁体名单独搜也命中），但"3 个名字"这个说法是不准的——去重之后才是。
_MAX_CANDIDATE_NAMES = 3
# 声优、正片集数各自的上限：都是【可选】字段，不该占用整体预算，更不该让一次已成功的识别作废。
_CAST_TIMEOUT = 20


async def _capped(client, method: str, url: str, **kw) -> tuple[int, bytes]:
    """本模块**全部**第三方出站的唯一出口：走 `services.fetch` 的四道闸。(R32)

    【为什么必须走它】此前这 6 处是裸的 `client.get/post` + `.text`/`.json()`，
    httpx 默认带 `Accept-Encoding: gzip`，会把**整个解压后的 body** 一次性读进内存 ——
    `services/fetch` 的四道闸（请求 identity / 线上原始字节封顶 /
    `decompressobj(max_length=)` 增量解压 / 多重编码拒收）一条都没生效。
    实测：一个 **255 KB** 的 gzip 响应（压缩比 1029:1）让进程 RSS 涨 **540 MB**；
    同一份响应交给 `fetch.get_text` 是 **+0 MB**（当场拦下）。
    而 `_mikan_bridge` 串在采集主链路上（`worker.poll_once → process_item → _resolve_anime`），
    `MIKAN_BASE` / `BGM_API` 又都是设置页可改的第三方地址。
    这个进程同时是 Web UI、qB 同步、交付协程与看守协程 —— 被 OOM 杀掉就是全没。
    对照：`sources/mikan.fetch_detail` 抓的是**同一台主机的同一个端点**，走 `fetch.get_text`
    就当场被 16 MB 上限拦下。同一件事在两个模块里两种待遇。

    【TooLarge 的归一只做这一处】`fetch.TooLarge` 不是 `httpx.HTTPError`，
    而本模块**每一个**调用点接的都是 `except httpx.HTTPError`
    （`_search_one` / `_mikan_bridge` / `_fetch_cast` / `fetch_by_id` / `resolve`）——
    让它逃出去就把"尽力而为、拿不到返回 None"的契约变成崩溃。
    在 5 个调用点各写一遍 `except (httpx.HTTPError, fetch.TooLarge)` 正是本项目
    第①号缺陷形状的温床，所以归一收在这一个函数里。
    选 `DecodingError` 而不是别的：它是 `HTTPError`（调用点接得住），
    又**不在** `_retryable` 的重试元组里 —— 压缩炸弹重试 3 次没有意义。
    """
    try:
        return await fetch.request_capped(client, method, url, **kw)
    except fetch.TooLarge as e:
        raise httpx.DecodingError(str(e)) from e


async def _retryable(make_request):
    """执行一次 HTTP 请求；遇瞬时错误(超时/连接/读)按 config.ENRICH_RETRY_TIMES 重试(指数退避)。

    make_request：无参 async，返回 `_capped` 的 (status_code, 封顶后的响应体)。重试用尽后把最后一次异常抛出（交由各调用点的
    try/except httpx.HTTPError 收成 None/{}）。非瞬时错误（如 404 正常返回）不在此重试。
    """
    times = max(1, config.ENRICH_RETRY_TIMES)
    for i in range(times):
        try:
            # 【总超时】httpx 的 timeout 是每次读的、逐块重置，服务端涓流发送就能永久挂住，
            # 而这是常驻的识别协程。给每次尝试套一个硬上限，和 sources/ 那边同一思路。
            async with asyncio.timeout(_ATTEMPT_TIMEOUT):
                return await make_request()
        except (httpx.TimeoutException, httpx.ConnectError, httpx.ReadError,
                httpx.RemoteProtocolError, TimeoutError) as e:
            if i + 1 >= times:
                # 【必须换成 httpx 的异常类型再抛】本模块所有调用点接的都是 except httpx.HTTPError
                # （_search_one / _mikan_bridge / _fetch_cast / fetch_by_id / resolve），
                # 而 asyncio.timeout 抛的 TimeoutError 是 OSError 的子类、不在那一支里，
                # 直接抛会穿透【全部】兜底，把"尽力而为、拿不到返回 None"的契约变成崩溃，
                # 进而掀翻整条识别链路（本模块 docstring 明写"绝不阻断主下载链路"）。
                if isinstance(e, TimeoutError) and not isinstance(e, httpx.TimeoutException):
                    raise httpx.TimeoutException(f"整体超时（{_ATTEMPT_TIMEOUT}s）") from e
                raise
            await asyncio.sleep(0.5 * (2 ** i))   # 0.5s → 1s → 2s …

# 【"没问成" vs "问了但搜不到"】两者的返回值都是 None，而上层必须能区分：
# retry_unmatched 的退避阶梯一共只有 REENRICH_MAX_TRIES 次、总跨度约 15 小时，正好能被
# bgm 的一次限流窗口或机房故障吃光——而"根本没问成"不该消耗那几次机会。
#
# 【只统计 bgm 这一个对端】计数器有两个消费者，问的都是"bgm 到底可不可达"：
#   · retry_unmatched（core/anime.py）——候选都是 bangumi_id 为空的番，走 resolve；
#   · 剧场版扫描的 _discover_loop（core/movies.py）——按 Mikan 给的 bgm id 走 fetch_by_id，
#     "一部都没问成"才判 bgm_down、不推进扫描基准。(R39) 此前 fetch_by_id 这条路一次都不记账，
#     计数恒为 0，那边无从区分"bgm 挂了"与"问到了、对方说没有(404)"。
# 早先这里把 Mikan 桥的失败也记进同一个数：于是"bgm 一切正常、只是 Mikan 打不开"会被
# 判成"bgm 整体不可达"，退避阶梯被无限退款、每个节拍重打一遍 bgm（实测 bgm 恒 200 也照样如此）。
# 同理，纯本地的解析异常（JSON 坏了、字段类型不对）也不算"没问成"——问是问到了。
# 【按 asyncio 任务分账，不是进程全局】(R21) 消费者 retry_unmatched 是这么用的：
#     before = net_failures(); await enrich_anime(aid); reached += (net_failures() == before)
# 而 `_bgm_fail` 原来是**进程级模块变量**——采集轮那条线
# （run_worker → poll_once → process_item → _resolve_anime → enrich.resolve → _search_one）
# 撞上 429/5xx 时同样会记账，两条协程互不相干、没有任何锁，
# 而 `before = ...` 与 `await enrich_anime(aid)` 之间**正是采集轮最容易插进来的窗口**。
# 被污染的方向恰恰是最坏的那个：reached 被少算 → `reached == 0` 更容易成立 →
# 整轮 enrich_tries 被退款 → 退避阶梯永不推进、每个检查节拍都重打一遍 bgm，
# 正是那段注释拼命要防的事。
# ContextVar 天然按任务隔离：Task 创建时复制上下文，任务内的 set 不外泄。
_bgm_fail_ctx: ContextVar[int] = ContextVar("autorss_bgm_fail", default=0)


def _note_bgm_fail() -> None:
    """记一次【bgm 没问成】。只在"请求没能拿到一个可信答复"时调：连接层失败、429、5xx。"""
    _bgm_fail_ctx.set(_bgm_fail_ctx.get() + 1)


def net_failures() -> int:
    """**当前任务**累计的【bgm 没问成】次数。上层取调用前后的差值，判断这一次到底问成没有。

    按任务而不是按进程记账的理由见上面那段注释——按进程记的话，另一条协程的失败
    会被算到本次调用头上。
    """
    return _bgm_fail_ctx.get()


# 【整体预算超时单独记一个数，不并进上面那个】预算超时不一定是 bgm 的锅（Mikan 桥也在预算里），
# 并进 net_failures 会让退避阶梯被错误退款（理由见 resolve 的 except TimeoutError）。
# 消费者是采集轮的 bgm 熔断（core.anime._resolve_anime）：它关心的是"这一部是不是白等了一整个预算"，
# 不管是谁拖的。同样按任务分账。
_budget_timeout_ctx: ContextVar[int] = ContextVar("autorss_resolve_budget_timeout", default=0)


def budget_timeouts() -> int:
    """**当前任务**里 resolve 撞上整体预算超时的累计次数。用法同 net_failures（取前后差值）。"""
    return _budget_timeout_ctx.get()


# 只认剧集页自己的番组标题。Mikan 没收录的 hash 会被 302 到首页，首页也全是 /Home/Bangumi/ 链接 ——
# 裸匹配会取到首页排第一的那部番，把种子绑到毫不相干的番上（2026-12 真库绑错过两次）。首页没有 bangumi-title。
_MIKAN_BANGUMI_RE = re.compile(r'class="bangumi-title"[^>]*>\s*<a[^>]*href="/Home/Bangumi/(\d+)')
_BGM_SUBJECT_RE = re.compile(r"bgm\.tv/subject/(\d+)")
_CJK_RE = re.compile(r"[一-鿿぀-ヿ]")
_UA = {"User-Agent": "autorss/1.0 (anime rss downloader)"}
_SURE = 0.6        # 名字像到这个程度就不必再问 Mikan；只决定要不要多问一次，绑不绑的下限是 BGM_NAME_MATCH
_LIVE_ACTION = 6   # bgm 条目类型：三次元（真人剧、特摄）；动画是 2


def _parse_date(s: str | None) -> datetime | None:
    # bgm 用 ISO(Y-M-D)；不放歧义的 D/M/Y。
    s = (s or "").strip()
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%m/%d/%Y"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def _date_ok(bgm_dt: datetime, est: datetime | None, release: datetime | None) -> bool:
    """放送日是否合理：贴近『集数倒推的首播日』(±35天)，或落在种子发布前后的兜底窗口。"""
    if est is None and release is None:
        # 完全没有时间基准时不卡日期。(R39) 这时带 hash、带集号的条目先由 Mikan-hash 桥按 hash
        # 精确定番（见 _resolve_inner），桥没给答案才落到这里，交给名字重叠+bgm 相关性排序。
        return True
    if est is not None and abs((est - bgm_dt).days) <= 35:
        return True
    if release is not None and -21 <= (release - bgm_dt).days <= 45:
        return True
    return False


def _name_not_contradicted(query: str, subject: dict) -> bool:
    """中文/日文名做字符重叠校验；纯罗马音交给搜索相关性+日期，不额外卡。"""
    if not _CJK_RE.search(query):
        return True
    cand = f"{subject.get('name_cn', '')} {subject.get('name', '')}"
    if len(query) < 2:                       # 单字 CJK 名：2-gram 循环为空会恒 False，退回子串包含判断
        return query in cand
    return any(query[i:i + 2] in cand for i in range(len(query) - 1) if query[i:i + 2].strip())


def _same_name(query: str, subject: dict) -> bool:
    """条目的中文名或原名与搜索词逐字相同（不计大小写和空白）。"""
    q = re.sub(r"\s+", "", query).casefold()
    return any(re.sub(r"\s+", "", str(subject.get(k) or "")).casefold() == q for k in ("name_cn", "name"))


def _names_of(subject: dict) -> list[str]:
    """条目的全部名字：中文名、原名、infobox 里的别名（常含罗马音、英文名、台湾译名）。搜索结果和条目详情同形。"""
    aka = next((it.get("value") for it in subject.get("infobox") or []
                if isinstance(it, dict) and it.get("key") == "别名"), None)
    aka = re.split(r"[、/／]", aka) if isinstance(aka, str) else aka if isinstance(aka, list) else []
    out: list[str] = []
    for n in (subject.get("name_cn"), subject.get("name"), *(x.get("v") if isinstance(x, dict) else x for x in aka)):
        n = str(n or "").strip()
        if n and n not in out:
            out.append(n)
    return out


def _looks_like(names, subject: dict) -> float:
    """标题里的名字与条目的名字有多像；够不上『番名相似度下限』的给 0。(R45)"""
    sc = name_score(names, _names_of(subject))
    return sc if sc * 100 >= config.BGM_NAME_MATCH else 0.0


def _season_in(names) -> int | None:
    """标题里写的第几季；没写、或者写的是第 1 季（条目名字里不会标）给 None。"""
    n = next((x for x in map(season_from_name, names) if x), 1)
    return n if n > 1 else None


def _other_season(names, subject: dict) -> bool:
    """标题里写了第几季，而条目的名字里没有一个是那一季的。"""
    n = _season_in(names)
    return n is not None and n not in map(season_from_name, _names_of(subject))


def _single_ep_cannot_host(subject: dict, episode) -> bool:
    """候选是【单集】条目（特典/OVA/PV），而本条是第 2 集及以后 —— 这一集不可能属于它。(R39)

    与 core.anime 里 binding_looks_wrong 的判据②同口径：那边是绑上之后从库里种子事后发现，
    这里是绑定之前就拦。集数取 eps（正片数），没有才退 total_episodes（把 OP/ED/特别篇也数进去了，见 _fetch_main_eps），
    所以命中它就等于"绑上之后 total_episodes 会是 1"。
    集数为 0 / 缺字段（bgm 还没填）不算单集；集号为空 / 特别篇(-1) / 未知(-2) / 0 / 1 不启用。
    1 和 2 是"单集作品"的定义值，不是可调阈值，与判据②里写死的 ==1 同一性质，不进设置。
    """
    if not isinstance(episode, (int, float)) or episode < 2:
        return False
    return (subject.get("eps") or subject.get("total_episodes")) == 1


async def _search_one(client, name, est, release, episode=None, names=None):
    """用一个名字搜 bgm，在通过日期+名字校验的 subject 里取名字最像的（差不多像就听 bgm 的相关性排序）。

    episode：本条的集号。选中的候选若是单集条目而本条是第 2 集及以后，
    这个名字【弃权】返回 None（见下面循环里的注释）。
    names：标题里的全部名字，给了就拿来核对。一个都不像时照旧取第一个 —— 罗马音本来就常核对不上，
    由 _resolve_inner 拿 Mikan 桥来印证，印证不了就不绑。(R45)
    【为什么不直接取第一个】2026-12 生产库 745 个搜索词回放：取第一个认错 44 次，取最像的 22 次，没有一个由对变错
    （『ワンピース』第一个是捕头传，『幼女战记 2』第一个是迷你剧场）。
    """
    try:
        code, raw = await _retryable(lambda: _capped(
            client, "POST", f"{config.BGM_API}/v0/search/subjects", headers=_UA,
            json={"keyword": name, "filter": {"type": [2, _LIVE_ACTION]}},
        ))
        if code != 200:
            # 429（限流）与 5xx 同样是【没问成】——而它们恰恰是最可能整批发生、
            # 最该退款的一类。4xx 里除 429 之外算"问到了但对方说不行"，不计。
            if code == 429 or code >= 500:
                _note_bgm_fail()
            return None
        body = json.loads(raw)
        # bgm 正常返回 {"data": [...]}；防它返回数组/非对象/data 非列表导致 AttributeError 逃逸
        data = body.get("data") if isinstance(body, dict) else None
        results = data if isinstance(data, list) else []
    except httpx.HTTPError:
        _note_bgm_fail()     # 连接层失败：这次【没问成】，与"问了但搜不到"要分开
        return None
    except (ValueError, TypeError):
        return None          # 对端回了东西但格式不对——问是问到了
    top = 0
    if names:
        dated = [d for d in results if isinstance(d, dict) and (dt := _parse_date(d.get("date"))) is not None
                 and _date_ok(dt, est, release)]
        like = [_looks_like(names, d) for d in dated]
        top = max(like, default=0)
        if top:
            first, undated = dated[0], est is None and release is None
            band = [d for d, sc in zip(dated, like) if sc >= top - 0.05]
            # 标题写了第几季就挑那一季。没有日期约束时同一季的都要看（『第二季 第2部分』名字长、没那么像），好知道分不分得清
            pool = [d for d, sc in zip(dated, like) if sc] if undated and _season_in(names) else band
            results = [d for d in pool if not _other_season(names, d)] or band
            for d in results:
                # 给 _resolve_inner 看的两个记号。_over：bgm 排第一的那条名字不像、被越过了。
                # _vague：没有日期约束，分不出是哪一季 —— 同样像的不止一条，或者标题写了第几季而这条不是那一季
                d["_over"] = None if like[0] else first
                d["_vague"] = undated and (len(results) > 1 or _other_season(names, d))
    live = None
    for d in results:
        if not isinstance(d, dict):
            continue
        dt = _parse_date(d.get("date"))
        if dt is None:
            continue
        # 上面已经按全部名字（含别名）挑过的，不再用这道只看中文名和原名的粗筛：『海贼王』只写在『航海王』的别名里
        if _date_ok(dt, est, release) and (top or _name_not_contradicted(name, d)):
            # 【先过闸的是三次元条目 → 这个名字弃权】(R44) 真库 anime#123：同季的特摄『Kamen Rider MYTH』
            # 只搜动画时，第一个过闸的是当季动画『朱色假面』（罗马音不校验名字重叠），整部特摄并进了那部动画，
            # 它的第 2~8 集全被当成"已有别的版本"跳过。弃权之后落到别的候选名或 Mikan 桥，桥按 hash 能查到特摄自己的条目。
            # 后面若有动画条目与搜索词同名，还是认它：动画与同名真人版同季播出时，不能因此认不出动画。
            if d.get("type") == _LIVE_ACTION:
                live = live or d
                continue
            if live is not None and not _same_name(name, d):
                break
            # 【单集条目收到第 N 集 → 这个名字弃权，不往下找】(R39) 真库 anime#96：
            # 'Akane-banashi' 第一个过闸的是 664060『AKANE On My Mind』(1 集·其他)，绑上之后
            # 第 3~12 集全挂在一个特典下（binding_looks_wrong ② 事后才发现）。
            # 【不能 continue 去取排名更低的候选】那是拿一个更弱的候选顶替、等于替用户新猜一次：
            # 标题『… OVA - 02』被解析成 ep=2，而 OVA 每部在 bgm 上单独一条(1 集)；同系列 TV
            # 恰好也在日期窗口里的话，continue 就改绑到 TV、复用已有的 TV 番，OVA 第 2 集与
            # TV 第 2 集共用去重键 (aid,2)——OVA 那份先 sent，TV 第 2 集就被 have_eps 永久挡掉，
            # 静默漏集且不可逆。弃权之后这条落到别的候选名、Mikan-hash 桥或『待识别』，不猜。
            if _single_ep_cannot_host(d, episode):
                log.info("bgm 候选 %s『%s』只有 1 集，而本条是第 %s 集：名字『%s』弃权",
                         d.get("id"), d.get("name_cn") or d.get("name") or "", episode, name[:40])
                return None
            return d, dt   # 连同已解析的放送日返回，供 resolve 复用、免二次解析
    if live is not None:
        log.info("bgm 搜『%s』先命中三次元条目 %s『%s』，这个名字弃权", name[:40],
                 live.get("id"), live.get("name_cn") or live.get("name") or "")
    return None


async def _mikan_bridge(client, info_hash):
    """兜底：hash → Mikan 剧集页 → Mikan番组页 → bgm id。"""
    if not re.fullmatch(r"[0-9a-f]{40}", info_hash or ""):
        return None  # 只把 40 位 hex 拼进 URL：防非法 hash 造成路径穿越/请求注入
    try:
        code1, body1 = await _retryable(lambda: _capped(
            client, "GET", f"{config.MIKAN_BASE}/Home/Episode/{info_hash}"))
        if code1 != 200:
            return None
        m = _MIKAN_BANGUMI_RE.search(body1.decode("utf-8", "replace"))
        if not m:
            return None
        code2, body2 = await _retryable(lambda: _capped(
            client, "GET", f"{config.MIKAN_BASE}/Home/Bangumi/{m.group(1)}"))
        if code2 != 200:
            return None
        sm = _BGM_SUBJECT_RE.search(body2.decode("utf-8", "replace"))
        return int(sm.group(1)) if sm else None
    except httpx.HTTPError:
        # 【不记 bgm 的账】这是 Mikan，不是 bgm。混在一起会让"Mikan 打不开"被判成
        # "bgm 整体不可达"，把退避阶梯无限退款。
        return None


def _infobox_get(infobox, *keys) -> str | None:
    """从 bgm infobox 取某键的文本值（值可能是字符串或 [{v:..}] 列表）；按给定键顺序取第一个命中的。"""
    idx = {it.get("key"): it.get("value") for it in (infobox or [])
           if isinstance(it, dict) and it.get("key")}
    for k in keys:
        v = idx.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
        if isinstance(v, list):
            parts = [str(x.get("v") if isinstance(x, dict) else x).strip() for x in v]
            parts = [p for p in parts if p]
            if parts:
                return "、".join(parts)
    return None


async def _fetch_cast(client, bgm_id, limit=8) -> str | None:
    """取『主角』的声优名（去重、只要 CV 名不要角色名）→ '声优、声优…' 文本；失败/无主角返回 None。
    只抓主角、不存人物 URL（要全部演员表点 bgm 链接）。"""
    try:
        # 与其它 bgm 调用一致走 _retryable（瞬时超时/连接/读错误按 ENRICH_RETRY_TIMES 指数退避）——
        # 否则声优抓取遇一次瞬时超时即丢 cast，而规范名/放送日等字段会重试，口径不一（B8）。
        code, raw = await _retryable(lambda: _capped(
            client, "GET", f"{config.BGM_API}/v0/subjects/{bgm_id}/characters", headers=_UA))
        if code != 200:
            return None
        data = json.loads(raw)
    except (httpx.HTTPError, ValueError):
        return None
    if not isinstance(data, list):
        return None
    names: list[str] = []
    for ch in data:
        if not isinstance(ch, dict) or ch.get("relation") != "主角":
            continue
        for a in (ch.get("actors") or []):
            nm = a.get("name") if isinstance(a, dict) else None
            if nm and nm not in names:
                names.append(nm)
    return "、".join(names[:limit]) or None


async def _fetch_main_eps(client, bgm_id) -> tuple[int, int | None] | None:
    """(正片集数, 第一集的集号)；没问成返回 None，bgm 还没列分集返回 (0, None)。

    为什么要多问这一次 (R44)：条目详情里的 total_episodes 是【全部章节行数】，OP / ED / 特别篇各算一行 ——
    2026-12 生产库 162 部里 26 部因此偏大（12 集的番记成 14~16），季末误报"缺第 13、14 集"、永远判不了下齐，
    还会随 bgm 补录 OP/ED 越刷越大。eps 字段是对的，但集数写成「*」的番它是 0。type=0 只数正片，两种都对。
    第一集的集号（sort）是 bgm 自己记的：续作常从上一季接着编（第二季从 13 起、JOJO 第二部分从 2 起），
    与字幕组用的全系列号是同一套，拿它当偏移就不用从发布时间里猜（见 core.anime._apply_bgm）。"""
    code, raw = await _retryable(lambda: _capped(
        client, "GET", f"{config.BGM_API}/v0/episodes?subject_id={bgm_id}&type=0&limit=1", headers=_UA))
    if code != 200:
        return None
    d = json.loads(raw)
    if not isinstance(d, dict) or not isinstance(d.get("total"), int):
        return None
    rows = d.get("data") if isinstance(d.get("data"), list) else []
    first = rows[0].get("sort") if rows and isinstance(rows[0], dict) else None
    ok = isinstance(first, (int, float)) and first >= 1 and float(first).is_integer()
    return max(0, d["total"]), int(first) if ok else None


async def _extras(client, bgm_id):
    """两个可选字段并行取：(声优, 正片集数与首集号)。各自限时，取不到回 None，不影响识别 ——
    走到这里 bgm_id 与详情都已到手，罩在整体预算里的话，一个涓流的接口会让【已经成功】的识别整份作废。"""
    async def one(what, coro):
        try:
            async with asyncio.timeout(_CAST_TIMEOUT):
                return await coro
        except Exception as e:
            log.info("%s取不到（不影响识别）：%s: %s", what, type(e).__name__, e)
            return None
    return await asyncio.gather(one("声优信息", _fetch_cast(client, bgm_id)),
                                one("正片集数", _fetch_main_eps(client, bgm_id)))


async def main_eps(bgm_id: int) -> tuple[int, int | None] | None:
    """按 id 单独取一次（正片集数, 首集号），给存量番补数据用。没问成返回 None。"""
    try:
        async with httpx.AsyncClient(**config.http_client_kwargs(
                max(1, config.ENRICH_TIMEOUT), url=config.BGM_API)) as client:
            async with asyncio.timeout(_CAST_TIMEOUT):
                return await _fetch_main_eps(client, bgm_id)
    except Exception as e:      # 建 client 失败（代理配错）也在这里，理由同 _fetch_by_id_inner
        log.info("正片集数取不到 %s：%s: %s", bgm_id, type(e).__name__, e)
        return None


async def names_of(bgm_id: int) -> str | None:
    """按 id 只取条目的全部名字（一行一个），给存量番补 aka 用。没拿到返回 None。"""
    try:
        async with httpx.AsyncClient(**config.http_client_kwargs(
                max(1, config.ENRICH_TIMEOUT), url=config.BGM_API)) as client:
            async with asyncio.timeout(_CAST_TIMEOUT):
                return "\n".join(_names_of(await _subject(client, bgm_id))) or None
    except Exception as e:      # 建 client 失败（代理配错）也在这里，理由同 _fetch_by_id_inner
        log.info("条目名字取不到 %s：%s: %s", bgm_id, type(e).__name__, e)
        return None


def _clean_summary(s: str | None) -> str | None:
    """bgm 简介：统一换行、去行尾空白、把连续 2 行以上空白压成 1 行（避免大段空白）。"""
    s = (s or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not s:
        return None
    # 去每行尾部空白（含全角空格）。不用 `[ \t　]+(?=\n)`：一长串空白后面不是换行时它平方回溯
    # （4 万个空格 9 秒，跑在事件循环上）。前面已 strip()，末行没有尾随空白，与正则写法逐字等价。
    s = "\n".join(ln.rstrip(" \t　") for ln in s.split("\n"))
    s = re.sub(r"\n{3,}", "\n\n", s)           # 连续 2 行以上空白 → 压成 1 行
    return s


def _subject_to_info(bgm_id, meta: dict, main: tuple | None = None) -> dict:
    """bgm subject 元数据 → 统一的富集 info 字典（resolve 与手动绑定共用）。cast 由调用方另调 /characters 填。
    main：_fetch_main_eps 的结果。没有它时总集数只是估计（total_sure=False），库里已有值就不覆盖 ——
    否则一次超时会让 12 变回 14，已下齐的标记被撤销、假缺集重现（见 engine.apply_bgm_meta）。"""
    jp_name = meta.get("name") or None                  # 原名（日文）
    display_name = meta.get("name_cn") or jp_name        # 规范名，无中文退日文
    dt = _parse_date(meta.get("date"))
    ib = meta.get("infobox")
    return {
        "bangumi_id": bgm_id,
        "display_name": display_name,
        "jp_name": jp_name,
        "air_date": dt.strftime("%Y-%m-%d") if dt else None,
        "air_weekday": dt.weekday() if dt else None,     # 0=周一
        "quarter": quarter_of(dt) if dt else None,
        # 剧场版用它，理由见 sources.parse.movie_quarter_of（12 月首映的片不该归到次年）。
        # 两个都给出来，由调用方按自己是哪条线选——别在这里判，enrich 不知道自己在为谁工作。
        "movie_quarter": movie_quarter_of(dt) if dt else None,
        "total_episodes": (max(main[0], meta.get("eps") or 0) if main and (main[0] or meta.get("eps"))
                           else meta.get("eps") or meta.get("total_episodes")) or None,
        "total_sure": bool(main and main[0]),
        "ep_start": main[1] if main else None,           # 本季第一集的集号；续作常不是 1
        "aka": "\n".join(_names_of(meta)) or None,        # 条目的全部名字，一行一个；判"混进了别的作品"用（番剧才有这一列）
        "platform": meta.get("platform") or None,        # TV/剧场版/OVA…
        "cover_url": (meta.get("images") or {}).get("large") or None,
        "rating": (meta.get("rating") or {}).get("score") or None,
        "summary": _clean_summary(meta.get("summary")),
        "author": _infobox_get(ib, "原作"),
        "director": _infobox_get(ib, "导演", "監督", "总导演"),
        "music": _infobox_get(ib, "音乐", "音楽"),
        "duration": _infobox_get(ib, "片长", "时长"),   # 剧场版展示用；番剧无 duration 列，写回时跳过
    }


async def fetch_by_id(bgm_id: int) -> dict | None:
    """按明确的 bgm subject id 直接取元数据（『富集失败』页手动绑定用）。取不到返回 None。

    【同样要有整体预算】它串在【UI 同步等待】的路径上（详情页点『绑定 bgm』的 on_click，
    外层没有任何 timeout），而内部是两次串行的 _retryable —— 最坏
    2 × ENRICH_RETRY_TIMES × _ATTEMPT_TIMEOUT ≈ 9 分钟，期间按钮一直转圈。
    剧场版扫描也在 per-movie 循环里调它，还被 _scan_lock 罩着。
    """
    try:
        async with asyncio.timeout(_RESOLVE_BUDGET):
            return await _fetch_by_id_inner(bgm_id)
    except TimeoutError:
        # 【这里要记一笔 bgm 没问成，与 resolve 外层【不记】的理由不同】(R39)
        # resolve 的预算罩着 Mikan 桥，超时说不清是谁慢；这个预算里只有 bgm 一个对端
        # （subject + characters，而 characters 自己有 _CAST_TIMEOUT 兜着），超时就是 bgm 没答上来。
        # 不记的话，剧场版扫描撞上 bgm 涓流时每部都"没拿到、也没记失败"，会被当成"问到了、没有"。
        _note_bgm_fail()
        log.warning("按 id 取 bgm 超时（整体 %ds）：%s", _RESOLVE_BUDGET, bgm_id)
        return None


async def _fetch_by_id_inner(bgm_id: int) -> dict | None:
    try:
        # url= 不能省：它是"内网地址不走代理"唯一的输入（见 config._direct_mounts）。
        # BGM_API 是设置页可改的地址，指向局域网自建镜像是正当用法。(R21 补，此前 7 处只传了 5 处)
        async with httpx.AsyncClient(**config.http_client_kwargs(
                max(1, config.ENRICH_TIMEOUT), url=config.BGM_API)) as client:
            code, raw = await _retryable(lambda: _capped(
                client, "GET", f"{config.BGM_API}/v0/subjects/{bgm_id}", headers=_UA))
            if code != 200:
                # (R39) 与 _search_one 同口径：429/5xx 是【没问成】，404（条目被合并/删除、
                # NSFW 条目对未登录请求）是"问到了、对方说没有"，不计。
                if code == 429 or code >= 500:
                    _note_bgm_fail()
                return None
            try:
                j = json.loads(raw)
            except ValueError as e:
                # 【单独接住，不落进下面的 catch-all】JSON 坏了是"问到了、对方给的东西不对"，
                # 与 _search_one / _resolve_inner 同口径不记 bgm 失败；落进 catch-all 就会被记成没问成。
                log.warning("按 id 取 bgm：响应不是合法 JSON %s: %s", bgm_id, e)
                return None
            # 【要自己的小超时，不能裸调】一个涓流的 /characters 会把 3 次重试各拖满 _ATTEMPT_TIMEOUT(90s)≈270s，
            # 撑破外层 _RESOLVE_BUDGET(120s)，于是一次【已经拿到 subject 的成功取数】被整份丢掉。
            # discover_movies 走的就是这条：info=None → 新片以 bangumi_id 为空落库、归档进 unknown/，
            # 而剧场版线没有 retry_unmatched 那样的后台重识别，只能人工再点。
            cast, main = await _extras(client, bgm_id)
    except Exception as e:
        # 【口径与兄弟路径 _resolve_inner 一致（那边是 except Exception）】只接
        # (httpx.HTTPError, ValueError) 漏掉一整族：代理填成 'socks5://…' 而没装 socksio 时，
        # httpx.AsyncClient 是在【建 client 那一步】抛 ImportError（不是发请求时），
        # 而它既不是 HTTPError 也不是 ValueError。漏出去之后一路穿透 bind_anime_bgm /
        # bind_movie_bgm / manual.identify_folder（三者都没有 try）逃进 NiceGUI 的 on_click——
        # 而 NiceGUI 默认只 log.exception，用户侧连一条 notify 都没有：按钮点了没反应。
        # 同一个弹窗里的『重新识别』走 resolve、那条是 except Exception，同样的故障它会正常弹提示：
        # 同一页同一故障，一个按钮报错、旁边那个装死。
        # (R39) 走到这里的都是请求机制本身的失败（建 client、连接层、重试用尽），记一笔没问成——
        # 与 _resolve_inner 末尾的 catch-all 同口径。纯本地的 JSON 解析已在上面单独接住。
        _note_bgm_fail()
        log.warning("按 id 取 bgm 失败 %s: %s: %s", bgm_id, type(e).__name__, e)
        return None
    if not isinstance(j, dict) or not j.get("id"):
        return None
    try:
        info = _subject_to_info(bgm_id, j, main)
    except Exception as e:
        # 纯本地转换也要兜——与 _resolve_inner 里给同一句加的独立 try 同款理由：
        # bgm 换一次字段形状（rating 从 dict 变成字符串之类）就是 AttributeError/TypeError，
        # 而它同样会从本函数逃出去变成一个死键。实测 _subject_to_info(1, {"id":1,"rating":"8.5"}) 抛 AttributeError。
        log.warning("bgm 详情字段形状异常 %s: %s: %s", bgm_id, type(e).__name__, e)
        return None
    info["cast"] = cast
    return info


def _dedup_names(names: list) -> list:
    """按"转简体后是否相同"去重，保序。见 _MAX_CANDIDATE_NAMES 的说明。"""
    from sources.parse import t2s
    out, seen = [], set()
    for n in names:
        k = t2s(n or "").strip().lower()
        if k and k not in seen:
            seen.add(k)
            out.append(n)
    return out


async def resolve(names, release_time=None, episode=None, info_hash=None, check_name=True) -> dict | None:
    """→ {bangumi_id, air_date, quarter, display_name}；拿不到、或者拿到的条目名字对不上又没有旁证时返回 None。
    check_name=False：不核对名字，给"只是列个候选、由人来点头"的调用方用。『番名相似度下限』设成 0 也一样。"""
    names = [names] if isinstance(names, str) and names else (names or [])
    if not names and not info_hash:
        return None

    # 集数倒推首播日（周更番第 N 集≈首播后 N-1 周），作为日期校验基准。
    #
    # 集号落在 1..30 之外时【连同 release 一起放弃日期校验】，不能像以前那样退回拿 release_time
    # 当首播日：那样 _date_ok 的两条判据会塌缩成同一个 [bgm_air-35, bgm_air+45] 窗口，而长番
    # 第 40 集的发布时间距首播已 280 天，窗口必然落空 → _search_one 把【包括正确答案在内的】
    # 全部候选 continue 掉，名字投票整条路径失效。
    # 也不能无脑把倒推外推到更大集号：跨季绝对编号（S2 第 4 集被写成 16）倒推会指到【上一季】的
    # 首播日，反而把正确的续季 subject 判否。所以宁可不设基准。
    #
    # 【不设基准时先问 Mikan-hash 桥，问不到再投票】(R39) 不设基准的代价是名字投票失去全部时间约束：
    # 搜 'Re:Zero kara Hajimeru Isekai Seikatsu'，140001(第一季)排第 1、633836(第四季)排第 5，
    # 绝对编号的第 78/79 集就稳稳绑到 2016 年的第一季。生产副本里首条种子落在这一支的番共 19 部，
    # 名字投票绑错 4 部（#100/#165/#115/#150）；同样 19 个 hash 问桥：13 个有答案、全部等于最终的
    # 正确绑定，另 6 个没答案（回落名字投票，与原来一样）。再拿 125 部已确认番的首条 hash 测：
    # 119 个与现绑定一致、0 个不一致、6 个无答案。桥是按 hash 精确查番组，不是按名字猜。
    # 只有"日期闸关着 + 带 hash + 带集号"才走这个顺序：剧场版传 episode=None、日期闸开着的季番都照旧
    # 名字优先。桥自己有上限、超时回落投票，细节见 _resolve_inner。
    est = release_time
    date_ref = release_time      # 传给 _date_ok 的 release 基准；放弃校验时与 est 一起置 None
    if isinstance(episode, (int, float)):
        if 1 <= episode <= 30:
            if release_time is not None:
                est = release_time - timedelta(weeks=int(episode) - 1)
        else:
            est = date_ref = None    # 长番 / 绝对编号 / -1 特别篇 / -2 未识别

    # 【整体时间预算】识别是【串在采集主链路上】的：process_item 在种子落库【之前】调它，
    # 而 poll_once 又要等所有条目处理完才轮到 flush 放行下载。
    # 没有这层封顶时，最坏情况是 候选名数 × 重试次数 × _ATTEMPT_TIMEOUT ——
    # 实测单番可达 ~22 分钟，二十个新番就能把整轮采集与下载放行堵住数小时；
    # 而 nyaa 的 RSS 是滑动窗口，被堵期间滚出去的条目【永远不会再被采到】。
    # 超时就当"这次没识别成"，番留在『待识别』，由 run_reenrich_retry 按退避重来。
    try:
        async with asyncio.timeout(_RESOLVE_BUDGET):
            names = _dedup_names(names)
            return await _resolve_inner(names[:_MAX_CANDIDATE_NAMES], est, date_ref, info_hash, episode,
                                        match=names if check_name and config.BGM_NAME_MATCH > 0 else None)
    except TimeoutError:
        # 【这里不能再自己记一次 bgm 失败】预算罩住的不只是 bgm，还有 Mikan 桥
        # （_mikan_bridge）——而它自己的注释明写着"不记 bgm 的账：混在一起会让
        # 'Mikan 打不开' 被判成 'bgm 整体不可达'，把退避阶梯无限退款"。
        # 无条件记的话，Mikan 涓流就能让每一轮都退款：enrich_tries 永远回到 0、
        # 每个检查节拍重打一遍 bgm，而 bgm 从头到尾都是 200。实测复现过。
        # 内层已经在每个真实的 bgm 失败点各记了一笔，这里【不记 bgm 的账】才是准确的。
        _budget_timeout_ctx.set(_budget_timeout_ctx.get() + 1)
        log.warning("富集超时（整体 %ds），按未识别处理：%s",
                    _RESOLVE_BUDGET, (names[0] if names else info_hash or "")[:40])
        return None


async def _subject(client, bgm_id) -> dict:
    """条目详情；没拿到给 {}。"""
    try:
        code, raw = await _retryable(lambda: _capped(
            client, "GET", f"{config.BGM_API}/v0/subjects/{bgm_id}", headers=_UA))
        if code == 429 or code >= 500:
            _note_bgm_fail()   # 口径同 _search_one
        j = json.loads(raw) if code == 200 else None
        return j if isinstance(j, dict) else {}  # 防 bgm 返回数组/非对象
    except httpx.HTTPError:
        _note_bgm_fail()   # 详情取不到同样是【没问成 bgm】
    except ValueError:
        pass               # JSON 坏了——问到了，只是对方给的东西不对
    return {}


async def _resolve_inner(names, est, date_ref, info_hash, episode=None, match=None) -> dict | None:
    """resolve 的主体。拆出来只为让上面那层 asyncio.timeout 包得干净。

    match：标题里的全部名字，给了就要求条目名字对得上。(R45) 认定一部番要有下面之一：
      · 名字对得上（中文名 / 原名 / 别名里有一个像，见 _looks_like），并且放送日也对得上、或者是 Mikan 按 hash 查到的；
      · 名字对不上，但 Mikan 按 hash 查到的那条，bgm 按名字搜也搜到了它 —— 两条互不相干的路给出同一个答案；
      · 名字对不上，但它和标题对得上的那条是同一个系列（『药师少女的独语』只登记在第一季的别名里，Mikan 指向第三季）。
    只有一条路说是、名字又不像的，不绑：番名对照登记一次就不再问，绑错一次，那个名字以后的每一集都落进别人那部番，
    跟它同集号的真集还会被当成"已有别的版本"跳过（真库 #123 / #135 / #146）。
    没有日期约束时名字分不出是哪一季：同样像的不止一条、或者和 Mikan 说的不是同一条，都不猜。
    名字只是勉强够上的（不到 _SURE）也要问 Mikan，说的不是同一条就不按它绑：『出发吧怪奇组』和同季的『出发吧，北极！』有 0.44。"""
    def like(subject) -> float:
        return _looks_like(match, subject) if match else 1.0
    undated = est is None and date_ref is None
    # 【桥要自己的上限，不能裸调】ENRICH_TIMEOUT 只是逐块读超时，涓流响应下每次尝试
    # 能拖到 _ATTEMPT_TIMEOUT(90s)，桥两个 GET 各重试 ENRICH_RETRY_TIMES 次，
    # 加起来远超 _RESOLVE_BUDGET——Mikan 一涓流，名字投票根本轮不到、投出来的结果也跟着作废，
    # 而名字优先时那 19 部里投票能对 15 部。上限全由现有设置推出（不新增设置），
    # 再夹到整体预算的一半，保证名字投票至少还剩一半时间。
    cap = min(max(1, config.ENRICH_TIMEOUT) * max(1, config.ENRICH_RETRY_TIMES), _RESOLVE_BUDGET // 2)

    began = asyncio.get_running_loop().time()

    async def ask_mikan(client, spare=0):
        """spare：给后面留多少秒，留不出来就不等了。"""
        wait = min(cap, _RESOLVE_BUDGET - spare - (asyncio.get_running_loop().time() - began))
        try:
            async with asyncio.timeout(wait):
                return await _mikan_bridge(client, info_hash)
        except TimeoutError:
            # 【就地接住、不记 bgm 的账】TimeoutError 是 Exception 的子类，漏到本函数末尾的
            # catch-all 会被 _note_bgm_fail 记成"bgm 没问成"，而这是 Mikan 慢——
            # retry_unmatched 的退避阶梯会被错误退款（理由同 _mikan_bridge 的注释）。
            # 外层整体预算先到时，这里接不住（内层收到的是取消），照常往外传给 resolve。
            log.info("Mikan-hash 桥 %ds 内没答上来，只看名字投票：%s", max(0, wait), info_hash[:16])
            return None

    try:
        # 【两个地址都要报】这一个客户端既打 BGM_API（搜索/详情）又打 MIKAN_BASE
        # （_mikan_bridge 桥接）。mounts 按 host 挂，所以两个一起传即可。(R21)
        async with httpx.AsyncClient(**config.http_client_kwargs(
                max(1, config.ENRICH_TIMEOUT),
                url=(config.BGM_API, config.MIKAN_BASE))) as client:
            bgm_id = via_hash = None     # via_hash：桥给的答案，名字核对过才算数
            meta = {}
            bridged = False      # 这个 hash 已经问过桥（不论问没问到），第②步不再问第二次
            # ⓪ 日期闸关着（resolve 把 est/date_ref 都置了 None）且带 hash、带集号 → 先问桥。
            # 理由与生产数据见 resolve 里的注释。
            if undated and info_hash and isinstance(episode, (int, float)):
                bridged = True
                via_hash = await ask_mikan(client)
                if via_hash is not None:
                    meta = await _subject(client, via_hash)
                    bgm_id = via_hash if not meta or like(meta) else None     # 没取到详情：下面按未识别处理
                if bgm_id is not None:
                    log.info("日期闸关闭（第 %s 集），按 hash 经 Mikan 桥定到 bgm %s，跳过名字投票：%s",
                             episode, bgm_id, "/".join(names)[:60] or info_hash[:16])
            # ① 多名搜 bgm，统计投票（被几个名字命中）+ 记录日期贴合度。桥已经给了答案就整段跳过。
            votes: Counter = Counter()
            gap: dict = {}
            unlike: dict = {}    # 搜到了、名字却对不上的：{条目 id: 名字}，要有桥来印证
            liked: list = []     # 名字对得上的（含分不出哪一季、不计票的）
            for name in (names if bgm_id is None else []):
                hit = await _search_one(client, name, est, date_ref, episode, match)
                if hit:
                    d, bdt = hit   # bdt 已由 _search_one 解析（且必非 None，命中前已校验）
                    bid = d.get("id")
                    if bid is None:
                        continue
                    if over := (d if not like(d) else d.get("_over")):
                        unlike[over.get("id")] = over.get("name_cn") or over.get("name") or ""
                    if over is d:
                        continue
                    liked.append(d)
                    if d.get("_vague"):
                        continue
                    votes[bid] += 1
                    g = abs(((est or date_ref) - bdt).days) if (bdt and (est or date_ref)) else 999
                    gap[bid] = min(gap.get(bid, 10 ** 9), g)
            if votes:
                # 优先被多个名字一致命中的；其次放送日最贴的
                ranked = sorted(votes, key=lambda i: (-votes[i], gap.get(i, 10 ** 9)))
                best = ranked[0]
                bkey = (votes[best], gap.get(best, 10 ** 9))
                tied = [i for i in ranked if (votes[i], gap.get(i, 10 ** 9)) == bkey]
                if len(tied) > 1:
                    # 【平票不绑，退『待识别』】以前这里直接取 sorted 的第一个——而 Python 的
                    # sorted 是稳定排序，全平局时"第一个"就是【候选名的书写顺序】，等于
                    # 拿种子标题里哪个名字写在前面来决定绑哪部番。
                    #
                    # 这不是理论风险：长番（集号 > 30）会走进 est=date_ref=None 那一支，
                    # 放送日校验整个关闭 → gap 恒为 999 → 只要几个名字各命中一个不同的 subject
                    # 就是全平局。真库 anime#99 实测：
                    #   '海贼王' → 311310「海贼王女」(2021-10-02，2-gram「海贼」误命中)
                    #   'ワンピース' → 90795     'One Piece S01E1174' → 975「航海王」(正确)
                    # 三票全平 → 取第一个 → 绑成「海贼王女」，随后 air_date=2021 早于开始使用日，
                    # 整部番被判「超期忽略」，一集都不会下。而且详情页的『重新识别』同样平局、
                    # 会把人工绑好的 975 再覆盖成另一部（实测 90390「航海王：奈美之章」）。
                    #
                    # 平局时【什么都不绑】更好：bgm_id 留 None 会落到下面的 Mikan-hash 桥
                    # （日期闸关着且带集号时桥已在第⓪步问过、没答上来才轮到投票，这时直接留『待识别』）——
                    # 那是按 info_hash 精确查番组，比"按名字书写顺序猜"可靠得多；桥也不通就留在
                    # 『待识别』等人工绑定，由 run_reenrich_retry 按退避重试。宁可多一条待办，
                    # 不要一个静默绑错的番（绑错之后没有任何告警，而它会连带决定归档目录与超期判定）。
                    log.info("bgm 识别平票（%d 个候选各 %d 票、放送日贴合度相同），不绑定、留待人工：%s",
                             len(tied), votes[best], "/".join(names)[:60])
                else:
                    bgm_id = best

            # ② Mikan-hash 桥：没投出结果、搜到过名字不像的（胜者可能是越过了正主选中的）、或者胜者只是勉强像，才问。
            # 第⓪步问过就不再问（同一个 hash 答案不会变；超时过的也不再问，否则 Mikan 涓流时同一次识别要被它拖两回）。
            voted = bgm_id
            shaky = voted is not None and any(d.get("id") == voted and like(d) < _SURE for d in liked)
            if info_hash and not bridged and (voted is None or unlike or shaky):
                # 已经投出结果时这一问只是复核，要给取详情留 20 秒：别让挂死的 Mikan 把整体预算耗光、连投出来的也作废
                via_hash = await ask_mikan(client, spare=0 if voted is None else 20)
                if via_hash is not None:
                    meta = await _subject(client, via_hash)
            if via_hash is not None and via_hash != voted:
                if via_hash in unlike or (voted is None or undated or shaky) and (
                        not meta or like(meta) or any(_looks_like(_names_of(d), meta) for d in liked)):
                    bgm_id = via_hash
                elif undated or shaky:
                    bgm_id = None
            if bgm_id is None and (unlike or liked or via_hash is not None):
                log.info("候选条目的名字和标题对不上、分不出是哪一季，或者和 Mikan 说的不一样，又没有旁证，不绑定、留待人工："
                         "%s ← 搜到 %s，Mikan 指向 %s", "/".join(names)[:60],
                         {**unlike, **{d.get("id"): d.get("name_cn") or d.get("name") for d in liked}} or "无", via_hash or "无")

            # ③ 取 bgm 元数据（规范名/原名/放送日 + 简介/总集数/类型/封面/评分 + 原作/导演/音乐）
            cast = main = None
            if bgm_id is not None:
                if bgm_id != via_hash:
                    meta = await _subject(client, bgm_id)
                cast, main = await _extras(client, bgm_id)

        if bgm_id is not None and not meta:
            # 【搜到了 id、却没取到详情】(bgm 502/限流/超时，或 subject 被删) 不能算识别成功：
            # _subject_to_info 会给出一个只有 bangumi_id、其余字段全空的 info，调用方据此把番记成
            # 『已识别』——从此 display_name/原名/放送日/总集数 永久为空，而 retry_unmatched 只捞
            # 『没有 bangumi_id』的番，这一部再也轮不到自动重试，只能人工进详情页点重新识别。
            # 当作本次识别失败：番停在『待识别』，下一次退避重试会连搜带取重来一遍。
            log.warning("富集：搜到 bgm id=%s 但详情取不到，按未识别处理（等下次重试）", bgm_id)
            return None
        if bgm_id is None:
            return None
        try:
            # 【纯本地转换单独兜住】到这里网络部分已经全部结束。把它留在下面那个 catch-all 里，
            # bgm 改一次响应形状（字段换类型）就会被记成"没问成 bgm"，进而每轮退款、
            # 每个节拍重打一遍 bgm——而三个端点其实全是 200。
            info = _subject_to_info(bgm_id, meta, main)
            info["cast"] = cast
            info["by_name_only"] = undated and bgm_id != via_hash     # 放送日没核对过、Mikan 也没说：认得出作品，认不准是哪一季
        except Exception as e:
            log.warning("bgm 元数据解析失败（问到了，但对方给的形状不对）%s: %s", bgm_id, e)
            return None
        return info
    except Exception as e:
        # 走到这里的都是【请求机制本身】出了问题：建 client 失败（代理配错/缺 socksio）、
        # 传输层错误。纯本地的解析异常已经被上面那个 try 拦住，不会落进这里。
        _note_bgm_fail()
        # 【不能只接 httpx.HTTPError】代理配错时抛的不是它：socks5:// 少装 socksio 抛 ImportError、
        # 代理 URL 少写 scheme 抛 ValueError，两者都发生在【建 client】那一步、不继承 HTTPError。
        # 从这里逃出去只会被上游 worker 的 per-item except 收成一行"处理失败"，看不出是代理的问题。
        # 口径与 services/qbittorrent._request 对齐：识别失败就是识别失败，不该有掀翻调用方的权力。
        log.warning("富集失败 %s: %s: %s", (names[0] if names else info_hash or "")[:16],
                    type(e).__name__, e)
        return None
