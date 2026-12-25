"""(r51) 删除整部番的记录：连对照、种子一起删，番名进『不再收的番名』，RSS 里还挂着的不会再建回来。"""
from datetime import datetime

import pytest
from nicegui import ui
from sqlmodel import select

import config
from core import anime
from db.models import Anime, AnimeAlias, AnimeTorrent
from sources.base import ParsedItem
from tests.test_r40_ui_detail import _fire, _until
from tests.test_r41_cleanup_pages import _live

_MAIN = "tests/render_detail_main.py"


@pytest.fixture(autouse=True)
def _names(monkeypatch):
    monkeypatch.setitem(config._v, "ANIME_BLOCKED_NAMES", [])      # set_many 改过的内存值，用完还原
    monkeypatch.setattr(anime, "_block_logged", set())


@pytest.fixture
def asked(monkeypatch):
    """不联网：记下问过 bgm 的番名，一律查无。"""
    got = []

    async def _none(names, *a, **k):
        got.append(names)
    monkeypatch.setattr(anime.enrich, "resolve", _none)
    return got


def _item(title, n, season=1, ep=1):
    return ParsedItem(info_hash=f"{n:040x}", raw_title=f"[ANi] {title} - {ep:02d} [1080P]", anime_title=title, season=season,
                      episode=ep, quarter="26D", release_time=datetime(2026, 12, 22, 16), download_url=f"https://x/{n}.torrent",
                      source="ANi", site="nyaa", policy="auto", priority=100, search_names=[title], episode_abs=None)


def _add(db, title="假面骑士MY-TH", season=1, status="skipped", **kw):
    with db.get_session() as s:
        a = Anime(**{**dict(title=title, display_name=title, season=season, quarter="26D", confirmed=True, rejected=True), **kw})
        s.add(a)
        s.commit()
        s.add(AnimeAlias(title=title, season=season, anime_id=a.id))
        for ep in (1, 2):
            s.add(AnimeTorrent(info_hash=f"{a.id * 100 + ep:040x}", anime_id=a.id, source="ANi", site="nyaa", anime_title=title,
                               raw_title=f"{title} - {ep}", season=season, episode=ep, quarter="26D", status=status,
                               download_url="https://x/a.torrent"))
        s.commit()
        return a.id


def _count(db):
    with db.get_session() as s:
        return tuple(len(s.exec(select(c)).all()) for c in (Anime, AnimeAlias, AnimeTorrent))


async def test_deleted_record_does_not_come_back(clean_tables, asked):
    i = _add(clean_tables)
    assert anime.delete_anime_record(i) is None
    assert _count(clean_tables) == (0, 0, 0) and config.ANIME_BLOCKED_NAMES == ["假面骑士MY-TH S1"]
    assert not await anime.process_item(_item("假面骑士MY-TH", 1, ep=11))
    assert _count(clean_tables) == (0, 0, 0) and not asked, "被屏蔽的不该再去问 bgm"
    config.set_many({"ANIME_BLOCKED_NAMES": ""})
    assert await anime.process_item(_item("假面骑士MY-TH", 1, ep=11)) and _count(clean_tables) == (1, 1, 1), "去掉之后照常收"


async def test_only_the_same_name_and_season_is_blocked(clean_tables, asked):
    """在追的第二季番名解析出来和第一季一模一样，不能跟着被挡。"""
    keep = _add(clean_tables, "某番", season=2, rejected=False)
    assert anime.delete_anime_record(_add(clean_tables, "某番")) is None
    assert _count(clean_tables) == (1, 1, 2)
    assert await anime.process_item(_item("某番", 1, season=2, ep=3)) and not await anime.process_item(_item("某番", 2))
    assert await anime.process_item(_item("某番外传", 3)), "只是含有这个名字的不挡"
    with clean_tables.get_session() as s:
        assert len(s.exec(select(AnimeTorrent).where(AnimeTorrent.anime_id == keep)).all()) == 3
    config.set_many({"ANIME_BLOCKED_NAMES": "某番"})
    assert not await anime.process_item(_item("某番", 4, season=2, ep=4)), "名单里不写季号的，每一季都挡"


async def test_name_with_a_comma_survives_the_setting(clean_tables, asked):
    """名单按逗号分隔存：番名自带逗号的不能被拆成两条。"""
    config.set_many({"ANIME_BLOCKED_NAMES": "甲"})
    assert anime.delete_anime_record(_add(clean_tables, "Hello, World")) is None
    assert config.ANIME_BLOCKED_NAMES == ["甲", "Hello， World S1"], "原来的名单要留着"
    assert not await anime.process_item(_item("Hello, World", 1))


def test_refuses_what_should_not_be_deleted(clean_tables):
    on, have = _add(clean_tables, "在追", rejected=False), _add(clean_tables, "有文件", status="sent")
    assert "先点『忽略本番』" in anime.delete_anime_record(on)
    assert "2 条种子交给过 qB" in anime.delete_anime_record(have)
    assert anime.delete_anime_record(999) == "这部番已经不在了"
    assert _count(clean_tables) == (2, 2, 4) and config.ANIME_BLOCKED_NAMES == []


@pytest.mark.nicegui_main_file(_MAIN)
async def test_button_only_on_ignored_and_asks_first(user, clean_tables):
    on, off = _add(clean_tables, "在追", rejected=False), _add(clean_tables, "不要的")
    btn = lambda t: [b for b in _live(user, ui.button) if b.text == t]       # noqa: E731
    await user.open(f"/detail/{on}")
    assert not btn("删除记录")
    await user.open(f"/detail/{off}")
    for answer, left in (("取消", (2, 2, 4)), ("删除", (1, 1, 2))):
        _fire(user, btn("删除记录")[0], "click")
        await _until(lambda: btn(answer), "没有弹确认框")
        assert any("不要的 S1" in x.text and "2 条种子" in x.text for x in _live(user, ui.label))
        _fire(user, btn(answer)[0], "click")
        await _until(lambda: _count(clean_tables) == left and not btn("取消"), f"点『{answer}』之后不对")
