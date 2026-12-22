"""(R44) 巡检与口径：下齐的第二条通路、下一部分接着编号、锁源只差一集也提醒、单部作品不报断更、
当季的算法、剧场版来源名与跨年补扫、每日放送。"""
from datetime import datetime, timedelta

import pytest

import core.anime as A
from core import movies, schedule
from db.models import Anime, AnimeTorrent

NOW = datetime(2026, 12, 23, 12, 0)     # 周三


@pytest.fixture
def add(clean_tables):
    """建一部番 + 种子。rows：[(组, 集号, 状态, 发布时间)]；入库时刻＝发布时间。返回番（脱离会话）。"""
    seq = [0]

    def _add(rows=(), **kw):
        with clean_tables.get_session() as s:
            a = Anime(**{"title": "某番", "season": 1, "quarter": "26D", "confirmed": True, "bangumi_id": seq[0] + 1, **kw})
            s.add(a)
            s.flush()
            for src, ep, st, rel in rows:
                seq[0] += 1
                s.add(AnimeTorrent(info_hash=f"{seq[0]:040x}", anime_id=a.id, source=src, site="mikan", episode=ep, status=st,
                                   raw_title=f"[{src}] 某番 - {ep:02g}", anime_title="某番", qb_progress=float(st == "sent"),
                                   release_time=rel, created_at=rel))
            s.commit()
            s.refresh(a)
            s.expunge(a)
            return a
    return _add


def _weekly(src, eps, start, st="sent"):
    return [(src, e, st, start + timedelta(weeks=i)) for i, e in enumerate(eps)]


# ---------------- 下齐的第二条通路 ----------------

AIR = datetime(2026, 7, 4, 1, 0)


def test_solo_run_marks_a_whole_season(add, cfg):
    """bgm 没记首集号、字幕组从 13 数到 24：1..12 永远凑不齐，但同一个组连续下完了整季，第 13 集又正好落在首播那天。"""
    a = add(_weekly("ANi", range(13, 25), AIR), total_episodes=12, air_date="2026-07-04")
    assert A._solo_run_finished([a]) == {a.id}
    cfg(ANIME_FINISH_UNSUB=True)
    assert A._solo_run_finished([a]) == set(), "开着『下齐后停止自动下』时不用这条：判早一集就真的漏一集"


@pytest.mark.parametrize("eps,shift", [([*range(13, 19), *range(20, 25)], 0), (range(13, 24), 0), (range(13, 25), 21)],
                         ids=["中间缺一集", "还差一集", "第一集不在首播前后"])
def test_solo_run_needs_the_whole_run(add, eps, shift):
    a = add(_weekly("ANi", eps, AIR + timedelta(days=shift)), total_episodes=12, air_date="2026-07-04")
    assert A._solo_run_finished([a]) == set()


def test_solo_run_ignores_a_group_still_ahead(add):
    """组里还有更大的号没下完：不是整季到手。"""
    a = add(_weekly("ANi", range(13, 25), AIR) + [("ANi", 25, "pending", AIR + timedelta(weeks=12))],
            total_episodes=12, air_date="2026-07-04")
    assert A._solo_run_finished([a]) == set()


# ---------------- 下一部分接着编号 ----------------

def _two_parts(gap_weeks, second=(13, 14, 16)):
    first = _weekly("ANi", range(1, 13), AIR)
    start = first[-1][3] + timedelta(weeks=gap_weeks)
    return first + _weekly("ANi", second, start)


def test_continued_season_is_reported_with_its_gap(add):
    a = add(_two_parts(10), total_episodes=12, air_date="2026-07-04")
    got = A.continued_seasons([a])[a.id]
    assert (got["last"], got["first"], got["eps"], got["missing"]) == (12, 13, [13, 14, 16], [15])
    assert got["weeks"] == 10


@pytest.mark.parametrize("rows", [_two_parts(1), _two_parts(10, second=(25, 26))], ids=["紧接着多出几集", "不是从下一集接的"])
def test_continued_season_quiet_cases(add, rows):
    a = add(rows, total_episodes=12, air_date="2026-07-04")
    assert A.continued_seasons([a]) == {}


def test_continued_season_after_folded_numbers(add):
    """药屋第三季（前面 48 集）已折成 1..12，下一部分从 61 起：照样认得出接上来的和中间漏的。没折掉的 58 是本季的号，不算。"""
    first = _weekly("喵萌", range(1, 13), AIR)
    a = add(first + _weekly("喵萌", (61, 62, 64), first[-1][3] + timedelta(weeks=12)) + [("X", 58, "sent", first[9][3])],
            total_episodes=12, air_date="2026-07-04", ep_offset=48, ep_start=49)
    got = A.continued_seasons([a])[a.id]
    assert (got["last"], got["eps"], got["missing"]) == (12, [61, 62, 64], [63])
    assert A.episode_gaps([a]) == {a.id: [63]}
    b = add(first + _weekly("喵萌", (13, 14, 16), first[-1][3] + timedelta(weeks=12)), total_episodes=12, air_date="2026-07-04",
            ep_offset=48, ep_start=49)
    assert A.continued_seasons([b])[b.id]["missing"] == [15], "用季内号接着编的也要认"


def test_continued_season_can_be_turned_off(add, cfg):
    a = add(_two_parts(10), total_episodes=12, air_date="2026-07-04")
    cfg(ANIME_CONTINUE_GAP_WEEKS=0)
    assert A.continued_seasons([a]) == {}


# ---------------- 锁定源只落后一集 ----------------

@pytest.mark.parametrize("days,plan,want", [
    (3, {}, False),                       # 字幕组晚几天是常态
    (15, {}, True),                       # 满了兜底天数、计划里又没有它：不会自己好，要说
    (15, {"eps": {12: []}}, False),       # 兜底已经安排上了：别报
], ids=["才几天", "兜底补不上", "兜底会补"])
def test_single_lagging_episode(monkeypatch, cfg, days, plan, want):
    cfg(ANIME_LOCK_FALLBACK_DAYS=14, ANIME_LOCK_LAG_EPS=2)
    lag = {"eps": [12], "groups": ["Nix"], "since": datetime.now() - timedelta(days=days), "lock_max": 11}
    monkeypatch.setattr(A, "locked_out_episodes", lambda animes: {1: lag})
    monkeypatch.setattr(A, "lock_fallback_preview", lambda: ({1: plan} if plan else {}, {}))
    assert (1 in A._lag_worth_alert([])[0]) is want
    cfg(ANIME_LOCK_FALLBACK_DAYS=0)
    assert A._lag_worth_alert([])[0] == {}, "关了兜底就没有这条例外"


@pytest.mark.parametrize("eps,missed,why,has,hasnt", [
    ([12], [12], None, "第 12 集别的组没有『简日』版本，不会自动补", "会自动用别的组补"),
    ([11, 12], [12], None, "会自动用别的组补一份；第 12 集别的组没有", None),
    ([12], [], None, "会自动用别的组补一份。", "不会自动补"),
    ([12], [], "有源连续失败", "自动兜底被挡住了：有源连续失败。", "会自动用别的组补"),
], ids=["没有这个版本", "一部分能补", "都能补", "被闸挡住"])
def test_lag_banner_does_not_promise_what_will_not_happen(cfg, eps, missed, why, has, hasnt):
    from core import alerts
    cfg(ANIME_LOCK_FALLBACK_DAYS=14)
    g = {"id": 150, "born": NOW, "name": "药屋", "lock": "喵萌", "eps": eps, "groups": ["Nix"], "lock_max": 11,
         "lock_ep": 11, "since": NOW, "why": why, "kw": "简日", "kw_missed": missed}
    text = alerts._lag(g)["text"]
    assert has in text and (hasnt is None or hasnt not in text), text


def test_lock_at_text_names_both_numbers():
    assert A.lock_at_text({"lock_max": 23, "lock_ep": 11}) == "第 23 集（本季第 11 集）"
    assert A.lock_at_text({"lock_max": 11, "lock_ep": 11}) == A.lock_at_text({"lock_max": 11}) == "第 11 集"


# ---------------- 单部作品不报断更 ----------------

@pytest.mark.parametrize("st,told", [("sent", 0), ("pending", 1)], ids=["已经下完", "还没下"])
async def test_downloaded_single_work_is_not_idle(add, cfg, monkeypatch, st, told):
    """真库 #97：剧场版早就下完了，文件名没有集号，每 3 小时照样记一次『长期没有新种子』。"""
    said = []

    async def _notify(event, msg, **kw):
        said.append(msg)
        return True
    monkeypatch.setattr(A, "notify_event", _notify)
    cfg(ANIME_IDLE_DAYS=14, ANIME_POLL_OK_LAST="")
    A._mark_backfilled(A._IDLE_BACKFILL_KEY)
    add([("Nix", -2, st, datetime.now() - timedelta(days=20))], platform="剧场版", total_episodes=1)
    assert await A.sweep_idle() == told and len(said) == told


# ---------------- 当季 ----------------

@pytest.mark.parametrize("day,want", [((2026, 12, 23), "26D"), ((2027, 1, 1), "27A"), ((2026, 3, 31), "26A"), ((2026, 9, 5), "26C")])
def test_airing_quarter(day, want):
    """归档规则把 12 月开播的算进下一年的冬季番；『现在在播哪一季』不能照用，否则换季前一个月一部都刷不到。"""
    from sources.parse import airing_quarter
    assert airing_quarter(datetime(*day)) == want


# ---------------- 剧场版 ----------------

@pytest.mark.parametrize("raw,group,want", [
    ("[4K][DBD-Raws][名侦探柯南][1080P]", "4K", "DBD-Raws"),
    ("[DBD-Raws][名侦探柯南][1080P]", "DBD-Raws", "DBD-Raws"),
    ("[4K] 名侦探柯南 1080P", "4K", "4K"),
])
def test_movie_group(raw, group, want):
    from sources.mikan import _movie_group
    assert _movie_group(raw, group) == want


@pytest.mark.parametrize("now,last,failed,want", [
    ((2027, 3, 9), (2026, 12, 28), False, [2026]), ((2027, 3, 9), (2027, 3, 1), False, []),
    ((2027, 1, 20), (2027, 1, 12), False, [2026]), ((2027, 1, 20), (2027, 1, 12), True, []), ((2027, 1, 20), None, False, []),
], ids=["上次还在去年", "今年扫过了", "1 月里每轮都补", "当年那轮失败", "从没扫过"])
async def test_scans_in_january_cover_last_year(monkeypatch, cfg, now, last, failed, want):
    """年底那次扫描之后才挂进 Mikan 去年各季的片，只扫当年看不到。1 月里不止补一次：补扫那次恰好断网、
    或元旦后先手动扫过一次，都不能让去年从此没人管。"""
    scanned = []

    class _Now(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(*now)

    async def _scan(y):
        return {"failed": failed, "mikan_ids": {1}}

    async def _discover(y):
        scanned.append(y)
        return {"mikan_ids": {2}}
    monkeypatch.setattr(movies, "datetime", _Now)
    monkeypatch.setattr(movies, "scan_now", _scan)
    monkeypatch.setattr(movies, "discover_movies", _discover)
    monkeypatch.setattr(movies, "_scan_retry_at", None)
    stamp = "" if last is None else datetime(*last).isoformat()
    cfg(MOVIE_SCAN_ENABLED=True, MOVIE_REFRESH_BACK_YEARS=0, MOVIE_SCAN_INTERVAL=1, MOVIE_SCAN_LAST=stamp)
    assert await movies.auto_scan_tick() is True
    assert scanned == want


# ---------------- 每日放送 ----------------

def test_usual_slot_ignores_one_odd_week():
    """休播后补发的那一集不该把『通常几点到』带偏；跨周日零点的两侧算近。"""
    t = datetime(2026, 12, 6, 23, 50)                       # 周日深夜
    times = [t, t + timedelta(days=7, minutes=20), t + timedelta(days=16), t + timedelta(days=21)]
    assert schedule.usual_slot(times) == schedule._minute_of_week(t)
    assert schedule.usual_slot([]) is None


@pytest.fixture
def local(monkeypatch):
    """发布时间按本地时刻算：换台机器跑时区不同，用例不该跟着变。"""
    monkeypatch.setattr(schedule.engine, "release_local", lambda site, t: t)


def _items(now=NOW):
    sch = schedule.week_schedule(now)
    return {it["anime_id"]: (d, it["episode"], it["state"], it["last"]) for d, day in enumerate(sch["days"]) for it in day["items"]}


def test_week_schedule_states(add, local):
    mon, thu = datetime(2026, 12, 21, 1, 0), datetime(2026, 12, 17, 22, 0)
    back = lambda end, n: [end - timedelta(weeks=n - 1 - i) for i in range(n)]                    # noqa: E731
    came = add([("ANi", i + 1, "sent", t) for i, t in enumerate(back(mon, 11))], total_episodes=12)
    ended = add([("ANi", i + 1, "sent", t) for i, t in enumerate(back(mon, 12))], total_episodes=12)
    soon = add([("ANi", i + 1, "sent", t) for i, t in enumerate(back(thu, 11))], total_episodes=12)
    late = add([("ANi", i + 1, "sent", t) for i, t in enumerate(back(mon - timedelta(days=7), 10))], total_episodes=12)
    done = add([("ANi", i + 1, "sent", t) for i, t in enumerate(back(thu, 12))], total_episodes=12)
    got = _items()
    assert got[came.id] == (0, 11, schedule.DONE, False)
    assert got[ended.id] == (0, 12, schedule.DONE, True)
    assert got[soon.id] == (3, 12, schedule.UPCOMING, True)
    assert got[late.id] == (0, 11, schedule.LATE, False)
    assert done.id not in got, "上周已经播完的，这周不该还列着"


def test_week_schedule_does_not_call_an_early_episode_late(add, local):
    """平时周一到，上一集周日就到了：按周一推出来的那一刻说的是同一集，不能整周挂着『还没到』。"""
    mon = datetime(2026, 12, 7, 13, 0)
    a = add([("ANi", i + 1, "sent", mon - timedelta(weeks=4 - i)) for i in range(6)]
            + [("ANi", 7, "sent", datetime(2026, 12, 20, 18, 0))], total_episodes=12)
    assert a.id not in _items()
    assert _items(NOW + timedelta(days=7))[a.id][:3] == (0, 8, schedule.LATE)
    late = add([("ANi", i + 1, "sent", mon - timedelta(weeks=5 - i)) for i in range(6)]
               + [("ANi", 7, "sent", datetime(2026, 12, 18, 4, 0))], total_episodes=12)
    assert _items()[late.id][:2] == (0, 8), "上一集是晚到的，这周一说的就是下一集"


def test_list_signature_follows_the_numbers(add):
    """后台把全系列号折成季内号：条数和状态都没变，进度和缺集却变了，番剧表要跟着重建。"""
    from db import get_session
    a = add([("ANi", 13, "sent", NOW)], total_episodes=12)
    before = A.list_signature()
    with get_session() as s:
        t = s.exec(A.select(AnimeTorrent)).one()
        t.episode = 1
        s.add(t)
        s.commit()
    assert a and A.list_signature() != before


def test_week_schedule_knows_the_last_episode_of_a_continued_season(add, local):
    """折不动的续作（第 2 集起、共 11 集）：第 12 集才是最后一集。"""
    mon = datetime(2026, 12, 21, 1, 0)
    a = add([("ANi", e, "sent", mon - timedelta(weeks=12 - e)) for e in range(2, 13)], total_episodes=11, ep_start=2)
    assert _items()[a.id] == (0, 12, schedule.DONE, True)


@pytest.mark.parametrize("ago,want", [
    (timedelta(days=5), ("下集约 周五 12:00", False)),
    (timedelta(days=7), ("下集约 今天 12:00", False)),
    (timedelta(days=10), ("第 4 集晚了 3 天", True)),
    (timedelta(days=50), ("7 周没更新", False)),
])
def test_card_notes(add, local, cfg, ago, want):
    cfg(ANIME_IDLE_DAYS=14)
    a = add(_weekly("ANi", (1, 2, 3), NOW - ago - timedelta(weeks=2)), total_episodes=12)
    assert schedule.card_notes([a], NOW) == {a.id: want}


def test_card_notes_silent_when_nothing_to_expect(add, local):
    full = add(_weekly("ANi", (1, 2, 3), NOW - timedelta(days=20)), total_episodes=3)
    ignored = add(_weekly("ANi", (1,), NOW - timedelta(days=3)), rejected=True)
    marked = add(_weekly("ANi", (1,), NOW - timedelta(days=3)), finished_at=NOW)
    assert schedule.card_notes([full, ignored, marked, add()], NOW) == {}
