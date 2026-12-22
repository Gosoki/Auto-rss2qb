"""后台轮询器：常驻协程，每 ANIME_POLL_INTERVAL 秒抓一次所有源并处理。

源不再写死——每轮从 DB 的 SourceGroup 表重建（在 UI 改了组，下一轮就生效）。
抓取入库后，统一由 flush_ready_downloads 按『缓冲窗口 + 优先级』决定下哪些。
"""
import asyncio
from collections import Counter
from datetime import datetime, timezone
import logging
import time

from sqlalchemy.exc import InterfaceError, OperationalError

from core import anime
import config
from core import digest, engine, health, ipfilter, movies
import db
from db.models import AnimeTorrent
from core.anime import flush_ready_downloads, list_source_groups, process_item
from services import fetch
from services.notify import (QB_DOWN_TEXT, QB_UP_TEXT, event as notify_event,
                             state as notify_state)
from sources import SOURCES
from sources.nyaa import nyaa_feed_url

log = logging.getLogger("autorss")

# 【两把独立的轮次锁】常态下后台协程各自定时跑；页面上还有几个随时可点的手动入口（设置页『重新激活
# 全部任务』、/movies『立即扫描』），它们做的是同一件事，并发跑就是把同一批请求重打一遍：
#   · 采集轮：同一批 RSS 被抓两遍、同一批条目走两遍 process_item；
#   · 剧场版整年扫描：MOVIE_SCAN_LAST 要等整轮跑完才写，扫描期间 auto_scan_tick 恒判『到点』，
#     于是两轮 Mikan+bgm 的整年请求并发打出去（有被限流的风险），且 _upsert_movie 是"先查后插"——
#     加这把锁时 mikan_id 上还没有唯一约束，两轮交错时未识别的番组会留下两行重复 Movie
#     （唯一约束后来由 D-12 补上；并发两轮的请求翻倍与限流风险不变）。
# 【必须是两把、不能合成一把】采集与剧场版扫描本就互不相干（run_movie_scan 的 docstring 明写"只碰
# 剧场版"）。合成一把的话，一次十几分钟的整年扫描会把 TV 采集连同 flush_ready_downloads 整段憋住。
# 后台协程【等】自己那把锁（本来就在定时循环里，晚一点无所谓）；手动入口【不等】，直接回报"已有一轮在跑"。
_poll_lock = asyncio.Lock()    # 采集一轮：抓所有源 + 放行到点的下载
_build_skipped: list[str] = []   # build_sources 最近一次跳过的组名；poll_once 把它并进 ANIME_POLL_FAILED（R36 ux-5）
_scan_lock = asyncio.Lock()    # 剧场版整年扫描
# 【下面这两把是 R27 补的，补的不是并发、是"在途闸看得见"】
# `engine.maintenance_blockers()` 逐条列出"跨 await 持业务库主键"的后台线，
# 而 R23 那条守卫的判据是"每一把模块级轮次锁都必须被闸看见" ——
# 判据只看得见【已经有锁】的线。归档与巡检这两条**一把锁都没有**，
# 于是它们既不在闸里、也不会被守卫报出来：约束的作用域比验证的作用域小（第②种形状）。
# 加锁之后，那条现成的守卫自动把它们纳进来，以后新增一条也一样。
#
# · 归档：`archive_old_completed` 把 (id, info_hash) 读成列表 → `await qb.delete()`
#   （单次上限 _QB_TOTAL_TIMEOUT=45 秒）→ 出 await 后 `s.get(model_cls, tid)` 按主键写回。
# · 巡检：`sweep_finished` / `sweep_idle` 拿着 `Anime.id` 去 `await notify_event()`
#   （每条上限 NOTIFY_TIMEOUT）→ 回来 `s.get(Anime, a.id)` 写 finished_at / 通知记账。
# 两条都在 `db/transfer.py` 保留主键的前提下会把回写落进【另一个库的另一行】。
_archive_lock = asyncio.Lock()   # 完成归档一轮
_sweep_lock = asyncio.Lock()     # 完结/断更/积压巡检一轮（含交付残骸清扫）


def build_sources() -> list:
    """据 DB 里启用的源组构建本轮的源实例（按优先级从高到低）。"""
    _build_skipped.clear()      # 本轮构造阶段就被跳过的组名（配置坏了 / 未知站点），给仪表盘的『抓取失败』计数
    srcs = []
    for g in list_source_groups(enabled_only=True):
        subs = [x.strip() for x in (g.subgroups or "").split(",") if x.strip()]
        tfilter = [x.strip() for x in (g.title_filter or "").split(",") if x.strip()]
        cls = SOURCES.get(g.site)
        if cls is None:
            log.warning("未知源类型 %s（组 %s），跳过", g.site, g.name)
            _build_skipped.append(g.name)
            continue
        # 【每个组各自兜住】build_sources 是在 poll_once 的 for 语句【之外】求值的，
        # 所以下面那个 per-source 的 try 够不着这里：一个组构造失败（feed 为空让
        # nyaa_feed_url raise、或将来别的校验）就会掀翻【整轮采集】——连同 flush_ready_downloads
        # 一起不跑，而日志里只有一行不含组名的"本轮异常"。
        # 同一份数据在上面那个未知 site 的分支里只是 warning 跳过，两边口径本就该一致。
        try:
            # nyaa 的 feed 可以只填用户名，要先拼成 RSS URL；mikan 的 feed 本来就是 URL。
            # 这是两个源之间唯一还需要分情况的地方，所以留在这儿而不是塞进源类。
            url = nyaa_feed_url(g.feed) if g.site == "nyaa" else g.feed
            srcs.append(cls(g.name, url, g.policy, g.priority, subs, tfilter))
        except Exception as e:
            log.error("源组『%s』配置有问题，本轮跳过它（其余源照抓）：%s", g.name, e)
            _build_skipped.append(g.name)
    return srcs


def log_task_exit(t: asyncio.Task) -> None:
    """(R36 体检) 后台协程任何一条意外退出都要有一行 ERROR，并把协程名记进 health（全站横幅）；
    被 cancel 的不记。main.py 把它挂在每条后台 Task 的 done 回调上。

    住在这里不住 main.py：测试要能在 NiceGUI 应用已启动之后导入它（import main 会在应用启动后加中间件而炸）。

    以前是零日志：background_tasks 持强引用 ⇒ Task.__del__ 永不执行 ⇒ asyncio 那句
    'Task exception was never retrieved' 永远不打。一条线死了（R36 在 run_sweep 上就抓到一处：
    启动清扫抛一次异常整条巡检永久死掉）用户只会觉得"好几天没更新了"。逐条协程去包 try 必然漏一处，
    挂在 Task 上的这一个回调对每一条一视同仁。
    """
    if t.cancelled():
        return                          # 关服 / 主动停：不是故障，不挂横幅
    health.note_dead(t.get_name())      # 页面横幅（health.tasks_problem）：只记日志的话不看日志的人永远不知道
    e = t.exception()
    if e is not None:
        log.error("后台协程 %s 意外退出：%s: %s", t.get_name(), type(e).__name__, e, exc_info=e)
    else:
        log.warning("后台协程 %s 退出了 —— 它们本该永远跑着", t.get_name())


def loop_error(what: str, e: BaseException, **kw) -> None:
    """后台循环的统一异常记账。(R21/R22)

    【为什么要收成一处】维护期（切库 / 整库迁移）里 `db.get_session()` 会抛 `DatabaseBusy`，
    而它可能落在任意一条后台循环的轮次中间 —— 那不是"异常"，是**计划内的**、
    用户自己点出来的、秒级的暂停。逐条报成 `ERROR ...异常` 会在日志页顶出一片红，
    掩盖同一时间段里真正的错误。
    本项目有二十几处这样的记账点（数字别写死，每加一条后台线就会变），逐处判必然漏一处（第①号形状），
    所以收成一个函数。
    """
    if isinstance(e, db.DatabaseBusy):
        log.info("%s：%s —— 整库维护中，这一轮跳过，维护结束后自动继续", what, e)
        return
    log.error("%s异常: %s", what, e, **kw)


async def poll_once() -> None:
    # 【每轮只探一次 qB】传给本轮所有 process_item，让"最高优先级即时下载"在 qB 不可达时
    # 别去白取种（详见 anime.process_item 的 qb_alive 说明）。探测本身就是 flush 前那一次，
    # 顺带把状态型通知的翻转也发了，所以不额外增加请求。
    qb_alive = await anime.qb_precheck()
    anime.bgm_round_start()          # bgm 熔断按轮计（见 anime._resolve_anime）
    # 【本轮内同 URL 的 feed 只抓一次】(R36 体检，见 RssSource.fetch) 真库两对源组同 URL。
    # 缓存的字节只活到"后面再没有源要用这个 URL"为止就弹掉：一轮可能跑几个小时（D-06），
    # 别让 4 个 feed 的字节整轮挂着。键是 feed URL —— Mikan『我的番组』把 token 放在 query 里，
    # 这个 dict 的键【不许进日志/诊断输出】（脱敏口径见下面 fetch.redact 那段）。
    health.touch()
    sources = build_sources()
    health.forget_sources({s.name for s in sources} | set(_build_skipped))
    for _n in _build_skipped:
        health.record_source(_n, False, "源组配置有问题（未知站点 / feed 为空）")
    feed_cache: dict = {}
    new_gaps: list[dict] = []        # 本轮发现的 RSS 断档（见 core/health.check_window）
    # (r39 A13) 每个 feed 本轮第一次碰到时记着的 seen，与本轮撞上过业务库连接错误的 feed —— 决定组末
    # seen 推进到哪（规则见每组末尾的 mark_seen）。键同 feed_cache，【不许进日志】。
    round_prev: dict = {}
    broke_urls: set = set()
    uses_left = Counter(getattr(s, "rss_url", None) for s in sources)
    # 本轮"没抓到"的源名，轮末写进 ANIME_POLL_FAILED 给仪表盘看。分母要含构造阶段就被跳过的组
    # （feed 为空 / 未知站点），不然配置坏了的源组在徽标上是隐形的（核实意见）。
    failed_sources: list[str] = list(_build_skipped)
    fetched_any = False              # 本轮至少一个源抓到了 → 轮末更新 ANIME_POLL_OK_LAST
    # 抓到并处理完的源 (名字, 条数, 新增)，轮末并成一行 INFO：每源一行的话稳态一天几百行，
    # 把 /logs 的 200 条环形缓冲几小时就冲满，"新增 / 已加入qB"反而看不见。
    round_stats: list[tuple[str, int, int]] = []
    # 【整轮早退时 seen 一起回滚】DatabaseBusy / existing_hashes 等从这个循环里抛出去时，前面已处理完的组
    # 已经把 seen 推进到了抓取时刻，而它们算出的断档（new_gaps）在下面才写进 FEED_GAPS、才推送、才交给锁定源兜底
    # —— 早退就全丢了，下一轮拿推进过的 seen 去比也再算不出来。还原成轮前的样子，下一轮整轮重算、照常报一次。
    # 只包这个循环：收尾那几步（写 FEED_GAPS、推送）出了错不回滚，否则下一轮会把已经写过的断档再报一次。
    # 本轮因空 feed 清掉的 seen 不还原：还原了，下一轮它出现的第一条就会拿空之前的 seen 去比、误报断档。
    # 边界：回滚后下一轮拿更老的 seen 去比，feed 窗口短于『连续早退的轮数 + 约半个轮询间隔』的话，早退期间
    # 已入库的那一段也可能被报成断档（与上面"撞上连接错误、seen 原地不动"同一个暴露面；现有源的 feed 窗口最短约 1 天）。
    _seen_snap = dict(health._load_seen())
    try:
        for source in sources:
            _url = getattr(source, "rss_url", None)
            uses_left[_url] -= 1
            try:
                items = await source.fetch(content_cache=feed_cache)
                fetched_any = True
            except Exception as e:
                failed_sources.append(source.name)
                health.record_source(source.name, False, f"{type(e).__name__}: {fetch.redact(e)[:100]}")
                # 【必须脱敏】httpx 自己抛的 HTTPStatusError/ConnectError 的 str() 带完整 URL，
                # 而 Mikan『我的番组』订阅地址把 token 放在 query 里 ——
                # 随便一次 403/500 就把 ?token=… 整条写进 data/autorss.log（滚动 5 份）
                # 与 /logs 页的「下载完整日志」。这里以前既不截断也不脱敏。
                # 【连续失败不逐轮记 ERROR】(r37) 10-14 断网 30 小时，6 个源每轮各一行 ERROR、共 480 行，
                # 把日志缓冲冲得一条有用的都不剩。第一次记 ERROR，到告警阈值记一行 WARNING，之后每 12 轮一行 INFO。
                n = health.fail_streak(source.name)
                th = max(1, config.ALERT_SOURCE_FAIL_ROUNDS)
                if n == 1:
                    log.error("抓取失败 %s: %s: %s", source.name, type(e).__name__,
                              fetch.redact(e)[:200])
                elif n == th:
                    log.warning("源 %s 已连续 %d 轮抓取失败：%s: %s", source.name, n, type(e).__name__,
                                fetch.redact(e)[:200])
                elif n % 12 == 0:
                    log.info("源 %s 仍然抓取失败（连续 %d 轮）：%s", source.name, n, type(e).__name__)
                continue
            finally:
                health.touch()
                if uses_left[_url] <= 0:
                    feed_cache.pop(_url, None)   # 后面没有源再用它了，字节不必整轮挂着
            if health.fail_streak(source.name) >= 2:
                log.info("源 %s 恢复了（之前连续 %d 轮抓取失败）", source.name, health.fail_streak(source.name))
            health.record_source(source.name, True)
            # 【窗口溢出】这一轮 feed 里最老的一条都比 seen（这之前的发布都已处理过）还晚 → 中间那段已经滚出 RSS（r37 #1）
            # 【只算不写】(r39 A13) 抓到了不等于入库了：seen 等本组条目处理完再写，见本组末尾。
            _key = _url or source.name
            _t = datetime.now(timezone.utc)
            _oldest = getattr(source, "oldest_entry_time", None)
            if _key not in round_prev:
                round_prev[_key] = health.seen_at(_key)
            _gap = health.check_window(_key, _oldest, now=_t, commit=False)
            if _gap:
                new_gaps.append(health.gap_record(source.name, *_gap))
                log.warning("RSS 断档：源 %s 在 %s ~ %s 之间的发布已滚出 feed（这段时间没抓到或没入库），可能漏集",
                            source.name, _gap[0].astimezone().strftime("%m-%d %H:%M"),
                            _gap[1].astimezone().strftime("%m-%d %H:%M"))
            # 【本源这一批的 hash 一次查完】RSS 一轮的条目绝大多数是上一轮就见过的，
            # 逐条各开一个 session 去查等于把 100 次数据库往返摊在采集主链路上
            # （本地 SQLite 约 42ms/100 条；远程 MySQL 是每轮 0.4~2 秒的裸阻塞）。
            # 预取是在【本源开抓之前】做的，所以本轮里前一个源刚入库的 hash 已经在里面了
            # （每个源各预取一次）。缺口只有一个：同一个 feed 里出现【重复条目】——
            # 那条 hash 预取时不存在、第一次处理后才存在，不补进集合的话第二条会再走一遍
            # 识别与入库（唯一约束会挡下写入，但 bgm 请求已经白打出去了）。
            # 所以处理完就补进集合：无论它是被入库还是被过滤掉，同一轮里再见到都该是同样的结局。
            known = engine.existing_hashes(
                AnimeTorrent, [getattr(i, "info_hash", "") for i in items])
            # (r39 I8) 别的源先收过、行上优先级比本源低的待下种子：提到本源的优先级（见 anime.promote_known）。
            # 本源没设优先级（0）时不查库。items 已按本组字幕组/标题过滤过，提的只是本组真会收的那些。
            promote = anime.promotable_hashes([getattr(i, "info_hash", "") for i in items],
                                              getattr(source, "priority", 0) or 0)
            new = 0
            for item in items:
                try:
                    if getattr(item, "info_hash", "") in promote:
                        anime.promote_known(item)
                    if await process_item(item, known_hashes=known, qb_alive=qb_alive):
                        new += 1
                except db.DatabaseBusy:
                    # 【整轮早退，不要逐条记】(R22) 维护一开，后面每一条的 get_session() 都会一样失败。
                    # 逐条落成 ERROR 的量是致命的：一轮 feed 几十到几千条（真实 Mikan 番组 feed 4193 条），
                    # 而 /logs 的环形缓冲只有 200 条 —— 一次切库就把实时视图整块冲掉，
                    # 同一时间段里真正的错误全被挤出去。冒到 run_worker 的 loop_error，整轮只留一行 INFO。
                    raise
                except Exception as e:
                    loop_error(f"处理 {getattr(item, 'anime_title', '?')}", e)
                    # 业务库连不上：这一条没入库，本组的 seen 不能推进到抓取时刻（见下）。
                    # 判据与 pages/layout.py 的页面兜底同口径：锁竞争、表结构这类不算"库停了"。
                    if isinstance(e, (OperationalError, InterfaceError)) and db.looks_like_connection_error(e):
                        broke_urls.add(_key)
                finally:
                    health.touch()
                    if getattr(item, "info_hash", ""):
                        known.add(item.info_hash)   # 同一 feed 内的重复条目不再重复识别（理由见上）
            # 【seen 推进到哪】(r39 A13) seen 的意思是"这之前的发布都处理过了"，下一轮拿它判断有没有断档。
            # 早先抓到就写成抓取时刻：条目撞上业务库连接错误被 loop_error 吞掉，seen 照样推进 ——
            # 库停得久一点、那几条滚出 feed，下一轮判不出断档，就是静默漏集。
            # · 没撞上连接错误 → 推进到抓取时刻 _t（与以前相同）；
            # · 撞上了 → 只推进到 max(本轮开头的 seen, 本轮 feed 最老一条)：本轮已报过的断档下一轮不重报；
            #   失败的条目要是在下一轮之前滚出了 feed，[本轮最老, 下一轮最老] 会作为新断档报出来；
            #   最老一条早于原 seen 时等于原地不动，下一轮整组重来。
            # · 同一个 URL 被两组共用时，本轮只要有一组撞上，后面的组也按这条写（否则后一组的 _t 会把它盖掉）。
            # · 本轮 feed 一条带时间的都没有（关键词搜索 / 单番 feed 合法地为空）→ 清掉 seen，不记抓取时刻：
            #   记了的话，下一轮出现的第一条只要比这一轮晚 10 分钟以上发布，就被当成断档误报。光"不推进"不够——
            #   "有 → 空 → 再出现第一条"时会拿更老的 seen 去比，误报更大。代价是漏报方向的：feed 空着时停机，
            #   恢复后那一轮对它不报断档。
            # · DatabaseBusy / existing_hashes 抛出、整轮早退时，抛出的那一组走不到这里；前面各组已写的 seen
            #   由循环外的 except 还原成轮前的样子（空 feed 清掉的除外），下一轮整轮重算断档。
            if _oldest is None:
                health.forget_seen(_key)
            elif _key in broke_urls:
                health.mark_seen(_key, max((t for t in (round_prev[_key], _oldest) if t is not None),
                                           default=None))
            else:
                health.mark_seen(_key, _t)
            round_stats.append((source.name, len(items), new))
    except BaseException:
        _cur = health._load_seen()
        _emptied = set(_seen_snap) - set(_cur)
        _cur.clear()
        _cur.update({k: v for k, v in _seen_snap.items() if k not in _emptied})
        raise
    anime.bgm_round_end()

    # 没抓到的源不进这一行（失败行按连续失败轮数限频，见上面 fail_streak 那段；没有失败行的轮次
    # 只能从"N 个源"看出少了谁）；整轮早退（DatabaseBusy 等）走不到这里，不记。
    if round_stats:
        log.info("本轮采集：%d 个源共 %d 条，新增 %d｜%s", len(round_stats),
                 sum(c for _, c, _ in round_stats), sum(n for _, _, n in round_stats),
                 "、".join(f"{name} {c}(+{n})" if n else f"{name} {c}" for name, c, n in round_stats))

    try:
        n = await flush_ready_downloads(qb_alive=qb_alive)
        if n:
            log.info("缓冲窗口放行下载 %d 集", n)
    except Exception as e:
        loop_error("放行下载", e)
    try:
        await anime.replace_versions(qb_alive=qb_alive)   # 同组修正版：先下新版、下完删旧版
    except Exception as e:
        loop_error("修正版替换", e)
    try:
        await anime.deliver_single_works(qb_alive=qb_alive)   # 在追的单部作品一份都没下：挑一份下
    except Exception as e:
        loop_error("单部作品放行", e)
    try:
        # 锁定源停更兜底（E-74）。本轮新发现的断档要到下面才写进 FEED_GAPS，这里一并传进去：
        # 不然采集停摆后恢复的那一轮，断档闸还看不见这段空白，兜底正好在这一轮触发（#10 的形状）
        # 有源在失败时跳过 B 步、A 步照跑（r39 F29）：断档只在源抓到时才算得出来，承载锁定组的源连续失败期间
        # 既没有断档记录也没有锁定组新行，静默满 N 天会被当成停更。本轮没抓到的、连续失败到阈值的都算；
        # 整机断网（health.network_down）必然也在 failing_sources 里，不另判。
        _failing = bool(failed_sources) or bool(health.failing_sources())
        await anime.deliver_lock_fallback(qb_alive=qb_alive, new_gaps=new_gaps, sources_failing=_failing)
    except Exception as e:
        loop_error("锁定源兜底", e)
    # 【落一行"这一轮发生了什么"】(R36 体检 ux-5) 抓取失败以前只进日志 —— /logs 是 200 条环形缓冲，
    # 真库每天 400+ 行、约 10 小时就冲掉；一天看一次的用户在页面上看不到夜里的失败，6 条 feed 全 403 时
    # 仪表盘与正常时逐字相同。与剧场版的 MOVIE_SCAN_LAST 同一条路：运行时键、只记最近一轮、不做历史。
    # 写不进去只警告，不影响采集本身。【只在整轮正常跑完时写】维护早退（DatabaseBusy）/整轮异常到不了这里 ——
    # 半轮不能记成一轮；"很久没有新的一轮"由仪表盘按 2×轮询间隔判陈旧上红（核实意见两面都顾到）。
    try:
        _now = datetime.now().isoformat(timespec="seconds")
        _upd = {"ANIME_POLL_LAST": _now, "ANIME_POLL_FAILED": "\n".join(failed_sources),
                "SOURCE_FEED_SEEN": health.seen_snapshot()}
        if fetched_any:
            _upd["ANIME_POLL_OK_LAST"] = _now
        if new_gaps:
            _upd["FEED_GAPS"] = health.gaps_with(new_gaps)
        config.set_many(_upd)
    except Exception as e:
        log.warning("记录本轮采集结果失败（仪表盘的『上次采集』不会更新）：%s", e)
    health.touch()
    if new_gaps:
        # 一次性事件、绕开普通限流桶：恢复那一轮的交付通知很可能把每小时的额度打满，而这条比它们都要紧
        await notify_event("feed_gap", "RSS 断档，这段时间的发布可能漏了：" + "；".join(
            health.gap_text(g) for g in new_gaps) + "。去这段时间有更新的番的详情页点『自动补齐』；"
            "番剧表上的缺集提示要等余量过了或下一集入库才出现",
            bypass_rate=True)
    if fetched_any:
        await _heartbeat()


async def _heartbeat() -> None:
    """外部心跳：每轮采集成功后 GET 一次 HEARTBEAT_URL（r37 #8）。整台机器/容器停了的时候
    程序自己什么都做不了（09-27 那 15 天就是这样），只有外部监控收不到心跳才会响。失败只记一行，不影响采集。"""
    url = config.HEARTBEAT_URL
    if not url:
        return
    import httpx
    try:
        async with httpx.AsyncClient(**config.http_client_kwargs(10, url=url)) as client:
            await fetch.get_bytes(client, url, cap=16 * 1024, timeout=10)
    except fetch.TooLarge:
        pass
    except Exception as e:
        log.warning("外部心跳没发出去：%s: %s", type(e).__name__, fetch.redact(e)[:120])


# 【本进程是否还欠一次"启动复位"】只有进程启动时会置 True，main.py 两支都会：
# 库可用那一支由 init_business_state()（sweep_leftovers 默认 True）记账，run_sweep 一起来就消费；
# 【启动时业务库就不可用】的那一支直接置 True —— 那时 init_business_state 被跳过，
# 而库从进程启动起就一直 down、所有后台循环都按 is_data_down() 空转，
# 所以此刻库里的 downloading 必定是【上个进程】留下的残骸，复位它们是安全且必须的。
# 『欠着一次交付残骸清扫』。默认 False：运行中掉线再恢复、以及切库，都可能有交付协程正卡在
# await（取种最长 180s），把它的 downloading 占位打回去会当场解除集去重 → 同一集被两个源各下一份
# 到同一目录。只有"进程启动"那一次才欠着（启动时库就不可用的，要等到首次可用才清，那时所有后台循环都空转过，
# 绝不可能有协程在半途）。清扫本身见 engine.sweep_stale_delivering —— 它要 await 问 qB，
# 所以不能在 init_business_state（同步、还跑在线程里）里做，改由下面的 sweep_leftovers_if_pending 消费。
_stale_sweep_pending = False


def init_business_state(sweep_leftovers: bool = True) -> None:
    """业务库可用之后必做的初始化。各项操作都幂等，重复调用无害。**同步**，调用方常把它丢线程。

    sweep_leftovers 的取值规则见上面 _stale_sweep_pending 的说明。它在这里只**记账**、不动数据：
    真正的清扫要先问 qB（E-57），而那是个 await —— 由 `sweep_leftovers_if_pending()` 在协程里做。
    残骸没有第二条出路——sync_qb_status 显式跳过 downloading 行（交付协程独占），
    而 downloading ∈ HAVE_STATUSES，集去重闸会认定该集"已有一份"，flush/补下都不会再碰它。
    """
    global _stale_sweep_pending
    anime.seed_source_groups()          # 首启种入 ANi/Mikan 两个源组
    if sweep_leftovers:
        _stale_sweep_pending = True     # 记账，等协程里补做（清扫要 await 问 qB）
    engine.backfill_legacy_progress_once()   # 一次性：历史 sent 标记为已完成
    anime.rekey_aliases()                    # 幂等：解析规则变了就给存量别名补新键（E-39）
    anime.retry_unmatched_once_after_upgrade()   # 一次性：试满次数的待识别番用新的搜索名再排一次（r38）
    anime.backfill_confirm_reasons()         # 幂等：给早先就在待确认里的番补推断的原因
    anime.repair_truncated_episodes()        # 幂等：S01E1174 早年被截成 117 的存量行改回四位


async def sweep_leftovers_if_pending() -> None:
    """把欠着的那次『交付残骸清扫』做掉。幂等、随时可调；没欠着或库停摆时是空操作。(E-57)

    【为什么不在 init_business_state 里做】清扫要先问 qB（`await torrents_info`）才分得清
    "崩在交给 qB 之前"（该还原）与"崩在之后"（种子已在 qB 里下着，该落已交付）——
    而 init_business_state 是同步的、三个调用点还都把它丢进了线程。所以拆成"记账 + 协程里消费"两步。

    【持 `_sweep_lock`】与周期巡检轮同一把：清扫自己跨 await 持着业务库主键（E-46 的形状），
    在途闸靠这把锁看见它。
    """
    global _stale_sweep_pending
    if not _stale_sweep_pending or db.is_data_down():
        return
    async with _sweep_lock:
        await engine.sweep_stale_delivering()
    _stale_sweep_pending = False        # 做成了才清；失败则异常上抛、下一次调用继续尝试


async def run_db_watch() -> None:
    """业务库健康看守：每 30s 探一次。

    连不上 → 标停摆，各后台循环自己跳过本轮、页面显示明确提示（不回退本地库，理由见 db 模块）。
    恢复   → 自动补跑迁移 + 补跑 init_business_state，不必重启。
    探测本身极便宜（一条 SELECT 1），日志只在状态变化时由 probe_data_engine 记一行。
    """
    was_down = db.is_data_down()
    while True:
        # 【整库维护期间整轮跳过，且【不动 was_down】】(R22)
        # 维护（切库 / 整库迁移）会让 `is_data_down()` 为真 —— 那是有意的（后台循环的把门
        # 判据只此一条）。但看守协程把"真/假"喂给了 `notify_state("db_down", …)`，
        # 而那是**边沿触发**的：维护窗口只要撞上这条 30 秒节拍，用户就会收到一条
        # 『数据库停摆，采集/下载/同步已暂停』的推送，维护结束再收一条『数据库恢复』——
        # 为一次他自己刚点下去的、几秒钟的操作。
        # 更糟的是随后 `was_down and not now_down` 这条恢复边沿会成立，
        # 白跑一次 init_business_state。
        # 跳过时【不能碰 was_down】：它记的是"维护之前库到底是好是坏"，维护结束后照那个判。
        if db.maintenance_reason():
            await asyncio.sleep(30)
            continue
        try:
            # 【必须丢到线程里】建连接是同步调用：目标主机关机或被防火墙 DROP 时，
            # TCP 连接要挂到超时才返回（已用 db.MYSQL_CONNECT_TIMEOUT 压到 5 秒，但仍是 5 秒），
            # 直接 await 不了的同步调用会把整个事件循环卡死——页面、下载、qB 同步一起停。
            now_down = bool(await asyncio.to_thread(db.probe_data_engine))
            # 【await 之后必须再查一次】(R22) 上面 while 顶端那一查在 `to_thread` **之前**，
            # 而 `to_thread` 是真实的挂起点（MySQL 后端上还要走 SELECT 1，重连时最长 5 秒）。
            # 用户点『切库/迁移』的处理器在事件循环里同步置 `_maintenance`，正好落进这个窗口时，
            # 线程里的 `probe_data_engine` 命中它自己那句 `if _maintenance: return _maintenance`，
            # now_down 变 True → 照样推一条假的『数据库停摆』。同样不动 was_down。
            if db.maintenance_reason():
                await asyncio.sleep(30)
                continue
            # 【状态型通知挂在这里】看守协程是全项目唯一知道"停摆↔恢复"何时翻转的地方；
            # 挂进 db.mark_data_down 反而不对——那是同步函数，且页面撞上异常时也会调它。
            await notify_state("db_down", now_down,
                               f"数据库停摆，采集/下载/同步已暂停：{db.data_down_reason()}",
                               "数据库恢复，后台已自动接上")
            # 【补读配置放在边沿【之外】】它曾被写在下面 `was_down and not now_down` 的边沿里，
            # 而那个分支在它最该起作用的场景下【不可达】：建表/迁移失败走的是 mark_data_fatal，
            # 此后 probe_data_engine 恒返回 fatal，边沿永不成立 —— 于是"进程到死都用着默认配置"
            # 这件它本来要防的事照旧发生。
            # 配置库恒是本地 SQLite（见 db 的双引擎说明），本就不必等业务库回来，每轮试一次即可。
            if not config.loaded_from_db:
                try:
                    config.load_from_db()
                    log.info("已补读数据库里的配置（启动时那次没跑成）")
                except Exception as e:
                    log.error("补读配置失败（下次探测再试）: %s", e)
            if not now_down:              # 库停摆时那边有自己的告警，采集健康不用再判
                await _check_poll_health()
                try:                      # 每日摘要：没到点只读内存配置；单独兜住，坏了不拖累下面的恢复补跑
                    await digest.tick()
                except Exception as e:
                    loop_error("每日摘要", e)
            if was_down and not now_down:
                # 补跑停摆期间漏掉的初始化。是否清扫遗留的 downloading 看本进程欠不欠那一次：
                # 【启动时就停摆】→ 欠（main.py 跳过了初始化，且此刻不可能有交付协程在跑）；
                # 【运行中掉线又回来】→ 不欠（可能有协程正卡在 await，动它的占位会重复下载）。
                #
                # 【必须上线程】(R28) 这个函数做的全是同步库往返（seed_source_groups /
                # backfill_legacy_progress_once / rekey_aliases），而此刻 db.engine
                # 可能指向 MySQL。上一行的 `probe_data_engine` 早就 `to_thread` 了，
                # 另外两个调用点（设置页『切到 MySQL』、顶栏『立即重连』）也都上了线程 ——
                # **只有这一条是裸的**：R27 修的是同一件事，只落到 pages/settings.py 一处，
                # 而守卫也只读那一个文件（第②种形状：约束的作用域比验证的小）。
                # 这条路径还偏偏跑在"MySQL 刚回来、可能立刻又抖回去"那一刻：
                # pool_pre_ping 重连 5 秒、慢查询 15 秒才切断，事件循环整段冻住，
                # 而且它是**无人值守**的（另外两处是用户点了按钮在等）。
                await asyncio.to_thread(init_business_state, _stale_sweep_pending)
                # 记完账当场消费掉：清扫要 await 问 qB，所以它在协程里做而不在上面那个线程里。(E-57)
                await sweep_leftovers_if_pending()
            was_down = now_down
        except Exception as e:          # 探测自己出岔子也别让看守协程死掉，否则永远发现不了恢复
            loop_error("数据库看守", e)
        await asyncio.sleep(30)


async def _check_poll_health() -> None:
    """采集停摆 / 暂停太久 / 源连续失败 → 状态型通知（翻转时各发一条；source_down 已在坏着时
    又冒出新的失败源也再推一条，见下）。挂在看守协程的 30 秒节拍上：
    采集循环自己卡住时它发现不了自己，而看守协程是独立的一条。判据见 core/health.py。"""
    try:
        problem = health.poll_problem()
        await notify_state("poll_stall", problem is not None, problem or "", "采集恢复正常")
        sp = health.sources_problem()
        # 【带上成员】(r39 A11) A 挂着时 B 也挂了，纯边沿不会再说话；传失败源组名，出现新的失败源就再推一条
        # （文案照旧是 sources_problem 的全量列表）。断网刚开始可能按源逐条推几条（每个 kind 每小时 12 条封顶），
        # 最后一条是"多半断网"：poll_once 逐个抓源，黑洞式断网下每个源要等满连接超时才算失败，
        # 看守读的是实时的失败名单，会依次看到 {A}、{A,B}…… 每次都是新成员。是吵不是误报，r39 审查后选择接受。
        await notify_state("source_down", sp is not None, sp or "", "源抓取恢复正常",
                           members=frozenset(n for n, _, _ in health.failing_sources()))
    except Exception as e:
        loop_error("采集健康检查", e)


async def run_worker() -> None:
    log.info("轮询器启动（采集%s），每 %d 秒一轮",
             "开" if config.ANIME_POLL_ENABLED else "关·在设置页开启", config.ANIME_POLL_INTERVAL)
    while True:
        if not config.ANIME_POLL_ENABLED or db.is_data_down():
            # 暂停/停摆不是"停摆（卡死）"：各有各的提醒（暂停太久、数据库停摆）。这里不刷"最近有动静"的话，
            # 一恢复就会拿几个小时前的时刻去判，先推一条『已经 N 小时没动静，重启可恢复』再推『恢复正常』（r38）
            health.touch()
            await asyncio.sleep(15)  # 暂停中/数据库停摆：短睡轮询开关，恢复后约 15s 内继续
            continue
        try:
            async with _poll_lock:       # 与手动『重新激活』互斥，别把同一批源抓两遍
                await poll_once()
        except Exception as e:
            loop_error("本轮", e)
        await asyncio.sleep(max(60, config.ANIME_POLL_INTERVAL))  # 每轮读当前值；下限 60s 兜底，防坏值(0/负)忙循环


async def run_reenrich_retry() -> None:
    """独立协程：按指数退避对『待识别』番重跑 bgm 识别（到点判定与翻倍在 anime.retry_unmatched）。

    刻意独立于主采集轮询——重试是串行 bgm 请求，放主循环里会拖住 poll_once/下载放行。采集暂停时也暂停重试。
    以『检查节拍』周期性醒来看谁到点（节拍 ≤ 基准等待、封顶 10 分钟），到点的才真打 bgm。
    """
    log.info("待识别重试协程启动（指数退避：基准 %d 分、翻倍封顶 %d 分、最多 %d 次）",
             config.REENRICH_RETRY_BASE, config.REENRICH_RETRY_MAX, config.REENRICH_MAX_TRIES)
    while True:
        await asyncio.sleep(max(60, min(config.REENRICH_RETRY_BASE * 60, 600)))  # 检查节拍(秒)：≤基准、封顶10分；先睡后查
        if not config.ANIME_POLL_ENABLED or db.is_data_down():
            continue                # 采集暂停 / 数据库停摆 → 重试也暂停
        try:
            await anime.retry_unmatched()
        except Exception as e:
            loop_error("延迟重识别", e)
        try:
            await anime.refresh_meta_due()   # 收录集数到倍数的番刷一次 bgm 资料（同一条 bgm 串行线）
        except Exception as e:
            loop_error("定期刷新 bgm 资料", e)
        try:
            await anime.fill_main_eps()      # 还不知道本季首集号的番补问一次（老库升级后头一两个小时）
        except Exception as e:
            loop_error("补问正片集数", e)
        try:
            await anime.fill_aka()           # 同上，补条目的别名（判"混进了别的作品"要用）
        except Exception as e:
            loop_error("补问条目别名", e)


async def run_ipfilter() -> None:
    """独立协程：定期更新 qB 的 IP 过滤屏蔽列表（实现见 core/ipfilter）。
    每 10 分钟看一眼：交给 qB 的那份下完了就收尾，到期了就更新。不碰业务库，停摆期间照常跑。"""
    log.info("屏蔽列表更新协程启动（%s）", f"每 {config.IPFILTER_DAYS} 天"
             if config.IPFILTER_DAYS > 0 else "关·在设置页开启")
    while True:
        await asyncio.sleep(600)
        try:
            await ipfilter.tick()
        except Exception as e:
            loop_error("屏蔽列表更新", e)


async def run_backup() -> None:
    """独立协程：按 BACKUP_INTERVAL_HOURS 自动备份整库（开关在设置页）。

    刻意独立而不是挂在别的循环上：备份要在【采集/下载都可能正忙】的时候照做，
    而且它不该被采集暂停或 qB 掉线连累——那两种情形恰恰是最需要有备份的时候。
    每 10 分钟心跳一次，是否真备由 backup.auto_tick 按"距上次多久"判（跨重启不会误重备）。

    【业务库停摆时【照备】】这里原来有一道 `if not db.is_data_down()`，理由写的是
    "此时业务库连接本身就不可信"。那道门的作用域比它保护的东西大：backup_now 的快照源
    恒为 meta_engine（db/__init__ 里写死本地 SQLite），VACUUM INTO 全程不碰 data 引擎——
    业务库连不上，与本地配置库能不能备份【无关】。
    而后果是反的：MySQL 掉线期间一份备份都不做，且 mark_data_fatal 是不自愈的，
    于是"业务库出事"这个最需要有备份的时刻，恰好是备份彻底停摆的时刻。
    """
    from db import backup
    log.info("自动备份协程启动（%s，每 %d 小时，保留 %d 份）",
             "开" if config.BACKUP_ENABLED else "关·在设置页开启",
             config.BACKUP_INTERVAL_HOURS, config.BACKUP_KEEP)
    while True:
        await asyncio.sleep(600)          # 先睡后做：启动瞬间不抢资源，且刚起来备一份意义不大
        try:
            await asyncio.to_thread(backup.auto_tick)   # VACUUM INTO 是同步 IO，别卡事件循环
        except Exception as e:
            loop_error("自动备份", e)


async def archive_round() -> None:
    """跑一轮完成归档，全程持 `_archive_lock`。

    【锁必须盖住整个区间】`archive_old_completed` 是『读 (id, hash) → await qb.delete()
    → 出 await 后按主键写回 archived_at』，而在途闸只挡"开始维护"——
    锁没盖住的那一段等于不设防。抽成模块级函数（原来是 `run_qb_sync` 里的闭包）
    正是为了让用例能在**函数内部**问一次闸：光断言"闸认识这把锁"是测不到
    "这条线真的拿着它跑"的，把 `async with` 删掉那种断言照样绿。
    """
    async with _archive_lock:
        try:
            await engine.fill_content_paths()     # 先补文件路径（播放用），再归档：归档后 qB 里就问不到了
        except Exception as e:
            loop_error("补记文件路径（忽略，下轮再来）", e)
        try:
            await engine.recheck_stalled()        # 停滞的种子复查一次：qB 那边恢复/下完了就放回来（r38）
        except Exception as e:
            loop_error("停滞复查（忽略，下轮再来）", e)
        await engine.archive_old_completed()


async def sweep_round() -> None:
    """跑一轮完结/断更/积压巡检（含交付残骸清扫），全程持 `_sweep_lock`。

    【各段各自 try】交付残骸清扫、下齐判定、断更提醒、积压告警、锁源落后提醒、缺集提醒、缺集自动补互不相干：
    sweep_finished 抛一次异常不该让断更提醒与失败/停滞/积压告警整轮不跑——而后两者恰恰是"出事了要有人知道"的那一类。

    【交付残骸的清扫挂在这里】(R24) `status=downloading` 但本进程并没有协程在管的行
    是交付途中库抖了一下留下的残骸：sync 显式跳过它、集去重认定该集已有一份、
    看守协程的恢复边沿也不复位它 —— 以前只有重启进程才清得掉，
    而它还会把设置页的切库/迁移永久拒死。放在巡检轮上：有界、周期性、不碰在途的那些。

    【锁盖整轮】(R27) 完结判定与断更提醒都是"拿着 Anime.id 去 await 通知、
    回来按同一个主键写回"，锁只盖住其中一段等于没盖。整轮持锁的代价是这期间切库/迁移被拒（默认 3 小时一轮）：
    前几段一轮几十秒；缺集自动补那一段要跨种子站搜索和逐集交付（每集取种最长 180 秒），最多 3 部番各缺几集时
    可能持续到分钟级。闸只挡"开始维护"、不打断已经在跑的，用户等这一轮过去重试即可。
    """
    async with _sweep_lock:
        for name, fn in (("交付残骸清扫", engine.sweep_stale_delivering),
                         ("下齐判定", anime.sweep_finished),
                         ("断更提醒", anime.sweep_idle),
                         ("积压告警", anime.sweep_alerts),
                         ("锁源落后提醒", anime.sweep_lock_lag),
                         ("缺集提醒", anime.sweep_gaps)):
            try:
                r = fn()
                # 各段现在都是协程（清扫自 E-57 起也要 await 问 qB）
                if asyncio.iscoroutine(r):
                    await r
            except Exception as e:
                loop_error(f"巡检·{name} ", e, exc_info=True)
        # 缺集自动补放在缺集提醒之后：提醒照常先推，补回来的再另推一条。qB 没开或连不上时搜到了也下不了，
        # 而入库就算"见过这一集"、缺集提示会消失，所以干脆不搜。采集暂停时先挡掉、不探 qB：
        # 暂停期间别的后台线都不探，探了会在 qB 关着时推『连不上』、恢复时再推一条
        try:
            if (config.ANIME_GAP_AUTOFILL_DAYS > 0 and config.ANIME_POLL_ENABLED and config.QB_ENABLED
                    and await anime.qb_precheck()):
                await anime.autofill_gaps()
        except Exception as e:
            loop_error("巡检·缺集自动补 ", e, exc_info=True)


async def run_sweep() -> None:
    """独立协程：定期巡检『完结』与『断更』（开关在设置页）。

    刻意独立于采集轮询：这两件事回答的是"有没有【没发生】的事"，而采集循环只在有东西可抓时才动。
    尤其是断更检测——源失效/字幕组停更时采集轮看起来一切正常（抓到 0 条不是错误），
    只有这条巡检会说话。数据库停摆时跳过。
    """
    log.info("下齐/断更巡检协程启动（%s，每 %d 分钟；断更阈值 %d 天）",
             "下齐判定开" if config.ANIME_FINISH_ENABLED else "下齐判定关",
             config.SWEEP_INTERVAL_MIN, config.ANIME_IDLE_DAYS)
    # 【交付残骸的清扫要先做，不能等那个长睡】(E-57) 上个进程遗留的 downloading 占位既不被 sync 复查、
    # 又占着 HAVE_STATUSES（集去重认定该集已有一份），等 3 小时才清是不行的 —— 以前这件事是
    # init_business_state 里的 reset_downloading（同步、问不了 qB），现在统一走 sweep_stale_delivering。
    # 完结判定/断更提醒仍然先睡后做（避免"每次重启都立刻重判一遍"），只有清扫提前。
    # 【要包 try】(R36 体检) 这是后台协程里唯一一个不在 try 里的非 sleep await。它每次正常启动都真的
    # 会对两张种子表发 SELECT（MySQL 上可以抛 gone away / read_timeout），抛一次整条巡检协程就死掉 ——
    # 且**零日志**：main.background_tasks 持强引用，Task.__del__ 永不执行，asyncio 那句
    # "exception was never retrieved" 也永远不打。死掉之后失去的是巡检的每一段
    # （残骸清扫 / 完结 / 断更 / 积压 / 锁源落后 / 缺集）。
    # 失败也无妨：欠账（_stale_sweep_pending）留着不清，长睡之后的 sweep_round 每轮都会再跑一次残骸清扫
    # （那一段自带 try）—— 残骸最终会清掉，只是这个标志位不会被清；它唯一的后续影响是下一次"运行中掉线
    # 又回来"的恢复边沿会多跑一次清扫，而"打断真在途的交付"已被 _delivering 登记挡住。（核实意见）
    try:
        await sweep_leftovers_if_pending()
    except Exception as e:
        loop_error("巡检·启动残骸清扫", e, exc_info=True)
    # 先睡后做：启动瞬间不抢资源，也避免"每次重启都立刻重判一遍"。
    await asyncio.sleep(max(60, config.SWEEP_INTERVAL_MIN * 60))
    while True:
        if db.is_data_down():
            # 【短睡重试，而不是睡满一整个巡检周期】巡检间隔默认 3 小时，库恢复后再等 3 小时
            # 才做第一次巡检，那段时间里完结/断更/积压全是瞎的。
            # 【长睡必须移出循环体】早先它是 while 的第一条语句，于是这里的 continue 回到的
            # 正是那个 3 小时长睡——"短睡重试"是个彻头彻尾的空操作，实测 sleep 序列
            # [10800, 30, 10800, 10800]：库在 3 小时时恢复，第一次巡检落在 6 小时。
            await asyncio.sleep(30)
            continue
        await sweep_round()          # 一轮的内容与"为什么各段各自 try"写在它的 docstring 里
        await asyncio.sleep(max(300, config.SWEEP_INTERVAL_MIN * 60))   # 做完再睡到下一轮


async def run_movie_scan() -> None:
    """独立协程：按 MOVIE_SCAN_INTERVAL 自动扫描 Mikan 当年剧场版/OVA（开关在 /movies 订阅源）。

    每 5 分钟心跳一次，是否真扫由 movies.auto_scan_tick 按『距上次扫描的间隔』判（跨重启也不会误重扫）。
    只碰剧场版，与 TV 采集互不相干。
    """
    log.info("剧场版自动扫描协程启动（%s，每 %d 秒）",
             "开" if config.MOVIE_SCAN_ENABLED else "关·在 /movies 订阅源开启", config.MOVIE_SCAN_INTERVAL)
    while True:
        try:
            if not db.is_data_down():
                # 与 /movies『立即扫描』和手动『重新激活』互斥（同一把 _scan_lock），别并发跑两轮整年扫描
                async with _scan_lock:
                    if await movies.auto_scan_tick():
                        log.info("剧场版自动扫描完成")
        except Exception as e:
            loop_error("剧场版自动扫描", e)
        await asyncio.sleep(300)  # 5 分钟心跳，到点才真扫


# 完成归档的墙钟节流间隔（秒）。内层高频轮询期间也要能跑到它，见 run_qb_sync 里的说明。
_ARCHIVE_EVERY = 600


async def run_qb_sync() -> None:
    """qB 状态同步：事件驱动 + 保底自查。

    平时停在 qb_kick 上休眠（0 开销）；有种子交付给 qB 时被 kick 立即醒来，按活跃间隔轮询这批『在下的』，
    全下完就回去休眠。另设保底超时（QB_SYNC_BACKSTOP_MIN 分钟）——即便漏了 kick / 重启 / qB 开关切换，也每隔
    这么久醒来自查一次、兜住漏网的在下种子。快路径管跟手、慢路径管最终一致，且种子在 qB 里照下不受影响。
    """
    log.info("qB 状态同步启动（事件驱动，活跃间隔 %ds，保底 %d 分钟）",
             config.QB_SYNC_INTERVAL, config.QB_SYNC_BACKSTOP_MIN)
    try:
        if not db.is_data_down() and engine.needs_qb_poll():
            engine.qb_kick.set()      # 启动即自查：接上重启前遗留的『在下的』种子
    except Exception as e:            # 停摆时直接跳过，别白查一次库再把异常记成噪声
        loop_error("qB 同步启动自查（忽略，靠保底兜住）", e)
    while True:
        # 三档节奏：① 高频轮询在下面内层 while（有活跃下载，每 QB_SYNC_INTERVAL 秒）；② 还有没下完的在下种子
        # 但都不活跃(慢/stalled/暂停) → 每 QB_IDLE_RECHECK_MIN 分钟自查一次，别等一个保底周期才发现完成；
        # ③ 全无在下 → 睡到保底 QB_SYNC_BACKSTOP_MIN。任一 kick 立即打断醒来。
        try:
            has_unfinished = engine.needs_qb_poll()
        except Exception:
            has_unfinished = True      # 拿不准(DB 锁等) → 用中档短超时，宁可多查一次
        wait_min = config.QB_IDLE_RECHECK_MIN if has_unfinished else config.QB_SYNC_BACKSTOP_MIN
        try:
            await asyncio.wait_for(engine.qb_kick.wait(), timeout=max(60, wait_min * 60))
        except asyncio.TimeoutError:
            pass                       # 到点：没人 kick 也醒来自查一遍
        engine.qb_kick.clear()
        # 【停摆闸放在这里，不能放在上面 wait_for 之前】本循环里其余每一处都按 is_data_down() 把门，
        # 唯独【醒来之后】的 archive_old_completed() 与内层循环是裸的同步库调用。而这一觉最长睡
        # QB_SYNC_BACKSTOP_MIN（默认 120 分钟）——放在睡前判等于用两小时前的结论决定现在做不做，
        # 库正是在这段睡眠里挂掉的话照样会冻住事件循环（MYSQL_CONNECT_TIMEOUT，5 秒）。
        if db.is_data_down():
            await asyncio.sleep(30)
            continue
        if config.QB_ENABLED and config.QB_SYNC_STATUS:
            # 【qB 掉线的告警不该只挂在采集轮上】那条预检在 flush 里，而采集可以被用户关掉
            # （全新库默认就是关的），于是"开箱即用"的配置下 qb_down 事件恒不触发。
            # 这个循环是唯一一条与采集开关无关、又必然要碰 qB 的路径。
            try:
                await notify_state("qb_down", not await engine.qb.reachable(),
                                   QB_DOWN_TEXT, QB_UP_TEXT)
            except Exception as e:
                loop_error("qB 可达性探测（忽略）", e)
        # 【归档不能只挂在"内层循环退出"这个事件上】(R22)
        # 它原来只在这里跑一次，而内层 while 的四个出口里有一个是 `has_active_downloading()` ——
        # 只要每轮都有一条在真下，idle 恒被清零、内层永不退出，外层这一句一次都不做。
        # 判据是 `qb_dlspeed >= max(1, QB_ACTIVE_FLOOR_KBPS*1024)`，而设置页写着"0=只要有速度就算"，
        # 于是 `QB_ACTIVE_FLOOR_KBPS=0` + 一条涓流种子就能把循环永久钉住：
        # **`QB_ARCHIVE_AFTER_DAYS` 对它的目标用户（长期挂着下载的人）恒不生效**
        # （R22 实测：跑满 200 个内层同步轮，archive 调用 0 次）。
        # 所以改成"墙钟节流的心跳"：外层醒来一次，内层每隔 _ARCHIVE_EVERY 秒也顺手做一次。
        last_archive = 0.0

        async def _maybe_archive(force: bool = False) -> None:
            nonlocal last_archive
            now = time.monotonic()
            if not force and now - last_archive < _ARCHIVE_EVERY:
                return
            last_archive = now
            try:
                await archive_round()
            except Exception as e:
                loop_error("完成归档（忽略，下轮再来）", e)

        await _maybe_archive(force=True)
        idle = 0                            # 连续几轮没在真下（局部计数，本次唤醒周期内累加、下次唤醒清零，无需入库）
        try:
            while (config.QB_ENABLED and config.QB_SYNC_STATUS
                   and not db.is_data_down() and engine.needs_qb_poll()):
                try:
                    await anime.sync_qb_status()   # 每轮批量刷新所有在下的：有活种子时慢的/stalled 的也顺便一起更新
                    await movies.sync_qb_status()
                except Exception as e:
                    loop_error("qB 状态同步", e)
                await _maybe_archive()             # 墙钟节流，理由见上面 _maybe_archive
                if engine.has_active_downloading():
                    idle = 0
                else:
                    idle += 1
                    if idle >= max(1, config.QB_SLOW_ROUNDS):
                        break   # 连续 N 轮没一个在真下(全 stalled/排队/慢速爬行) → 退出高频轮询，回等 kick/保底、休眠
                await asyncio.sleep(max(5, config.QB_SYNC_INTERVAL))
        except Exception as e:
            # needs_qb_poll()/has_active_downloading() 若因 DB 锁等抛错，别让它掀翻 while True（否则 qB 同步永久死掉）
            loop_error("qB 同步内层循环（回退休眠，等下次 kick/保底）", e)


async def scan_movies_now(year: int, letters: list) -> dict | None:
    """剧场版手动扫描（/movies 的『扫描』按钮走这里）：与后台整年扫描共用 _scan_lock。

    页面自己的防抖只在单个浏览器标签里有效，挡不住后台那一轮、也挡不住第二个标签页，
    而这正是最容易并发跑两轮整年扫描的入口。返回 movies.scan_now 的结果；已有一轮在跑则返回 None。
    """
    if _scan_lock.locked():
        return None
    async with _scan_lock:
        return await movies.scan_now(year, letters)


async def run_all_once() -> tuple[bool, str]:
    """手动『重新激活全部任务』（设置页按钮）：立刻跑一轮 = 抓所有源入库 → 放行到点的下载发往 qB
    → 按需扫剧场版 → 唤醒 qB 状态检查（顺带完成归档）。等价于重启服务后各协程立刻做的那一轮，但不重启进程。
    返回 (是否全部照做, 给用户看的结果)——有任何一段被跳过就是 False，页面据此用警告色，
    别把『其实什么都没做』显示成绿色的成功。

    采集暂停时跳过抓源（与 run_worker 同口径，暂停就是暂停）；数据库停摆时整个跳过（各后台循环都按
    db.is_data_down() 把门，这里不该是唯一的例外——那只会撞一串写库异常）。
    两段轮次各自看自己的锁：后台正在跑哪一段就跳过哪一段，另一段照做，不会因为剧场版在扫描就连采集也不跑。
    刻意【不】做残骸清扫：那是启动时清上次异常退出的残留，运行中 status=downloading 的都是真在下的
    种子，复位成 pending 会让 flush 认为该集『还没有』而另挑一个源重下一份。
    """
    if db.is_data_down():
        return False, "数据库停摆中，未执行（先到设置页『数据库』修好连接）"
    # qB 检查【无条件先做】：qb_kick 只是置一个 Event，与别的轮在不在跑毫无关系，
    # 而"刷新在下种子的进度 + 完成归档"正是用户点这个按钮最常见的诉求，不该被别的段的跳过连累。
    engine.qb_kick.set()
    notes = []
    if not config.ANIME_POLL_ENABLED:
        log.info("重新激活：采集处于暂停，跳过抓源")
        notes.append("采集处于暂停、未抓源")
    elif _poll_lock.locked():
        notes.append("已有一轮采集在跑、未重复抓源")
    else:
        async with _poll_lock:
            await poll_once()
    if _scan_lock.locked():
        notes.append("已有一轮剧场版扫描在跑")
    else:
        try:
            async with _scan_lock:
                # (r39 F26) 用户明确点的：绕过失败退避闸（否则修好网络后点这里，扫描被静默跳过还报绿色成功）
                if await movies.auto_scan_tick(respect_backoff=False):
                    log.info("重新激活：剧场版自动扫描完成")
        except Exception as e:
            loop_error("重新激活：剧场版扫描", e)
            notes.append("剧场版扫描出错（详见日志）")
    log.info("重新激活全部任务：完成%s", ("（" + "；".join(notes) + "）") if notes else "")
    tail = ("（" + "；".join(notes) + "）") if notes else ""
    return not notes, f"已重新激活{tail}，详情见日志页"
