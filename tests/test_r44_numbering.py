"""(R44) 用 bgm 记的正片数与首集号定集号口径：接着上一季编号的续作不再靠发布时间猜。

三种形状（O＝首集号−1，T＝正片数）：
  · O ≥ T（ANi 的 13~24）：折成 1..T，两套编号合成一套；
  · 0 < O < T（JOJO 第二部分 2..12）：折不动，按原号记账，正片范围是 O+1..O+T；
  · O = 0：照旧。
"""
import hashlib
from datetime import date, datetime, timedelta

import pytest
from sqlmodel import select

import core.anime as A
from db.models import Anime, AnimeTorrent

AIR = date(2026, 7, 4)          # 早就播完了：下齐判定不会被"还没播到最后一集"挡住


def _add(db, rows=(), first=1, **kw):
    """rows：[(组, 标题里的集号, 状态[, 发布时间])]。没给发布时间的按周更推：first＝字幕组这一季从第几号编起
    （比它小的号当季内号，从 1 数）。返回番 id。"""
    f = {"title": "某番", "season": 2, "quarter": "26C", "confirmed": True, "bangumi_id": 100,
         "air_date": AIR.isoformat(), **kw}
    with db.get_session() as s:
        a = Anime(**f)
        s.add(a)
        s.flush()
        for i, (src, ep, st, *rel) in enumerate(rows):
            s.add(AnimeTorrent(info_hash=f"{a.id:08x}{i:032x}", anime_id=a.id, source=src, anime_title="某番",
                               raw_title=f"[{src}] 某番 - {ep:02d} [1080p]", episode=ep, status=st,
                               qb_progress=1.0 if st == "sent" else 0.0,
                               release_time=rel[0] if rel else datetime.combine(AIR, datetime.min.time())
                               + timedelta(weeks=ep - (first if ep >= first else 1))))
        s.commit()
        return a.id


def _apply(db, aid, **info):
    with db.get_session() as s:
        a = s.get(Anime, aid)
        A._apply_bgm(a, info, keep_path=True)
        s.add(a)
        s.commit()


def _get(db, aid):
    with db.get_session() as s:
        a = s.get(Anime, aid)
        eps = sorted(t.episode for t in s.exec(select(AnimeTorrent).where(AnimeTorrent.anime_id == aid)))
        return a.ep_offset, eps


# ---------------- 学偏移 ----------------

def test_offset_comes_from_first_episode_number(clean_tables):
    """第二季从 13 起、共 12 集：O=12 ≥ T=12，存量的 13、14 折成 1、2；另一个组的季内号 1 不动。"""
    aid = _add(clean_tables, [("ANi", 13, "sent"), ("ANi", 14, "sent"), ("Nix", 1, "skipped")], first=13)
    _apply(clean_tables, aid, total_episodes=12, ep_start=13)
    assert _get(clean_tables, aid) == (12, [1, 1, 2])


def test_small_offset_is_not_learned(clean_tables):
    """O < T 采用了会造出歧义段（每个组各下一份），只按原号记账。"""
    aid = _add(clean_tables, [("ANi", 13, "sent")], first=13)
    _apply(clean_tables, aid, total_episodes=13, ep_start=13)
    assert _get(clean_tables, aid) == (None, [13])


def test_offset_from_the_title_is_kept(clean_tables):
    aid = _add(clean_tables, [], ep_offset=24)
    _apply(clean_tables, aid, total_episodes=12, ep_start=13)
    assert _get(clean_tables, aid)[0] == 24


def test_rebind_withdraws_the_learned_offset(clean_tables):
    """换绑到另一个条目：上一个条目的首集号与偏移都不能留，折过的行展开回标题里的号。"""
    aid = _add(clean_tables, [("ANi", 13, "sent"), ("ANi", 14, "sent")], first=13)
    _apply(clean_tables, aid, bangumi_id=100, total_episodes=12, ep_start=13)
    assert _get(clean_tables, aid) == (12, [1, 2])
    _apply(clean_tables, aid, bangumi_id=200, total_episodes=24, ep_start=1)
    assert _get(clean_tables, aid) == (None, [13, 14])


def test_rebind_without_answer_forgets_first_episode(clean_tables):
    """换绑时没问到首集号：留空等后台补问，不能拿上一个条目的顶替。"""
    aid = _add(clean_tables, [], ep_start=13)
    _apply(clean_tables, aid, bangumi_id=200, total_episodes=12, ep_start=None)
    with clean_tables.get_session() as s:
        assert s.get(Anime, aid).ep_start is None


@pytest.mark.parametrize("weeks,folded", [(12, False), (0, True)], ids=["本季第13周发的", "首播那周发的"])
def test_thirteenth_episode_by_release_date(clean_tables, weeks, folded):
    """bgm 少记一集：季内编号的组发出第 13 集。O=12、T=12 时它也像全系列号的第 1 集，看发布时间贴着哪个。"""
    rel = datetime.combine(AIR, datetime.min.time()) + timedelta(weeks=weeks)
    aid = _add(clean_tables, [("Nix", 13, "pending", rel)])
    _apply(clean_tables, aid, total_episodes=12, ep_start=13)
    assert _get(clean_tables, aid)[1] == ([1] if folded else [13])


# ---------------- 折不动的续作（0 < O < T）----------------

@pytest.mark.parametrize("have,done", [(range(2, 13), True), (range(2, 12), False), (range(1, 12), True)],
                         ids=["2..12 全到手", "缺最后一集", "按季内号 1..11"])
def test_continued_numbering_can_finish(have, done):
    """JOJO 第二部分：bgm 记第 2 集起、共 11 集。只认 1..11 的话永远判不了下齐。"""
    a = Anime(title="x", total_episodes=11, ep_start=2, air_date=AIR.isoformat())
    assert A.is_finished(a, set(have)) is done


def test_no_false_gap_for_the_episode_of_the_previous_season(clean_tables):
    """从第 2 集起编的番没有第 1 集：不能报『缺第 1 集』。"""
    aid = _add(clean_tables, [("ANi", e, "sent") for e in range(2, 13)], first=2, total_episodes=11, ep_start=2)
    with clean_tables.get_session() as s:
        a = s.get(Anime, aid)
        s.expunge(a)
    assert A.missing_episodes(a, set(range(2, 13)), today=date(2026, 12, 23)) == []
    assert A.missing_episodes(a, set(range(2, 13)) - {5}, today=date(2026, 12, 23)) == [5]


def test_last_ep():
    f = lambda **k: A.last_ep(Anime(title="x", **k))          # noqa: E731
    assert f(total_episodes=12) == 12
    assert f(total_episodes=11, ep_start=2) == 12
    assert f(total_episodes=12, ep_start=13, ep_offset=12) == 12       # 已折成 1..T
    assert f() == 0


def test_conflict_ignores_its_own_range_and_half_episodes(clean_tables):
    """13..25 是它自己的正常范围，13.5 是插入话：都不是『另一套编号』。真有季内号混进来才算。"""
    aid = _add(clean_tables, [("ANi", e, "sent") for e in (13, 14, 25)], first=13, total_episodes=13, ep_start=13)
    assert A.episode_numbering_conflict(aid) == []
    b = _add(clean_tables, [("ANi", 1, "sent")], total_episodes=12, bangumi_id=101)
    with clean_tables.get_session() as s:
        s.add(AnimeTorrent(info_hash="f" * 40, anime_id=b, raw_title="某番 - 12.5", episode=12.5, status="sent"))
        s.commit()
    assert A.episode_numbering_conflict(b) == []


# ---------------- 清理清单上写文件名里的号 ----------------

def test_cleanup_shows_the_number_in_the_file_name(clean_tables):
    aid = _add(clean_tables, [("ANi", 13, "sent"), ("Nix", 1, "sent")], first=13)
    _apply(clean_tables, aid, total_episodes=12, ep_start=13)
    with clean_tables.get_session() as s:
        a = s.get(Anime, aid)
        got = {t.source: (t.episode, A._raw_ep(a, t)) for t in s.exec(select(AnimeTorrent))}
    assert got == {"ANi": (1, 13), "Nix": (1, 1)}


# ---------------- 老库升级：后台逐部补问 ----------------

@pytest.fixture
def ask(monkeypatch):
    """桩掉向 bgm 补问。answers：{bgm id: 答案}；返回问过的 id。"""
    asked, answers = [], {}

    async def _main(bid):
        asked.append(bid)
        return answers.get(bid)

    async def _sweep(ids=None):
        return 0
    monkeypatch.setattr(A.enrich, "main_eps", _main)
    monkeypatch.setattr(A, "sweep_finished", _sweep)
    monkeypatch.setattr(A, "_eps_asked", {})
    return asked, answers


async def test_fill_only_asks_what_is_unknown(clean_tables, ask):
    asked, answers = ask
    _add(clean_tables, bangumi_id=1, ep_start=1)
    _add(clean_tables, bangumi_id=2, rejected=True, confirmed=False)
    _add(clean_tables, bangumi_id=3, finished_at=datetime(2026, 9, 30))
    _add(clean_tables, bangumi_id=None)
    aid = _add(clean_tables, [("ANi", 13, "sent")], first=13, bangumi_id=5, total_episodes=16)
    answers[5] = (12, 13)
    assert await A.fill_main_eps() == 1
    assert asked == [5]
    assert _get(clean_tables, aid) == (12, [1])
    assert await A.fill_main_eps() == 0 and asked == [5], "补上的不再问"


async def test_fill_stops_when_bgm_is_down(clean_tables, ask):
    """bgm 没答上来：这一批剩下的也别排队等超时；没问成的不算问过，下个节拍还来。"""
    asked, answers = ask
    for i in (1, 2, 3):
        _add(clean_tables, bangumi_id=i)
    assert await A.fill_main_eps() == 0 and len(asked) == 1
    answers.update({i: (12, 1) for i in (1, 2, 3)})
    assert await A.fill_main_eps() == 3


async def test_fill_asks_once_a_day_when_not_listed_yet(clean_tables, ask, monkeypatch):
    asked, answers = ask
    aid = _add(clean_tables, bangumi_id=7, total_episodes=12)
    answers[7] = (0, None)
    await A.fill_main_eps()
    await A.fill_main_eps()
    assert asked == [7]
    A._eps_asked[aid] = datetime.now() - timedelta(hours=25)
    await A.fill_main_eps()
    assert asked == [7, 7]
    with clean_tables.get_session() as s:
        assert s.get(Anime, aid).total_episodes == 12, "bgm 还没列分集，别把已知的总集数清成 0"


# ---------------- bgm 没记首集号时退回按发布时间猜：时差接近半周的配对 ----------------

def _pair(lag_days, n=11, first=13):
    """季内组每周一集，全系列组晚 lag_days 天（负数＝早）发同一集。"""
    t0 = datetime(2026, 10, 4)
    inn = {k: t0 + timedelta(weeks=k - 1) for k in range(1, n + 1)}
    return {"Nix": inn, "ANi": {k + 12: t + timedelta(days=lag_days) for k, t in inn.items() if k + 12 >= first}}


@pytest.mark.parametrize("lag,first,off,sure", [(-1, 13, 12, True), (-1, 14, 12, True), (-3.4, 13, 12, False)],
                         ids=["时差一天", "全系列组漏了本季第一集", "时差接近半周"])
def test_best_offset(cfg, lag, first, off, sure):
    """d 与 d+1 都落在七天窗口里：挑时间差小的那档；分不清时偏移照给，但标成没把握（清理默认不勾）。"""
    cfg(ANIME_TWO_NUMBERING_DAYS=7, ANIME_TWO_NUMBERING_TIE_DAYS=1, ANIME_TWO_NUMBERING_PAIRS=3)
    a, b, d, _, ok = A._best_offset(_pair(lag, first=first), 12)
    assert (a, b, d, ok) == ("ANi", "Nix", off, sure)


# ---------------- 同一个组把上一季的旧集补发进来 ----------------

def _item(src, ep, rel, mark="1080p"):
    from sources.base import ParsedItem
    h = hashlib.sha1(f"{src}{ep}{mark}{rel:%m%d%H}".encode()).hexdigest()
    return ParsedItem(h, f"[{src}] 某番 - {ep:02d} [{mark}]", "某番", 2, float(ep), "26C",
                      rel, "", src, "nyaa", "auto", 0)


def _week(n):
    return datetime.combine(AIR, datetime.min.time()) + timedelta(weeks=n, hours=1)


@pytest.fixture
def arrive(clean_tables, monkeypatch):
    """第 week 周来了一条，走真实的入库 → (集号, 标没标『不属于本季』)。交付换成桩：同集没有着落就算下完。"""
    async def _anime_id(item):
        return arrive.aid

    async def _dl(tid, force=False, **kw):
        with clean_tables.get_session() as s:
            t = s.get(AnimeTorrent, tid)
            if t.foreign_season or s.exec(select(AnimeTorrent.id).where(AnimeTorrent.anime_id == t.anime_id, AnimeTorrent.id != tid,
                                                                        AnimeTorrent.episode == t.episode, A._COVERED_SQL)).first():
                return False
            t.status, t.qb_progress = "sent", 1.0
            s.add(t)
            s.commit()
        return True
    monkeypatch.setattr(A, "_resolve_anime", _anime_id)
    monkeypatch.setattr(A, "download_anime_torrent", _dl)

    async def arrive(src, ep, week, days=0, mark="1080p"):
        it = _item(src, ep, _week(week) + timedelta(days=days), mark)
        assert await A.process_item(it, known_hashes=set(), qb_alive=True)
        with clean_tables.get_session() as s:
            t = s.exec(select(AnimeTorrent).where(AnimeTorrent.info_hash == it.info_hash)).one()
            await _dl(t.id)
            s.refresh(t)
            return t.episode, t.foreign_season
    arrive.aid = _add(clean_tables, [], total_episodes=12)
    _apply(clean_tables, arrive.aid, total_episodes=12, ep_start=13)
    return arrive


def _have(db, aid):
    """真算到手的 {本季集号: 标题里的号}。"""
    with db.get_session() as s:
        return {int(t.episode): int(A._orig_episode(t.raw_title)) for t in s.exec(select(AnimeTorrent).where(
            AnimeTorrent.anime_id == aid, A._COVERED_SQL))}


def _aside(db, aid):
    """标成『不属于本季』的集号。"""
    with db.get_session() as s:
        return sorted(int(t.episode) for t in s.exec(select(AnimeTorrent).where(
            AnimeTorrent.anime_id == aid, AnimeTorrent.foreign_season)))


def _state(db, aid):
    with db.get_session() as s:
        a = s.get(Anime, aid)
    return A.is_finished(a, A.episode_coverage([aid]).get(aid, set())), A.episode_gaps([a]).get(aid, [])


async def test_last_season_reposted_midway_does_not_eat_this_one(clean_tables, arrive):
    """真库 #86：ANi 播到第 18 集那天把第一季 01~12 整批补发。07~12 占住位置的话，本季 19~24 一集都不下、还判成下齐。"""
    db, aid = clean_tables, arrive.aid
    for e in range(13, 19):
        assert await arrive("ANi", e, e - 13) == (e - 12, False)
    for e in range(12, 0, -1):
        await arrive("ANi", e, 5)
    assert _aside(db, aid) == list(range(1, 13)), "凑够一批就认得出来，先到的那两条跟着补标"
    for e in range(19, 24):
        assert await arrive("ANi", e, e - 13) == (e - 12, False)
    assert _have(db, aid) == {k: k + 12 for k in range(1, 12)}
    assert _state(db, aid) == (False, [12]), "缺的终集要报得出来"
    await arrive("ANi", 24, 11)
    assert _state(db, aid) == (True, [])


async def test_old_season_already_in_the_library_is_recognised_when_the_offset_is_learned(clean_tables):
    """老库升级：两季的种子早就都下了，学到偏移那一刻一起认出来。"""
    db = clean_tables
    aid = _add(db, [("ANi", e, "sent") for e in range(1, 25)], first=13, total_episodes=12)
    _apply(db, aid, total_episodes=12, ep_start=13)
    assert _have(db, aid) == {k: k + 12 for k in range(1, 13)}
    assert _state(db, aid) == (True, [])


async def test_old_episode_that_already_took_the_place_gives_it_back(clean_tables, arrive):
    """停播过一周，补发的第 07 集跟本季的步子对得上、当时认不出；第 19 集一来就认出来，位置让给它。"""
    for e in range(13, 19):
        await arrive("ANi", e, e - 13)
    assert await arrive("ANi", 7, 6) == (7, False)
    assert await arrive("ANi", 19, 7) == (7, False)
    assert _have(clean_tables, arrive.aid) == {k: k + 12 for k in range(1, 8)}


async def test_group_that_switches_to_season_numbers_is_believed(clean_tables, arrive):
    """组中途从全系列号改写季内号：不是上一季的，照常下。"""
    for e in (13, 14, 15):
        await arrive("ANi", e, e - 13)
    for e in (4, 5, 6):
        assert await arrive("ANi", e, e - 1) == (e, False)
    assert set(_have(clean_tables, arrive.aid)) == {1, 2, 3, 4, 5, 6}


@pytest.mark.parametrize("nix,ani,taken", [((11, 0), (11, 1), 12), ((10, 2), (11, 0), 12), ((13, 0), (11, 0), 24), ((10, 0), (11, 2), 24)],
                         ids=["跟着播的", "先行配信早五天", "补得晚", "早出一周多"])
async def test_another_group_with_season_numbers(clean_tables, arrive, nix, ani, taken):
    """别的组写的第 12 集：早几天的是先行配信，跟 24 是同一集，只下一份；早出一周以上（ANIME_TWO_NUMBERING_DAYS）的才当上一季的，24 照常下。"""
    for src, ep, at in sorted([("Nix", 12, nix), ("ANi", 24, ani)], key=lambda x: x[2]):
        await arrive(src, ep, *at)
    assert _have(clean_tables, arrive.aid) == {12: taken}


@pytest.mark.parametrize("lead", [3, 21], ids=["三天前", "停播三周前"])
async def test_another_group_reposts_last_season_just_before_the_new_one(clean_tables, arrive, lead):
    """别的组在第 24 集前几天把上一季整批补发：成批放出、而 24 是单独一集 —— 是上一季的，24 照常下。"""
    for e in range(13, 24):
        await arrive("ANi", e, e - 13)
    for e in range(1, 13):
        await arrive("C组", e, 14, -lead)
    await arrive("ANi", 24, 14)
    assert _aside(clean_tables, arrive.aid) == list(range(1, 13))
    assert _have(clean_tables, arrive.aid) == {k: k + 12 for k in range(1, 13)}
    assert _state(clean_tables, arrive.aid) == (True, [])


async def test_finale_that_never_came_is_still_missing_after_the_repost(clean_tables, arrive):
    """第 23、24 集一直没收到，同一个组又把上一季整批补发：上一季的 11、12 不能顶上去。"""
    db, aid = clean_tables, arrive.aid
    for e in range(13, 23):
        await arrive("ANi", e, e - 13)
    for e in range(1, 13):
        await arrive("ANi", e, 12)
    assert _state(db, aid) == (False, [11, 12])


@pytest.mark.parametrize("pref", [None, "NEST"], ids=["没锁源", "锁了它"])
async def test_streaming_group_ahead_by_days_is_this_season(clean_tables, arrive, pref):
    """季内号的组一直比全系列号的早五天：同一季的两种编号，一条都不能标。"""
    db, aid = clean_tables, arrive.aid
    with db.get_session() as s:
        s.get(Anime, aid).pref_source = pref
        s.commit()
    for e in range(1, 13):
        await arrive("NEST", e, e - 1, -5)
        await arrive("ANi", e + 12, e - 1)
    assert _aside(db, aid) == [] and _have(db, aid) == {k: k for k in range(1, 13)}


async def test_a_slow_group_does_not_make_the_others_look_early(clean_tables, arrive):
    """真库 #140：桜都写季内号、比 ANi 晚几天；LoliHouse 写全系列号、攒几集一起放，晚两三周。跟最慢的比，谁都"早"。"""
    for e in range(1, 7):
        await arrive("ANi", e + 12, e - 1)
        await arrive("桜都", e, e - 1, 4)
    for e in range(13, 19):
        await arrive("LoliHouse", e, 8)
    assert _aside(clean_tables, arrive.aid) == []


@pytest.mark.parametrize("late", [0, 2])
async def test_whole_season_drop_with_one_more_episode_than_bgm_says(clean_tables, arrive, late):
    """整季一次放出 13 集、bgm 只记了 12：第 13 集是季内号，不能折成第 1 集。源里新的排在前面，13 最先到；或者晚两天才放。"""
    for e in range(13, 0, -1) if not late else range(1, 14):
        await arrive("NEST", e, 0, late if e == 13 else 0)
    assert _aside(clean_tables, arrive.aid) == [] and _have(clean_tables, arrive.aid) == {k: k for k in range(1, 14)}


@pytest.mark.parametrize("each", [1, 3], ids=["逐周", "一次放三集"])
async def test_one_group_two_scripts_two_numberings(clean_tables, arrive, each):
    """同一个组同一天发两份：简体写季内号、繁体写全系列号。是同一集，不是上一季的。"""
    for e in range(1, 13):
        week = (e - 1) // each * each
        await arrive("X组", e + 12, week, mark="繁日")
        await arrive("X组", e, week, mark="简日")
    assert _aside(clean_tables, arrive.aid) == []


async def test_group_switches_numbering_while_two_episodes_a_week(clean_tables, arrive):
    """改写季内号之后一周放两集：不满三集不算一批，照常是本季的。"""
    for e in range(13, 17):
        await arrive("X组", e, e - 13)
    for e in range(5, 13):
        assert await arrive("X组", e, 4 + (e - 5) // 2) == (e, False)
    assert _state(clean_tables, arrive.aid) == (True, [])


async def test_v2_of_an_early_episode_after_the_switch(clean_tables, arrive):
    """前半季写季内号、后半季写全系列号，之后又给第 6 集出了 v2：单独一集，没有第 18 集跟它成对，不标。"""
    for e in range(1, 7):
        await arrive("X组", e, e - 1)
    for e in range(19, 22):
        await arrive("X组", e, e - 13)
    it = _item("X组", 6, _week(9))
    it.info_hash, it.raw_title = "f" * 40, "[X组] 某番 - 06v2 [1080p]"
    assert await A.process_item(it, known_hashes=set(), qb_alive=True)
    assert _aside(clean_tables, arrive.aid) == []


async def test_repost_in_a_show_that_cannot_be_folded(clean_tables, arrive):
    """接着上一季编号、但本季比上一季长（折不动）：补发的 1~12 不占位置，本季缺的照样报。"""
    db, aid = clean_tables, arrive.aid
    _apply(db, aid, total_episodes=13, ep_start=13)
    for e in range(13, 25):
        if e != 19:
            await arrive("ANi", e, e - 13)
    for e in range(1, 13):
        await arrive("ANi", e, 12)
    assert _aside(db, aid) == list(range(1, 13))
    assert _state(db, aid) == (False, [19, 25])


async def test_bgm_adds_an_episode_so_the_show_no_longer_folds(clean_tables, arrive):
    """T 从 12 补记成 13、O=12：从此折不动。折过的展开回原号，缺的照样报；改回 12 又折回去。"""
    db, aid = clean_tables, arrive.aid
    for e in range(13, 25):
        if e != 19:
            await arrive("ANi", e, e - 13)
    _apply(db, aid, total_episodes=13, ep_start=13)
    assert _get(db, aid)[0] is None and _state(db, aid) == (False, [19, 25])
    assert A.episode_numbering_conflict(aid) == []
    _apply(db, aid, total_episodes=12, ep_start=13)
    assert _get(db, aid)[0] == 12 and _state(db, aid) == (False, [7])


async def test_season_number_group_keeps_the_offset_when_bgm_adds_an_episode(clean_tables, arrive):
    """同上，但还有个组用季内号：它的第 13 集和 ANi 的『13』（本季第 1 集）撞号，偏移得留着按组去重，否则真终集被挡掉。"""
    db, aid = clean_tables, arrive.aid
    for e in range(1, 13):
        await arrive("NEST", e, e - 1, 1)
        if e <= 6:
            await arrive("ANi", e + 12, e - 1)
    _apply(db, aid, total_episodes=13, ep_start=13)
    assert _get(db, aid)[0] == 12 and A.ambiguous_range(A.get_anime(aid)) == (12, 13)


async def test_locked_group_with_season_numbers_reposts_last_season(clean_tables, arrive):
    """锁的组写季内号，播到第 6 集时又整批补发 1~12：同一集隔周发了两遍，那一批是上一季的，后半季照常下。"""
    db, aid = clean_tables, arrive.aid
    with db.get_session() as s:
        s.get(Anime, aid).pref_source = "NEST"
        s.commit()
    for e in range(1, 7):
        await arrive("NEST", e, e - 1)
    for e in range(1, 13):
        await arrive("NEST", e, 5, 1)
    assert _aside(db, aid) == list(range(1, 13))
    for e in range(7, 13):
        assert await arrive("NEST", e, e - 1) == (e, False)
    assert _aside(db, aid) == list(range(1, 13)) and _state(db, aid) == (True, [])


async def test_repost_of_the_whole_season_after_it_ended_is_not_last_season(clean_tables, arrive):
    """播完之后同一个组整季重发（BD）：第 5 集一直缺，正好由它补上。"""
    for e in range(1, 13):
        if e != 5:
            await arrive("NEST", e, e - 1)
    for e in range(1, 13):
        await arrive("NEST", e, 20)
    assert _aside(clean_tables, arrive.aid) == [] and _state(clean_tables, arrive.aid) == (True, [])


async def test_repost_one_by_one_while_the_finale_is_missing(clean_tables, arrive):
    """旧季隔天补一集、凑不成批，本季 23、24 又没收到：11、12 也得认出来。"""
    db, aid = clean_tables, arrive.aid
    for e in range(13, 23):
        await arrive("ANi", e, e - 13)
    for e in range(1, 13):
        await arrive("ANi", e, 10, 2 * e)
    assert _aside(db, aid) == list(range(1, 13)) and _state(db, aid) == (False, [11, 12])


async def test_long_hiatus_does_not_change_which_numbering_a_group_uses(clean_tables, arrive):
    """停播八周后 ANi 接着发 19：按首播日推像季内号，但它前面发的是 13~18。C 组停播中补的旧季认得出来，19~24 照常下。"""
    db, aid = clean_tables, arrive.aid
    for e in range(13, 19):
        await arrive("ANi", e, e - 13)
    for e in range(1, 13):
        await arrive("C组", e, 8)
    for e in range(19, 25):
        assert await arrive("ANi", e, e - 13 + 8) == (e - 12, False)
    assert _aside(db, aid) == list(range(1, 13)) and _have(db, aid) == {k: k + 12 for k in range(1, 13)}


async def test_last_season_reposted_days_before_a_triple_finale(clean_tables, arrive):
    """22~24 一次放出，C 组四天前整批补了旧季：对应的那几集不是一次放出来的，照样认得出。"""
    db, aid = clean_tables, arrive.aid
    for e in range(13, 22):
        await arrive("ANi", e, e - 13)
    for e in range(1, 13):
        await arrive("C组", e, 9, -4)
    for e in (22, 23, 24):
        await arrive("ANi", e, 9)
    assert _aside(db, aid) == list(range(1, 13)) and _have(db, aid) == {k: k + 12 for k in range(1, 13)}


async def test_locking_a_group_takes_back_what_was_guessed_about_it(clean_tables, arrive):
    """没锁时整季一次放出的组会被当成补旧季；锁了它就是信它，标记自己撤掉。用户手标的不撤。"""
    db, aid = clean_tables, arrive.aid
    for e in range(1, 13):
        await arrive("NEST", e, 0)
    for e in (13, 14, 15):
        await arrive("ANi", e, e - 13, 1)
    assert _aside(db, aid) == list(range(1, 13))
    with db.get_session() as s:
        tid = s.exec(select(AnimeTorrent.id).where(AnimeTorrent.source == "ANi", AnimeTorrent.episode == 1)).one()
    A.set_foreign_season(tid, True)
    A.set_pref_source(aid, "NEST")
    assert _aside(db, aid) == [1] and _have(db, aid)[12] == 12


async def test_two_seasons_reposted_into_the_third(clean_tables, arrive):
    """第三季从 25 编起（O=24、T=12），前两季 1~24 整批补进来：中间那季的 13~24 既不是季内号也不是本季的，一样要标，
    否则当成"超出总集数"，把缺集检查整个关掉（真库 #6 的形状）。"""
    db, aid = clean_tables, arrive.aid
    _apply(db, aid, total_episodes=12, ep_start=25)
    for e in range(25, 31):
        await arrive("ANi", e, e - 25)
    for e in range(1, 25):
        await arrive("ANi", e, 5, 1)
    for e in range(32, 37):
        await arrive("ANi", e, e - 25)
    assert _aside(db, aid) == list(range(1, 25)) and _state(db, aid) == (False, [7])


async def test_reposting_two_episodes_does_not_condemn_the_whole_drop(clean_tables, arrive):
    """整季一次放出，两周后挑两集重发：不是按周往下走的，那一批照样是本季的。"""
    for e in range(1, 13):
        await arrive("NEST", e, 0)
    for e in (3, 4):
        await arrive("NEST", e, 2)
    assert _aside(clean_tables, arrive.aid) == [] and _state(clean_tables, arrive.aid) == (True, [])


@pytest.mark.parametrize("new,hours", [(6, 2), (7, -3)], ids=["新集两小时后补", "新集三小时前补"])
async def test_repost_on_the_day_a_new_episode_comes_out(clean_tables, arrive, new, hours):
    """补旧季那天正好有本季的一集：两条同号，只有跟着整批出来的那条是旧季的。"""
    db, aid = clean_tables, arrive.aid
    for e in range(1, new):
        await arrive("NEST", e, e - 1)
    todo = [(new, 0)] + [(e, hours / 24 + e / 1440) for e in range(1, 13)]
    for e, d in sorted(todo, key=lambda x: x[1]):
        await arrive("NEST", e, new - 1, d)
    for e in range(new + 1, 13):
        await arrive("NEST", e, e - 1)
    assert _aside(db, aid) == list(range(1, 13)) and _state(db, aid) == (True, [])
    with db.get_session() as s:
        mine = s.exec(select(AnimeTorrent).where(AnimeTorrent.anime_id == aid, AnimeTorrent.foreign_season.is_not(True))).all()
    assert sorted(t.episode for t in mine) == list(range(1, 13)) and all(t.status == "sent" for t in mine)


async def test_group_renumbers_and_repeats_its_first_episodes(clean_tables, arrive):
    """发了 13~15 之后改写季内号、把 1~3 也重发一遍，再逐周发 4~12：后面的是本季的。"""
    db, aid = clean_tables, arrive.aid
    for e in (13, 14, 15):
        await arrive("X组", e, e - 13)
    for e in (1, 2, 3):
        await arrive("X组", e, 2, 1)
    for e in range(4, 13):
        assert await arrive("X组", e, e - 1) == (e, False)
    assert _aside(db, aid) == [1, 2, 3] and _state(db, aid) == (True, [])


async def test_unmarking_does_not_leave_a_stale_deleted_flag(clean_tables, arrive):
    """标着旧季时用户删过它、本季那一集另下了一份；标记撤掉后，"该集已删"不能还算这一集有着落。"""
    db, aid = clean_tables, arrive.aid
    for e in range(1, 13):
        await arrive("NEST", e, 0)
    for e in (13, 14, 15):
        await arrive("ANi", e, e - 13, 1)
    with db.get_session() as s:
        t = s.exec(select(AnimeTorrent).where(AnimeTorrent.source == "NEST", AnimeTorrent.episode == 2)).one()
        t.status, t.ep_dropped, tid = "deleted", True, t.id
        s.commit()
    A.set_pref_source(aid, "NEST")
    with db.get_session() as s:
        t = s.get(AnimeTorrent, tid)
        assert (t.foreign_season, t.ep_dropped) == (False, False)


async def test_sweep_catches_the_one_that_was_being_delivered(clean_tables, arrive):
    """认出来那一刻正在交付的行先不动；交付完由巡检补标，位置让出来。"""
    db, aid = clean_tables, arrive.aid
    for e in range(13, 19):
        await arrive("ANi", e, e - 13)
    await arrive("ANi", 7, 6)
    with db.get_session() as s:
        t = s.exec(select(AnimeTorrent).where(AnimeTorrent.raw_title.contains("- 07 "))).one()
        t.status, tid = "downloading", t.id
        s.commit()
    await arrive("ANi", 19, 8)
    assert _aside(db, aid) == [], "交付中的不碰"
    with db.get_session() as s:
        s.get(AnimeTorrent, tid).status = "sent"
        s.commit()
    A._sweep_last_season()
    assert _aside(db, aid) == [7]


async def test_undo_is_respected(clean_tables, arrive):
    """用户点了『撤销』＝认定它就是本季这一集：后台不能下一条种子来时又标回去。"""
    db = clean_tables
    await arrive("ANi", 13, 0)
    await arrive("ANi", 14, 1)
    assert await arrive("ANi", 1, 3) == (1, True)
    with db.get_session() as s:
        tid = s.exec(select(AnimeTorrent.id).where(AnimeTorrent.foreign_season)).one()
    assert A.set_foreign_season(tid, False)
    await arrive("ANi", 15, 4)
    with db.get_session() as s:
        assert not s.get(AnimeTorrent, tid).foreign_season


async def test_rebind_forgets_what_was_last_season(clean_tables, arrive):
    """绑错季改绑到第一季：原来认成"上一季"的正是现在这一季。"""
    db, aid = clean_tables, arrive.aid
    await arrive("ANi", 13, 0)
    await arrive("ANi", 14, 1)
    assert await arrive("ANi", 1, 3) == (1, True)
    with db.get_session() as s:
        a = s.get(Anime, aid)
        a.ep_start = 13
        A._apply_bgm(a, {"bangumi_id": 101, "total_episodes": 12, "ep_start": 1}, keep_path=True)
        s.add(a)
        s.commit()
        assert sorted((t.episode, t.foreign_season) for t in s.exec(select(AnimeTorrent))) == [(1, False), (13, False), (14, False)]


async def test_missing_episode_is_searched_by_both_numbers(clean_tables, cfg, monkeypatch):
    """折过集号之后缺的是『第 8 集』，而 ANi 的标题写的是 20：只搜 08 一条都搜不到。"""
    import sources
    asked = []

    class _Stub:
        def __init__(self, *a, **kw):
            pass

        async def fetch(self, content_cache=None):
            return []
    for site in ("nyaa", "mikan"):
        monkeypatch.setitem(sources.SOURCES, site, _Stub)
        monkeypatch.setitem(sources.SEARCH_URL, site, lambda q: asked.append(q) or f"https://x/?q={q}")
    cfg(ANIME_BACKFILL_EXTRA_EPS=4)
    aid = _add(clean_tables, [("ANi", e, "sent") for e in range(13, 25) if e != 20], first=13, total_episodes=12)
    _apply(clean_tables, aid, total_episodes=12, ep_start=13)
    await A.backfill_source(aid)
    assert {q.rsplit(" ", 1)[-1] for q in asked if " " in q} == {"08", "20"}, asked
