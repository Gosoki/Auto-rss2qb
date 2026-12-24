"""(r47) 弹窗统一外框：全站每个弹窗都走 layout.dialog_box / detail_box；标题和按钮不跟着内容滚；
『编辑季度』改成年份 + 四个季节来选；清理完要手动删的那几份，框的标题跟着换。"""
import re
from pathlib import Path

import pytest
from nicegui import ui
from nicegui.testing.user_interaction import UserInteraction

from tests.test_r40_ui_detail import _anime, _in, _row, _until
from tests.test_r41_cleanup_pages import _live

_DETAIL = "tests/render_detail_main.py"
_PAGES = Path(__file__).resolve().parent.parent / "pages"


def _click(user, el):
    UserInteraction(user, {el}, None).click()


def _open_dlg(user):
    return [d for d in _live(user, ui.dialog) if d.value]


def _btn(user, text):
    return next(b for b in _live(user, ui.button) if b.text == text or b._props.get("aria-label") == text)


def test_every_dialog_uses_the_shared_frame():
    """弹窗自己拿 ui.card() 搭外框，宽度、标题、按钮位置就又各是各的，手机上也不会从底部升起来。"""
    n = 0
    for f in sorted(_PAGES.glob("*.py")):
        src = f.read_text(encoding="utf8")
        assert not re.search(r"with\s+\w*dlg\w*\s*,\s*ui\.(?!card\(\)\.classes\(f?\"dlg )", src), f"{f.name}：弹窗内容要放进 dialog_box / detail_box"
        for var in re.findall(r"(\w+)\s*=\s*(?:ui\.dialog|page_dialog)\(\)", src):
            n += 1
            assert re.search(rf"(?:dialog_box|detail_box|_gone_view)\(\s*{var}\b", src), f"{f.name}：{var} 没用统一外框"
    assert n >= 15, f"只认出 {n} 个弹窗，扫描的写法对不上代码了"


def test_only_the_body_scrolls():
    css = re.sub(r"/\*.*?\*/", "", (_PAGES / "theme.css").read_text(encoding="utf8"), flags=re.S)
    rule = {k: re.search(rf"(?m)^\{k} \{{([^}}]*)\}}", css).group(1) for k in (".dlg", ".dlg-h", ".dlg-b", ".dlg-f")}
    assert "overflow: hidden" in rule[".dlg"]
    assert "overflow-y: auto" in rule[".dlg-b"] and "min-height: 0" in rule[".dlg-b"]
    assert "flex: none" in rule[".dlg-h"] and "flex: none" in rule[".dlg-f"]


@pytest.mark.nicegui_main_file(_DETAIL)
async def test_quarter_picker_saves_the_key(user, clean_tables):
    from core import anime as A
    with clean_tables.get_session() as s:
        aid = _anime(s, quarter="26C").id
    await user.open(f"/detail/{aid}")
    _click(user, _btn(user, "编辑季度"))
    await _until(lambda: _open_dlg(user), "没弹出来")
    dlg = _open_dlg(user)[0]
    year = next(e for e in dlg.descendants() if isinstance(e, ui.number))
    sea = next(e for e in dlg.descendants() if isinstance(e, ui.toggle))
    assert (year.value, sea.value) == (2026, "C"), "打开时要停在现在的季度上"
    save = _btn(user, "保存")
    _click(user, _btn(user, "上一年"))
    assert year.value == 2025
    sea.value = "B"
    assert any("归档到" in l.text for l in dlg.descendants() if isinstance(l, ui.label))

    year.value = 26                      # 只填两位：不猜，按钮按不下去
    assert not save.enabled
    year.value = None                    # 清空后点加号：从原来的年份接着数，不是从 0 开始
    assert not save.enabled
    _click(user, _btn(user, "下一年"))
    assert year.value == 2027 and save.enabled
    year.value = 1999
    _click(user, save)
    await _until(lambda: A.get_anime(aid).quarter == "99B", "没存进去")


@pytest.mark.parametrize("old", ["", "未知"])
@pytest.mark.nicegui_main_file(_DETAIL)
async def test_quarter_picker_opens_without_a_valid_quarter(user, clean_tables, old):
    with clean_tables.get_session() as s:
        aid = _anime(s, quarter=old).id
    await user.open(f"/detail/{aid}")
    _click(user, _btn(user, "编辑季度"))
    await _until(lambda: _open_dlg(user), "没有季度的番打不开『编辑季度』")
    _click(user, _btn(user, "下一年"))
    assert _btn(user, "保存").enabled


@pytest.mark.nicegui_main_file(_DETAIL)
async def test_cleanup_result_replaces_the_question(user, clean_tables, monkeypatch):
    """删完之后框里换成『这几份要你自己删』：还顶着『删掉 N 份？』和删除按钮的话，像是还没删。"""
    from core import anime as A
    it = dict(drop_id=1, drop_hash="d", drop_src="乙", drop_ep=13, keep_id=2, keep_hash="k", keep_src="甲", keep_ep=1,
              checked=True, note="", size=None)
    monkeypatch.setattr(A, "cleanup_preview", lambda aid, kind, keep_src=None: dict(
        items=[it] if kind == "two" else [], skipped=[], warn=[], offset=12))

    async def probe(items):
        return dict(qb=True, items=[dict(i, size=1024) for i in items], warn=[])

    async def execute(aid, kind, picks):
        return dict(deleted=[], skipped=[], failed=[], bytes=0, gone=[(1, "/a/乙 13.mkv")])
    monkeypatch.setattr(A, "cleanup_probe", probe)
    monkeypatch.setattr(A, "cleanup_execute", execute)
    with clean_tables.get_session() as s:
        aid = _anime(s, pref_source="甲").id
        _row(s, aid, "甲", 1)
    await user.open(f"/detail/{aid}")
    _click(user, _btn(user, "看清单并清理"))
    await _until(lambda: any(b.text == "删掉勾选的 1 份" and b.enabled for b in _live(user, ui.button)), "删除按钮没亮")
    _click(user, _btn(user, "删掉勾选的 1 份"))
    await _until(lambda: any(l.text == "/a/乙 13.mkv" for l in _live(user, ui.label)), "没列出要自己删的路径")
    texts = {e.text for e in _open_dlg(user)[0].descendants() if isinstance(e, (ui.label, ui.button))}
    assert "这几份要你自己删" in texts and not [t for t in texts if t and "删掉" in t], texts
    dlg = _open_dlg(user)[0]
    _click(user, next(b for b in _live(user, ui.button) if b.text == "关闭" and _in(b, ui.dialog) is dlg))
    await _until(lambda: not _open_dlg(user), "点『关闭』关不掉")


@pytest.mark.nicegui_main_file(_DETAIL)
async def test_detail_without_a_cover_uses_one_column(user, clean_tables):
    """没有海报时头部不留海报那一列：还按原来的分区排，文字会缩进去一截（待识别的番本来就没有封面）。"""
    with clean_tables.get_session() as s:
        bare, full = _anime(s, cover_url=None).id, _anime(s, title="乙", bangumi_id=4243, cover_url="https://lain.bgm.tv/pic/cover/l/a.jpg").id
    for aid, want in ((bare, True), (full, False)):
        await user.open(f"/detail/{aid}")
        hero = next(e for e in user.client.layout.descendants() if "hero" in e.classes)
        assert ("no-cover" in hero.classes) is want
    css = (_PAGES / "theme.css").read_text(encoding="utf8")
    assert '.hero.no-cover { grid-template-columns: minmax(0, 1fr) auto; grid-template-areas: "main rate"' in css


@pytest.mark.nicegui_main_file(_DETAIL)
async def test_detail_head_carries_rating_and_bgm_link(user, clean_tables):
    """评分和 bgm 链接都在海报头里，各只出现一次；没评分、没认出 bgm 的不留空位。"""
    with clean_tables.get_session() as s:
        full, bare = _anime(s, rating=8.0, bangumi_id=4243).id, _anime(s, title="乙", rating=None, bangumi_id=None).id
    for aid, want in ((full, ["bgm.tv/subject/4243"]), (bare, [])):
        await user.open(f"/detail/{aid}")
        els = user.client.layout.descendants()
        links = [e for e in els if isinstance(e, ui.link) and "bgm.tv/subject/" in str(e._props.get("href"))]
        rates = [e for e in user.client.layout.descendants() if "hero-rate" in e.classes]
        assert [e.text for e in links] == want and len(rates) == len(want)
        for e in links + rates:
            assert any("hero" in p.classes for p in e.ancestors())
        if rates:
            assert [x.text for x in rates[0].descendants() if isinstance(x, ui.label)] == ["★ 8.0", "力荐"]


@pytest.mark.nicegui_main_file(_DETAIL)
async def test_detail_long_texts_get_their_own_room(user, clean_tables):
    """特别长的番名降一档字号；字段按长短占格：短的两个一行，长的独占整行。"""
    with clean_tables.get_session() as s:
        long = _anime(s, display_name="才女的侍从 在满是高岭之花的贵族学校暗中照顾（毫无生活自理能力的）学院第一大小姐",
                      director="筆坂明規", music="神前暁、Kevin Penkin、桶狭間ありさ", author="長い原作者の名前、" * 8).id
        short = _anime(s, title="乙", display_name="药屋少女的呢喃 第三季", bangumi_id=4243).id
    for aid, want in ((long, True), (short, False)):
        await user.open(f"/detail/{aid}")
        flow = next(e for e in user.client.layout.descendants() if "title-flow" in e.classes)
        assert ("long" in flow.classes) is want
        if want:
            size = {}
            for e in user.client.layout.descendants():
                if "facts" in e.classes:
                    size = {c.default_slot.children[0].text: c.classes[0] for c in e.default_slot.children}
            assert (size["导演"], size["音乐"], size["原作"]) == ("s", "m", "l"), size


@pytest.mark.nicegui_main_file(_DETAIL)
async def test_reused_dialog_drops_the_form_position(user, clean_tables):
    """同一个 dialog 会清空重建：上一次是要打字的（手机上留在上方），下一次打开清单不能还停在上面。"""
    import sys
    await user.open("/detail/0")
    box = sys.modules["pages.layout"].dialog_box
    with user.client.layout:
        dlg = ui.dialog()
        box(dlg, "甲", form=True)
        assert "is-form" in dlg.classes
        dlg.clear()
        box(dlg, "乙")
        assert "is-form" not in dlg.classes and "ar-dlg" in dlg.classes
