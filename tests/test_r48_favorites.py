"""(r48) 收藏：卡片和详情上的心形、列表里的『收藏』筛选。只是记号，不碰订阅状态和下载。"""
import pytest
import sqlalchemy as sa
from nicegui import ui
from nicegui.testing.user_interaction import UserInteraction

from db.models import Anime, Movie
from tests.test_r40_ui_detail import _row, _until
from tests.test_r41_cleanup_pages import _labels, _live

_MAIN = "tests/render_main.py"


def _add(db, cls, **kw):
    base = dict(title="某番", display_name="某番", quarter="26C", bangumi_id=1)
    if cls is Anime:
        base.update(season=1, confirmed=True)
    base.update(kw)
    with db.get_session() as s:
        row = cls(**base)
        s.add(row)
        s.commit()
        return row.id


def _fav(db, cls, row_id):
    with db.get_session() as s:
        return s.get(cls, row_id).favorite


def test_upgrade_leaves_nothing_marked(upgrade_from):
    eng = upgrade_from("c3d5a8e10b47")
    with eng.begin() as c:
        for t in ("anime", "movie"):
            cols = {x["name"]: x for x in sa.inspect(c).get_columns(t)}
            assert "favorite" not in cols
            need = {n: (0 if isinstance(x["type"], (sa.Integer, sa.Boolean)) else "2026-01-01 00:00:00")
                    for n, x in cols.items() if not x["nullable"] and x["default"] is None and n != "id"}
            c.execute(sa.text(f"insert into {t} ({','.join(need)}) values ({','.join(':' + n for n in need)})"), need)
    upgrade_from.to_head(eng)
    with eng.connect() as c:
        for t in ("anime", "movie"):
            assert c.execute(sa.text(f"select favorite from {t}")).scalars().all() == [0]


@pytest.mark.parametrize("cls", [Anime, Movie])
def test_set_and_clear(clean_tables, cls):
    from core import anime, engine, movies
    sig = anime.list_signature if cls is Anime else movies.list_signature
    i, before = _add(clean_tables, cls), sig()
    assert engine.set_favorite(cls, i, True) and _fav(clean_tables, cls, i)
    assert sig() != before, "别的标签页里点的收藏，切回列表时要看得到"
    assert engine.set_favorite(cls, i, False) and sig() == before
    assert engine.set_favorite(cls, i + 999, True) is False


@pytest.mark.parametrize("cls", [Anime, Movie])
def test_merge_keeps_the_mark(clean_tables, cls):
    """改绑 bgm 会把两条并成一条、删掉旧的那条：收藏点在哪一条上都不能丢。"""
    from core import anime, movies
    merge = anime._merge_anime if cls is Anime else movies._merge_movie
    for loser_fav in (True, False):
        keep = _add(clean_tables, cls, title="留下的", favorite=not loser_fav, bangumi_id=None)
        gone = _add(clean_tables, cls, title="并掉的", favorite=loser_fav, bangumi_id=None)
        with clean_tables.get_session() as s:
            merge(s, gone, keep)
        assert _fav(clean_tables, cls, keep), f"收藏在{'并掉' if loser_fav else '留下'}的那条上"


# ---------------------------------------------------------------- 页面

def _hearts(user, on=None):
    return [b for b in _live(user, ui.button) if "fav" in b.classes and (on is None or ("is-on" in b.classes) == on)]


def _tap(user, btn):
    """点心形。事件带 .stop（不往外冒泡），模拟器的 click() 只认裸 click，这里直接触发。"""
    evs = [ln for ln in btn._event_listeners.values() if ln.type.split(".")[0] == "click"]
    assert [ln.type for ln in evs] == ["click.stop"], "会冒泡的话，点心形会顺带打开详情"
    with user.client:
        btn._handle_event({"listener_id": evs[0].id, "args": {}})


def _chip(user):
    return next(e for e in user.find(ui.element).elements if "fchip-fav" in e.classes and not e.is_deleted)


def _card_of(btn):
    return next(p for p in btn.ancestors() if isinstance(p, ui.card))


def _titles(user):
    return sorted(x.text for x in _live(user, ui.label) if "cover-card-title" in x.classes)


@pytest.mark.nicegui_main_file(_MAIN)
async def test_mark_then_filter(user, clean_tables, cfg):
    a = _add(clean_tables, Anime, title="甲", display_name="甲", bangumi_id=1)
    _add(clean_tables, Anime, title="乙", display_name="乙", bangumi_id=2, quarter="25A")
    cfg(ANIME_SHOW_REJECTED=False)        # 设置里关了『番剧表里也显示已忽略的番』
    c = _add(clean_tables, Anime, title="丙", display_name="丙", bangumi_id=3, quarter="24B", rejected=True, favorite=True)
    with clean_tables.get_session() as s:
        _row(s, c, "ANi", 1, status="sent")
    await user.open("/?t=manage")
    assert "全部 2" in _labels(user) and "收藏 1" in _labels(user) and "丙" not in _titles(user)

    heart = next(b for b in _hearts(user, False) if "甲" in [x.text for x in _card_of(b).descendants() if isinstance(x, ui.label)])
    _tap(user, heart)
    assert _fav(clean_tables, Anime, a) and "is-on" in heart.classes and heart._props["aria-label"] == "取消收藏"
    assert not heart.is_deleted and "收藏 2" in _labels(user), "只改心形和数字，不重建一百多张卡片"

    UserInteraction(user, {_chip(user)}, None).click()
    await _until(lambda: heart.is_deleted and _titles(user) == ["丙", "甲"], "收藏的要一部不落：散在别的季、设置里不显示的都算")
    assert "1/12" not in _labels(user) and "1/?" in _labels(user), "设置里不显示的那部，卡片上照样要有集数"
    assert "匹配" not in _labels(user), "胶囊上已经写着几部"
    next(iter(user.find(marker="anime-search").elements)).value = "丙"
    await _until(lambda: "匹配 1 / 2 部" in _labels(user), "分母是收藏的总数，不是列表里显示的")
    next(iter(user.find(marker="anime-search").elements)).value = ""
    await _until(lambda: _titles(user) == ["丙", "甲"], "清空搜索后没回来")

    heart = next(b for b in _hearts(user, True) if "甲" in [x.text for x in _card_of(b).descendants() if isinstance(x, ui.label)])
    _tap(user, heart)
    assert not _fav(clean_tables, Anime, a) and "收藏 1" in _labels(user)
    assert _titles(user) == ["丙", "甲"], "点错了要能原地点回来，卡片先留着"


@pytest.mark.nicegui_main_file(_MAIN)
async def test_empty_filter_says_how(user, clean_tables):
    _add(clean_tables, Anime)
    await user.open("/?t=manage")
    assert "收藏 0" in _labels(user), "一部都没收藏也要看得见这个筛选"
    UserInteraction(user, {_chip(user)}, None).click()
    await _until(lambda: "还没有收藏的番" in _labels(user) and "收藏 0" in _labels(user), "空的时候要说怎么收藏，胶囊还得在")


@pytest.mark.nicegui_main_file(_MAIN)
async def test_marking_keeps_half_done_choices(user, clean_tables):
    """待确认卡片上选了一半的下载源，不能因为点了一下心形就没了；详情里点的，背后卡片的心跟着变。"""
    i = _add(clean_tables, Anime, confirmed=False)
    with clean_tables.get_session() as s:
        _row(s, i, "ANi", 1)
    await user.open("/?t=confirm")
    sel, heart = _live(user, ui.select)[0], _hearts(user)[0]
    sel.value = "ANi"
    UserInteraction(user, {next(x for x in _live(user, ui.label) if "cover-card-title" in x.classes)}, None).click()
    await _until(lambda: len(_hearts(user)) == 2, "详情标题旁边没有心形")
    _tap(user, next(b for b in _hearts(user) if b is not heart))
    assert _fav(clean_tables, Anime, i) and "is-on" in heart.classes
    dlg = next(d for d in _live(user, ui.dialog) if d.value)
    dlg.close()
    assert not sel.is_deleted and sel.value == "ANi"


@pytest.mark.nicegui_main_file(_MAIN)
async def test_opening_a_quarter_later_shows_the_current_mark(user, clean_tables):
    """待确认里收着的季度，卡片点开时才建：这期间在番剧表里点过收藏，不能按建面板时的旧数据画成没收藏。"""
    _add(clean_tables, Anime, title="新", display_name="新", confirmed=False, quarter="26D", bangumi_id=1)
    i = _add(clean_tables, Anime, title="旧", display_name="旧", confirmed=False, quarter="26C", bangumi_id=2)
    await user.open("/?t=confirm")
    tabs = _live(user, ui.tabs)[0]
    shut = next(e for e in _live(user, ui.expansion) if not e.value)
    assert _titles(user) == ["新"], "前提：旧的那一季收着，卡片还没建"
    tabs.value = "manage"
    await _until(lambda: "收藏 0" in _labels(user), "番剧表没建出来")
    for e in _live(user, ui.expansion):
        if e is not shut:
            e.value = True
    heart = next(b for b in _hearts(user) if "旧" in [x.text for x in _card_of(b).descendants() if isinstance(x, ui.label)])
    _tap(user, heart)
    tabs.value = "confirm"
    shut.value = True
    await _until(lambda: _titles(user).count("旧") == 2, "旧的那一季没展开")
    assert _fav(clean_tables, Anime, i) and len(_hearts(user, True)) == 2 and "收藏 1" in _labels(user)


@pytest.mark.nicegui_main_file(_MAIN)
async def test_vanished_row_is_reported(user, clean_tables):
    i = _add(clean_tables, Anime)
    await user.open("/?t=manage")
    heart = _hearts(user)[0]
    with clean_tables.get_session() as s:
        s.delete(s.get(Anime, i))
        s.commit()
    _tap(user, heart)
    await user.should_see("这一部已经不在了")
    assert "is-on" not in heart.classes and "收藏 0" in _labels(user)


@pytest.mark.nicegui_main_file(_MAIN)
async def test_movies(user, clean_tables):
    a = _add(clean_tables, Movie, title="甲", display_name="甲", bangumi_id=1, air_date="2026-01-01")
    b = _add(clean_tables, Movie, title="乙", display_name="乙", bangumi_id=2, quarter="20A", favorite=True)
    _add(clean_tables, Movie, title="丙", display_name="丙", bangumi_id=3, quarter="26A", rejected=True, favorite=True)
    await user.open("/movies?t=list")
    assert "全部 2" in _labels(user) and "收藏 2" in _labels(user)
    assert _titles(user) == ["甲"], "前提：默认只展开最新一年，忽略的不在列表里"
    _tap(user, _hearts(user)[0])
    assert _fav(clean_tables, Movie, a) and "收藏 3" in _labels(user)

    UserInteraction(user, {_chip(user)}, None).click()
    await _until(lambda: _titles(user) == ["丙", "乙", "甲"], "收藏的片散在各年，忽略了的也要列出来")
    assert len(_hearts(user, True)) == 3, "忽略了的那张卡也要有心形，否则没法取消"
    assert "恢复订阅" in {x.text for x in _live(user, ui.button)} and "匹配" not in _labels(user)

    title = next(x for x in _live(user, ui.label) if "cover-card-title" in x.classes and x.text == "乙")
    UserInteraction(user, {title}, None).click()
    await _until(lambda: len(_hearts(user)) == 4, "详情标题旁边没有心形")
    _tap(user, next(h for h in _hearts(user) if any(isinstance(p, ui.dialog) for p in h.ancestors())))
    assert not _fav(clean_tables, Movie, b) and "收藏 2" in _labels(user)
    assert len(_hearts(user, True)) == 2, "背后卡片的心要跟着变"


@pytest.mark.nicegui_main_file(_MAIN)
async def test_movies_all_ignored(user, clean_tables):
    _add(clean_tables, Movie, rejected=True, favorite=True)
    await user.open("/movies?t=list")
    assert "收藏 1" in _labels(user) and "还没有收藏" not in _labels(user), "上面写着收藏 1，下面不能说还没有收藏"
