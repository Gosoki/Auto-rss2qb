"""(r50) 仪表盘上的『我的收藏』：打开就看得见，不用先去番剧表再点筛选。"""
import asyncio
from datetime import datetime, timedelta

import pytest
from nicegui import ui
from nicegui.testing.user_interaction import UserInteraction

from db.models import Anime, AnimeTorrent
from tests.test_r40_ui_detail import _row, _until
from tests.test_r41_cleanup_pages import _labels, _live
from tests.test_r48_favorites import _add, _card_of, _fav, _tap

_MAIN = "tests/render_main.py"
_NOW = datetime.now()


def _strip(user):
    """那一排上的番名，从左到右；没有那一排时 None。"""
    box = [e for e in user.find(ui.element).elements if "fav-strip" in e.classes and not e.is_deleted]
    return [x.text for x in sorted(box[0].descendants(), key=lambda e: e.id)
            if isinstance(x, ui.label) and "cover-card-title" in x.classes] if box else None


def _show(db, name, i, days_ago=None, **kw):
    aid = _add(db, Anime, title=name, display_name=name, bangumi_id=i, **kw)
    if days_ago is not None:
        with db.get_session() as s:
            t = s.get(AnimeTorrent, _row(s, aid, "ANi", 1, status="sent"))
            t.created_at = _NOW - timedelta(days=days_ago)
            s.add(t)
            s.commit()
    return aid


def _heart_of(user, name):
    return next(b for b in _live(user, ui.button) if "fav" in b.classes and any(isinstance(p, ui.card) for p in b.ancestors())
                and name in [x.text for x in _card_of(b).descendants() if isinstance(x, ui.label)])


def _tick(user):
    """跑一次 30 秒定时器。"""
    with user.client:
        next(t for t in user.client.elements.values() if isinstance(t, ui.timer) and t.interval == 30.0).callback()


def _all_link(user):
    return next(e for e in user.find(ui.element).elements if "fav-all" in e.classes and not e.is_deleted)


@pytest.mark.nicegui_main_file(_MAIN)
async def test_strip_order_and_marking_in_place(user, clean_tables):
    a = _show(clean_tables, "旧更新", 1, 5, favorite=True)
    _show(clean_tables, "刚更新", 2, 0, favorite=True, quarter="24A")
    _show(clean_tables, "下齐了", 3, 0, favorite=True, finished_at=_NOW)
    _show(clean_tables, "忽略了", 4, 0, favorite=True, rejected=True)
    _show(clean_tables, "没收藏", 5, 0)
    await user.open("/?t=overview")
    assert _strip(user) == ["刚更新", "旧更新", "下齐了", "忽略了"] and "全部 4 部" in _labels(user)
    _tap(user, _heart_of(user, "旧更新"))
    await asyncio.sleep(.3)         # 重建是放到后台跑的，不等一下看到的总是旧的
    assert not _fav(clean_tables, Anime, a) and "全部 3 部" in _labels(user)
    assert "旧更新" in _strip(user), "点错了要能原地点回来"
    _tick(user)
    await _until(lambda: _strip(user) == ["刚更新", "下齐了", "忽略了"], "取消了的，下次刷新要退出这一排")


@pytest.mark.nicegui_main_file(_MAIN)
async def test_marking_in_detail_shows_at_once(user, clean_tables):
    """一部都没收藏时没有这一排；在详情里收藏，不用等下一次刷新就出现，取消也马上退出。"""
    i = _show(clean_tables, "某番", 1, 0)
    await user.open("/?t=overview")
    assert _strip(user) is None and "我的收藏" not in _labels(user)
    tbl = next(t for t in _live(user, ui.table) if any(ln.type == "opendetail" for ln in t._event_listeners.values()))
    with user.client:        # 『新入库』里点番名
        tbl._handle_event({"listener_id": next(ln.id for ln in tbl._event_listeners.values() if ln.type == "opendetail"),
                           "args": {"detail_id": i}})
    heart = lambda: next((b for b in _live(user, ui.button) if "fav" in b.classes       # noqa: E731
                          and any(isinstance(p, ui.dialog) and p.value for p in b.ancestors())), None)
    await _until(heart, "详情没打开")
    _tap(user, heart())
    assert _fav(clean_tables, Anime, i)
    await _until(lambda: _strip(user) == ["某番"], "详情里收藏了，背后那一排没出来")
    _tap(user, heart())
    await _until(lambda: _strip(user) is None, "取消了还留着")


@pytest.mark.nicegui_main_file(_MAIN)
async def test_timer_leaves_it_alone_until_a_favorite_changes(user, clean_tables):
    """横着滑到一半，别的番来了新集不能把它弹回最左边。"""
    a = _show(clean_tables, "收藏的", 1, 3, favorite=True)
    b = _show(clean_tables, "别的", 2, 3)
    await user.open("/?t=overview")
    heart = _heart_of(user, "收藏的")
    with clean_tables.get_session() as s:
        _row(s, b, "ANi", 2, status="sent")
        s.commit()
    _tick(user)
    await asyncio.sleep(.3)
    assert not heart.is_deleted, "收藏的没变，不该重建"
    with clean_tables.get_session() as s:
        _row(s, a, "ANi", 2, status="sent")
        s.commit()
    _tick(user)
    await _until(lambda: heart.is_deleted and any(x.text.startswith("2/") for x in _heart_of(user, "收藏的").parent_slot.parent.descendants()
                                                  if isinstance(x, ui.label)), "收藏的来了新集，这一排要跟着变")


@pytest.mark.parametrize("been_there", [False, True])
@pytest.mark.nicegui_main_file(_MAIN)
async def test_all_link_opens_the_filtered_list(user, clean_tables, been_there):
    for i, name in enumerate(("甲", "乙", "丙"), 1):
        _show(clean_tables, name, i, i, favorite=name != "丙", quarter=f"2{i}A")
    await user.open("/?t=manage" if been_there else "/?t=overview")
    tabs = _live(user, ui.tabs)[0]
    if been_there:
        next(iter(user.find(marker="anime-search").elements)).value = "丙"
        await _until(lambda: "匹配 1 / 3 部" in _labels(user), "前提：留着一个搜索词")
        tabs.value = "overview"
        await _until(lambda: _strip(user) == ["甲", "乙"], "仪表盘没建出来")
    UserInteraction(user, {_all_link(user)}, None).click()
    want = lambda: tabs.value == "manage" and not next(iter(user.find(marker="anime-search").elements)).value and sorted(      # noqa: E731
        x.text for x in _live(user, ui.label) if "cover-card-title" in x.classes
        and not any("fav-strip" in p.classes for p in x.ancestors())) == ["乙", "甲"]
    await _until(want, "要到番剧表、只列收藏的，以前的搜索词要清掉")


@pytest.mark.nicegui_main_file(_MAIN)
async def test_late_note_shows_up_without_new_data(user, clean_tables, monkeypatch):
    """『下集约…』变成『晚了 1 天』是按时刻走的：仪表盘一直开着，库里什么都没变也要跟上。"""
    import sys
    sched = sys.modules["pages.anime"].schedule
    i = _show(clean_tables, "某番", 1, 1, favorite=True)
    monkeypatch.setattr(sched, "card_notes", lambda animes, now=None: {i: ("下集约 周三 22:30", False)})
    await user.open("/?t=overview")
    assert "下集约 周三 22:30" in _labels(user)
    monkeypatch.setattr(sched, "card_notes", lambda animes, now=None: {i: ("第 2 集晚了 1 天", True)})
    _tick(user)
    await _until(lambda: "第 2 集晚了 1 天" in _labels(user), "还写着旧的时间")


@pytest.mark.nicegui_main_file(_MAIN)
async def test_all_link_during_maintenance_does_not_blank_the_list(user, clean_tables):
    """维护那几秒里点『全部 N 部』：原来的卡片留着，恢复后再切回来就是只看收藏的。"""
    _show(clean_tables, "甲", 1, 1, favorite=True)
    _show(clean_tables, "乙", 2, 1)
    await user.open("/?t=manage")
    tabs = _live(user, ui.tabs)[0]
    cards = lambda: sorted(x.text for x in _live(user, ui.label) if "cover-card-title" in x.classes      # noqa: E731
                           and not any("fav-strip" in p.classes for p in x.ancestors()))
    tabs.value = "overview"
    await _until(lambda: _strip(user) == ["甲"], "仪表盘没建出来")
    with clean_tables.maintenance("测试"):
        UserInteraction(user, {_all_link(user)}, None).click()
        await _until(lambda: tabs.value == "manage", "没跳过去")
        await asyncio.sleep(.3)
        assert cards() == ["乙", "甲"], "维护期间把列表清空了"
    tabs.value = "overview"
    await asyncio.sleep(.1)
    tabs.value = "manage"
    await _until(lambda: cards() == ["甲"], "恢复后没补刷")
