"""OVA・剧场版页 `/movies`：仿番剧那边的标签布局 —— 仪表盘 / 列表 / 待识别 / 已忽略 / 订阅源。

剧场版数据（Movie/MovieTorrent）与 TV 番剧完全分离，逻辑在 movies.py；本页只管展示与交互。
剧场版整个列表本身就是『待人工下载』，故不设『待确认』；订阅源=固定的 Mikan 季度扫描（非 RSS 订阅）。
"""
from datetime import datetime

from nicegui import ui

import config
import db
from db.models import Movie, MovieTorrent
from core import engine, movies as mov, worker
from sources.parse import SEASON_CN
from .layout import (Favorites, SEVERITY_COLOR, WEEKDAY_CN, barline, busy, busy_action, clickable, confirm, cover_box, cover_thumb, cover_title,
                     detail_box, detail_hero, dialog_box, issue_list,
                     page_dialog, page_visibility, wait_dialog,
                     rating_spec, require_bind_confirm,
                     require_config_loaded,
                     expand_collapse_bar, flat_grid, frame, group_box,
                     human_size, kpi_row, live_status, meta_block,
                     name_of, named, page_tabs, paginate, parse_bgm_id, poll_time_text, progress_bar, qb_live_text,
                     recent_table, run_row, section, status_list,
                     torrent_status_cn, warn_banner)

# 同 pages/anime.py：{键: 显示名} 只留这一份，设置页的下拉与本页的键集合都从它来
_TABS_DEF = (("overview", "仪表盘", "dashboard"), ("list", "列表", "movie"),
             ("fail", "待识别", "sync_problem"), ("reject", "已忽略", "block"),
             ("sources", "订阅源", "rss_feed"))
MOVIE_TAB_LABELS = {k: name for k, name, _ in _TABS_DEF}
_TABS = tuple(MOVIE_TAB_LABELS)


def _mov_live_status(*a):
    """剧场版把库态 pending 的『待下』显示为蓝色『可下载』（与影片页术语/配色统一）；其余同 live_status。"""
    text, color = live_status(*a)
    return ("可下载", "blue") if text == "待下" else (text, color)


def _group_by_year_quarter(items):
    """按年份分组，年内**保持传入顺序**（list_movies 已按上映日倒序）。
    返回 [(年份4位, [("", [movie...])]), ...]，年份倒序、未知垫底。

    【年内不再按季度分段/排序】(R33, E-47) 剧场版按年归档（E-30），季母对它没有意义；
    R31 已把二级小标题去掉，但这里仍按季度键给年内**排序** —— 于是新识别的片（一律 `<yy>A`）
    永远沉到本年最底下。现在年内顺序交给 list_movies 的 `air_date DESC`，这层只负责按年切。
    保留 [(季度, [...])] 的返回形状（单个空季度键），调用方不用改。
    """
    from collections import defaultdict
    by_year: dict = defaultdict(list)
    for it in items:
        # 【用四位年做分组键】原来是 f"{_y - 2000:02d}"：1999 年的片会算出 '-1'，
        # 下面的 -int(y) 排序把它当成最大、显示又拼成『20-1 年』。四位年三处都正确。
        _y = engine.quarter_year(it.quarter or "")
        year = str(_y) if _y is not None else "未知"
        by_year[year].append(it)
    out = []
    for year in sorted(by_year, key=lambda y: (1, 0) if y == "未知" else (0, -int(y))):
        out.append((year, [("", by_year[year])]))
    return out


def _season_toggle_btn(key: str, name: str, selected: set) -> None:
    """季度点选按钮：在 selected 集里=填充蓝，不在=描边灰；点击切换。比多选下拉直观，不用展开。"""
    # 【尺寸档跟同行走】这一行里的其它控件都是 12px（btn-sm），这四个按钮此前是默认的 14px。
    b = ui.button(name).classes("btn-sm")

    def _restyle():
        if key in selected:
            b.props(remove="outline").props("unelevated color=primary")
        else:
            # 【未选中用 grey 而不是 blue-grey】(R21) Quasar 把 color=blue-grey 渲染成
            # `.text-blue-grey`，而 quasar.important.prod.css 里那条是 `color:#607d8b!important`
            # —— 全站唯一一个**没被 layout 的 token 表接管**的按钮颜色：在卡片底 #1d1d1d 上
            # 对比度只有 3.86:1（低于 4.5:1 的可读下限），而站里其余中性按钮走的
            # `.q-btn.text-grey`（已重映射成 gray-400）是 6.48:1。
            b.props(remove="unelevated").props("outline color=grey")

    def _toggle():
        selected.discard(key) if key in selected else selected.add(key)
        _restyle()

    b.on("click", _toggle)
    _restyle()


def _notify_relocate_movie(rep):
    """把 relocate_movie 结果转成用户提示（对齐番剧 notify_relocate_anime）。"""
    if rep.get("error"):
        ui.notify(f"移动失败：{rep['error']}", type="negative")
        return
    parts = []
    if rep.get("moved"):
        parts.append(f"已移动 {rep['moved']} 个版本到新目录")
    if rep.get("redownload"):
        # (r39 Q2) 不写『连不上』（连不上走 error 分支、一行都不动）；也不许诺『待重下』——
        # 剧场版没有自动下载的路径，清成待下之后只能在版本列表里逐个手动点（core/movies 只有手动下这一条）。
        parts.append(f"{rep['redownload']} 个版本 qB 里已没有这条种子（多半是下完后被移除）→ 已清成待下"
                     "（剧场版不会自动重下，需要在版本列表里手动点『下载』）")
    if rep.get("in_place"):       # (r39 Q2) 文件本就在当前目录：relocate 不碰它们，说一声免得用户以为漏了
        parts.append(f"{rep['in_place']} 个版本 qB 已不跟踪、文件本就在当前目录，未改动")
    if rep.get("failed"):
        parts.append(f"{rep['failed']} 个版本移动被拒（{rep.get('fail_code')}：新目录不可写，未改动）")
    if rep.get("stalled_kept"):   # 停滞版本有意不动：保留停滞标记与删除入口，但文件没跟着走，要说清楚
        parts.append(f"{rep['stalled_kept']} 个版本处于停滞、未移动（保留停滞标记）")
    if rep.get("special_kept"):   # 剧场版没有集号，今天恒为 0；与番剧侧对齐着读，免得将来静默漏报（E-4）
        parts.append(f"{rep['special_kept']} 个版本 qB 未跟踪、未移动（不会自动重下；"
                     "要搬到新目录：先点『删除』（只标记，文件留在原处）再点『下载』）")
    if rep.get("delivering"):     # 正在交付给 qB 的版本：路径在交付前就定死了，搬不了也不能碰
        parts.append(f"{rep['delivering']} 个版本正在交付给 qB、未移动"
                     "（它会先落到旧目录，交付完成后再点一次即可搬过来）")
    msg = "；".join(parts) or "无需移动"
    warn = bool(rep.get("redownload") or rep.get("failed")
                or rep.get("stalled_kept") or rep.get("special_kept") or rep.get("delivering"))
    # 目录只取实际被清的版本所在处、下完再删、只删这几个，理由见 pages/anime_detail.notify_relocate_anime 同一处 (r39 Q2)。
    # special_kept 有意不进任何清理提示：那是唯一的一份
    if rep.get("redownload") and rep.get("redownload_dirs"):
        if rep["redownload_dirs"] == ["原目录未记录"]:   # (r39 F4) 同番剧侧：别把这几个字拼得像一个路径
            msg += (f"。⚠️ 这 {rep['redownload']} 个版本原来放在哪里没有记录，等新目录下完后自行核对"
                    "（下完前旧文件如果还在，那是唯一一份）")
        else:
            msg += (f"。⚠️ 这 {rep['redownload']} 个版本的旧文件（如果还在）在 {'、'.join(rep['redownload_dirs'])}："
                    "等新目录重新下完再删，下完前那是唯一一份；只删这几个版本，别整目录删")
        # (r39 F1) 不断言『该目录里』，理由见番剧侧同一处
        if any(rep.get(k) for k in ("stalled_kept", "special_kept", "failed", "delivering")):
            msg += "；另有停滞、特别篇、移动被拒或交付中的文件没跟着搬、仍在用，删之前认准是哪几个版本"
    # (r39 F1) 只用停滞行自己的目录，不用 old_path（被清行与停滞行的并集），理由见番剧侧同一处
    if rep.get("stalled_kept") and rep.get("stalled_dirs"):
        msg += f"。⚠️ 停滞的半成品留在 {'、'.join(rep['stalled_dirs'])}，需你手动处理"
    ui.notify(msg, type="warning" if warn else "positive",      # 要人自己处理的不自动消失，理由见番剧侧同一处
              **(dict(timeout=0, close_button="知道了") if warn else {}))


async def _maybe_relocate_movie(movie_id, old_path, refresh_cb):
    """重绑/重识别改了季度后：归档目录变了且有已下版本就问是否搬迁，并按结果提示（对齐番剧）。"""
    new_path = mov.movie_save_path(movie_id)
    if not new_path:
        return
    # 与 relocate_movie 选行同谓词：HAVE 且【未归档】（已归档的不在 qB、移不动，
    # 算进来会导致『说要搬 N 个 → 点确认 → 报"无需移动"』）
    _ts = mov.movie_torrents(movie_id)
    dl = [t for t in _ts if t.status in engine.HAVE_STATUSES and not t.archived_at]
    arch = [t for t in _ts if t.status in engine.HAVE_STATUSES and t.archived_at]
    # 与番剧侧同一道判据、同一份实现，理由见 engine.rows_in_wrong_dir
    stale = engine.rows_in_wrong_dir(_ts, new_path)
    if not engine.needs_relocate(_ts, new_path, old_path):
        return   # 路径没变，且盘上文件也都在该在的地方
    if not dl:
        if arch:
            ui.notify(f"归档目录已更新。但有 {len(arch)} 个版本已归档（不在 qB，无法代为移动），"
                      f"其文件仍在旧目录 {old_path or '原位置'}，需你手动处理", type="warning",
                      timeout=0, close_button="知道了")
        else:
            ui.notify("归档目录已更新（无已下文件，新版本将下到新目录）", type="positive")
        return
    _extra = f"；另有 {len(arch)} 个版本已归档、无法代为移动（文件留在旧目录）" if arch else ""
    # 数量＝relocate 实际会动的行、标题用 same_dir、括号不断言原因，理由见 pages/anime_detail.maybe_relocate_anime 同一处 (r39 F5/F35)
    _n = len(stale) + sum(1 for t in dl if not t.save_path)
    if not _n:
        ui.notify(f"归档目录已更新（已下的文件本就在新目录，不用移动{_extra}）",
                  type="warning" if arch else "positive")
        return
    if not engine.same_dir(new_path, old_path):     # 两种来路两种话，理由同上
        _title, _body = "归档目录变了，移动已下文件？", f"{_n} 个版本已下，移到新目录：{new_path}{_extra}"
    else:
        _title, _body = ("有已下文件不在归档目录里，搬回去？",
                         f"{_n} 个版本的文件落在别处（上次没搬成，或改过下载目录设置），搬回当前归档目录：{new_path}{_extra}")
    if not await confirm(_title, _body,
                         ok_label="移动文件", ok_icon="drive_file_move", ok_color="primary"):
        ui.notify("已更新记录，未移动文件（新版本将下到新目录，旧文件留在原处）", type="warning")
        return
    rep = await mov.relocate_movie(movie_id, old_path)
    refresh_cb()
    _notify_relocate_movie(rep)


def _confirm_and_bind(movie_id: int, refresh_cb):
    """详情页『重新识别』与待识别『重试识别』共用：core 只出候选，写库一律走带回显的绑定。(r39 M2)

    原来这两个按钮调 enrich_movie：按名字模糊搜、不校验日期，撞上别人已占的 bgm 时不写绑定却照样弹
    『识别成功』，Mikan 番组页上的精确链接也没用上。现在 suggest_movie_bgm（Mikan 优先）给候选，
    先把它的说明弹出来（尤其是『与当前绑定不同』），再过 require_bind_confirm（E-13 的两道回显闸），
    之后与『绑定 bgm』完全同一条路：bind_movie_bgm → 同样的提示 → 搬迁确认。

    返回交给 busy_action 的无参协程函数。调用方要把它以 `_go` 这个名字传给 busy_action：
    tests/test_ui_busy 按名字核"回显闸在防抖里"，内层函数也就叫 `_go`。
    """
    async def _go():
        r = await mov.suggest_movie_bgm(movie_id)
        bid = r["bgm_id"]
        if bid is None:
            ui.notify(r["msg"], type="warning")
            return
        # 候选与现绑定不同 → 用警告色：确认下去会改掉现在的绑定（可能是用户亲手改过的）
        ui.notify(r["msg"], type="warning" if r["current"] not in (None, bid) else "info")
        if not await require_bind_confirm(movie_id, bid, kind="movie"):
            return
        old_path = mov.movie_save_path(movie_id)
        _rep: dict = {}    # 收『这次绑定冻结了哪些字段』，见 core 里 report 出参的说明
        ok = await mov.bind_movie_bgm(movie_id, bid, report=_rep)
        refresh_cb()
        _msg = ("绑定失败：ID 不存在或取不到 bgm 数据" if not ok
                else ("已绑定，但这一部有【已归档】的文件搬不动 —— 片名/目录保持原样，只换了 bgm 与封面简介。要一并改名：先在 qB 里重新添加那些种子（或手动移动文件），再绑一次" if _rep.get("frozen") else "已绑定并识别 ✓"))
        ui.notify(_msg, type=("negative" if not ok
                              else "warning" if _rep.get("frozen") else "positive"))
        if ok:
            await _maybe_relocate_movie(movie_id, old_path, refresh_cb)
    return _go


def render_movie_detail(movie_id: int, refresh_outer=None, favs=None) -> None:
    """把某剧场版详情渲染进当前容器：资料 + 版本列表（逐条下/删）+ 识别/忽略。关闭键由外框 layout.detail_box 给。
    favs：外层页面的收藏心形，同 render_anime_detail。"""
    favs = favs or Favorites(Movie)
    if mov.get_movie(movie_id) is None:
        ui.label("剧场版不存在").classes("text-gray-400 p-4")
        return

    @ui.refreshable
    def body():
        cur = mov.get_movie(movie_id)
        if cur is None:
            ui.label("剧场版不存在").classes("text-gray-400 p-4")
            return
        ts = mov.movie_torrents(movie_id)
        sources = sorted({t.source for t in ts})
        # 【叫年份，不叫季度】(R31) 剧场版按年归档（E-30），编辑那一栏也叫『年份』
        _y = engine.quarter_year(cur.quarter or "")
        wd = f" {WEEKDAY_CN[cur.air_weekday]}" if cur.air_weekday is not None else ""
        kind = cur.mikan_type or "剧场版"       # Mikan 桶判定；下面的徽标写它，要点行里就不再重复
        head, tags, acts = detail_hero(
            cur.cover_url, name_of(cur), cur.jp_name,
            [cur.platform if cur.platform != kind else None, cur.duration, f"归档 {_y} 年" if _y else "年份未知",
             f"{cur.air_date} 上映{wd}" if cur.air_date else None], rating=cur.rating)
        with head:
            favs.heart(cur)
            named(ui.button(icon="edit", on_click=_bind), "改绑 bgm").props(
                "flat round dense color=primary").classes("btn-sm").tooltip(
                "认错了？手动绑定正确的 bgm（粘链接或 ID）")
        with tags:
            ui.badge(kind).props("color=deep-purple")
            if cur.rejected:
                ui.badge("已忽略").props("color=grey")
            elif not cur.bangumi_id:
                ui.badge("待识别").props("color=red")

        if not cur.rejected:
            acts.classes("act-4")   # 四个次级按钮：手机上两行两列，不会有一个单独掉到第二行
        with acts:   # 与番剧详情同一套：主操作独占一行，三个常驻的等宽
            if cur.rejected:
                ui.button("恢复订阅", icon="undo", on_click=_restore).props(
                    "unelevated color=primary").classes("act-main")
            ui.button("重新识别", icon="refresh", on_click=_enrich).props("flat")
            _rb = ui.button("刷新版本", icon="cloud_download", on_click=_refresh_versions).props("flat")
            _rb.set_enabled(bool(cur.mikan_id))
            _rb.tooltip("去 Mikan 重新拉这一部的全部版本（BD 常在首映后半年到一年半才出，"
                        "而发现是按整年扫的）" if cur.mikan_id
                        else "这部片没有 Mikan 番组 id，无法刷新（重新扫描该年份可补上）")
            ui.button("编辑年份", icon="event", on_click=_edit_year).props("flat").tooltip(
                "手动改归档年份（下载目录里那一层）。bgm 把 12 月首映的片算成次年时在这里改回来——"
                "在这个入口之前，剧场版侧唯一的纠正办法是手改数据库")
            if not cur.rejected:
                ui.button("忽略本片", icon="block", on_click=_reject).props("flat color=grey")

        meta_block([
            ("原作", cur.author),
            ("导演", cur.director),
            ("音乐", cur.music),
            ("声优", cur.cast),
            ("来源", " · ".join(sources) or "—"),
        ], cur.bangumi_id, cur.summary)
        ui.label(f"版本（{len(ts)}）").classes("sec-t mt-2")
        if not ts:
            ui.label("（还没有版本）").classes("text-gray-500")
            return
        for t in ts:
            with ui.column().classes("ep-row ep-end w-full gap-1"):
                with ui.row().classes("items-center gap-2 w-full text-sm"):
                    ui.label(engine.torrent_time(t)).classes("shrink-0 text-gray-400 text-xs")
                    ui.label(t.raw_title or t.source).classes("grow break-all")
                with ui.row().classes("items-center gap-2 flex-wrap"):   # 状态标签 + 下载：统一左下
                    live = qb_live_text(t)
                    _why_line = ""   # 出过事的行把原因印出来：气泡要逐行悬停，手机上基本按不出来
                    if live:  # 完成(做种/100%)才绿，下载中用蓝
                        _done = (t.qb_progress or 0) >= 1
                        ui.badge(live).props(f"color={'green' if _done else 'blue'}").tooltip(
                            "qB 实时状态")
                    else:  # 无 qB 实时态：刚交付未同步→下载中；其余按状态
                        # 失败原因挂在徽标 tooltip 上。剧场版【没有】番剧那套自动退避重发（core/movies.py
                        # 的论证正是"失败时人就在跟前，给个能看的 fail_reason 比排队重发有用"）——
                        # 而这个字段原本任何页面都不显示，那句论证在 UI 上是落空的：qB 连不上时状态还会
                        # 落回 pending，列表只显示『待下』，用户完全看不出点过一次且失败了。
                        # 走 _mov_live_status 同款改写：剧场版侧 pending 一律叫『可下载』。
                        # 此前这里直接用 torrent_status_cn 显示『待下』，同一页同一状态两个名字。
                        _st = torrent_status_cn(t.status, t.qb_progress, t.qb_synced_at)
                        # 颜色也要跟同页一致：pending 在本页别处是 blue（见 _mov_live_status），
                        # 只有这里写死了 blue-grey —— 文案统一了颜色没统一，反而更像两个状态。
                        _b = ui.badge("可下载" if _st == "待下" else _st).props(
                            "color=blue" if _st == "待下" else "color=blue-grey")
                        if t.status == "stalled":
                            # (E-3) 停滞的原因也在 fail_reason 里，但它不是"上次失败"：盘上有半成品，
                            # 且有意不自动重发。颜色留 SEVERITY_COLOR 的 deep-orange，别改成失败的 orange。
                            if t.fail_reason:
                                _why_line = f"停滞原因：{t.fail_reason}"
                            _b.props(f"color={SEVERITY_COLOR['stalled']}").tooltip(
                                (f"{t.fail_reason}；" if t.fail_reason else "")
                                + "半成品文件在下载目录里；要重试点右边『下载』，要放弃点『删除』")
                        elif t.fail_reason:
                            _why_line = f"上次失败：{t.fail_reason}（不自动重发）"
                            _b.props("color=orange").tooltip(
                                f"上次失败：{t.fail_reason}（剧场版不自动重发，要重试就点右边『下载』）")
                    # 已在 qB 里：core/movies._download_movie_torrent_inner 开头同一道幂等短路，点了也不会下 → 置灰不隐藏（位置不动）
                    _in_qb = t.status == "downloading" or (t.status in engine.TRACKED_STATUSES and not t.archived_at)
                    _vdl = ui.button("下载", icon="download", on_click=_force(t.id, t.archived_at)).props(
                        "flat dense").classes("btn-sm")
                    _vdl.set_enabled(config.QB_ENABLED and not _in_qb)
                    _vdl.tooltip("qB 未启用，去设置页开启后可下载" if not config.QB_ENABLED
                                 else "已经在下载或已经下好了，不用再点" if _in_qb
                                 else "已归档：文件还在盘上，点这里把这一版重新交回 qB" if t.archived_at
                                 else "强制下这一版本到文件夹")
                    # 交付中的占位行不给删除按钮，理由同番剧详情页（E-49 后占位段不清归档标记）
                    if t.status in engine.HAVE_STATUSES and t.status != "downloading":
                        named(ui.button(icon="delete_forever", on_click=_del(
                                t.id, t.archived_at, t.save_path, raw=t.raw_title or "")), "删除这一版本").props(
                            "flat dense color=negative").classes("btn-sm").tooltip(
                            "已归档：不在 qB，只能标记已删，文件需你手动清理" if t.archived_at
                            else "删除这一版本的文件（qB+硬盘，不可撤销）")
                    if t.status in engine.DOWNLOADABLE_STATUSES:   # 未下载的可直接排除
                        ui.button("排除", icon="block", on_click=_exclude(t.id)).props(
                            "flat dense color=grey").classes("btn-sm").tooltip(
                            "不想要这版本：从可下载排除（不删文件，只改状态；可恢复）")
                    if t.status == "excluded":   # 已排除：给『恢复』放回可下
                        ui.button("恢复", icon="undo", on_click=_unexclude(t.id)).props(
                            "flat dense color=primary").classes("btn-sm").tooltip("放回可下载")
                if _why_line:
                    ui.label(_why_line).classes("text-gray-400 break-all text-xs")

    def _after():
        body.refresh()
        if refresh_outer:
            refresh_outer()

    async def _enrich(e):
        # 走 busy_action：取候选 + 两次 bgm 往返，期间按钮毫无反应、用户会连点，
        # 于是并发跑好几轮并重复弹搬迁确认框（与番剧详情页同款理由）。
        # 【键与『绑定』同一个 mov-bind:】(r39 M2) 这条现在也落到 bind_movie_bgm（无 CAS、末尾可能合并删行），
        # 键不同就能对同一部片并发绑两次、最后写的赢。
        _go = _confirm_and_bind(movie_id, _after)
        await busy_action(e.sender, f"mov-bind:{movie_id}", _go, fail="识别失败")

    async def _edit_year():
        """手动改归档年份 (E-33)。与番剧详情页的『编辑季度』对称，只是这里收的是【年份】。

        【为什么这里问年份、而库里存季度键】Movie.quarter 存的是季度键（如 26A），
        但剧场版实际只用其中的年份：归档目录走 MOVIE_QUARTER_FMT（默认 {yyyy}）、
        页面上那一栏就叫『年份』。列名与类型不动（改列要迁移），所以 UI 收年份、这里拼成键。
        """
        cur_m = mov.get_movie(movie_id)
        _y = engine.quarter_year(cur_m.quarter) if cur_m else None
        dlg = page_dialog()
        if dlg is None:
            return
        body_, foot = dialog_box(dlg, "编辑归档年份", "剧场版按年份归档（下载目录里那一层就是它）。bgm 把 12 月首映的片算成次年时，"
                                 "在这里改回来。改后可把已下文件移到新目录。", icon="event", form=True)
        with body_:
            inp = ui.input("年份", value=str(_y or datetime.now().year)).props("autofocus").classes("w-full")
            prev = ui.label().classes("text-sm text-blue-400")

            def _pv():
                v = (inp.value or "").strip()
                prev.text = (f"归档到 {v} 年" if v.isdigit() and 1900 <= int(v) <= 2099
                             else "填 4 位年份，如 2023")
            inp.on_value_change(lambda: _pv())
            _pv()
        with foot:
            ui.button("取消", on_click=lambda: dlg.submit(None)).props("flat")
            ui.button("保存", icon="save", on_click=lambda: dlg.submit(inp.value)).props("unelevated color=primary")
        try:
            val = await wait_dialog(dlg)
        finally:
            dlg.delete()
        if val is None:
            return
        v = (val or "").strip()
        if not (v.isdigit() and 1900 <= int(v) <= 2099):
            ui.notify("年份要填 4 位数字（1900–2099）", type="warning")
            return
        old_path = mov.movie_save_path(movie_id)
        # 季母固定 A：剧场版不看季，取年份一律走 engine.quarter_year()。
        if not mov.set_quarter(movie_id, f"{int(v) % 100:02d}A"):
            ui.notify("保存失败（这部片可能已被删除）", type="warning")
            return
        _after()
        # (r39 M1y) set_quarter 同时置了年份锁，这里把锁的效果和解除条件说出来
        ui.notify(f"归档年份已改为 {v}（后台扫描不会再改回；换绑到别的 bgm 会按新条目重算）", type="positive")
        await _maybe_relocate_movie(movie_id, old_path, _after)

    async def _refresh_versions(e):
        async def _go():
            r = await mov.refresh_movie_torrents(movie_id)
            if not r["ok"]:
                ui.notify(r["msg"], type="warning")
                return
            _after()
            ui.notify(f"站上 {r['seen']} 个版本，新增 {r['added']} 个"
                      if r["added"] else f"站上 {r['seen']} 个版本，没有新的",
                      type="positive" if r["added"] else "info")
        await busy_action(e.sender, f"mov-refresh:{movie_id}", _go,
                          fail="刷新版本失败")

    def _reject():
        mov.reject_movie(movie_id)
        _after()
        ui.notify("已忽略", type="positive")

    def _restore():
        mov.restore_movie(movie_id)
        _after()
        ui.notify("已恢复", type="positive")

    def _force(mt_id, archived=None):
        async def h():
            ok = await mov.download_movie_torrent(mt_id)
            _after()
            if ok:
                ui.notify("已强制下载到文件夹", type="positive")
            elif not config.QB_ENABLED:
                ui.notify("未启用 qB（设置页『发送种子到 qB』关着），无法真正下载", type="warning")
            elif not archived and mov.torrent_status(mt_id) in engine.TRACKED_STATUSES:
                # 幂等短路（连点、或另一个标签页已经点过）：这一版已经在下 / 已下，不是失败。
                # 已归档的版本是『重新交回 qB』，失败会原样还原成 sent —— 那是真失败
                ui.notify("这一版已经在下载或已经下好了", type="info")
            else:
                ui.notify("下载失败，看日志", type="negative")
        return busy(f"mov-tor:{mt_id}", h, fail="下载失败")

    def _del(mt_id, archived=None, save_path="", raw=""):
        async def h():
            # 剧场版的版本只有原名能区分：放正文首行，确认框说清删的是哪一版（删除图标小、行又多，点偏一行就删错）
            _head = (raw + "\n") if raw else ""
            if archived:   # 已归档：种子早已移出 qB，删不到文件 → 明确告知路径，让用户自己清理
                if not await confirm(
                        "这一版本已归档，只能标记已删",
                        _head + f"它已从 qB 移除，本工具删不到文件。确认后仅标记为『已删』。\n\n"
                        f"⚠️ 文件仍在（需你手动删）：{save_path or '（未记录路径，请到下载目录自行查找）'}\n\n"
                        f"想连文件一起删：先点『下载』把它重新挂回 qB，再删。",
                        ok_label="标记已删", ok_icon="delete_forever"):
                    return
            elif not await confirm("删除这一版本的文件？",
                                   _head + "通过 qB 连同硬盘文件一起删除，不可撤销。",
                                   ok_label="删除文件", ok_icon="delete_forever"):
                return
            ok = await mov.delete_movie_torrent(mt_id)
            _after()
            if ok and (archived or ok == "gone"):   # "gone"：qB 里早已没有这条，什么都没删到
                ui.notify(f"已标记为已删；文件仍在 {save_path or '下载目录'}，需手动清理", type="warning",
                          **({} if archived else dict(timeout=0, close_button="知道了")))
            else:
                ui.notify("已删除该版本文件" if ok else "没删成（qB 未连上或无文件）",
                          type="positive" if ok else "warning")
        return h

    def _exclude(mt_id):
        async def h():
            if not await confirm("排除这一版本？",
                                 "从可下载里排除：不再显示为可下载、RSS 再遇到同种子也不重收；可随时点『恢复』放回。",
                                 ok_label="排除", ok_icon="block", ok_color="primary"):
                return
            ok = mov.exclude_torrent(mt_id)
            _after()
            ui.notify("已排除" if ok else "排除失败（已下载的用『删除文件』）",
                      type="positive" if ok else "warning")
        return h

    def _unexclude(mt_id):
        def h():
            mov.unexclude_torrent(mt_id)
            _after()
            ui.notify("已恢复到可下载", type="positive")
        return h

    async def _bind():
        dlg = page_dialog()
        if dlg is None:
            return
        body_, foot = dialog_box(dlg, "绑定 bgm", "自动认错了就把正确的 bgm 链接或 ID 填在这里，片名、封面都按它来。",
                                 icon="link", form=True)
        with body_:
            inp = ui.input(placeholder="bgm.tv/subject/464376 或 464376").props("autofocus").classes("w-full")
            inp.on("keydown.enter", lambda: dlg.submit(inp.value))   # 同番剧页：autofocus 就该能回车提交
        with foot:
            ui.button("取消", on_click=lambda: dlg.submit(None)).props("flat")
            ui.button("绑定", icon="link", on_click=lambda: dlg.submit(inp.value)).props("unelevated color=primary")
        try:
            val = await wait_dialog(dlg)
        finally:
            dlg.delete()
        if not val:
            return
        bid = parse_bgm_id(val)
        if bid is None:
            ui.notify("请粘贴 bgm 链接或数字 ID", type="warning")
            return
        # 【整条包进 busy_action】(R27) 剧场版这三个入口原来**一处都没有** ——
        # 而这条链路上有【两次】各 120 秒预算的 bgm 往返（`require_bind_confirm` 里的
        # `fetch_by_id` + `bind_movie_bgm` 里的那次），最长约 240 秒完全没有任何视觉反馈、
        # 按钮也不禁用。用户连点之后会叠出两个「绑定到《X》？」确认框，两条协程各自往下走一遍
        # `bind_movie_bgm`，而它末尾的身份守卫 `_merge_movie` 最后一步是 `s.delete(loser)`，
        # **没有撤销入口**。键与番剧侧分开（mov-bind:）：busy_action 的键是模块级的。
        async def _go():
            # 【绑定前回显】与番剧侧同一道闸：身份守卫 _merge_movie 的最后一步是 s.delete(loser)
            if not await require_bind_confirm(movie_id, bid, kind="movie"):
                return
            old_path = mov.movie_save_path(movie_id)
            _rep: dict = {}    # 收『这次绑定冻结了哪些字段』，见 core 里 report 出参的说明
            ok = await mov.bind_movie_bgm(movie_id, bid, report=_rep)
            _after()
            _msg = ("绑定失败：ID 不存在或取不到 bgm 数据" if not ok
                    else ("已绑定，但这一部有【已归档】的文件搬不动 —— 片名/目录保持原样，只换了 bgm 与封面简介。要一并改名：先在 qB 里重新添加那些种子（或手动移动文件），再绑一次" if _rep.get("frozen") else "已绑定并识别 ✓"))
            ui.notify(_msg, type=("negative" if not ok
                                  else "warning" if _rep.get("frozen") else "positive"))
            if ok:
                await _maybe_relocate_movie(movie_id, old_path, _after)
        await busy_action(None, f"mov-bind:{movie_id}", _go, fail="绑定失败")

    body()


@ui.page("/movies")
def movies_page(t: str = ""):
    """t = 当前 tab（写在 URL ?t= 里），刷新后停在同一 tab。
    默认空串：顶栏导航进来（无 ?t=）时留给下面按 MOVIE_DEFAULT_TAB 决定默认停哪个 tab。"""
    with frame("movies"):
        list_page = {"n": 1, "expand": None}  # 剧场版列表：分页页码 + 一键展开/收起意图（None=默认仅最新年展开）
        # 用户手动开合过的折叠块 {年份键/底部折叠键: 开/合}。详情弹窗里的操作会整体重建面板，不记的话
        # 重建后一律回到默认（只开最新年、底部折叠全收）。点『全部展开/收起』时清空。与番剧页同口径。
        list_page["open"] = {}
        list_page["kw"] = ""            # 搜索词（输入框建在面板外面，理由见 pages/anime.py 的同款）
        list_page["fav"] = False        # 只看收藏的
        list_page["sort"] = "date"      # date＝按年份分组、年内按上映日；rating＝不分年份，评分从高到低（同番剧表）
        favs = Favorites(Movie)
        _match_lbl: dict = {}
        rej_open: dict = {}
        detail_dlg = ui.dialog()

        def _list_goto(e):
            list_page["n"] = int(e.value)
            list_panel.refresh()

        # 详情里的操作不立刻重建背后的页面，关弹窗时补刷一次（与番剧页同一个理由，见 pages/anime.py）
        _outer_stale = {"v": False}

        def _mark_outer_stale():
            # 详情已经关了（点完下载就按了 Esc，几秒后才跑完）：直接刷，别等下一次开关详情（同番剧侧 r39 U12）
            if detail_dlg.is_deleted:
                return
            if detail_dlg.value:
                _outer_stale["v"] = True
            else:
                refresh_all()

        def _on_detail_toggle(e):
            if not e.value and _outer_stale["v"]:
                _outer_stale["v"] = False
                refresh_all()
        detail_dlg.on_value_change(_on_detail_toggle)

        def open_detail(movie_id):
            detail_dlg.clear()
            with detail_box(detail_dlg):
                render_movie_detail(movie_id, refresh_outer=_mark_outer_stale, favs=favs)
            detail_dlg.open()

        list_dlg = ui.dialog()   # KPI『失败』点开的种子清单（对齐番剧页）

        def _open_failed():
            """失败 KPI 点开：列出失败/停滞的版本，点片名进详情页补下重试 / 忽略。"""
            list_dlg.clear()
            rows = mov.failed_rows()
            groups: dict = {}        # 同番剧侧 _open_torrent_list：同一部的几个版本合成一块，失败/停滞徽标 + 原因
            for r in rows:
                g = groups.setdefault(r["movie_id"] or r["name"], (
                    r.get("cover"), r["name"], lambda mid=r["movie_id"]: open_detail(mid), []))   # 不关本弹窗，详情叠上面
                g[3].append(("", (torrent_status_cn(r["status"]), SEVERITY_COLOR[r["status"]])
                             if r.get("status") in SEVERITY_COLOR else None, r.get("fail_reason"), r["raw"]))
            # 清单里有停滞，KPI 也叫『失败/异常』
            body, _ = dialog_box(
                list_dlg, "失败 / 异常",
                "下载失败过（取种/发送失败）或长期停滞无进展的版本。点片名进详情页补下重试 / 忽略。" if rows else "",
                icon="error_outline", tone="bad" if rows else "", size="l", count=f"{len(rows)} 条", close=True)
            with body.classes("picks" if rows else ""):
                if not rows:
                    ui.label("现在一条都没有").classes("dlg-say text-gray-500 text-sm")
                issue_list(groups.values())
            list_dlg.open()

        # ---- 事件 ----
        async def _scan(year_in, sel):
            yr = int(year_in.value or datetime.now().year)
            letters = [k for k in SEASON_CN if k in sel]   # 按 A/B/C/D 顺序取选中的
            if not letters:
                ui.notify("至少选一个季度", type="warning")
                return
            ui.notify(f"扫描 {yr} 年 {len(letters)} 个季度的剧场版/OVA…（走 Mikan+bgm，请稍候）", type="info")
            # 走 worker 那把 _scan_lock 而不是页面自己的标志：一次全年扫描是几分钟的 Mikan+bgm 串行请求，
            # 而页面级防抖只在【本浏览器标签】里有效——挡不住后台自动扫描那一轮，也挡不住第二个标签页。
            # 并发跑两轮不只是请求翻倍：_upsert_movie 是"先查后插"，当时 mikan_id 上还没有唯一约束，
            # 两轮交错时未识别的番组会留下两行重复 Movie（唯一索引是之后 D-12 补的）。
            res = await worker.scan_movies_now(yr, letters)
            if res is None:
                ui.notify("已有一轮剧场版扫描在跑（后台自动扫描或另一处触发），本次跳过", type="warning")
                return
            refresh_all()
            # 『稍后自动重试』只在真排了重试时说（当年四季 + 开了自动扫描），否则如实让用户自己再扫。
            # 不报具体时刻：退避会一直翻倍到 MOVIE_SCAN_INTERVAL，只给时分会误导。
            _later = ("稍后自动重试" if res.get("retry_at") and config.MOVIE_SCAN_ENABLED
                      else "稍后再扫一次")
            tail = f"，{res['errors']} 个出错" if res["errors"] else ""
            if res.get("failed") and not res.get("bgm_down"):   # bgm_down 那句已经说了重试，别说两遍
                tail += f"；{_later}"
            # 颜色按 core 给的 failed（整轮失败）判：别把其实什么都没扫到显示成绿色的成功；个别出错不算。
            # bgm_down 也算 failed，但那一轮源站是扫到了的（只是 bgm 没问成），仍叫"扫描完成"，下一句单说 bgm。
            prefix = "扫描失败" if res.get("failed") and not res.get("bgm_down") else "扫描完成"
            ui.notify(
                f"{prefix}：命中 {res['seen']} 部，新增 {res['movies']}，版本 {res['torrents']}{tail}",
                type="warning" if res.get("failed") else "positive")
            if res.get("bgm_down"):
                # (r39 M8) 判据是『一部都没问成』（连接失败/限流/5xx），bgm 答『没有』(404) 不算，所以这句不会误报。
                ui.notify(f"bgm 连接失败（一部都没问成），新片暂留待识别，{_later}", type="warning")

        def _reject(movie_id):
            def h():
                mov.reject_movie(movie_id)
                refresh_all()
                ui.notify("已忽略（『已忽略』tab 可恢复）", type="positive")
            return h

        def _restore(movie_id):
            def h():
                mov.restore_movie(movie_id)
                refresh_all()
                ui.notify("已恢复", type="positive")
            return h

        def _redownload(mt_id):
            async def h():   # 重下一条已删除的剧场版种子，找回文件（download_movie_torrent 对 deleted 会重新交 qB）
                ok = await mov.download_movie_torrent(mt_id)
                refresh_all()
                ui.notify("已重新下载" if ok else "重新下载失败（qB 未连上 / 种子不可用）",
                          type="positive" if ok else "warning")
            return busy(f"mov-tor:{mt_id}", h, fail="重新下载失败")

        def _unexclude_mv(mt_id):
            def h():   # 取消排除：把 excluded 放回可下
                mov.unexclude_torrent(mt_id)
                refresh_all()
                ui.notify("已恢复到可下载", type="positive")
            return h

        def _bind_from_input(movie_id, inp):
            async def h(e):
                bid = parse_bgm_id(inp.value or "")
                if bid is None:
                    ui.notify("请粘贴 bgm 链接或数字 ID", type="warning")
                    return

                async def _go():
                    # 【绑定前回显】同上，这里是『待识别』列表里的绑定按钮
                    if not await require_bind_confirm(movie_id, bid, kind="movie"):
                        return
                    old_path = mov.movie_save_path(movie_id)
                    _rep: dict = {}    # 收『这次绑定冻结了哪些字段』，见 core 里 report 出参的说明
                    ok = await mov.bind_movie_bgm(movie_id, bid, report=_rep)
                    refresh_all()
                    _msg = ("绑定失败：ID 不存在或取不到 bgm 数据" if not ok
                            else ("已绑定，但这一部有【已归档】的文件搬不动 —— 片名/目录保持原样，只换了 bgm 与封面简介。要一并改名：先在 qB 里重新添加那些种子（或手动移动文件），再绑一次" if _rep.get("frozen") else "已绑定并识别 ✓"))
                    ui.notify(_msg, type=("negative" if not ok
                                          else "warning" if _rep.get("frozen") else "positive"))
                    if ok:
                        await _maybe_relocate_movie(movie_id, old_path, refresh_all)
                await busy_action(e.sender, f"mov-bind:{movie_id}", _go,
                                  fail="绑定失败")
            return h

        def _refail(movie_id):
            async def h(e):
                # 与详情页『重新识别』同一条路（_confirm_and_bind）：取候选 + 两次 bgm 往返，
                # 同样会改名字/年份并可能触发搬迁确认。剧场版这边原来整条都没有防抖。
                # 键统一成 mov-bind:（理由见详情页 _enrich），与旁边的『绑定』互斥。
                _go = _confirm_and_bind(movie_id, refresh_all)
                await busy_action(e.sender, f"mov-bind:{movie_id}", _go,
                                  fail="重新识别失败")
            return h

        def _save_scan(f):
            # 与设置页『保存』同一道闸：值取自用 config.* 渲染的控件，配置没读出来时它们是硬编码默认，
            # 写下去就是把库里已有的扫描设置覆盖成默认，而且会弹一句绿色的成功提示。
            if not require_config_loaded():
                return
            try:
                secs = max(3600, int(float(f["hours"].value or 12) * 3600))
            except (ValueError, TypeError):
                ui.notify("间隔要填数字（小时）", type="warning")
                return
            # (r39 M3/M8) ui.number 回的是 float：int(float()) 存整数（存成 '2.0' 读回会变 0、设置静默失效）；
            # 钳位走 core 里那一份界值（读取处同一个 clamp_scan_setting）。留空 = 保持当前值（0 是合法值，不能用 or）。
            try:
                vals = {}
                for k, fk in (("MOVIE_REFRESH_BACK_YEARS", "back"), ("MOVIE_SCAN_RETRY_MIN", "retry")):
                    raw = f[fk].value
                    vals[k] = mov.clamp_scan_setting(
                        k, int(float(raw)) if raw not in (None, "") else getattr(config, k))
            except (ValueError, TypeError):
                ui.notify("往前刷新年数 / 失败重试分钟要填数字", type="warning")
                return
            config.set_many({
                "MOVIE_SCAN_ENABLED": "true" if f["enabled"].value else "false",
                "MOVIE_SCAN_INTERVAL": str(secs),
                **{k: str(v) for k, v in vals.items()},
            })
            sources_panel.refresh()
            on = "开" if f["enabled"].value else "关"
            back = vals["MOVIE_REFRESH_BACK_YEARS"]
            ui.notify(f"已保存：自动扫描{on}，每 {secs // 3600} 小时一次；"
                      + (f"顺带刷新往前 {back} 年的版本" if back else "不往前刷新")
                      + f"；整轮失败 {vals['MOVIE_SCAN_RETRY_MIN']} 分钟后起重试", type="positive")

        def _movie_card(m, ts):
            # 一部片一张封面卡，摆法与番剧卡片同一份（layout.cover_box）：
            #   左上 待识别/已下 · 右上 bgm 评分 · 底部 版本数 + 类型（Mikan 判定的剧场版/OVA），悬停看有哪些组。
            # 封面/片名点开详情；整张卡不可点——卡里有按钮，点它们会冒泡成"打开详情"。
            # "已下" = 这部片有几个版本已经落到盘上（含停滞的半成品）——与同页搬迁框的
            # "{n} 个版本已下"、详情页"删除文件"按钮的门槛同集合，三者可互相校验。
            # 不用 TRACKED：sent→stalled 只是引擎停止轮询的内部决定，盘上文件一点没变，
            # 若跟着 TRACKED 走，这个数字会无缘无故从 1 掉到 0，还把占空间的半成品藏起来。
            ndone = sum(1 for t in ts if t.status in engine.HAVE_STATUSES)
            srcs = sorted({t.source for t in ts if t.source})
            with ui.card().tight().classes("cover-card w-full"):
                cover_box(m.cover_url, heart=lambda: favs.heart(m),
                          top_left=[None if m.bangumi_id else
                                    ("待识别", "red", "bgm 没匹配上，去『待识别』手动绑定"),
                                    ("已下", "green", f"已下 {ndone} 个版本 / 共 {len(ts)} 个版本") if ndone else None],
                          top_right=[rating_spec(m.rating)],
                          foot={"left": f"{len(ts)} 版本" if ts else "", "right": m.mikan_type or "剧场版",
                                "tip": f"共 {len(ts)} 个版本" + ("，还没下" if not ndone else f"，已下 {ndone} 个")
                                       + ("\n来源：" + " · ".join(srcs) if srcs else "")}).classes("cursor-pointer").on(
                    "click", lambda mid=m.id: open_detail(mid))
                with ui.column().classes("px-3 py-2 gap-1.5 w-full grow"):
                    cover_title(name_of(m)).classes("cursor-pointer").on(
                        "click", lambda mid=m.id: open_detail(mid))
                    ui.label(f"放送 {m.air_date or '—'}").classes("text-xs text-gray-400")
                    # 不带图标：带图标的『挑版本』更宽，常见卡宽下也会把『忽略』挤到下一行。
                    # 【别加 no-wrap】两个按钮并排要 142px，卡内不够时（手机两列约 100px；桌面卡宽 <168px 的那几段
                    # 窗口宽度）不许换行只会各自折字——手机上是一字一行。放开换行＝放得下就并排、放不下『忽略』落第二行，
                    # 与番剧『待确认』卡片同一个样子。
                    with ui.row().classes("w-full gap-2 items-center mt-auto pt-1"):
                        # 【叫『挑版本』不叫『下载』】(r37 #19) 它只是打开详情、自己挑一个版本下 ——
                        # 叫『下载』会让人以为点了就开始下，而触屏上看不到解释它的 tooltip
                        ui.button("挑版本",
                                  on_click=lambda mid=m.id: open_detail(mid)).props(
                            "unelevated color=primary").classes("grow").tooltip("打开详情，自己挑一个版本下载")
                        ui.button("忽略", on_click=_reject(m.id)).props("flat color=grey")

        def _reject_card(m, srcs):
            """已忽略的片：『已忽略』页，以及列表里只看收藏时用。"""
            with ui.card().tight().classes("cover-card w-full"):
                cover_box(m.cover_url, heart=lambda: favs.heart(m),
                          top_left=[("已忽略", "grey", None)],
                          top_right=[rating_spec(m.rating)],
                          foot={"right": m.mikan_type or "剧场版",
                                "tip": "来源：" + (" · ".join(srcs) or "—")}).classes(
                    "cursor-pointer").on("click", lambda mid=m.id: open_detail(mid))
                with ui.column().classes("px-3 py-2 gap-1.5 w-full grow"):
                    cover_title(name_of(m)).classes("cursor-pointer").on(
                        "click", lambda mid=m.id: open_detail(mid))
                    with ui.row().classes("w-full gap-2 items-center no-wrap mt-auto pt-1"):
                        ui.button("恢复订阅", icon="undo", on_click=_restore(m.id)).props(
                            "unelevated color=primary").classes("grow")

        # ---- 面板 ----
        @ui.refreshable
        def kpi_panel():       # 标签栏下面那排数字卡 4+4，摆法同番剧仪表盘
            ov = mov.overview()
            k, st = ov["kpi"], ov["status"]
            # 剧场版没有"待确认"：逐个版本人工挑，要处理的只有没认出来的和下载出错的
            kpi_row([
                ("剧场版", k["total"], "", lambda: tabs.set_value("list"), "库里全部剧场版（单位：部）"),
                ("已识别", k["matched"], "", None, "已匹配上 bgm 的（单位：部）"),
                ("待识别", k["unmatched"], "bad", lambda: tabs.set_value("fail"), "没自动匹配上 bgm 的，要手动绑定（单位：部）"),
                ("已忽略", k["rejected"], "", lambda: tabs.set_value("reject"), "不要的（单位：部）"),
            ], [
                ("已交付", st["sent"], "ok", None, "已发给 qB 的版本（单位：个，含仍在下载的）"),
                ("可下载", st["pending"], "", lambda: tabs.set_value("list"),
                 "还没下的版本（单位：个）。剧场版没有自动下载，去『列表』里自己挑一个版本下"),
                # 与番剧页同口径：点开的 failed_rows() 查的是 error+stalled，只数 error 会出现"写 0、点开列出 N 条"
                ("失败/异常", st["error"] + st["stalled"], "bad", _open_failed, "下载出错，或交付后长期没有进展的版本（单位：个）"),
                ("版本", k["versions"], "", None, "全部版本数，各状态之和（单位：个）"),
            ])
            if not ov["config"]["qb"]:
                warn_banner("qB 未启用：剧场版也只采集不下载（设置页开启『发送种子到 qB』后生效）")

        @ui.refreshable
        def overview_panel():
            ov = mov.overview()
            q = ov["qb"]
            _qb_on = ov["config"]["qb"]
            with section("运行状态", extra="o3"), ui.element("div").classes("run"):
                # 剧场版扫描默认关闭，暂停不用红（红色留给真出错）。开关 / 间隔在『订阅源』tab 调
                run_row("ok" if config.MOVIE_SCAN_ENABLED else "warn", "扫描",
                        ("" if config.MOVIE_SCAN_ENABLED else "已暂停 · ") + f"上次 {poll_time_text(config.MOVIE_SCAN_LAST)}",
                        f"后台每 {_scan_every()}扫一次 Mikan 的剧场版/OVA 桶（『订阅源』页切换开关、改间隔）")
                # qB 未启用也照常显示：qb_summary 只查库、不打 qB 接口，此时列的是最后已知进度，只把手动同步按钮禁掉
                run_row("" if not _qb_on else "on" if q["downloading"] else "ok", "qB",
                        ("" if _qb_on else "未启用 · ")
                        + (f"↓ {human_size(q['dlspeed'])}/s · 下载中 {q['downloading']}" if q["dlspeed"] else
                           f"下载中 {q['downloading']}" if q["downloading"] else f"空闲 · 已完成 {q['completed']}"),
                        f"已完成＝qB 报告进度已满的版本数（真正下完的）；正在跟踪 {q['tracked']} 个，"
                        f"平均完成度 {q['avg_progress'] * 100:.0f}%",
                        ("立刻刷新", "sync", _qb_sync_now, _qb_on,
                         "立即向 qB 拉一次最新进度（不必等后台轮询）" if _qb_on else "qB 未启用，去设置页开启后可同步"))

        def _scan_every() -> str:
            h = config.MOVIE_SCAN_INTERVAL // 3600
            return f"{h // 24} 天" if h >= 48 and h % 24 == 0 else f"{h} 小时"

        @ui.refreshable
        def stats_panel():
            ov = mov.overview()
            # ── 各年份（剧场版数）──(R31) 剧场版按【年】归档（E-30），季母对它没有意义：
            # 按季度分会把同一年劈成最多 4 根柱，而新入库的片一律落进 `<yy>A`。
            with section("各年份", "剧场版数", extra="o6"), ui.column().classes("w-full gap-0"):
                maxv = max((tot for _, tot, _ in ov["by_year"]), default=1) or 1
                if not ov["by_year"]:
                    ui.label("—").classes("text-gray-500 text-sm")
                for yk, tot, _ in ov["by_year"]:
                    barline("未知年份" if yk == "未知" else f"{yk} 年", tot, maxv, lw="w-20")
            # ── 版本明细 ──（剧场版逐版本人工下，无待确认/首选/备用概念，只列库态计数）
            with section("版本明细", "各状态之和＝版本数", extra="o7"):
                st = ov["status"]
                status_list([
                    ("已交付", st["sent"], "green", "已发送给 qB 的版本数（含仍在下的）。真正下完的看『运行状态』里的『已完成』"),
                    ("可下载", st["pending"], "blue", "还没下的版本，进详情逐条下"),
                    ("跳过数", st["skipped"], "blue-grey", "已忽略剧场版留下的版本；恢复时若一版都没下过会放回可下载"),
                    ("失败数", st["error"], "red", "下载出错的版本", _open_failed),
                    ("下载中", st["downloading"], "blue", "正在交付给 qB 的瞬时态（通常一闪而过）"),
                    ("停滞", st["stalled"], "deep-orange", "已交付但长期零推进，脱离轮询、等人工处理", _open_failed),
                    ("已删除", st["deleted"], "grey", "人工删过的版本"),
                    ("已排除", st["excluded"], "grey", "人工排除的版本（不再参与下载）"),
                    ("版本数", ov["kpi"]["versions"], "grey", "全部版本数（各状态之和）"),
                ])

        @ui.refreshable
        def inflight_panel():
            rows = mov.inflight_movie_rows()
            _inflight_total = engine.inflight_count(MovieTorrent)
            with section(f"正在下载（{_inflight_total}{'，显示前 %d' % len(rows) if _inflight_total > len(rows) else ''}）", extra="o4"):
                if not config.QB_SYNC_STATUS:
                    ui.label("已关闭 qB 状态跟踪：发送即视为『已下』，不跟踪下载进度（设置页可重新开启）。").classes(
                        "text-gray-500 text-sm")
                    return
                if not rows:
                    ui.label("暂无正在下载的版本").classes("text-gray-500 text-sm")
                    return
                for r in rows:
                    text, _color = _mov_live_status(r["status"], r["qb_state"], r["qb_progress"],
                                                    r["qb_synced_at"], r["qb_dlspeed"])
                    with ui.element("div").classes("dl-row"):
                        # overflow-wrap:anywhere 而不是 break-all：后者把英文片名从词中间拆开（同 .cover-card-title）
                        ui.label(r["name"]).classes("min-w-0").style("overflow-wrap:anywhere")
                        ui.label(text).classes("text-xs text-gray-400 num text-right")
                        progress_bar(r["qb_progress"] or 0)

        _recent_all = {"v": False}      # 是否已点开『再看 N 个』

        @ui.refreshable
        def recent_panel():
            rows = []
            for r in mov.recent_movie_rows(50):
                text, color = _mov_live_status(r["status"], r["qb_state"], r["qb_progress"],
                                               r["qb_synced_at"], r["qb_dlspeed"])
                rows.append({
                    "id": r["id"],
                    "detail_id": r["movie_id"],
                    "time": r["time"],
                    "born": r.get("born"),
                    "cover": cover_thumb(r.get("cover")),
                    "name": r["name"],
                    "src": r["source"],
                    "raw": r["raw"] or "—",
                    "status": text,
                    "status_color": color,
                })
            with section("新入库", "最近 50 个版本", extra="o5"):
                first = rows if _recent_all["v"] else rows[:20]
                recent_table(first, "剧场版",
                             on_row_click=lambda row: row.get("detail_id") and open_detail(row["detail_id"]))
                if len(first) < len(rows):
                    def _more():
                        _recent_all["v"] = True
                        recent_panel.refresh()
                    ui.button(f"再看 {len(rows) - len(first)} 个", icon="expand_more", on_click=_more).props(
                        "flat color=primary").classes("self-center")

        @ui.refreshable
        def list_panel():
            items = mov.list_movies()
            # 收藏的一部不落，忽略了的也列（同番剧表）。年内仍按上映日倒序，口径同 list_movies
            fav_items = sorted((m for m in items + mov.list_rejected_movies() if m.favorite),
                               key=lambda m: (m.air_date or "", m.id), reverse=True)
            if not items and not fav_items:
                ui.label("还没有剧场版/OVA。去『订阅源』tab 点『立即扫描』从 Mikan 拉取。").classes(
                    "text-gray-500 p-4")
                return
            kw, only_fav = list_page["kw"].lower(), list_page["fav"]

            def _only(v):
                def h():
                    list_page.update(fav=v and not list_page["fav"], n=1, expand=None, shown=0)
                    list_panel.refresh()
                return h
            with ui.element("div").classes("fchips w-full"):
                clickable(ui.label(f"全部 {len(items)}").classes("fchip num" + ("" if only_fav else " is-on")), _only(False))
                favs.chip(fav_items, only_fav, _only(True))
                if list_page["sort"] != "rating":
                    ui.space()
                    expand_collapse_bar(list_page, list_panel.refresh)
            if only_fav:
                items = fav_items
            total = len(items)
            if kw:     # 中文名 / 解析名 / 日文名 / bgm ID，同番剧表的搜索口径
                items = [m for m in items if any(kw in str(v).lower() for v in
                                                 (m.display_name, m.title, m.jp_name, m.bangumi_id) if v)]
            if _match_lbl.get("el") is not None:
                _match_lbl["el"].text = f"匹配 {len(items)} / {total} 部" if kw else ""
            if not items:
                ui.label(f"（没有匹配「{list_page['kw']}」的剧场版）" if kw else
                         "还没有收藏的剧场版。点封面右下角的心形就收进这里，详情页标题旁边也有一颗。" if only_fav else
                         "这里的剧场版都忽略了。去『已忽略』可以恢复，收藏过的点上面的『收藏』看。").classes("text-gray-500 p-4")
                return

            def card(m, ts):
                if m.rejected:
                    _reject_card(m, sorted({t.source for t in ts if t.source}))
                else:
                    _movie_card(m, ts)
            if list_page["sort"] == "rating":
                tmap = mov.torrents_by_movie([m.id for m in items])
                flat_grid(sorted(items, key=lambda m: (m.rejected, -(m.rating or 0))),      # 同分的仍按上映日，新的在前
                          lambda m: card(m, tmap.get(m.id, [])), list_page)
                return
            yrs = max(1, config.MOVIE_PAGE_YEARS)  # 防 0（每页 0 年会除零）
            shown, total_pages, page = paginate(_group_by_year_quarter(items), list_page["n"], yrs)
            list_page["n"] = page
            if total_pages > 1:
                with ui.row().classes("items-center gap-3 w-full flex-wrap"):
                    ui.pagination(1, total_pages, direction_links=True, value=page,
                                  on_change=_list_goto)
                    ui.label(f"共 {total_pages} 页 · 每页 {yrs} 年").classes("text-xs text-gray-500")
            exp = list_page["expand"]  # None=默认仅最新年展开(年内卡片全铺开)；True/False=一键全展开/收起(跨页一致)
            tmap = mov.torrents_by_movie(
                [m.id for _, qs in shown for _, grp in qs for m in grp])  # 本页种子一次查齐
            for i, (year, quarters) in enumerate(shown):
                # 默认仅最新年展开；搜索 / 只看收藏时一律展开（命中的散在各年，收着就看不见）、也不记开合
                year_open = (exp is not False) if kw or only_fav else list_page["open"].get(year, exp if exp is not None else i == 0)
                year_total = sum(len(grp) for _, grp in quarters)
                _yt = "未知年份" if year == "未知" else f"{year} 年"   # year 已是四位年（见 _group_by_year_quarter）
                year_exp = group_box(_yt, year_total, year_open)
                # 懒加载在『年』这级：年展开才建内容。年内不分二级，卡直接全铺开。
                _fl = {"built": False}

                def _fill(qs=quarters, box=year_exp, fl=_fl):
                    if fl["built"]:
                        return
                    fl["built"] = True
                    with box, ui.element("div").classes("cover-grid"):
                        # 【不再分二级季度小标题】(R31) 剧场版按年归档（E-30），季母对它没有意义：
                        # 存量那 53 条带着旧规则算出的 B/C/D，而新片一律 `<yy>A` ——
                        # 同一年被劈成最多 4 段小标题，且新旧片分在不同段里。
                        # 年这一级本来就是分组，二级只剩噪声。
                        for _q, grp in qs:
                            for m in grp:
                                card(m, tmap.get(m.id, []))

                def _toggle(e, y=year, f=_fill):
                    if not list_page["kw"] and not list_page["fav"]:
                        list_page["open"][y] = e.value     # 记住手动开合，面板重建后照此恢复
                    if e.value:
                        f()

                if year_open:
                    _fill()
                year_exp.on_value_change(_toggle)

        @ui.refreshable
        def fail_panel():
            items = mov.list_unmatched_movies()
            if not items:
                ui.label("没有待识别的剧场版。（bgm 没自动匹配上的会出现在这里，可绑定或忽略）").classes(
                    "text-gray-500 p-4")
                return
            ui.label("这些剧场版没自动匹配到 bgm：缺规范名/日语文件夹名/季度。可『重试识别』或粘贴 bgm 链接『绑定』。").classes(
                "text-xs text-gray-400 p-2")
            _smap = mov.source_map()   # 批量取来源，避免逐片查的 N+1
            for m in items:
                with ui.card().classes("w-full"):
                    with ui.row().classes("items-center gap-3 flex-wrap"):
                        ui.badge("待识别").props("color=red")
                        ui.label(name_of(m)).classes(
                            "text-lg cursor-pointer text-blue-400 hover:underline").on(
                            "click", lambda mid=m.id: open_detail(mid))
                        ui.label("来源: " + (" · ".join(_smap.get(m.id, [])) or "—")).classes(
                            "text-xs text-gray-400")
                    with ui.row().classes("items-stretch gap-3 flex-wrap"):
                        # 与番剧页 pages/anime.py 的同款输入框对齐：min-w-* 是【硬地板】，
                        # 窄屏收不下去、必定横向撑破卡片。改成 w-96 + min-w-0（让 q-input 真能收缩）
                        # + max-sm:w-full。剧场版『待识别』恰恰是最常在手机上处理的一页。
                        inp = ui.input(placeholder="bgm 链接或 ID").classes("w-96 min-w-0 max-sm:w-full")
                        ui.button("绑定", icon="link", on_click=_bind_from_input(m.id, inp)).props("unelevated color=primary")
                        ui.button("重试识别", icon="refresh", on_click=_refail(m.id)).props("flat color=grey")
                        ui.button("忽略", on_click=_reject(m.id)).props("flat color=grey")

        @ui.refreshable
        def reject_panel():
            rej = mov.list_rejected_movies()
            dels = mov.deleted_torrent_rows()      # 已删除种子（本页最底折叠①）
            excls = mov.excluded_torrent_rows()    # 已排除种子（本页最底折叠②）
            if not rej and not dels and not excls:
                ui.label("没有已忽略的剧场版。（列表里点『忽略』会进这里，可随时恢复）").classes(
                    "text-gray-500 p-4")
                return
            _smap = mov.source_map()   # 批量取来源，避免逐片查的 N+1
            # 与番剧侧的已忽略页同一个样子（r37 #19）：封面卡片、操作区压到卡底
            if rej:
                with ui.element("div").classes("cover-grid w-full"):
                    for m in rej:
                        _reject_card(m, _smap.get(m.id, []))

            # 已删除的种子：本页最底的独立折叠，可『重新下载』找回（与番剧侧对称）
            if dels:
                with ui.expansion(f"已删除的版本（{len(dels)}）", icon="delete_outline",
                                  value=rej_open.get("deleted", False)).on_value_change(
                        lambda e: rej_open.__setitem__("deleted", e.value)).classes(
                        "w-full mt-2"):
                    ui.label("你手动删掉文件的剧场版版本（终态，不会自动重下）。需要就点『重新下载』找回。").classes(
                        "text-xs text-gray-500 p-1")
                    for d in dels:
                        with ui.row().classes("items-center gap-3 w-full text-sm py-1").style(
                                "border-bottom:1px solid rgba(255,255,255,.06)"):
                            ui.label(d["name"]).classes(
                                "shrink-0 cursor-pointer text-blue-400 hover:underline").on(
                                "click", lambda mid=d["movie_id"]: open_detail(mid))
                            ui.label(d["raw"]).classes("text-gray-500 text-xs break-all min-w-0 grow")
                            _rb = ui.button("重新下载", icon="download",
                                            on_click=_redownload(d["id"])).props(
                                "flat dense color=primary").classes("btn-sm")
                            _rb.set_enabled(config.QB_ENABLED)
                            _rb.tooltip("强制重新下这一版本到原目录（找回删掉的文件）" if config.QB_ENABLED
                                        else "qB 未启用，去设置页开启后可下载")

            # 已排除的种子：独立折叠，可『恢复』放回可下（与番剧侧对称）
            if excls:
                with ui.expansion(f"已排除的版本（{len(excls)}）", icon="block",
                                  value=rej_open.get("excluded", False)).on_value_change(
                        lambda e: rej_open.__setitem__("excluded", e.value)).classes(
                        "w-full mt-2"):
                    ui.label("你从可下载里主动排除的剧场版版本（不显示为可下载、RSS 再遇到也不重收）。点『恢复』放回。").classes(
                        "text-xs text-gray-500 p-1")
                    for x in excls:
                        with ui.row().classes("items-center gap-3 w-full text-sm py-1").style(
                                "border-bottom:1px solid rgba(255,255,255,.06)"):
                            ui.label(x["name"]).classes(
                                "shrink-0 cursor-pointer text-blue-400 hover:underline").on(
                                "click", lambda mid=x["movie_id"]: open_detail(mid))
                            ui.label(x["raw"]).classes("text-gray-500 text-xs break-all min-w-0 grow")
                            ui.button("恢复", icon="undo", on_click=_unexclude_mv(x["id"])).props(
                                "flat dense color=primary").classes("btn-sm").tooltip(
                                "放回可下载")

        # 手动扫描表单的暂存：本面板会被『保存自动扫描设置』整块 refresh，而那个表单就在同一面板里。
        # 不暂存的话，用户刚填好的年份/季度会被静默清回默认值——同文件里的另一处注释
        # （"sources 是表单，刷一下用户没保存的编辑就没了"）已经写下过这条规则，但只对定时器执行了。
        _manual_form: dict = {}

        @ui.refreshable
        def sources_panel():
            ui.label("剧场版/OVA 的来源固定为 Mikan 季度浏览页的『剧场版/OVA 桶』——非 RSS 订阅，"
                     "不用像番剧那边配字幕组。识别走 bgm；是不是电影以 Mikan 桶为准（哪怕 bgm 识别成 TV 也留在这）。").classes(
                "text-xs text-gray-400 mb-2")

            # 自动扫描（定期自动抓，无需手动）
            with ui.card().classes("w-full"):
                ui.label("自动扫描").classes("font-bold")
                f = {}
                f["enabled"] = ui.switch("开启自动扫描（后台定期扫『当年』四季的剧场版/OVA）",
                                         value=config.MOVIE_SCAN_ENABLED)
                with ui.row().classes("items-center gap-3 flex-wrap"):
                    f["hours"] = ui.number("扫描间隔（小时）",
                                           value=round(config.MOVIE_SCAN_INTERVAL / 3600, 1),
                                           min=1, format="%g").classes("w-40")
                    # (r39 M3/M8) 范围取自 core 的 SCAN_SETTING_RANGE，与读取、保存时的钳位同一份
                    _blo, _bhi = mov.SCAN_SETTING_RANGE["MOVIE_REFRESH_BACK_YEARS"]
                    f["back"] = ui.number(
                        "往前刷新（年）",
                        value=mov.clamp_scan_setting("MOVIE_REFRESH_BACK_YEARS", config.MOVIE_REFRESH_BACK_YEARS),
                        min=_blo, max=_bhi, step=1, format="%d").classes("w-36").tooltip(
                        f"只按 Mikan 番组重拉种子，不碰 bgm、不改片的资料。0 = 关，最多 {_bhi} 年")
                    _rlo, _rhi = mov.SCAN_SETTING_RANGE["MOVIE_SCAN_RETRY_MIN"]
                    f["retry"] = ui.number(
                        "失败重试（分钟）",
                        value=mov.clamp_scan_setting("MOVIE_SCAN_RETRY_MIN", config.MOVIE_SCAN_RETRY_MIN),
                        min=_rlo, max=_rhi, step=5, format="%d").classes("w-36").tooltip(
                        "当年扫描整轮失败（Mikan 打不开，或 bgm 一部都没问成）时不推进『上次扫描』，"
                        f"按这个间隔起自动重试，每再失败一次翻倍、最长等一个扫描间隔（{_rlo}~{_rhi}）")
                    ui.button("保存", icon="save", on_click=lambda: _save_scan(f)).props("unelevated color=primary")
                last = config.MOVIE_SCAN_LAST
                try:      # 存的是 ISO 原串（2026-10-19T09:18:33），显示成人话
                    last = datetime.fromisoformat(last).strftime("%m-%d %H:%M") if last else "从未"
                except ValueError:
                    pass
                ui.label(f"上次扫描：{last}").classes("text-xs text-gray-400")
                ui.label("剧场版桶更新不频繁，间隔别设太小；改动即时生效，到点自动扫。").classes(
                    "text-xs text-gray-500")
                ui.label("自动扫描时顺带刷新往前 N 年的片的版本（BD 常在首映后半年到一年半才出），"
                         "只入库不下载。").classes("text-xs text-gray-500")

            # 手动立即扫描（可指定年份/季度回填历史）
            with ui.card().classes("w-full"):
                ui.label("手动立即扫描").classes("font-bold")
                # 季度选择同理：默认全选，但被 refresh 掉之前选过的要留住
                sel_seasons = _manual_form.setdefault("seasons", set(SEASON_CN))
                with ui.row().classes("items-stretch gap-3 flex-wrap"):
                    year = ui.number("年份", value=_manual_form.get("year") or datetime.now().year,
                                     format="%d").classes("w-28")
                    year.on("blur", lambda e, y=year: _manual_form.update(year=y.value))
                    with ui.row().classes("items-stretch gap-2"):
                        for _k, _v in SEASON_CN.items():
                            _season_toggle_btn(_k, _v, sel_seasons)
                    # 【走 busy_action】一次全年扫描是几分钟的 Mikan+bgm 串行请求，是全站最长的
                    # 前台操作之一，而它此前【既没有 loading 也没有本地去重】——用户从数据库那几个
                    # 会转圈的按钮学到的"转圈=在跑"，恰好在最需要它的地方失效。
                    # 服务端那把 worker._scan_lock 仍是真正的并发保险（见 _scan 里的说明），
                    # 这里加的是"点下去看得见"。
                    ui.button("立即扫描", icon="travel_explore",
                              on_click=lambda e: busy_action(
                                  e.sender, "movie-scan",
                                  lambda: _scan(year, sel_seasons), fail="扫描失败")).props(
                        "unelevated color=primary")
                ui.label("想补抓往年的剧场版就改年份手动扫；日常交给上面的自动扫描即可。").classes(
                    "text-xs text-gray-500")

        _seen: dict = {}        # {tab: 上次建面板时的签名}

        def refresh_all():
            kpi_panel.refresh()
            overview_panel.refresh()
            stats_panel.refresh()
            inflight_panel.refresh()
            recent_panel.refresh()
            _count_tabs()
            list_panel.refresh()
            fail_panel.refresh()
            reject_panel.refresh()
            sources_panel.refresh()
            for k in ("list", "fail", "reject"):
                if k in _built:
                    _note_sig(k)
            if list_dlg.value:          # 失败清单开着：在里面进详情处理完，清单和计数就地更新（同番剧侧 r39 U12）
                _open_failed()

        async def _qb_sync_now(e):
            """『下载状态』的立刻刷新：主动向 qB 拉一次在下版本的进度，不必等后台轮询（默认间隔可能上千秒）。

            【走 busy_action】(R36 体检 ux-2) 这个按钮被按下的典型时机恰恰是"我觉得 qB 那边不对劲"，
            也就是最可能走满 `_QB_TOTAL_TIMEOUT`（45 秒）的那一次 —— 以前从头到尾没碰过按钮元素，
            按下去就是 45 秒死键。异常也交给 busy_action 兜（fail=同步失败）。
            """
            if not config.QB_ENABLED:
                ui.notify("qB 未启用（去设置页开启『发送种子到 qB』）", type="warning")
                return
            if engine.sync_busy(MovieTorrent):
                # 后台那一轮正在跑。不排队等它：sync 对"qB 里查不到的种子"要连续两轮 miss 才判死，
                # 两轮压在一起会把宽限窗口抹平（见 engine._sync_locks）。这里直接告诉用户"已经在同步了"。
                ui.notify("已有一轮同步在跑，稍等片刻再看", type="info")
                return

            async def _go():
                n = await mov.sync_qb_status(manual=True)
                kpi_panel.refresh()
                overview_panel.refresh()
                inflight_panel.refresh()
                if n is None:
                    ui.notify("没能问到 qB（连不上或超时），本次一行都没改。"
                              "检查设置页的 qB 地址与账号密码，或看日志页。", type="negative")
                else:
                    ui.notify(f"已同步 {n} 个版本的进度" if n else "没有正在下载的版本",
                              type="positive")
            # 先一句 toast 再转圈（核实意见）：这个按钮所在的面板每 30 秒被定时器重建，loading 只活到下一个
            # tick；能盖住整段 45 秒的是 toast —— 与番剧页『刷新资料』的写法一致。
            ui.notify("正在向 qB 拉最新进度…（qB 不通时最长约 45 秒）", type="info")
            await busy_action(e.sender, "qb-sync-movie", _go, fail="同步失败")

        # ---- 标签 ----
        tabs, _set_tab_count = page_tabs(_TABS_DEF)

        def _count_tabs():
            if not db.is_data_down():
                _set_tab_count("fail", len(mov.list_unmatched_movies()))
        _count_tabs()

        def _build_overview():
            """摆法同番剧仪表盘（theme.css 的 .dash）：手机上从上到下，宽屏时状态与统计在右栏。"""
            kpi_panel()
            with ui.element("div").classes("dash"):
                with ui.element("div").classes("dash-side"):
                    overview_panel()
                    inflight_panel()
                    stats_panel()
                with ui.element("div").classes("dash-main"):
                    recent_panel()

        def _build_list():
            """列表 tab：先建一次稳定的搜索行，再建可刷新的面板本体。"""
            def _search(e):
                new = (e.value or "").strip()
                if new == list_page["kw"]:
                    return
                list_page.update(kw=new, n=1, expand=None, shown=0)
                list_panel.refresh()

            def _resort(e):
                list_page.update(sort=e.value, n=1, shown=0)
                list_panel.refresh()
            with ui.row().classes("items-center gap-3 w-full flex-wrap"):
                ui.input(placeholder="搜索片名 / bgm ID", on_change=_search).props("clearable debounce=300").classes(
                    "w-64 min-w-0 max-sm:w-auto max-sm:grow")
                ui.select({"date": "按上映日", "rating": "按评分"}, value="date", label="排序", on_change=_resort).classes(
                    "w-44 max-sm:w-32")
                _match_lbl["el"] = ui.label().classes("text-xs text-gray-500")
            list_panel()

        # 懒加载：首屏只构建当前 tab，切到别的 tab 首次才建（未建过的 .refresh() 是安全 no-op）
        _builders = {
            "overview": _build_overview, "list": _build_list, "fail": fail_panel,
            "reject": reject_panel, "sources": sources_panel,
        }
        _slots: dict = {}
        _built: set = set()

        def _build_tab(key):
            if key in _built or key not in _slots:
                return
            _built.add(key)
            _note_sig(key)
            with _slots[key]:
                _builders[key]()

        start = t if t in _TABS else (
            config.MOVIE_DEFAULT_TAB if config.MOVIE_DEFAULT_TAB in _TABS else "list")
        with ui.tab_panels(tabs, value=start).props("keep-alive transition-prev=fade transition-next=fade transition-duration=120").classes("w-full"):
            for _k in _TABS:
                _slots[_k] = ui.tab_panel(_k)   # 空面板本身作容器，懒建时直接填入（不套内层 div，保持 tab-panel 原生行距）

        # 列表 / 待识别 / 已忽略切回来时比一下签名，数据变了才重建（同番剧页的 _TAB_SIG）。待识别只看有哪几部：
        # 卡片上可能有填了一半的绑定框，别的变化不值得把它冲掉。仪表盘有 30 秒定时器、订阅源是表单，都不在这里
        _TAB_SIG = {"list": (mov.list_signature, list_panel), "reject": (mov.list_signature, reject_panel),
                    "fail": (lambda: frozenset(m.id for m in mov.list_unmatched_movies()), fail_panel)}

        def _note_sig(key):
            if key in _TAB_SIG and not db.is_data_down():
                _seen[key] = _TAB_SIG[key][0]()

        def _on_tab(e):   # 切 tab：写 URL(不重载) + 首次构建该 tab
            ui.run_javascript(f"history.replaceState(null,'','?t='+encodeURIComponent('{e.value}'))")
            already = e.value in _built
            _build_tab(e.value)
            if already and e.value in _TAB_SIG and not db.is_data_down():
                sig, panel = _TAB_SIG[e.value]
                if sig() != _seen.get(e.value):
                    panel.refresh()
                    _note_sig(e.value)
        tabs.on_value_change(_on_tab)
        _build_tab(start)   # 构建首屏 tab

        def _refresh_live():
            """30s 定时器：只刷【当前可见 tab】里会随 qB 实时态变化的那几块。

            此前本页【完全没有定时器】，于是仪表盘上的"qB 实时下载进度"永远静止，
            而那段文案与番剧页逐字相同——用户无从知道其中一个是死的。

            【只刷 overview 这一个 tab】其余 tab 各有理由不能被定时器碰：
              · sources 是表单（订阅源开关/年份/季度），刷一下用户没保存的编辑就没了；
              · list/fail/reject 有分页与展开状态，刷一下会跳回第一页。
            番剧页的同名函数也是这个口径（见 pages/anime.py 的 refresh_timer）。
            """
            if tabs.value != "overview" or "overview" not in _built:
                return
            if db.is_data_down() or not _vis["on"]:   # 停摆时别每 30s 白撞一次库；标签页在后台不刷（r37 #20）
                return
            kpi_panel.refresh()
            overview_panel.refresh()
            stats_panel.refresh()
            inflight_panel.refresh()
            recent_panel.refresh()   # overview tab 的第三块，进度数字同样会变（与番剧页同口径）

        _vis = page_visibility(lambda: _refresh_live())
        ui.timer(30.0, _refresh_live, immediate=False)   # 理由见 pages/anime.py 同一处（R36）
