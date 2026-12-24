"""(r49) 按评分排序：不分季度 / 年份，从高到低一整片；番剧表和剧场版列表同一个样子。"""
import pytest
from nicegui import ui
from nicegui.testing.user_interaction import UserInteraction

from db.models import Anime, Movie
from tests.test_r40_ui_detail import _until
from tests.test_r41_cleanup_pages import _labels, _live
from tests.test_r48_favorites import _add, _card_of, _chip

_MAIN = "tests/render_main.py"


def _order(user):
    """卡片上的番名，按页面里的先后。"""
    return [x.text for x in sorted(_live(user, ui.label), key=lambda e: e.id) if "cover-card-title" in x.classes]


def _sort(user):
    return next(s for s in _live(user, ui.select) if s._props.get("label") == "排序")


@pytest.mark.nicegui_main_file(_MAIN)
async def test_rating_sort_crosses_quarters(user, clean_tables):
    for i, (name, q, r, kw) in enumerate((
            ("新低", "26D", 5.0, {}), ("老高", "20A", 8.8, {}), ("没分", "26D", None, {}), ("待确认", "26C", 7.0, {"confirmed": False}),
            ("忽略高", "26D", 9.9, {"rejected": True, "favorite": True}), ("老收藏", "24B", 7.0, {"favorite": True})), 1):
        _add(clean_tables, Anime, title=name, display_name=name, quarter=q, rating=r, bangumi_id=i, **kw)
    await user.open("/?t=manage")
    assert _live(user, ui.expansion) and "全部展开" in _labels(user), "前提：平时按季度分组"
    _sort(user).value = "rating"
    want = ["老高", "老收藏", "待确认", "新低", "没分", "忽略高"]
    await _until(lambda: _order(user) == want, "要跨季从高到低；没评分的靠后，已忽略的最后")
    assert not _live(user, ui.expansion) and "全部展开" not in _labels(user), "没有折叠块了，展开收起没有用处"
    assert "20A" in _labels(user), "没有季度标题，卡片上要写是哪一季的"
    UserInteraction(user, {_chip(user)}, None).click()
    await _until(lambda: _order(user) == ["老收藏", "忽略高"], "收藏里也按评分排")
    _sort(user).value = "attn"
    await _until(lambda: _live(user, ui.expansion), "换回去要恢复按季度分组")


@pytest.mark.nicegui_main_file(_MAIN)
async def test_long_list_is_laid_in_steps(user, clean_tables):
    """一百多张不一次铺完；点过『再看』之后，面板重建也不缩回去。"""
    for i in range(130):
        _add(clean_tables, Anime, title=f"番{i:03d}", display_name=f"番{i:03d}", rating=9 - i / 100, bangumi_id=i + 1)
    await user.open("/?t=manage")
    _sort(user).value = "rating"
    more = lambda: next(b for b in _live(user, ui.button) if (b.text or "").startswith("再看"))      # noqa: E731
    await _until(lambda: len(_order(user)) == 60 and more().text == "再看 60 部", "先铺 60 张")
    UserInteraction(user, {more()}, None).click()
    assert _order(user) == [f"番{i:03d}" for i in range(120)] and more().text == "再看 10 部"

    old = _live(user, ui.card)[0]
    UserInteraction(user, {_card_of(next(x for x in _live(user, ui.label) if x.text == "番100"))}, None).click()     # 详情里忽略一部 → 列表重建
    await _until(lambda: any(b.text == "忽略本番" for b in _live(user, ui.button)), "详情没打开")
    UserInteraction(user, {next(b for b in _live(user, ui.button) if b.text == "忽略本番")}, None).click()
    next(d for d in _live(user, ui.dialog) if d.value).close()
    await _until(lambda: old.is_deleted and len(_order(user)) >= 120, "重建后缩回了 60 张")
    assert "番100" not in _order(user) and len(_order(user)) == 120

    next(iter(user.find(marker="anime-search").elements)).value = "番"
    await _until(lambda: len(_order(user)) == 60, "换了搜索词从头铺")


@pytest.mark.nicegui_main_file(_MAIN)
async def test_movies_rating_sort(user, clean_tables):
    for i, (name, d, r, kw) in enumerate((("新低", "2026-05-01", 5.0, {}), ("老高", "2010-05-01", 8.8, {}),
                                          ("同分旧", "2020-05-01", 7.0, {}), ("同分新", "2025-05-01", 7.0, {}),
                                          ("忽略高", "2024-05-01", 9.9, {"rejected": True, "favorite": True})), 1):
        _add(clean_tables, Movie, title=name, display_name=name, quarter=d[2:4] + "A", air_date=d, rating=r, bangumi_id=i, **kw)
    await user.open("/movies?t=list")
    _sort(user).value = "rating"
    await _until(lambda: _order(user) == ["老高", "同分新", "同分旧", "新低"], "跨年从高到低，同分的新片在前")
    assert not _live(user, ui.expansion) and "全部展开" not in _labels(user)
    UserInteraction(user, {_chip(user)}, None).click()
    await _until(lambda: _order(user) == ["忽略高"], "收藏里也要能看")
