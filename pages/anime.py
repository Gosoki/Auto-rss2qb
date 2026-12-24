"""主页 `/`：仪表盘（数字卡 / 每日放送 / 新入库 / 运行状态 / 统计）/ 番剧表[按季度] / 待确认 / 待识别 / 已忽略 / 订阅源。

刷新面板定义在 page 函数内部（每个浏览器连接各自一份），避免模块级
单例 refreshable 在多页面/多客户端下互相串。
"""
from collections import Counter
from datetime import date, datetime
from urllib.parse import quote

from nicegui import ui

import db
from db.models import Anime, AnimeTorrent
from core import alerts, anime, engine, schedule
import config
from .anime_detail import (lock_two_numbering, maybe_relocate_anime, render_anime_detail, restore_anime_gated,
                           subscribe_gated)
from .layout import (Favorites, SEVERITY_COLOR, WEEKDAY_CN, bar_list, busy, busy_action, clickable, confirm, cover_box, cover_thumb, cover_title,
                     detail_box, dialog_box, flat_grid, issue_list, order_controls,
                     ep_ranges_text, finished_tip,
                     require_bind_confirm,
                     ep_label,
                     expand_collapse_bar,
                     frame, group_box, group_by_quarter,
                     human_size, live_status, name_of, named, page_tabs, paginate, parse_bgm_id,
                     kpi_row, progress_bar, rating_spec, recent_table, run_row, season_label, section, source_options,
                     status_list,
                     torrent_status_cn, warn_banner, poll_time_text, poll_stale, page_visibility)
from .sources import render_sources
from sources.parse import season_from_name


# 仪表盘提示上『知道了』的气泡：收起来不等于处理了
_ACK_TIP = "先收起来；问题还在，处理完会自己消失"


def _banner_with_ack_tip(text, action) -> None:
    """warn_banner + 给它的『知道了』按钮挂气泡。warn_banner 不返回它建的按钮，只能建完在当前槽位里回头找。"""
    kids = ui.context.slot.children
    n0 = len(kids)
    warn_banner(text, action=action)
    for root in kids[n0:]:
        for el in root.descendants():
            if isinstance(el, ui.button) and el.text == "知道了":
                el.tooltip(_ACK_TIP)


def _kw_hit(a, kw: str) -> bool:
    """番剧表搜索框的匹配判据：大小写不敏感子串，命中中文名/解析名/日文名/bgm ID 任一。

    【为什么四个字段都要看】UI 显示的是 `display_name or title`，但同一部番在别处
    露出的是另外两个：日文名是**下载目录名**（用户从磁盘上看到的就是它），
    bgm ID 是详情页与外站链接上的身份键。只匹配显示名的话，
    "我在硬盘上看到这个目录，回来搜一下是哪部"这个最常见的用法直接搜不到。
    """
    return any(kw in str(v).lower()
               for v in (a.display_name, a.title, a.jp_name, a.bangumi_id) if v)


def _state_rank(a):
    """管理页组内排序：追番中(0) < 待确认(1) < 已拒绝(2)——后两者垫底。"""
    if a.rejected:
        return 2
    return 1 if not a.confirmed else 0


# 『各季度番剧』比例条的三段：(名字, theme.css 里 .dot/.seg 的颜色类)，顺序同 overview()['by_quarter_state']
_Q_PARTS = (("订阅", "on"), ("审核", "warn"), ("忽略", ""))
# 『新入库』里"不用管"的徽标色（备用项 / 已忽略 / 已下齐…）。只在【不是已到手的状态】时才算数，见 _fold_recent。
_NEUTRAL_BADGE = ("blue-grey", "grey", "teal")


def _fold_recent(rows) -> list[dict]:
    """『新入库』表按「番+集」并行：同一集的灰行并进这一集的领头行，彩色行一条不少。

    rows 的每行带两个临时键（返回前去掉）：
      · `_key` —— (anime_id, episode)；未知集/特别篇（集号 < 0）、集号为空、没挂番的为 None，永不并；
      · `_quiet` —— 灰且不是已到手的状态。
    领头行 = 同 _key 里第一条非 _quiet 的，没有就取第一条；其余 _quiet 行并进领头行的 `more`
    （『另 2 个版本：桜都字幕组 备用项 ×2』，带来源）。同一集两条彩色行（已完成 + 失败、两个源各下一份）
    各占一行——不许把红/绿压成灰字。顺序不重排：输出是输入的子序列。

    【_quiet 不能只看徽标色】关了 qB 状态跟踪时，已下的行也是灰色『已下』，只按颜色判会把刚下好的集并掉。
    【只并行、不默认隐藏】这张表是唯一把原始标题和规范番名按时间并排列出来的地方，
    错挂到别的番名下、标着『备用项』的种子要在这里被看见。
    """
    lead: dict = {}
    for i, r in enumerate(rows):
        k = r["_key"]
        if k is not None and (k not in lead or (rows[lead[k]]["_quiet"] and not r["_quiet"])):
            lead[k] = i
    keep, merged = [], {}
    for i, r in enumerate(rows):
        k = r["_key"]
        if k is None or not r["_quiet"] or lead[k] == i:
            keep.append(i)
        else:
            merged.setdefault(lead[k], []).append(r)
    out = []
    for i in keep:
        row = {k: v for k, v in rows[i].items() if k not in ("_key", "_quiet")}
        if i in merged:
            cnt = Counter(f'{m["src"] or ""} {m["status"]}'.strip() for m in merged[i])
            row["more"] = (f"另 {len(merged[i])} 个版本："
                           + "、".join(lb + (f" ×{n}" if n > 1 else "") for lb, n in cnt.items()))
        out.append(row)
    return out


# 本页的 tab：{键: 显示名}。设置页『默认标签页』下拉直接用它，页面侧的合法键集合由它派生——
# 早先两处各记一份（这里一个元组、settings 一个字典），加/改 tab 时漏改一处就静默不一致。
# 图标一并放进来：否则"只留一份"只兑现了【键】，显示名仍要在 ui.tab 里再抄一遍（改了也不报错）。
_TABS_DEF = (("overview", "仪表盘", "dashboard"), ("manage", "番剧表", "movie"),
             ("confirm", "待确认", "help_outline"), ("fail", "待识别", "sync_problem"),
             ("reject", "已忽略", "block"), ("sources", "订阅源", "rss_feed"))
ANIME_TAB_LABELS = {k: name for k, name, _ in _TABS_DEF}   # 设置页『默认标签页』下拉直接用它
_TAB_KEYS = tuple(ANIME_TAB_LABELS)

@ui.page("/")
def anime_page(t: str = ""):
    """t 为当前 tab（写在 URL ?t= 里），这样刷新（整页重载）能回到同一 tab、不跳回番剧表。
    默认空串：顶栏导航进来（无 ?t=）时留给下面按 ANIME_DEFAULT_TAB 决定默认停哪个 tab。"""
    with frame("manage"):  # 本页用 tab + 30s 定时刷新，不往顶栏右侧放自定义动作
        # 番剧表：分页页码 + 一键展开/收起意图（None=按默认）+ 搜索词。
        # 【搜索词必须存在这里、不能只留在输入框控件上】面板是 @ui.refreshable，
        # 翻页/展开/详情弹窗关闭都会整体重建它，控件上的值会跟着没。
        # open：用户手动开合过的折叠块 {季度键: 开/合}。详情弹窗里的操作（确认下载/补齐/忽略…）会整体重建
        # 这几个面板，不记的话重建后一律回到"只开最新一季"——正看着别的季度，一点操作它就被收起来了。
        # 点『全部展开/收起』时清空（expand_collapse_bar），以最后那次全局操作为准。
        # f：状态筛选（见 _FILTERS，空＝全部，"fav"＝只看收藏的）；sort：排序（见 _SORTS）
        # group：分季度、在每一季里排（True），还是不分季度全部排在一起；shown：不分时铺到第几张（见 layout.flat_grid）
        manage_page = {"n": 1, "expand": None, "kw": "", "open": {}, "f": "", "sort": "attn", "group": True}
        confirm_page = {"expand": None, "open": {}}   # 待确认/已忽略也按季度分组、默认只开第一组：同样要一键展开（R36 ux-6）
        # extra：已忽略页最底下那两个折叠块（已删除/已排除的种子）的开合，【不放进 open】——
        # 『全部展开/收起』只管季度，会把 open 整个清掉（r37 #16：顺手把用户展开的那两块也收了）
        reject_page = {"expand": None, "open": {}, "extra": {}}
        favs = Favorites(Anime, on_change=lambda: _fav_changed())

        def _manage_goto(e):
            manage_page["n"] = int(e.value)
            manage_panel.refresh()

        # 搜索框与命中计数【建在 refreshable 之外】(R27 修) —— 它们必须活过 manage_panel 的重建。
        # 第一版把搜索框建在 manage_panel 里面，而 on_change 最后一句就是
        # `manage_panel.refresh()`：refresh 会 container.clear() 把这个输入框一起删掉再新建一个，
        # 于是**每打完一段字停顿 300ms（debounce），焦点和光标就没了** ——
        # 用户搜「葬送」停一下想补「的芙莉莲」，后面一个字都打不进去。
        # 计数文案改成给稳定的 label 赋 .text（同 logs.py 的写法），不参与重建。
        _match_lbl: dict = {}

        def _set_match_count(hit: int, total: int) -> None:
            el = _match_lbl.get("el")
            if el is not None:
                el.text = f"匹配 {hit} / {total} 部" if total else ""

        def _build_manage_tab() -> None:
            """番剧表 tab：先建一次稳定的搜索行，再建可刷新的面板本体。"""
            with ui.row().classes("items-center gap-3 w-full flex-wrap"):
                # 纯前端过滤，不打库：过滤的是 list_all_anime() 本来就要取的那一份。
                # 【为什么贴着表放】它作用的对象是下面这张番剧表，与"全部展开/收起""分页"
                # 是同一组表控件，放到页面顶部会让人以为它管的是整页六个 tab。
                _match_lbl["kw"] = ui.input(placeholder="搜索番名 / bgm ID", value=manage_page["kw"],
                                            on_change=_manage_search).props(
                    "clearable debounce=300").classes(
                    "w-64 max-sm:w-full").mark("anime-search")
                order_controls(manage_page, {k: v[0] for k, v in _SORTS.items()}, "按季度", manage_panel.refresh)
                _match_lbl["el"] = ui.label().classes("text-xs text-gray-500 empty:hidden")
            manage_panel()

        def _manage_search(e):
            # clearable 的叉号把值置成 None，不是空串。
            new = (e.value or "").strip()
            if new == manage_page["kw"]:
                return          # debounce 期间的重复回调：不重建，免得打断正在输入的人
            manage_page["kw"] = new
            # 回第一页：paginate 本身会把越界页码夹回合法范围，所以不重置也不会出空页——
            # 但那样是"夹到结果集的最后一页"，搜完落在最后一页上，人以为没搜到。
            manage_page.update(n=1, shown=0)
            # 【换了搜索词就忘掉上一次的『全部展开/收起』】(r37 #15) 那是对【上一份】列表的意图：
            # 以前点过一次『全部收起』之后再搜，命中的季度照样收着（顶上写着"匹配 1 部"，卡片藏在折叠里）。
            # 搜索期间再点『全部收起』仍然有效 —— 那是对这一份结果的意图。
            manage_page["expand"] = None
            manage_panel.refresh()

        # ---- 刷新（页面局部，闭包内共享）----
        # 仪表盘的 head/charts/tail 是三个独立 refreshable，但用的是同一份 overview() 数据。
        # 各自调一次等于把它算三遍——overview() 要跑 15 条查询 + pending_breakdown，
        # 后者在大库时是整个仪表盘的开销大头（实测 19k 种子：overview 182ms，其中 157ms 是它）。
        # 这里让三者共用【本轮】的一份快照；每轮刷新开头清空，出了本轮不复用（不会读到陈旧值）。
        _ov_snap: dict = {}

        def _overview():
            if "v" not in _ov_snap:
                _ov_snap["v"] = anime.overview()
            return _ov_snap["v"]

        # 【30 秒定时器：数据没变就不重建】(R41 perf-1) 每轮照常取数，和各面板上一次建出来时用的那一份比，
        # 相等就不 refresh —— 生产 20 分钟才采集一轮，绝大多数轮重建出来的和上一轮一字不差，
        # 白白卡事件循环约 80ms、推约 38KB。比的是面板要显示的全部内容（含 qB 进度、"上次采集"这类
        # 随时间变的文案），任何一处变了都照常重建。用户操作之后（refresh_all）不走这道比较，一律重建。
        _live_sig: dict = {}    # {面板: 上一次建出来时用的数据}，面板自己建时写
        _live_snap: dict = {}   # 定时器本轮已经取好的数据，面板重建时直接用、不再取一遍

        def _take(key, fetch):
            data = _live_snap.pop(key) if key in _live_snap else fetch()
            _live_sig[key] = data
            return data

        def _changed(key, data) -> bool:
            if key in _live_sig and _live_sig[key] == data:
                return False
            _live_snap[key] = data
            return True

        def _tail_sig(ov):
            # overview_tail 除了 overview() 之外还读的东西：qB 开关、按此刻算的"上次采集"文案与是否超时
            c = ov["config"]
            return (ov, config.QB_ENABLED, poll_stale(c["poll_last"], c["poll"]),
                    poll_time_text(c["poll_last"]), poll_time_text(c["poll_ok_last"]))

        _acked = {"n": 0}      # 仍成立的已读提示有几条，alerts_panel 算好放这里

        @ui.refreshable
        def overview_head():   # 标签栏下面那排数字卡 5+5（计数，随定时器刷新，无交互态可丢）
            ov = _take("head", _overview)
            k = ov["kpi"]
            ps = ov["pending_split"]
            # 左五张数的是番（部），右五张数的是种子（条）。点开都是就地弹窗，不跳 tab：看完关掉还在仪表盘
            kpi_row([
                ("订阅中", k["tracking"], "", _open_pop("track"), "已确认、正在追的番（单位：部）"),
                # 缺集：按开播日推算应播、库里一条都没见过的集（r37 后续）——点开列出是哪几部
                ("缺集", k["gaps"], "hot", _open_gaps(), "应该播了、库里却一条种子都没有的番（单位：部）"),
                ("待识别", k["fail"], "bad", _open_pop("fail"), "没自动匹配上 bgm 的番，要手动绑定（单位：部）"),
                ("待确认", k["confirm"], "hot", _open_pop("confirm"), "新发现的番，等你点确认才开始下（单位：部）"),
                ("已忽略", k["rejected"], "", _open_pop("reject"), "不追的番，新种子照记但不下（单位：部）"),
            ], [
                ("已交付", k["done"], "ok", None, "已发给 qB 的种子（单位：条，含仍在下载的）"),
                ("未知集", ps["unknown"], "hot", _open_unknown, "集号没解析出来的种子，后台不自动下（单位：条）"),
                ("特别篇", ps["special"], "", _open_special, "特别篇·OVA 等，后台不自动下，要哪条自己点（单位：条）"),
                # 含长期停滞，和点开后的 failed_rows()/弹窗标题『失败 / 异常』一致
                ("失败/异常", ov["status"]["error"] + ov["status"]["stalled"], "bad", _open_failed,
                 "下载出错，或交付后长期没有进展的种子（单位：条）"),
                ("种子数", k["torrents"], "", None, "库里全部种子，各状态之和（单位：条）"),
            ])
            # ── qB 未启用提醒 ──
            if not ov["config"]["qb"]:
                warn_banner("qB 未启用：只采集元数据、不实际下载（设置页开启『发送种子到 qB』后生效）")

        # ── 每日放送 ──（数据与口径见 core/schedule.py）
        _day: dict = {"i": None}       # 看的是周几；None＝今天（过了零点自动跟着走）

        @ui.refreshable
        def schedule_panel():
            wk = _take("sched", schedule.week_schedule)
            cur = wk["today"] if _day["i"] is None else _day["i"]
            days = wk["days"]
            came = [sum(1 for x in d["items"] if x["state"] not in (schedule.UPCOMING, schedule.LATE)) for d in days]
            total = sum(len(d["items"]) for d in days)
            with section("每日放送", f"本周 {total} 部，已到 {sum(came)} 部" if total else "", extra="o2"):
                def _pick(i):
                    def h():
                        _day["i"] = None if i == wk["today"] else i
                        schedule_panel.refresh()
                    return h
                with ui.element("div").classes("days"):
                    for i, d in enumerate(days):
                        n = len(d["items"])
                        with clickable(ui.element("div").classes("day" + (" is-on" if i == cur else "")), _pick(i)):
                            ui.label("今天" if i == wk["today"] else WEEKDAY_CN[i]).classes(
                                "text-sm" + (" font-bold" if i == cur else ""))
                            # 过去和今天写"到了几部/共几部"，后面几天还没播，只写共几部
                            ui.label(f"{came[i]}/{n}" if i <= wk["today"] and n else f"{n}").classes(
                                "text-xs num " + ("text-gray-400" if n else "text-gray-500"))
                items = days[cur]["items"]
                if not items:
                    ui.label("这一天没有在追的番更新" if total else "还没有能排进来的番（追的番有了种子之后，这里按每集实际到的时间排）").classes(
                        "text-gray-500 text-sm py-2")
                    return
                with ui.element("div").classes("air"):
                    for x in items:
                        _air_item(x)

        _AIR_TEXT = {schedule.DONE: ("已下", "green"), schedule.DOWNLOADING: ("下载中", "blue"),
                     schedule.WAITING: ("已发布·待下", "orange"), schedule.LATE: ("还没到", "orange"),
                     schedule.UPCOMING: ("待更新", "blue-grey")}

        def _air_item(x):
            """放送表的一部番：小封面 + 番名 + 集号与状态 + 时刻。"""
            text, color = _AIR_TEXT[x["state"]]
            if x["state"] == schedule.DOWNLOADING:
                text += f" {(x['progress'] or 0) * 100:.0f}%"
            nxt = x["state"] in (schedule.UPCOMING, schedule.LATE)
            with clickable(ui.element("div").classes("air-i" + (" is-next" if x["state"] == schedule.UPCOMING else "")),
                           lambda aid=x["anime_id"]: open_detail(aid)):
                thumb = cover_thumb(x["cover"])
                if thumb:
                    im = ui.element("img")
                    im.props["src"], im.props["loading"], im.props["alt"] = thumb, "lazy", ""
                else:
                    ui.element("div").classes("noimg")
                with ui.column().classes("gap-1 min-w-0"):
                    ui.label(x["name"]).classes("t")
                    with ui.row().classes("items-center gap-x-2 gap-y-1"):
                        ui.badge(f"第{x['episode']}集 {text}").props(f"color={color}")
                        ui.label(("约 " if nxt else "") + x["at"].strftime("%H:%M")
                                 + (" · 最终集" if x["last"] else "")).classes("text-xs text-gray-400 num")

        @ui.refreshable
        def alerts_panel():
            # ── 『只报不改』的巡检发现 ──
            # 判据在 core/anime 的各个 suspect_*，身份/事实指纹、文案、已读过滤在 core/alerts。
            # 【文案为什么不在这里】它要被用在三个地方：这条横幅、『已读的提示』列表里的存档、
            # 以及巡检推送。留在页面里的话另外两处就得各抄一遍（第①号缺陷形状）。
            # dup/mva/wrb 三类各自"为什么只报不改"的长说明写在 core/anime 对应 suspect_* 的 docstring 里。
            # 【单独一个面板、不跟 30 秒定时器】(r37 #21) 它占仪表盘每轮一半的数据量（约 0.9 MB），
            # 而这些发现只在入库/绑定之后才会变：只在建页、用户操作（refresh_all）、点『知道了』时刷。
            _al = alerts.view()
            # 『超期忽略但还在更新』一部番一条发现，但横幅合成一条（真库一下子有 10 部，各占一条会把仪表盘淹掉）；
            # 『知道了』一次把这几条都标成已读，以后只有新冒出来的番才会再提示。
            _ign = [f for f in _al["live"] if f["kind"] == "ign"]
            if _ign:
                _odd = [f for f in _ign if f.get("impossible")]
                _plain = [f for f in _ign if not f.get("impossible")]
                _txt = ""
                if _plain:
                    _txt += (f"{len(_plain)} 部番开播早于『开始使用日』被自动判了超期忽略，但最近 {config.ANIME_IGNORED_AIRING_DAYS} 天还在收新集："
                             + "、".join(f["text"].split("』")[0] + "』" for f in _plain)
                             + "。要追就点『恢复订阅』（已经出的集会一起补下）。")
                for f in _odd:
                    _txt += f["text"]
                # 『恢复订阅』就地给：以前叫人去『已忽略』页自己找。多部时按钮上写番名（最多三个，其余去『已忽略』页）
                _acts = [("恢复订阅" + (f"『{_f['text'].split('』')[0].lstrip('『')[:8]}』" if len(_ign) > 1 else ""),
                          "undo", _restore(_f["anime_id"])) for _f in _plain[:3] if _f.get("anime_id")]
                _banner_with_ack_tip(_txt, _acts + [("知道了", "inbox", _ack_alerts(_ign))])
            # 『两套集号同时在下』：生产上一次就命中 5 部，每部一整条长横幅会把仪表盘（手机上尤其）淹掉。
            # 两部以上时合成一张卡：说明只在卡头讲一次，每部番一行短句 + 自己的按钮；已读仍按条记。
            _two = [f for f in _al["live"] if f["kind"] == "two"]
            if len(_two) >= 2:
                warn_banner(f"{len(_two)} 部番两套集号同时在下：一个组用全系列编号、一个组用季内编号，"
                            "同一集各下了一份到同一个目录。锁定其中一个组，以后每集就只下一份；已经下了的不动。",
                            action=("全部知道了", "inbox", _ack_alerts(_two)))
                with ui.column().classes("w-full gap-1 pl-8 -mt-1"):
                    for _a in _two:
                        with ui.row().classes("w-full items-center gap-x-2 gap-y-1 flex-wrap"):
                            ui.label(_a["brief"]).classes("text-sm min-w-0 grow")
                            _i = _a["open"][0]
                            _lk = _a["lock"]
                            with ui.row().classes("gap-1 shrink-0 flex-wrap"):
                                ui.button("详情", icon="info", on_click=lambda i=_i: open_detail(i)).props(
                                    "flat dense").classes("btn-sm")
                                for j, src in enumerate(_lk):
                                    ui.button(f"只下 {src}", icon="lock",
                                              on_click=_lock_two(_i, src, _lk[1 - j])).props(
                                        "flat dense").classes("btn-sm")
                                named(ui.button(icon="inbox", on_click=_ack_alert(_a)), "知道了").props(
                                    "flat dense").classes("btn-sm").tooltip("知道了：" + _ACK_TIP)
            for _a in _al["live"]:
                if _a["kind"] == "ign" or (_a["kind"] == "two" and len(_two) >= 2):
                    continue
                _pre = ""
                if _a["revived"]:
                    _chg = "；".join(f"{k} {o} → {n}" for k, o, n in _a["revived"]["changed"])
                    _pre = (f"【你在 {_a['revived']['at'].strftime('%m-%d %H:%M')} 标过已读，"
                            f"之后：{_chg}】")
                # 横幅叫人"去详情页核对 / 到番剧表打开这一条"：就地给入口（详情是本页的弹窗，不离站，
                # 所以图标不用 open_in_new）。打开详情不算已读；在详情里处理完关掉，refresh_all 会连横幅一起刷。
                # dup 有两条要核对，按钮上写 #id，与正文里的 (#a…) (#b…) 对得上。
                _ids = _a.get("open") or []
                _acts = [("打开详情" if len(_ids) == 1 else f"打开 #{i}", "info",
                          lambda i=i: open_detail(i)) for i in _ids]
                # 两套集号同时在下（U1-1）：两个组各给一个『只下 X』，锁哪个由人挑（确认框里说后果）
                _lk = _a.get("lock") or []
                _acts += [(f"只下 {src}", "lock", _lock_two(_ids[0], src, _lk[1 - j]))
                          for j, src in enumerate(_lk)]
                if _a["kind"] == "mix":
                    _acts.insert(0, ("拆出去", "call_split", _split_mix(_a)))
                # 长说明（rer 约 270 字、mva 约 190 字）在手机上占十几行：横幅只放短句，完整说明折起来。
                # two 只有一部时也走这里，但它的 brief 是给合并卡片里的行用的、不带处置说明，所以不用它
                _brief = _a.get("brief") if _a["kind"] in ("rer", "mva") else None
                _banner_with_ack_tip(_pre + (_brief or _a["text"]), _acts + [("知道了", "inbox", _ack_alert(_a))])
                if _a["kind"] == "mva":
                    # 两边各留一条的两种处置（D9：只忽略、不删文件，两边可能共用同一个种子）。手机上各占一行全宽
                    with ui.row().classes("w-full gap-2 pl-8 -mt-1 flex-col sm:flex-row"):
                        ui.button("留番剧，忽略剧场版", icon="movie", on_click=_mva_keep(_a, "anime")).props(
                            "flat dense").classes("btn-sm w-full sm:w-auto")
                        ui.button("留剧场版，忽略番剧", icon="tv_off", on_click=_mva_keep(_a, "movie")).props(
                            "flat dense").classes("btn-sm w-full sm:w-auto")
                if _brief:   # 放在 mva 两个按钮之后：短句说的是"用下面两个按钮"
                    # 左边一条横幅同色（amber-400）的竖线 + 下边距：看得出它挂在上面那条横幅下，不和下一条横幅粘在一起
                    with ui.expansion("完整说明").classes(
                            "self-stretch ml-8 -mt-1 mb-2 text-sm text-gray-400").style(
                            "border-left:2px solid rgba(251,191,36,.45)"):
                        ui.label(_a["text"]).classes("text-sm whitespace-pre-line")

            # 【首屏只数仍成立的】已不成立的已读记录不需要任何动作，常年挂在首屏只是噪音；
            # 但也不自动删（理由见 core/alerts.drop_gone：ign/rer 这类发现会消失又回来，留着的记录挡住横幅复活）。
            # 一条仍成立的都没有时入口不出；全部记录仍在对话框里（那时没有可取消的已读）。
            n = sum(1 for r in _al["acked"] if r["state"] == "fresh")
            if n != _acked["n"]:
                _acked["n"] = n
                overview_tail.refresh()       # 入口是『运行状态』里的一行（首次构建时它还没建，refresh 是空操作）

        @ui.refreshable
        def charts_panel():   # 源组与统计单独一个 refreshable：不跟 30s 定时器，滚动位置不会被打断
            ov = _overview()
            # ── 订阅源组 ──（只在源组增删改后才变，跟图表一样不必 30 秒一刷）
            with section("订阅源组", extra="o6"), ui.row().classes("gap-2 flex-wrap"):
                for name, site, policy, priority, enabled in ov["groups"]:
                    pol = "自动下载" if policy == "auto" else "人工审核"
                    tail = "" if enabled else " · 停用"
                    # outline：实心蓝是状态徽标和主按钮的颜色，源组是配置、不是状态也不可点；
                    # 人工审核组（会让新番先进待确认）用琥珀描边区分
                    ui.badge(f"{name} · {site} · {pol} · P{priority}{tail}").props(
                        "outline color=" + ("grey" if not enabled else "amber" if policy != "auto" else "blue-grey"))
            # ── 各季度番剧 ──
            bqs = ov["by_quarter_state"]
            with section(f"各季度番剧 · {len(bqs)} 季", extra="o6"):
                with ui.row().classes("items-center gap-3 flex-wrap"):
                    for _lab, _c in _Q_PARTS:
                        with ui.row().classes("items-center gap-1 text-xs text-gray-400"):
                            ui.element("div").classes(f"dot {_c}")
                            ui.label(_lab)
                with ui.column().classes("w-full gap-1").style("max-height:264px;overflow-y:auto"):
                    if not bqs:
                        ui.label("—").classes("text-gray-500 text-sm")
                    for q, *vals in bqs:                 # vals 与 _Q_PARTS 同序：订阅 / 审核 / 忽略
                        total = sum(vals)
                        _ql = engine.quarter_label(q)   # 同值算一次，label 与 tooltip 复用
                        with ui.row().classes("items-center gap-3 w-full text-sm min-w-0 no-wrap"):
                            ui.label(_ql).classes("w-14 shrink-0 truncate num").tooltip(_ql)
                            # 满宽 100% 的比例条，按订阅/审核/忽略切三段（0 段跳过）
                            with ui.element("div").classes("grow rounded overflow-hidden flex min-w-0").style("height:10px"):
                                for _val, (_n, _c) in zip(vals, _Q_PARTS):
                                    if _val and total:
                                        ui.element("div").classes(f"seg {_c}").style(
                                            f"width:{_val / total * 100:.1f}%").tooltip(f"{_n} {_val}")
                            ui.label(f"{total} 部").classes("shrink-0 text-gray-400 text-right text-xs num").style("min-width:2.75rem")
            # ── 种子来源 ──
            with section(f"种子来源 · {len(ov['by_source'])} 个源", extra="o6"):
                if not ov["by_source"]:
                    ui.label("—").classes("text-gray-500 text-sm")
                with ui.column().classes("w-full").style("max-height:300px;overflow-y:auto"):
                    bar_list(ov["by_source"])

        @ui.refreshable
        def overview_tail():   # 运行状态：采集 / qB / 待下 / 资料。随定时器刷新，qB 进度要 30s 更新
            ov = _overview()
            _live_sig["tail"] = _tail_sig(ov)
            ps, q, c = ov["pending_split"], ov["qb"], ov["config"]
            enr, tot = ov["enriched"]
            _qb_on = c["qb"]
            _failed = c["poll_failed"]
            _stale = poll_stale(c["poll_last"], c["poll"])
            with section("运行状态", extra="o3"), ui.element("div").classes("run"):
                # 【采集】说"实际发生过什么"而不是照抄配置 (R36 体检 ux-5)：6 条 feed 全 403 时要和正常时长得不一样。
                # 读的是 poll_once 每轮末写的运行时键，只有最近一轮，历史在日志里
                if not c["poll_last"]:
                    _tip = "还没跑完过一轮采集"
                else:
                    _tip = f"上一轮采集结束于 {c['poll_last']}" + ("（全部源抓取成功）" if not _failed else "")
                    if c["poll_ok_last"] and c["poll_ok_last"] != c["poll_last"]:
                        _tip += f"；上次至少一个源抓到：{poll_time_text(c['poll_ok_last'])}"
                    if _failed:
                        _tip += "；这些源没抓到：" + "、".join(_failed) + " —— 原因看日志页的『抓取失败』行"
                    if _stale:
                        _tip += (f"。已经超过两个轮询间隔（{c['poll']}s）没有完成新的一轮 —— "
                                 "采集关着、业务库停摆、上一轮被维护打断都会这样")
                run_row("bad" if _stale and c["poll_on"] else "warn" if _failed or not c["poll_on"] else "ok",
                         "采集", ("" if c["poll_on"] else "已暂停 · ") + f"上次采集 {poll_time_text(c['poll_last'])}"
                         + (f" · {len(_failed)} 个源抓取失败" if _failed else
                            f" · 每 {max(1, round(c['poll'] / 60))} 分钟" if c["poll_on"] else ""),
                         _tip + f"。一集首次发现后等 {c['grace']} 分钟再下，给更高优先级的源补齐（设置页可改）")
                # 【qB】未启用也照常显示：qb_summary 只查库、不打 qB 接口，此时列的是最后已知进度，只把手动同步按钮禁掉
                run_row("" if not _qb_on else "on" if q["downloading"] else "ok", "qB",
                         ("" if _qb_on else "未启用 · ")
                         + (f"↓ {human_size(q['dlspeed'])}/s · 下载中 {q['downloading']}" if q["dlspeed"] else
                            f"下载中 {q['downloading']}" if q["downloading"] else f"空闲 · 已完成 {q['completed']}"),
                         f"已完成 {q['completed']} 条＝qB 报告进度已满的（真正下完的）；正在跟踪 {q['tracked']} 条，"
                         f"平均完成度 {q['avg_progress'] * 100:.0f}%",
                         ("立刻刷新", "sync", _qb_sync_now, _qb_on,
                          "立即向 qB 拉一次最新进度（不必等后台轮询）" if _qb_on else "qB 未启用，去设置页开启后可同步"))
                run_row("on" if ps["will"] else "ok", "待下", f"将下载 {ps['will']}" if ps["will"] else "没有排队的",
                         "已确认番·本集首选，会自动下（特别篇/未知集不在其列，需手动下）",
                         ("补下全部", "download", _download_all, config.QB_ENABLED,
                          "订阅中所有待下集立即下，不等缓冲窗口" if config.QB_ENABLED else "qB 未启用，去设置页开启后可下载"))
                # 数字卡里没有它：『缺集』数的是一条种子都没有的番，这里是有种子、但被锁定源 / 版本关键词挡着
                if ps.get("locked"):
                    run_row("warn", "锁源", f"缺集 {ps['locked']}，等锁定的组",
                             "番锁了下载源（或设了版本关键词），锁定的组还没跟上，这些集一份都没下（单位：条种子）",
                             ("看看", "search", _open_locked, True, "列出是哪几部、哪几集"))
                # 【范围选择是 page 级的 reident_dlg，不是挂在按钮上的 ui.menu】(r39 U15) 本面板每 30 秒被定时器
                # 重建：菜单开着时会被收掉；更糟的是菜单项就是长操作的处理器槽位，几分钟后跑完时槽位早被回收，
                # 完成/失败提示都发不出来。
                run_row("ok" if enr == tot else "warn", "资料", f"已识别 {enr}/{tot}", "已匹配到 bgm 的番 / 全部",
                         ("刷新资料", "sync", reident_dlg.open, True,
                          "按 bgm 重新拉封面/评分/总集数/放送日等元数据。"
                          "【已经绑好的番只刷资料、不会改绑定】——批量重新匹配在真库上实测"
                          "错误率 4.3%，而已有绑定的正确率是 98%。"
                          "要改某一部的绑定去它的详情页，那里有绑定回显。"))
                if _acked["n"]:
                    run_row("", "提示", f"已读 {_acked['n']} 条", "点过『知道了』、但说的事现在仍成立的提示",
                             ("看看", "inbox", _open_acked, True, "翻看已读的提示，也能取消已读让它回到页面上"))

        @ui.refreshable
        def status_panel():    # 种子明细：每条种子现在算哪一类。随定时器刷新
            ov = _overview()
            k = ov["kpi"]
            ps = ov["pending_split"]
            # 待下拆 将下载/备用/已忽略番/锁源缺集/待确认/已下齐·停订/未知集/特别篇；失败、种子总数一并列出
            chips = [
                # sent = 已发给 qB（含仍在下的）；真正下完的数在下方 qB 实时区的『已完成』
                ("已交付", ov["status"]["sent"], "green",
                 "已发送给 qB 的种子数（含仍在下载的）。真正下完的看『运行状态』里的『已完成』"),
                ("将下载", ps["will"], "blue", "已确认番·本集首选，会自动下（特别篇/未知集不在其列，需手动下）"),
                ("备用项", ps["backup"], "blue-grey", "同集已有『将下载/已下』的更优版本，或该集已人工删除，或标了『不属于本季』，不会自动下"),
                # 已忽略的番（或已删掉的番）留下的待下（R41）：以前算在『备用项』里，而那张卡的说法对它们不成立
                *([("已忽略番", ps["ignored"], "blue-grey",
                    "番已被忽略（或已从番剧表删掉）留下的待下种子，不会自动下。要追就去『已忽略』页点『恢复订阅』")]
                  if ps.get("ignored") else []),
                # 被锁定源挡住、这一集一份都没有的（r37 #2）：以前混在『备用项』里，说法正好相反
                *([("锁源缺集", ps["locked"], "orange",
                    "番锁了下载源，这些是别的组发的、锁定源还没跟上的集——这一集一份都没下。"
                    "或被版本关键词挡住：有种子、但没有一条命中你设的『版本』（去详情页看是不是字幕组改了标签写法）。"
                    "点开看是哪几部，去详情页『只补这几集』或把下载源改回按优先级", _open_locked)]
                  if ps.get("locked") else []),
                ("待确认种子", ps["unconfirmed"], "orange", "番还没确认，去『待确认』页点确认才会下"),
                *([("已下齐·停订", ps["finished"], "teal",
                    "番已按 bgm 总集数下齐、且设置里开了『下齐后停止自动下新集』，所以这些不会自动下。"
                    "若那部番其实还没完（bgm 的总集数少记了），去详情页点『继续订阅』")]
                  if ps.get("finished") else []),
                ("未知集", ps["unknown"], "purple",
                 "集号没解析出来的（批量打包/命名怪）：后台不自动下。点开看是哪几条，"
                 "去详情页点『第?集』补集号、设为特别篇，或排除", _open_unknown),
                # 特别篇只作提示、不是待办：它们本来就不该自动下，堆着也不用管，所以只在非零时露出、用中性色
                *([("特别篇", ps["special"], "blue-grey",
                    "特别篇·OVA，以及剧场版/WEB 等单部作品：后台不自动下，不用处理。"
                    "点开看是哪几条，要哪条就到详情页对准它点『下载』", _open_special)]
                  if ps.get("special") else []),
                ("跳过数", ov["status"]["skipped"], "blue-grey",
                 "同集已有别版在下/已下被去重，或忽略番的积压；换源兜底时可能被复活"),
                ("失败数", ov["status"]["error"], "red", "下载出错的种子"),
            ]
            # 少见状态只在非零时露出：保证各 chip 之和 == 种子数（否则『各状态之和』就是句假话），
            # 又不让全新库挂一排 0。库态『下载中』恒≈0（交付即置 sent），同理只在非零时显示。
            for _lb, _key, _cl, _tip in (
                ("下载中", "downloading", "blue", "已挑中正在交付给 qB 的瞬时态（通常一闪而过）"),
                ("停滞", "stalled", "deep-orange", "已交付但长期零推进，脱离轮询、等人工处理"),
                ("已删除", "deleted", "grey",
                 "人工删过的种子。删的若是那一集仅剩的一份，后台不再自动下这一集的其它版本；"
                 "只删了重复份的，同集照常补"),
                ("已排除", "excluded", "grey", "人工排除的种子（不再参与自动下载）"),
            ):
                if ov["status"].get(_key):
                    chips.append((_lb, ov["status"][_key], _cl, _tip))
            chips.append(("种子数", k["torrents"], "grey", "全部种子数（各状态之和）"))
            with section("种子明细", "各状态之和＝种子数", extra="o7"):
                status_list(chips)

        @ui.refreshable
        def confirm_panel():
            pend = anime.pending_confirm()
            _seen["confirm"] = _sig("confirm", pend)   # 切回本 tab 时据此判断要不要重建（见 _TAB_SIG）
            if not pend:
                ui.label("没有待确认的番。（『人工审核』策略的源组发现的番、补齐入库了新种子的番会出现在这里）").classes("text-gray-500 p-4")
                return
            smap = anime.source_map()   # 批量取来源，避免逐番查的 N+1
            ready = anime.pending_episode_counts([a.id for a in pend])
            expand_collapse_bar(confirm_page, confirm_panel.refresh)
            exp = confirm_page["expand"]   # None=只开第一组；True/False=一键全展开/收起

            def _cards(items):
                # 收着的季度点开时才建卡片，这期间可能在番剧表里点过收藏，而本面板不为它重建（会冲掉选了一半的下载源）：
                # 心形按此刻的画，不按建面板时取的那份
                marked = engine.favorite_ids(Anime)
                for a in items:
                    a.favorite = a.id in marked
                    _confirm_card(a, smap.get(a.id, []), ready)
            for i, (q, items) in enumerate(group_by_quarter(pend)):
                _quarter_group(q, confirm_page["open"].get(q, i == 0 if exp is None else exp),
                               lambda qi=items: _cards(qi),
                               lambda v, q=q: confirm_page["open"].__setitem__(q, v), count=len(items))

        def _quarter_group(q, opened, build, remember, *, count, stats=()):
            """一个季度折叠块，里面是封面卡片网格。番剧表/待确认/已忽略三个 tab 与弹窗（_render_pop）共用。
            标题行：季名 + 部数 + stats（[(文案, 颜色类), ...]，番剧表给这一季的订阅中/缺集/待确认…）。
            · 懒建：收着的季度先不建卡片，第一次展开时才建（build() 在网格里建卡片）；
            · remember(开/合)：用户手动开合时调用，面板重建后照此恢复（不想记就传个空函数）。"""
            box = group_box(engine.quarter_label(q), count, opened, stats)
            built = {"v": False}

            def fill():
                if built["v"]:
                    return
                built["v"] = True
                with box, ui.element("div").classes("cover-grid"):
                    build()

            def toggle(e):
                remember(e.value)
                if e.value:
                    fill()

            if opened:
                fill()
            box.on_value_change(toggle)
            return box

        def _confirm_card(a, srcs, ready):
            # 待确认一张卡：封面/番名点开详情，下面是操作区。整张卡【不】可点——里面有下拉框和按钮，
            # 点它们会冒泡成"打开详情"。操作区用 mt-auto 压到卡底，同一行的卡按钮对齐。
            with ui.card().tight().classes("cover-card w-full"):
                _card_cover(a, status=("待确认", "orange", None), sources=srcs).classes(
                    "cursor-pointer").on("click", lambda aid=a.id: open_detail(aid))
                with ui.column().classes("px-3 py-2 gap-1.5 w-full grow"):
                    clickable(_card_title(a).classes("cursor-pointer"), lambda aid=a.id: open_detail(aid))
                    # 点不点确认要看的：什么时候开播、一共几集、现在就能下几集
                    ui.label(" · ".join(x for x in (
                        f"{a.air_date[5:] if (a.air_date or '')[:4] == str(datetime.now().year) else a.air_date} 开播" if a.air_date else "",
                        f"共 {a.total_episodes} 集" if a.total_episodes else "",
                        f"{ready.get(a.id, 0)} 集可下") if x)).classes("text-xs text-gray-400 num")
                    if a.confirm_reason != "review":     # 『人工审核源发现』是常态，不占一行；别的原因（补齐、绑定打回来的）要写
                        _rs, _rd = anime.confirm_reason_text(a.confirm_reason)
                        ui.label("原因: " + _rs).classes("text-xs text-gray-400").tooltip(_rd)
                    # 来源组是点不点确认的关键信息（人工审核的后备源什么组都可能进来），不截断：
                    # 『喵萌奶茶屋&LoliHouse』截掉后半就没意义了；多源时自然折行，操作区靠 mt-auto 仍压在卡底
                    ui.label("来源: " + (" · ".join(srcs) or "—")).classes("text-xs text-gray-400")
                    with ui.column().classes("w-full gap-2 mt-auto pt-1"):
                        # 预填当前锁定源：这个番可能是【补齐/绑定 bgm 打回来的】、本来就设过锁，
                        # 下拉恒空会让用户点一下『确认下载』就把锁静默解掉（选中值会被写回）。
                        # 与详情页那个【同一个控件】对齐：同样的 source_options、同样绑 pref_source。
                        # 卡片窄，空选项只写"按优先级"（全写会截成"下载源：按优…"），完整含义放悬停里说
                        sel = ui.select(source_options(srcs, "按优先级"),
                                        value=(a.pref_source or "")).classes("w-full")
                        sel.tooltip("下载源：不选＝按优先级、多源兜底；选一个组＝锁定只下这个组")
                        with ui.row().classes("w-full gap-2 items-center"):
                            ui.button("确认下载", on_click=_approve(a.id, sel)).props(
                                "unelevated color=primary").classes("grow")
                            ui.button("忽略", on_click=_reject(a.id)).props("flat color=grey").classes("max-sm:grow")

        @ui.refreshable
        def reject_panel():
            _seen["reject"] = _sig("reject", anime.list_signature())
            rej = anime.list_rejected_anime()
            dels = anime.deleted_torrent_rows()      # 已删除种子（本页最底折叠①）
            excls = anime.excluded_torrent_rows()    # 已排除种子（本页最底折叠②）
            if not rej and not dels and not excls:
                ui.label("没有已忽略的番。（待确认/详情页点『忽略』会进这里，可随时恢复）").classes("text-gray-500 p-4")
                return
            smap = anime.source_map()   # 批量取来源，避免逐番 N+1
            dlmap = anime.downloaded_counts([a.id for a in rej])   # 同上：可删文件数也一次取齐
            sw = anime.single_work_ids() if dels or excls else set()   # 集号标 SP 用（单部作品的 -2）
            expand_collapse_bar(reject_page, reject_panel.refresh)
            exp = reject_page["expand"]
            for i, (q, items) in enumerate(group_by_quarter(rej)):
                _quarter_group(q, reject_page["open"].get(q, i == 0 if exp is None else exp),
                               lambda qi=items: [_reject_card(a, smap.get(a.id, []), dlmap.get(a.id, 0))
                                                 for a in qi],
                               lambda v, q=q: reject_page["open"].__setitem__(q, v), count=len(items))

            # 已删除的种子：本页最底的独立折叠，可『重新下载』找回（deleted 是终态、不会自动重下）
            if dels:
                with ui.expansion(f"已删除的种子（{len(dels)}）", icon="delete_outline",
                                  value=reject_page["extra"].get("__deleted", False)).classes(
                        "w-full mt-2").on_value_change(
                        lambda e: reject_page["extra"].__setitem__("__deleted", e.value)):
                    ui.label("你手动删掉文件的种子（终态，不会自动重下）。需要就点『重新下载』找回。").classes(
                        "text-xs text-gray-500 p-1")
                    for d in dels:
                        with ui.row().classes("items-center gap-3 w-full text-sm py-1").style(
                                "border-bottom:1px solid rgba(255,255,255,.06)"):
                            ui.label(d["name"]).classes(
                                "shrink-0 cursor-pointer text-blue-400 hover:underline").on(
                                "click", lambda aid=d["anime_id"]: open_detail(aid))
                            ui.label(ep_label(d["episode"], d["anime_id"] in sw)).classes("shrink-0 text-gray-400")
                            ui.label(d["raw"]).classes("text-gray-500 text-xs break-all min-w-0 grow")
                            _rb = ui.button("重新下载", icon="download",
                                            on_click=_redownload(d["id"])).props(
                                "flat dense color=primary").classes("btn-sm")
                            _rb.set_enabled(config.QB_ENABLED)
                            _rb.tooltip("强制重新下这条到原目录（找回删掉的文件）" if config.QB_ENABLED
                                        else "qB 未启用，去设置页开启后可下载")

            # 已排除的种子：独立折叠，可『恢复』放回待下（excluded 是主动从待下排除的终态）
            if excls:
                with ui.expansion(f"已排除的种子（{len(excls)}）", icon="block",
                                  value=reject_page["extra"].get("__excluded", False)).classes(
                        "w-full mt-2").on_value_change(
                        lambda e: reject_page["extra"].__setitem__("__excluded", e.value)):
                    ui.label("你从待下里主动排除的种子（不自动下、RSS 再遇到也不重收）。点『恢复』放回待下。").classes(
                        "text-xs text-gray-500 p-1")
                    for x in excls:
                        with ui.row().classes("items-center gap-3 w-full text-sm py-1").style(
                                "border-bottom:1px solid rgba(255,255,255,.06)"):
                            ui.label(x["name"]).classes(
                                "shrink-0 cursor-pointer text-blue-400 hover:underline").on(
                                "click", lambda aid=x["anime_id"]: open_detail(aid))
                            ui.label(ep_label(x["episode"], x["anime_id"] in sw)).classes("shrink-0 text-gray-400")
                            ui.label(x["raw"]).classes("text-gray-500 text-xs break-all min-w-0 grow")
                            ui.button("恢复", icon="undo", on_click=_unexclude(x["id"])).props(
                                "flat dense color=primary").classes("btn-sm").tooltip(
                                "放回待下，重新参与下载/去重")

        def _reject_card(a, srcs, nf):
            # 已忽略一张卡：同待确认，封面/番名点开详情、操作区压到卡底。封面不置灰——这一页全是已忽略，灰了反而看不清。
            with ui.card().tight().classes("cover-card w-full"):
                # 与详情页同一套词：超期忽略(rejected 且 confirmed=False，按开始使用日自动判) / 已忽略(人工)
                status = (("超期忽略", "grey", "开播早于『开始使用日』，自动判的忽略。"
                                             "改开始使用日或点『恢复订阅』都能放回来")
                          if not a.confirmed else ("已忽略", "grey", None))
                _card_cover(a, status=status, sources=srcs).classes(
                    "cursor-pointer").on("click", lambda aid=a.id: open_detail(aid))
                with ui.column().classes("px-3 py-2 gap-1.5 w-full grow"):
                    clickable(_card_title(a).classes("cursor-pointer"), lambda aid=a.id: open_detail(aid))
                    with ui.row().classes("w-full gap-2 items-center no-wrap mt-auto pt-1"):
                        ui.button("恢复订阅", icon="undo", on_click=_restore(a.id)).props(
                            "unelevated color=primary").classes("grow")
                        if nf:  # 只有确实下过文件才给『删除文件』；卡片窄，只留图标，说明放 tooltip
                            named(ui.button(icon="delete_forever",
                                            on_click=_del_files(a.id, name_of(a), nf)), "删除已下的文件").props(
                                "flat color=negative").tooltip(
                                f"删除已下的 {nf} 个文件：连同 qB 里的硬盘文件一起删（不可撤销）")

        @ui.refreshable
        def fail_panel():
            items = anime.list_unmatched_anime()
            _seen["fail"] = _sig("fail", items)        # 同 confirm_panel
            if not items:
                ui.label("没有待识别的番。（bgm 没自动匹配上的番会出现在这里，可重试或手动绑定）").classes(
                    "text-gray-500 p-4")
                return
            ui.label("这些番没自动匹配到 bgm：缺规范名 / 日语文件夹名 / 季度。"
                     "可『重试识别』，或粘贴 bgm 链接/ID『绑定』，实在没有就『忽略』。").classes(
                "text-xs text-gray-400 p-2")
            smap = anime.source_map()   # 批量取来源，避免逐番 N+1
            for a in items:
                _fail_card(a, smap.get(a.id, []))

        def _fail_card(a, srcs):
            """待识别一张卡（整行宽）：『待识别』tab 与 KPI 弹窗共用。"""
            with ui.card().classes("w-full"):
                with ui.row().classes("items-center gap-3 flex-wrap"):
                    # 全站统一叫『待识别』：tab、KPI 卡、空状态文案、剧场版侧的 tooltip
                    # 都用这个词，只有这里曾写「未匹配」。同一个状态三个叫法会让用户
                    # 以为是三件事（GLOSSARY 里没有把它列为"有意的分歧"）。
                    ui.badge("待识别").props("color=red")
                    ui.label(name_of(a)).classes(
                        "text-lg cursor-pointer text-blue-400 hover:underline").on(
                        "click", lambda aid=a.id: open_detail(aid))
                    sl = season_label(a)
                    if sl:
                        ui.badge(sl).props("color=purple")
                    # 这枚徽标读的是 a.confirmed（不是源组策略）；手动绑定一律把番放回待确认（_bind_anime_bgm_inner）
                    ui.badge("待确认" if not a.confirmed else "自动").props(
                        f"color={'orange' if not a.confirmed else 'blue-grey'}").tooltip(
                        "还没确认：后台不会下它。识别或绑定成功后进『待确认』，点确认下载才开始追"
                        if not a.confirmed else
                        "已确认在追：没绑 bgm 也照常自动下新集。点『绑定』会把它放回『待确认』，要再点一次确认下载")
                    ui.label("来源: " + (" · ".join(srcs) or "—")).classes("text-xs text-gray-400")
                    ui.link("去 bgm 搜", f"https://bgm.tv/subject_search/{quote(a.title)}?cat=2").props(
                        "target=_blank").classes("text-xs")
                with ui.row().classes("items-stretch gap-3 flex-wrap"):
                    inp = ui.input(
                        placeholder="bgm 链接或 ID，如 bgm.tv/subject/464376 或 464376").classes("w-96 min-w-0 max-sm:w-full")   # 桌面 384px；手机满卡宽(min-w-0 让 q-input 真能收缩，否则撑破卡片横向溢出)
                    ui.button("绑定", icon="link", on_click=_bind(a.id, inp)).props("unelevated color=primary")
                    ui.button("重试识别", icon="refresh", on_click=_refail(a.id)).props("flat color=grey")
                    ui.button("忽略", on_click=_reject(a.id)).props("flat color=grey")

        def _inflight_view():
            """正在下载区要显示的全部内容：(总数, 显示条数, [(标题, 说明, 进度 0~1)…])；第三项 None＝关了 qB 状态跟踪。
            定时器拿它和上一轮比（见 _changed），所以面板只许从这里取数。"""
            rows = anime.inflight_anime_rows()
            total = engine.inflight_count(AnimeTorrent)
            if not config.QB_SYNC_STATUS:
                return total, len(rows), None
            sw = anime.single_work_ids() if rows else set()
            return total, len(rows), [
                (f'{r["name"]}  {ep_label(r["episode"], r["anime_id"] in sw)}',
                 live_status(r["status"], r["qb_state"], r["qb_progress"], r["qb_synced_at"], r["qb_dlspeed"])[0],
                 r["qb_progress"] or 0)
                for r in rows]

        @ui.refreshable
        def inflight_panel():
            _inflight_total, _n, items = _take("inflight", _inflight_view)
            with section(f"正在下载（{_inflight_total}{'，显示前 %d' % _n if _inflight_total > _n else ''}）", extra="o4"):
                if items is None:
                    ui.label("已关闭 qB 状态跟踪：发送即视为『已下』，不跟踪下载进度（设置页可重新开启）。").classes(
                        "text-gray-500 text-sm")
                    return
                if not items:
                    ui.label("暂无正在下载的种子").classes("text-gray-500 text-sm")
                    return
                for title, text, pct in items:
                    with ui.element("div").classes("dl-row"):
                        # overflow-wrap:anywhere 而不是 break-all：后者把英文番名从词中间拆开（同 .cover-card-title）
                        ui.label(title).classes("min-w-0").style("overflow-wrap:anywhere")
                        ui.label(text).classes("text-xs text-gray-400 num text-right")
                        progress_bar(pct)

        def _recent_view():
            """新入库表要显示的全部行（已折好）。定时器拿它和上一轮比，见 _changed。"""
            raw = anime.recent_anime_rows(50)
            # 待下/失败行标『将下载/备用』：只给『已确认』的番批量算 download_plan；
            # 未确认（待确认）的番不算、显示『待确认』——它要点确认才会下，标将下载是假的。
            pend_aids = {r["anime_id"] for r in raw
                         if r["status"] in engine.DOWNLOADABLE_STATUSES and r["anime_id"]}
            confirmed = anime.confirmed_anime_ids(pend_aids)
            # 【为什么不下】而不只是【下不下】：三种原因的指引完全不同，
            # 以前一律显示『待确认』并把用户指去那个 tab，而已忽略/已完结的番不在里面。
            off_why = anime.auto_off_reasons(pend_aids)
            # 两种口径【一次算出】：pending 行看『自动会下吗』，error 行看『补下会挑吗』
            # ——后台自动下从不重试 error，用同一个集合会标反。
            # 两者只差"候选含不含 error"，分开调会把番元数据、种子行、"已有一份"的键全部重算一遍。
            plan_ids, backfill_ids = anime.download_plans_for_ids(confirmed)
            sw = anime.single_work_ids()   # 单部作品的 -2 按特别篇标（SP / 『特别篇』徽标）
            rows = []
            for r in raw:
                if r["status"] in engine.DOWNLOADABLE_STATUSES:
                    conf = r["anime_id"] in confirmed
                    in_plan = r["id"] in (backfill_ids if r["status"] == "error" else plan_ids)
                else:
                    conf, in_plan = True, None
                text, color = live_status(r["status"], r["qb_state"], r["qb_progress"],
                                          r["qb_synced_at"], r["qb_dlspeed"], in_plan, conf,
                                          episode=r["episode"],
                                          auto_off=off_why.get(r["anime_id"], ""),
                                          retry_at=r.get("retry_at"),
                                          single_work=r["anime_id"] in sw,
                                          locked_out=r.get("locked_out", False),
                                          dropped=r.get("dropped", False))
                rows.append({
                    "id": r["id"],
                    "detail_id": r["anime_id"],
                    "time": r["time"],
                    "born": r.get("born"),
                    "cover": cover_thumb(r.get("cover")),
                    "name": f'{r["name"]}  {ep_label(r["episode"], r["anime_id"] in sw)}',
                    "src": r["source"],
                    "raw": r["raw"] or "—",
                    "status": text,
                    "status_color": color,
                    # 折行用的两个临时键，判据见 _fold_recent（_fold_recent 返回前去掉）
                    "_key": ((r["anime_id"], r["episode"]) if r["anime_id"] and r["episode"] is not None
                             and r["episode"] >= 0 else None),
                    "_quiet": r["status"] not in engine.HAVE_STATUSES and color in _NEUTRAL_BADGE,
                })
            return _fold_recent(rows)

        # quiet：要不要列出『备用项』这类不用管的行，默认列（见 _fold_recent）；all：是否已点开『再看 N 条』
        _recent_opt: dict = {"quiet": True, "all": False}

        @ui.refreshable
        def recent_panel():
            rows = _take("recent", _recent_view)
            with section("新入库", "最近 50 条种子", extra="o5") as head:
                def _flip():
                    _recent_opt["quiet"] = not _recent_opt["quiet"]
                    recent_panel.refresh()
                with head:
                    ui.space()
                    clickable(ui.label("只看要下的").classes(
                        "fchip" + ("" if _recent_opt["quiet"] else " is-on")), _flip).tooltip(
                        "收起『备用项』『已忽略』这些后台不会下的行")
                shown = rows if _recent_opt["quiet"] else [r for r in rows if r["status_color"] not in _NEUTRAL_BADGE]
                first = shown if _recent_opt["all"] else shown[:20]
                recent_table(first, "番剧",
                             on_row_click=lambda row: row.get("detail_id") and open_detail(row["detail_id"]))
                if len(first) < len(shown):
                    def _more():
                        _recent_opt["all"] = True
                        recent_panel.refresh()
                    ui.button(f"再看 {len(shown) - len(first)} 条", icon="expand_more", on_click=_more).props(
                        "flat color=primary").classes("self-center")

        def _fav_sig():
            """『我的收藏』那排有没有变：只看收藏的那几部，别的番来了新集不重建。
            card_notes 也要比：『下集约…』变『晚了 1 天』是按时刻走的，库里什么都没变。"""
            favs_now = [a for a in anime.list_all_anime() if a.favorite]
            ids = {a.id for a in favs_now}
            shows, rows = anime.list_signature()
            return (date.today(), schedule.card_notes(favs_now),
                    [x for x in shows if x[0] in ids], {x for x in rows if x[0] in ids})

        @ui.refreshable
        def fav_strip():
            """仪表盘上的『我的收藏』：一排封面，横着滑，刚更新的在前，下齐的、忽略的靠后。一部都没收藏时不占地方。"""
            _seen["fav"] = _fav_sig()
            rows = [a for a in anime.list_all_anime() if a.favorite]
            if not rows:
                return
            last = anime.last_arrivals()
            first = sorted(rows, key=lambda a: (a.rejected, a.finished_at is not None, -last.get(a.id, 0)))[:24]
            srcs, bad, notes = anime.source_map(), _bad_map(), schedule.card_notes(first)
            prog, gaps = anime.progress_and_gaps(first)
            with section("我的收藏") as head:
                with head:
                    ui.space()
                    if len(first) > 7:      # 最宽的屏一排放得下七张
                        for icon, name, d in (("chevron_left", "往前翻", -1), ("chevron_right", "往后翻", 1)):
                            named(ui.button(icon=icon, color=None).props("flat round dense").classes("fav-nav").on(
                                "click", js_handler="(e) => { const s = e.target.closest('.sec').querySelector('.fav-strip');"
                                f" s.scrollBy({{left: {d} * s.clientWidth * .9, behavior: 'smooth'}}) }}"), name)
                    with clickable(ui.element("div").classes("fav-all num"), _all_favs):
                        favs.count(rows, "全部 {} 部")
                        ui.icon("chevron_right")
                # 横着滑到哪儿记在浏览器里，重建后滑回去：不然在后面取消一部、或进详情点一下，整排就弹回最左边
                strip = ui.element("div").classes("fav-strip").on("scroll", js_handler="(e) => { window.favX = e.target.scrollLeft }")
                with strip:
                    for a in first:
                        _anime_card(a, srcs.get(a.id), prog.get(a.id), gaps.get(a.id), bad.get(a.id, 0), notes.get(a.id))
            # 新的这一排不一定已经画出来了：等到它出现再滑
            ui.run_javascript(f"(function go(n) {{ const s = document.getElementById('{strip.html_id}');"
                              " if (s) s.scrollLeft = window.favX || 0; else if (n) requestAnimationFrame(() => go(n - 1)) })(120)")

        def _all_favs():
            """去番剧表、只看收藏的。以前留下的搜索词清掉，不然只剩搜得到的那几部。"""
            manage_page.update(f="fav", kw="", n=1, expand=None, shown=0)
            if "manage" in _built:
                _match_lbl["kw"].value = ""
                _dirty.add("manage")
            tabs.set_value("manage")

        def _fav_changed():
            """在详情或弹窗里点的心形，背后那排马上跟着变；就在那排上点的先留着，点错了能原地点回来。"""
            if tabs.value == "overview" and (detail_dlg.value or pop_dlg.value or list_dlg.value):
                fav_strip.refresh()

        @ui.refreshable
        def manage_panel():
            # 面板设置：追番中恒显示；待确认/已拒绝各自按开关决定带不带上
            def _visible(a):
                if a.rejected:
                    return config.ANIME_SHOW_REJECTED
                if not a.confirmed:
                    return config.ANIME_SHOW_PENDING
                return True
            _seen["manage"] = _sig("manage", anime.list_signature())
            every = anime.list_all_anime()
            all_animes = [a for a in every if _visible(a)]
            # 收藏的一部不落：设置里关了『也显示已忽略 / 待确认』的，在『收藏』里照样看得到
            fav_animes = [a for a in every if a.favorite]
            if not all_animes and not fav_animes:
                _set_match_count(0, 0)
                ui.label("（还没有番剧，等采集）").classes("text-gray-500 p-4")
                return
            kw = (manage_page["kw"] or "").strip().lower()
            flt = manage_page["f"]
            src_map = anime.source_map()
            # 已下/可下 + 缺集提示（按开播日推算应播、库里却没见过的集）：共用一次分集统计
            prog_map, gap_map = anime.progress_and_gaps([a for a in every if a.favorite or _visible(a)])
            bad_map = _bad_map()
            hits = {f: [a for a in all_animes if fn(a, gap_map, bad_map)] for f, _name, fn in _FILTERS}
            hits["fav"] = fav_animes
            _filter_chips(hits, len(all_animes))
            animes = hits.get(flt, all_animes) if flt else all_animes
            if kw:
                animes = [a for a in animes if _kw_hit(a, kw)]
            _key, _last = _SORTS[manage_page["sort"]][1], anime.last_arrivals()
            animes = sorted(animes, key=lambda a: _key(a, gap_map, bad_map, prog_map, _last))
            notes = schedule.card_notes(animes)
            yrs = max(1, config.ANIME_PAGE_YEARS)  # 防 0（每页 0 季会除零）
            flat = not manage_page["group"]
            groups, total_pages, page = ([], 1, 1) if flat else paginate(group_by_quarter(animes), manage_page["n"], yrs * 4)
            manage_page["n"] = page
            if flt == "fav":      # 收藏里有列表不显示的番，不能拿列表的总数当分母；没搜索时胶囊上已经写着几部
                _set_match_count(len(animes), len(fav_animes) if kw else 0)
            else:
                _set_match_count(len(animes), len(all_animes) if kw or flt else 0)
            if total_pages > 1:
                with ui.row().classes("items-center gap-3 w-full flex-wrap"):
                    ui.pagination(1, total_pages, direction_links=True, value=page,
                                  on_change=_manage_goto)
                    ui.label(f"共 {total_pages} 页 · 每页 {yrs} 年").classes("text-xs text-gray-500")
            if not animes:
                ui.label("还没有收藏的番。点封面右下角的心形就收进这里，详情页标题旁边也有一颗。" if flt == "fav" and not kw else
                         f"（没有匹配{f'「{manage_page['kw']}」' if kw else '这个筛选'}的番剧）").classes("text-gray-500 p-4")
                return

            def card(a, note=None):
                _anime_card(a, src_map.get(a.id), prog_map.get(a.id), gap_map.get(a.id), bad_map.get(a.id, 0),
                            notes.get(a.id) or note)
            if flat:      # 没有季度标题了，卡片上没别的要说时写是哪一季的
                flat_grid(animes, lambda a: card(a, (engine.quarter_label(a.quarter), False)), manage_page)
                return
            by_q_all = dict(group_by_quarter(all_animes))     # 标题行的数字按整季算，不随筛选变
            exp = manage_page["expand"]  # None=各季按默认(仅最新季开)；True/False=一键全展开/收起(跨页一致)
            for i, (q, items) in enumerate(groups):
                if kw or flt:
                    # 【搜索/筛选期间一律展开、也不记开合】命中的番散在各季，收着的季度里搜到了也看不见
                    # （顶上写着"匹配 1 部"，卡片却藏在折叠里）。只有在【这次搜索里】点过『全部收起』才照它收着
                    # （换搜索词时 _manage_search 会把 expand 清回 None）。
                    # 不记：搜索时的开合是临时的，清空搜索后要回到平时的开合状态。
                    opened, remember = (exp if exp is not None else True), (lambda v: None)
                else:
                    opened = manage_page["open"].get(q, exp if exp is not None else i == 0)
                    remember = lambda v, q=q: manage_page["open"].__setitem__(q, v)   # noqa: E731
                _quarter_group(q, opened,
                               lambda qi=items: [card(a) for a in qi],
                               remember, count=len(items), stats=_quarter_stats(by_q_all.get(q, items), gap_map))

        def _quarter_stats(items, gap_map):
            """一季的四个数：[(文案, 颜色类), ...]，只列非零的。四项互斥（缺集另算，它是订阅中的一部分）。"""
            n = Counter("已忽略" if a.rejected else "待识别" if a.bangumi_id is None else
                        "待确认" if not a.confirmed else "订阅中" for a in items)
            n["缺集"] = sum(1 for a in items if a.id in gap_map)
            return [(f"{k} {n[k]}", c) for k, c in (("订阅中", "text-gray-400"), ("缺集", "text-orange-400"),
                                                   ("待确认", "text-orange-400"), ("待识别", "text-red-400"),
                                                   ("已忽略", "text-gray-500")) if n[k]]

        # 番剧表的筛选：(键, 名字, 判据(番, 缺集表, 失败表))。判据与卡片左上角标签、仪表盘待处理各数同一套
        _FILTERS = (
            ("track", "在追", lambda a, g, b: a.confirmed and not a.rejected and not a.finished_at),
            ("gap", "缺集", lambda a, g, b: a.id in g),
            ("bad", "失败/停滞", lambda a, g, b: a.confirmed and not a.rejected and b.get(a.id)),
            ("confirm", "待确认", lambda a, g, b: not a.confirmed and not a.rejected and a.bangumi_id is not None),
            ("done", "已下齐", lambda a, g, b: a.finished_at is not None and not a.rejected),
            ("reject", "已忽略", lambda a, g, b: a.rejected),
        )
        # 排序：(名字, 排序键(番, 缺集表, 失败表, 进度表, 最近入库表))。默认把要看一眼的顶到最前：
        # 失败/停滞、缺集、还有集没到手的在前，其余按最近一次来新集倒序；待确认、已下齐、已忽略依次垫底。
        # 『按评分』只把已忽略的放最后，没评分的在它们前面，同分的新番在前
        _SORTS = {
            "attn": ("要留意的在前", lambda a, g, b, p, r: (
                _state_rank(a), a.finished_at is not None,
                not (b.get(a.id) or a.id in g or (p.get(a.id) and p[a.id][0] < p[a.id][1])),
                -r.get(a.id, 0), a.id)),
            "id": ("按入库先后", lambda a, g, b, p, r: (_state_rank(a), a.id)),
            "rating": ("按评分", lambda a, g, b, p, r: (a.rejected, -(a.rating or 0), -a.id)),
            "name": ("按番名", lambda a, g, b, p, r: (_state_rank(a), name_of(a))),
        }

        def _filter_chips(hits, total):
            """筛选胶囊一排：全部 / 收藏 / 在追 / 缺集 / …，带数字；没有命中的不出（正选着的那个除外，否则点不回来）。"""
            def _set(f):
                def h():
                    manage_page.update(f="" if manage_page["f"] == f else f, n=1, expand=None, shown=0)
                    manage_panel.refresh()
                return h
            with ui.row().classes("w-full items-center gap-x-4 gap-y-2"), ui.element("div").classes("fchips grow"):
                clickable(ui.label(f"全部 {total}").classes("fchip num" + ("" if manage_page["f"] else " is-on")), _set(""))
                favs.chip(hits["fav"], manage_page["f"] == "fav", _set("fav"))
                for f, name, _fn in _FILTERS:
                    if hits[f] or manage_page["f"] == f:
                        clickable(ui.label(f"{name} {len(hits[f])}").classes(
                            "fchip num" + (" is-on" if manage_page["f"] == f else "")), _set(f))
                if manage_page["group"]:
                    ui.space()
                    expand_collapse_bar(manage_page, manage_panel.refresh)

        def _refresh_overview(charts, only_changed=False):
            # 刷新仪表盘：head(计数)+tail(种子状态/qB实时)恒刷；charts(图表)仅 charts=True 时刷。
            # 定时器传 charts=False → 不重建环图，保住悬停/图例翻页等交互态。
            # only_changed（定时器传）：head / tail 各自和上一次建出来时的数据比，没变就不重建（见 _changed）。
            _ov_snap.clear()          # 本轮取最新数据，下面三个面板共用这一份
            try:
                ov = _overview()
                if not only_changed or _changed("head", ov):
                    overview_head.refresh()
                if charts:            # 用户操作之后：横幅与图表一起刷（定时器两者都不碰，见 alerts_panel）
                    alerts_panel.refresh()
                    charts_panel.refresh()
                if not only_changed or _changed("tail", _tail_sig(ov)):
                    overview_tail.refresh()
                    status_panel.refresh()
            finally:
                _ov_snap.clear()      # 出了本轮就作废，避免下次读到陈旧快照
                _live_snap.pop("head", None)
                _live_snap.pop("tail", None)

        # 用户操作（确认/忽略/绑定/补齐…）之后每个 tab 要刷新的面板。
        _TAB_REFRESH = {
            "overview": lambda: (_refresh_overview(charts=True), fav_strip.refresh(),   # 用户操作不在悬停图表，可连图表一起刷
                                 schedule_panel.refresh(), inflight_panel.refresh(), recent_panel.refresh()),
            "manage": lambda: manage_panel.refresh(),
            "confirm": lambda: confirm_panel.refresh(),
            "fail": lambda: fail_panel.refresh(),
            "reject": lambda: reject_panel.refresh(),
        }
        _dirty: set = set()   # 建过、但自上次操作后还没刷新的 tab；切过去时补刷（见 _on_tab）

        # 【待确认/待识别 切回来时按数据签名决定刷不刷】(r39 U13) 这两个 tab 不进 30 秒定时器
        # （卡片上有半途输入，见 _refresh_live），于是后台新进来的番、别的标签页做的操作，切回来也看不到——
        # 空的待确认 tab 永远停在"没有待确认的番"。切回来时比一下签名：变了才重建，没变不碰，半途输入保得住。
        # · 用 frozenset 不用 tuple：pending_confirm() 没有 ORDER BY，MySQL 不保证行序，数据没变也会判成变了；
        # · 待确认要带上 pref_source：别处给某部番锁了源而成员没变时，卡片下拉还是旧快照，
        #   这时点卡片上的『确认下载』会把旧值写回、静默解掉刚设的锁（同 r37 #11）。
        # 不接到 page_visibility：待识别的典型操作就是切去别的浏览器标签页复制 bgm 链接再回来，回前台重建会打断它。
        _seen: dict = {}      # {tab: 上次建面板时的签名}，由各面板自己写；"fav" 是仪表盘的『我的收藏』

        def _sig(key, items):
            """两处共用的签名口径（面板建时记、切回来时比），免得两边各写一份算法分叉。"""
            if key == "manage":
                return date.today(), items      # 卡片上写着『下集约 今天』『晚了 N 天』：过了零点就得重建
            if key == "reject":
                return items            # core.anime.list_signature 已经是可比较的一份
            if key == "confirm":        # 卡片上写着『N 集可下』，后台又收进一集也算变了
                ready = anime.pending_episode_counts([a.id for a in items])
                return frozenset((a.id, a.pref_source or "", ready.get(a.id, 0)) for a in items)
            return frozenset(a.id for a in items)

        _TAB_SIG = {"confirm": lambda: _sig("confirm", anime.pending_confirm()),
                    "fail": lambda: _sig("fail", anime.list_unmatched_anime()),
                    # 番剧表 / 已忽略没有半途输入，但也只在数据真变了时重建：一百多张卡片，切来切去不该每次都闪
                    "manage": lambda: _sig("manage", anime.list_signature()), "reject": anime.list_signature}

        def _refresh_live(tab):
            """刷新某 tab 的只读实时区。只有仪表盘有实时区，其余 tab 一律不动。

            【不含 confirm/fail】它们有用户正在输入的绑定框/源下拉，重建会清空半途输入。

            【R27 把 reject 也摘了】那一支原来每 30 秒重建一次『已忽略』面板，而面板里
            每个 `ui.expansion` 都是 `value=(i == 0)` 硬编码重建、没有任何持久化的展开意图
            （对比 `manage_page["expand"]`）。于是用户刚展开的折叠块每 30 秒自动收起一次、
            滚动位置一起丢 —— 最难受的正是底部那个『已删除的种子』，它恰恰是用户展开去找条目
            点『重新下载』的地方：展开 → 找 → 还没点到就合上了。
            摘掉它不丢任何东西：本页的操作走 `refresh_all()`（切到『已忽略』时会补刷 reject_panel），
            而后台改动 rejected 的只有『开始使用日超期忽略』那条批量重算 ——
            那不是 30 秒尺度的实时量。顺带省掉每 30 秒一次事件循环上的同步查询
            （list_rejected_anime + deleted/excluded_torrent_rows + downloaded_counts，
            真库快照上整页构建 127ms）。
            """
            if tab == "overview":
                # 30s 定时器不碰图表，环图交互态不被打断；四块各自和上一轮比，数据没变就不重建（见 _changed）
                _refresh_overview(charts=False, only_changed=True)
                try:
                    if _fav_sig() != _seen.get("fav"):
                        fav_strip.refresh()
                    if _changed("sched", schedule.week_schedule()):
                        schedule_panel.refresh()
                    if _changed("inflight", _inflight_view()):
                        inflight_panel.refresh()
                    if _changed("recent", _recent_view()):
                        recent_panel.refresh()
                finally:
                    _live_snap.clear()

        def refresh_timer():
            # 30s 定时器：只刷『当前可见 tab』的实时区，隐藏 tab 不动（省 CPU、消除每 30s 的周期性卡顿）。
            # 【停摆/维护时不撞库】(R22) 剧场版页的同名函数早有这道闸，注释还写着"番剧页的
            # 同名函数也是这个口径"—— 而这一页根本没有：同一句话只在一处兑现，第①号形状。
            # 两个后果：① MySQL 掉线时首页每 30 秒撞一次库，而建连接是同步调用、上界 5 秒，
            #   事件循环每 30 秒被冻 5 秒，每开一个标签页翻一倍；
            # ② R21 之后维护期 is_data_down() 也为真，这些刷新会在 refresh 里抛 DatabaseBusy。
            if db.is_data_down() or not _vis["on"]:     # 标签页在后台：不刷（回到前台时 page_visibility 补一次）
                return
            _count_tabs()             # 标签上的数字与当前停在哪个 tab 无关，每轮都更新
            _refresh_live(tabs.value)

        _vis = page_visibility(lambda: refresh_timer())

        def refresh_all():
            """用户操作之后的刷新：【只立刻刷当前看着的 tab】，其余建过的 tab 记成待刷新、切过去时再刷。
            以前是把仪表盘（十几条查询 + 图表）、番剧表、待确认、已忽略……全部重建一遍，
            不管你在哪个 tab——在番剧表点一次确认下载，要白白重算一遍看不见的仪表盘。
            从用户看到的结果说两者等价：切到哪个 tab，那个 tab 都是最新的。"""
            cur = tabs.value
            _count_tabs()
            for key, fn in _TAB_REFRESH.items():
                if key == cur:
                    fn()
                elif key in _built:
                    _dirty.add(key)
            if pop_dlg.value:              # KPI 弹窗开着：在里面点的操作要立刻反映到弹窗上
                _render_pop()
            # 明细列表弹窗（未知集/缺集/失败…/已读的提示）同理 (r39 U12)：从列表进详情处理完关掉，
            # 列表里那一条还在、标题计数不变，看上去像没处理成功。按上次打开它的方式（含页码）就地重建
            if list_dlg.value and _list_view["fn"]:
                _list_view["fn"]()

        # 详情悬浮框（复用一个 dialog，点开时清空重建，避免累积 + 不跳页丢滚动位置）
        detail_dlg = ui.dialog()
        # 【详情里的操作不立刻重建背后的 tab】(r37 #23) 详情弹窗挡着整个页面，在里面每点一次（确认、补齐、改集号、
        # 排除……）就把背后的番剧表（一百多张卡片）整个重建一遍，用户一眼都看不到。记下"脏了"，关弹窗时补刷一次。
        _outer_stale = {"v": False}

        def _mark_outer_stale():
            # 【详情已经关了就直接刷】(r39 U12) 补齐/重新识别这类长操作，用户常常点完就关详情；
            # 等它跑完才来置标记，关弹窗那一刻早过去了 —— 外层要等下一次开关详情才刷，一直显示旧的。
            if detail_dlg.is_deleted:          # 整页已关（长操作在后台续跑完）：没有可刷的了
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

        def open_detail(anime_id):
            detail_dlg.clear()
            with detail_box(detail_dlg):
                render_anime_detail(anime_id, refresh_outer=_mark_outer_stale, favs=favs)
            detail_dlg.open()

        # KPI 卡点开：列出对应明细（未知集/缺集/特别篇/失败…），点番名进详情页处理。详情弹窗叠在本弹窗之上、
        # 不关掉它——关了详情仍回到这层列表，一层一层来。
        list_dlg = ui.dialog()

        _LIST_PAGE_SIZE = 50   # 弹窗每页条数：挂机久了这几类可能上百条，一次建几百个元素会明显卡
        _list_view: dict = {"fn": None}   # list_dlg 当前显示的是哪个列表：refresh_all 据此就地重建 (r39 U12)

        def _open_torrent_list(title, desc, fetch, page: int = 1, *, icon="error_outline", tone="warn", unit="条"):
            """未知集 / 缺集 / 锁源缺集 / 特别篇 / 失败异常 的明细弹窗。分页而不是一次全渲染——总数照实显示在标题里。"""
            # 迟绑定：page 在下面被 paginate 夹回合法页码，重建时用的是夹过之后的那一页
            look = {"icon": icon, "tone": tone, "unit": unit}
            _list_view["fn"] = lambda: _open_torrent_list(title, desc, fetch, page, **look)
            list_dlg.clear()
            rows = fetch()
            shown, pages, page = paginate(rows, page, _LIST_PAGE_SIZE)
            # 同一部番常出现两行（第 6 集失败、第 3 集停滞）：每行要凭可见文字就分得清——集号、失败/停滞徽标、原因。
            # 取值一律 .get：锁源缺集等列表的行不带集号/状态，缺了就什么都不追加。
            sw = anime.single_work_ids() if shown else set()
            groups: dict = {}        # 同一部番的几条合成一块（这一页之内），顺序按各自第一次出现
            for r in shown:
                g = groups.setdefault(r["anime_id"] or r["name"], (
                    r.get("cover"), r["name"], lambda aid=r["anime_id"]: open_detail(aid), []))   # 不关本弹窗，详情叠上面
                # 只有 error / stalled 出徽标（与仪表盘『失败数』『停滞』同源的文案与配色）；未知集/特别篇清单不出
                g[3].append((ep_label(r["episode"], r["anime_id"] in sw) if r.get("episode") is not None else "",
                             (torrent_status_cn(r["status"]), SEVERITY_COLOR[r["status"]])
                             if r.get("status") in SEVERITY_COLOR else None,
                             r.get("fail_reason"), r["raw"]))
            body, foot = dialog_box(list_dlg, title, desc if rows else "", icon=icon, tone=tone if rows else "", size="l",
                                    count=f"{len(rows)} {unit}", close=True)
            with body.classes("picks" if rows else ""):
                if not rows:
                    ui.label("现在一条都没有").classes("dlg-say text-gray-500 text-sm")
                issue_list(groups.values())
            if pages > 1:
                with foot.classes("justify-between"):
                    # 翻页＝按新页码重建本弹窗（fetch 会重查，数据变了页码也会被 paginate 夹回合法范围）
                    ui.pagination(1, pages, value=page, direction_links=True,
                                  on_change=lambda e: _open_torrent_list(title, desc, fetch, int(e.value), **look))
                    ui.label(f"第 {page}/{pages} 页").classes("text-xs text-gray-500")
            list_dlg.open()

        def _open_unknown():
            _open_torrent_list(
                "未知集", "批量打包/集号没解析出来的种子，后台不自动下。点番名进详情页：点『第?集』补集号或设为特别篇，"
                "要它就对准那一条点『下载』，不要就排除。（特别篇与剧场版/WEB 单部作品不在这里，它们不用处理）",
                anime.unknown_episode_rows, icon="help_outline")

        def _open_gaps(q=None):
            """缺集列表；q=季度键时只列那一季（番剧表顶部季度小结点的）。返回点击处理器。"""
            def h():
                _open_torrent_list(
                    "缺集" + (f" · {engine.quarter_label(q)}" if q else ""),
                    "按 bgm 开播日、每周一集推算早该播了、库里却一条种子都没有的集（采集停过或锁定的源断更都会这样）。"
                    "点番名进详情页点『自动补齐』：在追的番补到就直接下；当前下载源搜不到时会列出别的组有哪些集。",
                    anime.gap_rows if q is None else (lambda: [r for r in anime.gap_rows() if r["quarter"] == q]),
                    icon="event_busy", unit="部")
            return h

        def _open_locked():
            _open_torrent_list(
                "锁源缺集", "这些番锁了下载源，锁定的组停更或远远落后，别的组已经发了后面的集，"
                + (f"锁定组停更满 {config.ANIME_LOCK_FALLBACK_DAYS} 天、核对无误的会自动用别的组补一份，其余被锁挡着不下。"
                   if config.ANIME_LOCK_FALLBACK_DAYS > 0 else "但因为锁了源一集都不会下。")
                + "点番名进详情页：『只补这几集』用别的组补上（不改锁），或把下载源改回按优先级。"
                "也列出被版本关键词挡住的番：进详情页改『版本』关键词，或对准想要的那条点『下载』。",
                anime.locked_out_rows, icon="lock_clock", unit="部")

        def _open_special():
            _open_torrent_list(
                "特别篇", "特别篇·OVA，以及 bgm 判定为剧场版/WEB 等单部作品（总共 1 集）名下没有集号的种子。"
                "后台不自动下，也不用处理；要哪条就点番名进详情页、对准它点『下载』。其实是正片的，点集号改回来。",
                anime.special_episode_rows, icon="star_outline", tone="")

        def _ack_alert(f):
            """把一条发现收进『已读的提示』。f 是 core.alerts.view() 里的一项。"""
            def h():
                alerts.ack(f["ident"], f["kind"], f["fact"], f["text"])
                ui.notify("已收进『已读的提示』")     # 只说已经发生的事，不预告"以后不会再看到"
                alerts_panel.refresh()
            return h

        def _mva_keep(f, keep):
            """mva 的两个按钮：keep="anime" 忽略剧场版那条（M1）/ keep="movie" 忽略番剧那条（M2）。都不调 qB、不删文件。
            处理完把这条提示按处理后的事实收进已读：番剧被忽略时订阅位变了，用旧事实收的话它会立刻『复活』。"""
            async def h():
                if keep == "anime":
                    ok = await confirm("忽略剧场版这条？",
                                       f"剧场版《{f['m_name']}》没下的版本不再下。番剧这边不动，已下的文件不动。",
                                       ok_label="忽略剧场版", ok_icon="block", ok_color="primary")
                else:
                    k = anime.downloaded_counts([f["anime_id"]]).get(f["anime_id"], 0)
                    ok = await confirm("忽略番剧这条？",
                                       f"番剧『{f['a_name']}』没下的集不再下。已经下了的 {k} 个文件不动"
                                       "（剧场版那边可能用的就是同一个文件）；确实要删，到『已忽略』里这部番的卡片上删。",
                                       ok_label="忽略番剧", ok_icon="block", ok_color="primary")
                if not ok:
                    return
                if keep == "anime":
                    from core import movies
                    movies.reject_movie(f["movie_id"])
                else:
                    anime.reject_anime(f["anime_id"])
                for g in alerts.scan():
                    if g["ident"] == f["ident"]:
                        alerts.ack(g["ident"], g["kind"], g["fact"], g["text"])
                ui.notify("已忽略剧场版那条" if keep == "anime" else "已忽略番剧那条", type="positive")
                alerts_panel.refresh()
                refresh_all()
            return h

        def _split_mix(f):
            async def h():
                names = "、".join(f"『{t}』" for t, _ in f["keys"])
                if not await confirm("拆成另一部番？", f"{names}的种子搬到一条新的番，停在『待识别』等你绑定 bgm，以后的种子也归那边；"
                                     + (f["after"] and f["after"] + "。") + "文件不动。",
                                     ok_label="拆出去", ok_icon="call_split", ok_color="primary"):
                    return
                res = anime.split_anime(f["open"][0], f["keys"])
                if res is None:
                    ui.notify("没拆成：番名对照刚刚变了，刷新后再试", type="warning")
                else:
                    ui.notify(f"已拆出『{res['title']}』（{res['moved']} 条种子），去『待识别』给它绑定 bgm"
                              + (f"；本番有 {res['freed']} 条种子放回待下" if res["freed"] else ""), type="positive")
                alerts_panel.refresh()
                refresh_all()
            return h

        def _lock_two(anime_id, src, other):
            async def h():
                if await lock_two_numbering(anime_id, src, other):
                    alerts_panel.refresh()       # 锁了源这条就不成立了，横幅随之消失
                    refresh_all()
            return h

        def _ack_alerts(fs):
            """一次把好几条发现收进『已读的提示』（合成一条横幅的那一类用）。"""
            def h():
                for f in fs:
                    alerts.ack(f["ident"], f["kind"], f["fact"], f["text"])
                ui.notify(f"已收进『已读的提示』（{len(fs)} 条）")
                alerts_panel.refresh()
            return h

        def _open_acked():
            """『已读的提示』列表。

            【必须是对话框，不能是就地展开】仪表盘的 overview_head 每 30 秒被
            `ui.timer` 重建一次（见本文件底部）。放一个 ui.expansion 在里面的话，
            用户展开去点『取消已读』，最多 30 秒就被合上 —— R27 已经为完全同构的
            bug 付过一次学费（见 _refresh_live 那段 docstring）。对话框活在
            client.layout 上，不受面板重建影响。
            """
            _list_view["fn"] = _open_acked
            list_dlg.clear()
            # 仍成立的排前面（稳定排序，组内仍按标记时间倒序）；标题分开数，与『运行状态』里『提示 · 已读 N 条』（只数仍成立的）对得上
            rows = sorted(alerts.view()["acked"], key=lambda r: r["state"] != "fresh")
            _n_fresh = sum(1 for r in rows if r["state"] == "fresh")
            _n_gone = len(rows) - _n_fresh
            body, foot = dialog_box(
                list_dlg, "已读的提示", "这些是你点过『知道了』的巡检发现。它们的关键事实变了会自己回到页面上："
                "比如那条番从『超期忽略』变成『追番中』、改了 bgm 绑定、或者出问题的集号变了。", icon="inbox", size="l",
                count=f"仍成立 {_n_fresh} 条" + (f" · 已不成立 {_n_gone} 条" if _n_gone else ""), close=True)
            with body.classes("gap-0"):
                if not rows:
                    ui.label("（还没有收起过任何提示）").classes("dlg-say text-gray-500 text-sm")
                for r in rows:
                    with ui.element("div").classes("ack"):
                        with ui.element("div").classes("ack-h"):
                            # 两句都是【此刻算出来的事实】，不写"已解决"——程序判不出用户是修好了还是删了
                            ui.badge("现在仍然成立" if r["state"] == "fresh" else "现在已经不成立了"
                                     ).props("color=orange" if r["state"] == "fresh" else "color=green")
                            ui.label(alerts.KINDS.get(r["kind"], r["kind"])).classes("text-xs text-gray-400")
                            ui.label(f"标记于 {r['at'].strftime('%Y-%m-%d %H:%M')}").classes(
                                "text-xs text-gray-500 num")
                            ui.space()
                            ui.button("取消已读", icon="undo",
                                      on_click=_unack(r["ident"])).props("flat dense").classes("btn-sm")
                        # 旧快照里有字面 **，只在显示时去掉
                        ui.label((r["summary"] or "—").replace("**", "")).classes("text-sm").style("overflow-wrap:anywhere")
            if _n_gone:
                with foot:
                    ui.button("清掉已经不成立的", icon="delete_sweep", on_click=_drop_gone).props("flat color=grey")
            list_dlg.open()      # 【别漏这一行】建完内容还要真的打开，否则点『查看』毫无反应

        def _unack(ident):
            def h():
                alerts.unack(ident)
                ui.notify("已取消已读，它回到了上面的提示里")
                alerts_panel.refresh()
                _open_acked()          # 就地重建列表，数字与行跟着变
            return h

        def _drop_gone():
            n = alerts.drop_gone()
            ui.notify(f"清掉了 {n} 条已经不成立的记录")
            alerts_panel.refresh()
            _open_acked()

        def _open_failed():
            _open_torrent_list(
                "失败 / 异常",
                "下载失败过（取种/发送失败）或长期停滞无进展的种子。正集可在详情页『下载该源』重试；特别篇/未知集只能对准那一条点『下载』。",
                anime.failed_rows, tone="bad")

        # 订阅中 / 待识别 / 待确认 / 已忽略 的弹窗：仪表盘 KPI 与番剧表季度小结点开的都是它（以前是跳到对应 tab）。
        # 卡片与 tab 里同一套（_anime_card / _fail_card / _confirm_card / _reject_card），按钮照旧能用；
        # 卡片里的操作走 refresh_all()，弹窗开着时它会就地重建弹窗（见 refresh_all）。
        # 已忽略弹窗只列番，不带 tab 底部那两个『已删除/已排除的种子』折叠（KPI 数的是番）。
        pop_dlg = ui.dialog()
        _pop: dict = {"kind": None, "q": None, "expand": None, "open": {}}
        _POP_TITLE = {"track": "订阅中", "fail": "待识别", "confirm": "待确认", "reject": "已忽略"}
        _POP_ICON = {"track": "movie", "fail": "sync_problem", "confirm": "help_outline", "reject": "block"}   # 与标签栏同一套

        def _pop_items(kind, q):
            if kind == "fail":
                items = anime.list_unmatched_anime()
            elif kind == "confirm":
                items = anime.pending_confirm()
            elif kind == "reject":
                items = anime.list_rejected_anime()
            else:
                # 订阅中：仪表盘那张数的是已确认未忽略的全部；季度小结那张还要求绑了 bgm
                # （没绑的算进同一张卡的『待识别』，四项互斥）——各自对上点它的那个数
                items = [a for a in anime.list_all_anime() if a.confirmed and not a.rejected
                         and (q is None or a.bangumi_id)]
            return items if q is None else [a for a in items if (a.quarter or "") == q]

        def _open_pop(kind, q=None):
            """返回点击处理器：打开 kind 的弹窗，q=季度键时只列那一季。"""
            def h():
                _pop.update(kind=kind, q=q, expand=None, open={})
                _render_pop()
                pop_dlg.open()
            return h

        def _render_pop():
            kind, q = _pop["kind"], _pop["q"]
            items = _pop_items(kind, q)
            pop_dlg.clear()
            body, _foot = dialog_box(
                pop_dlg, _POP_TITLE[kind] + (f" · {engine.quarter_label(q)}" if q else ""),
                "没自动匹配到 bgm：可『重试识别』，或粘贴 bgm 链接/ID『绑定』，实在没有就『忽略』。" if kind == "fail" and items else "",
                icon=_POP_ICON[kind], tone={"fail": "bad", "confirm": "warn"}.get(kind, "") if items else "",
                size="xl", count=f"{len(items)} 部", close=True, form=kind == "fail" and bool(items))
            with body:
                if not items:
                    ui.label("现在一部都没有").classes("dlg-say text-gray-500 text-sm")
                    return
                smap = anime.source_map()
                if kind == "fail":
                    for a in items:
                        _fail_card(a, smap.get(a.id, []))
                    return
                if kind == "track":
                    prog, gaps = anime.progress_and_gaps(items)
                    bad = _bad_map()      # 同一张卡在弹窗里别长得和番剧表不一样
                    notes = schedule.card_notes(items)
                    card = lambda a: _anime_card(a, smap.get(a.id), prog.get(a.id), gaps.get(a.id),   # noqa: E731
                                                 bad.get(a.id, 0), notes.get(a.id))
                elif kind == "confirm":
                    ready = anime.pending_episode_counts([a.id for a in items])
                    card = lambda a: _confirm_card(a, smap.get(a.id, []), ready)   # noqa: E731
                else:
                    dl = anime.downloaded_counts([a.id for a in items])
                    card = lambda a: _reject_card(a, smap.get(a.id, []), dl.get(a.id, 0))   # noqa: E731
                groups = group_by_quarter(items)
                if len(groups) == 1:          # 只有一季（季度小结点的都是）：不套折叠，直接铺卡片
                    with ui.element("div").classes("cover-grid w-full"):
                        for a in groups[0][1]:
                            card(a)
                    return
                expand_collapse_bar(_pop, _render_pop)
                exp = _pop["expand"]
                for i, (gq, qi) in enumerate(groups):
                    _quarter_group(gq, _pop["open"].get(gq, i == 0 if exp is None else exp),
                                   lambda qi=qi: [card(a) for a in qi],
                                   lambda v, gq=gq: _pop["open"].__setitem__(gq, v), count=len(qi))

        # ---- 事件处理（闭包，直接引用上面的刷新函数）----
        def _approve(anime_id, sel=None):
            async def h():
                pref = (sel.value if sel is not None else "") or ""
                n = await subscribe_gated(anime_id, "confirm", pref)   # E-52 的闸，四个入口共用
                if n is None:
                    return
                refresh_all()
                ui.notify(f"已确认，补下 {n} 集" + (f"（源：{pref}）" if pref else ""), type="positive")
            return busy(f"anime-dl:{anime_id}", h, fail="确认下载失败")

        def _reject(anime_id):
            def h():
                anime.reject_anime(anime_id)
                refresh_all()
                ui.notify("已忽略，移到『已忽略』页", type="positive")
            return h

        def _restore(anime_id):
            async def h():
                n = await restore_anime_gated(anime_id)     # E-52 的闸在里面，两个入口共用
                if n is None:
                    return
                refresh_all()
                ui.notify(f"已恢复到『订阅中』，补下 {n} 集", type="positive")
            return busy(f"anime-dl:{anime_id}", h, fail="恢复订阅失败")

        def _del_files(anime_id, name, cnt):
            async def h():
                # (E-73) 以前这里误抄了单集删除的文案（"这一集…删的是这一条种子"）。整部删完后这些集一份不剩，
                # 都成了"该集已删"：恢复订阅、换源兜底、补下都不会再为它们下别的版本。
                if not await confirm(f"删除《{name}》的 {cnt} 个已下文件？",
                                     "通过 qB 连同硬盘文件一起删除，不可撤销。\n"
                                     "删掉后这些集就算『不要了』：以后恢复订阅，后台也不会再自动下这些集的其它版本"
                                     "（要哪一集就到详情页对准那一条点『下载』）。",
                                     ok_label="删除文件", ok_icon="delete_forever"):
                    return
                r = await anime.delete_anime_files(anime_id)
                refresh_all()
                if not r or not r["total"]:
                    ui.notify("没删成（qB 未连上或已无文件）", type="warning")
                elif r["left"]:
                    # qB 对不认识的种子也回成功：已经不在 qB 里的（归档了、或在 qB 里手动移除过）删不到文件，如实说
                    ui.notify(f"删了 {r['deleted']} 个；另有 {r['left']} 个已经不在 qB 里、文件没删，"
                              f"要自己去删：{'；'.join(r['paths'][:3])}", type="warning", timeout=0,
                              close_button="知道了")
                else:
                    ui.notify(f"已删除 {r['deleted']} 个文件", type="positive")
            return h

        def _redownload(tid):
            async def h():   # force 重下一条已删除种子，找回文件
                ok = await anime.download_anime_torrent(tid, force=True)
                refresh_all()
                ui.notify("已重新下载" if ok else "重新下载失败（qB 未连上 / 种子不可用）",
                          type="positive" if ok else "warning")
            return busy(f"anime-tor:{tid}", h, fail="重新下载失败")

        def _unexclude(tid):
            def h():   # 取消排除：把 excluded 放回待下
                anime.unexclude_torrent(tid)
                refresh_all()
                ui.notify("已恢复到待下", type="positive")
            return h

        def _bind(anime_id, inp):
            async def h(e):
                bid = parse_bgm_id(inp.value or "")
                if bid is None:
                    ui.notify("请粘贴 bgm 链接或数字 ID", type="warning")
                    return
                # 走 busy_action：**从回显闸就开始包**。(R27) 原来只包了下半段，
                # 而 `require_bind_confirm` 第一句就是 `enrich.fetch_by_id`（预算 120 秒）——
                # bgm 慢或不通时那 120 秒里按钮不 loading、也没有去重键，用户连点就会
                # 叠出两个「绑定到《X》？」确认框、两条协程各跑一遍 fetch。
                async def _go():
                    # 【绑定前回显】与详情页同一道闸（共用 layout.require_bind_confirm）：
                    # 这里是『待识别』列表里的绑定按钮，同样会触发身份合并、同样会删掉另一条番。
                    if not await require_bind_confirm(anime_id, bid):
                        return
                    # 【必须在识别之前记下旧目录】待识别的番 jp_name/display_name 都是空的，
                    # apply_bgm_meta 的 keep_path 只冻结【已有值】的字段，挡不住它们被 bgm 名整体写入
                    # → 归档目录当场就变了。不问搬迁的话，之前下好的集会被静默遗弃在旧目录，
                    # 同一部番裂成两个文件夹（详情页那条路径一直是问的，这里漏了）。
                    old_path = anime.anime_save_path(anime_id)
                    _rep: dict = {}    # 收『这次绑定冻结了哪些字段』，见 core 里 report 出参的说明
                    ok = await anime.bind_anime_bgm(anime_id, bid, report=_rep)
                    refresh_all()
                    # 【冻结了就别报绿】(R22) 有已归档文件时 keep_path 会把番名/季度全冻住，
                    # 而用户来点这个按钮多半正是为了纠正认错的名字 —— 报成功等于骗他。
                    _msg = ("绑定失败：ID 不存在或取不到 bgm 数据" if not ok
                            else ("已绑定，但这一部有【已归档】的文件搬不动 —— 片名/目录保持原样，只换了 bgm 与封面简介。要一并改名：先在 qB 里重新添加那些种子（或手动移动文件），再绑一次" if _rep.get("frozen") else "已绑定并识别 ✓"))
                    ui.notify(_msg, type=("negative" if not ok
                                          else "warning" if _rep.get("frozen") else "positive"))
                    if ok:
                        await maybe_relocate_anime(anime_id, old_path, refresh_all)
                await busy_action(e.sender, f"bind:{anime_id}", _go,
                                  fail="绑定失败")
            return h

        def _refail(anime_id):
            async def h(e):
                # 走 busy_action：识别预算 120 秒，期间按钮无反应会被连点（同详情页理由）
                async def _go():
                    old_path = anime.anime_save_path(anime_id)   # 同 _bind：识别成功会改归档目录
                    # 【必须走 manual_enrich】这里曾直接调 enrich_anime，不清 enrich_tries：
                    # 试满 5 次的番点了这个按钮只当场试一次，此后仍然一次都不自动重试，
                    # 而详情页那个同名按钮是清的——同一个操作两个页面两种行为。
                    ok = await anime.manual_enrich(anime_id)
                    refresh_all()
                    ui.notify("识别成功 ✓" if ok else "还是没识别到（可手动粘贴 bgm 链接绑定）",
                              type="positive" if ok else "warning")
                    if ok:
                        await maybe_relocate_anime(anime_id, old_path, refresh_all)
                await busy_action(e.sender, f"refail:{anime_id}", _go,
                                  fail="识别失败")
            return h

        async def _download_all(e):
            # 【补下全部要防重入】它可能跑几十秒，而同文件 `_reident`（『刷新资料』）早就有现成写法。
            # 连点会叠出多轮并发补下：同一集被多轮各挑一次候选，qB 侧靠 409 兜着，
            # 但日志与"已触发 N 集"的数字会变得没法解释。
            async def _go():
                n = await anime.download_all_pending()
                refresh_all()   # 含 manage_panel，好让季度小结的已下/待下计数也即时更新
                ui.notify(f"已触发补下 {n} 集", type="positive")
            await busy_action(e.sender, "download-all", _go, fail="补下失败")

        async def _qb_sync_now(e):
            """『下载状态』的立刻刷新：主动向 qB 拉一次在下种子的进度，不必等后台轮询（默认间隔可能上千秒）。

            【走 busy_action】(R36 体检 ux-2) 这个按钮被按下的典型时机恰恰是"我觉得 qB 那边不对劲"，
            也就是最可能走满 `_QB_TOTAL_TIMEOUT`（45 秒）的那一次 —— 以前从头到尾没碰过按钮元素，
            同一行另外两个按钮都有反馈，只有它是 45 秒死键。异常也交给 busy_action 兜（fail=同步失败）。
            """
            if not config.QB_ENABLED:
                ui.notify("qB 未启用（去设置页开启『发送种子到 qB』）", type="warning")
                return
            if engine.sync_busy(AnimeTorrent):
                # 后台那一轮正在跑。不排队等它：sync 对"qB 里查不到的种子"要连续两轮 miss 才判死，
                # 两轮压在一起会把宽限窗口抹平（见 engine._sync_locks）。这里直接告诉用户"已经在同步了"。
                ui.notify("已有一轮同步在跑，稍等片刻再看", type="info")
                return

            async def _go():
                n = await anime.sync_qb_status(manual=True)
                _refresh_overview(charts=False)              # 刷计数区，不重建环图（保住图例排除态）
                inflight_panel.refresh()                     # 『正在下载』列表的进度条也跟着更新
                if n is None:
                    # 【None ≠ 0】没能问到 qB（连不上/超时）。busy_action 的 except 接不住它：
                    # 整条链从头到尾不抛异常（理由见 engine.sync_qb_status 的三态说明）。
                    ui.notify("没能问到 qB（连不上或超时），本次一行都没改。"
                              "检查设置页的 qB 地址与账号密码，或看日志页。", type="negative")
                else:
                    ui.notify(f"已同步 {n} 条种子的进度" if n else "没有正在下载的种子",
                              type="positive")
            # 先一句 toast 再转圈（核实意见）：这个按钮所在的面板每 30 秒被定时器重建，loading 只活到下一个
            # tick；能盖住整段 45 秒的是 toast —— 与同页『刷新资料』的写法一致。
            ui.notify("正在向 qB 拉最新进度…（qB 不通时最长约 45 秒）", type="info")
            await busy_action(e.sender, "qb-sync-anime", _go, fail="同步失败")

        def _reident(seasons):
            async def h():
                reident_dlg.close()
                scope = {1: "当季", 2: "近半年", 4: "近1年", None: "全部"}.get(seasons, "")

                async def _go():
                    ui.notify(f"正在刷新元数据（{scope}）…走 bgm，可能要一会儿。"
                              "已绑好的番只刷资料、不会改绑定；没认出来的会再试一次", type="info")
                    cnt = await anime.reenrich_scope(seasons)
                    _refresh_overview(charts=True)   # 重识别改了数据，连图表一起刷
                    ui.notify(f"完成：{cnt} 部刷到了 bgm 资料", type="positive")
                # 走 busy_action：整轮 bgm 遍历可能跑几分钟，按 key 去重挡连点（也挡两个标签页同时点），
                # 异常给『刷新资料失败』而不是静默。btn 传 None：触发按钮在 overview_tail 里、每 30 秒被重建，
                # loading 留不住，进度靠 toast 表达（同 _qb_sync_now 的理由）。
                await busy_action(None, "reident-anime", _go, fail="刷新资料失败")
            return h

        # 『刷新资料』的范围选择 (r39 U15)：建在 page 级、只建一次、内容静态 —— 不随 overview_tail 的 30 秒重建消失，
        # 里面按钮作处理器槽位，长操作跑完时完成/失败提示一定发得出来。
        reident_dlg = ui.dialog()
        _rb, _rf = dialog_box(reident_dlg, "刷新资料", "按 bgm 重新拉封面、评分、总集数、放送日。已经绑好的番只刷资料，不会改绑定。",
                              icon="sync")
        with _rb:
            for _lb, _ss, _d in (("刷新当季", 1, "只刷这一季"), ("刷新半年", 2, "近 2 季"),
                                 ("刷新一年", 4, "近 4 季"), ("刷新全部", None, "要跑几分钟")):
                with ui.button(_lb, on_click=_reident(_ss)).props("flat color=primary").classes("opt"):
                    ui.label(_d).classes("text-xs text-gray-400")
        with _rf:
            ui.button("取消", on_click=reident_dlg.close).props("flat")

        def _card_cover(a, *, dim: bool = False, status=None, sources=None, prog=None, missing=None, bad=0):
            """番剧卡片的封面区（番剧表/待确认/已忽略共用），摆法与剧场版同一份（layout.cover_box）：
              · 左上：要引起注意的 —— 状态 status=(文案, 颜色, 悬停说明或 None)、缺集；正常追着的番这里是空的；
              · 右上：bgm 评分，下面叠季号（番名里已经写了第几季的不再重复）；
              · 右下：收藏的心形；
              · 底部：已下/应有的集数 + 进度条，右边是『已下齐』、非 TV 类型、几个源
                （只有番剧表给 prog；missing＝缺集，见下；bad＝失败/停滞的种子条数，只改悬停说明）。
            dim：封面置灰（番剧表里的已忽略番）。返回容器，调用方可再挂点击。"""
            fin = None
            if a.finished_at:
                # 开了『下齐后停止自动下新集』时写明停订：那是行为变化，不写的话它和正常追番的番
                # 长得一样，用户只会觉得"它好久没更新了"。说明与详情页同一份（layout.finished_tip）。
                fin = ("已下齐·停订" if config.ANIME_FINISH_UNSUB else "已下齐", "teal",
                       finished_tip(a, "进详情页点『继续订阅』"))
            sl = season_label(a)
            # 【已下/可下】分子＝已发给 qB 的不同正集号数，分母＝库里见过的不同正集号数。
            # 按【集号】数而不是按种子条数：同一集常有好几个源各一份，按条数数出来的比值没有意义。
            #   · 分子 < 分母 → 有集号还没到手（锁定源锁太死 / 关键词没匹配上 / 卡在缓冲窗口）
            #   · 分母 > bgm 记的总集数 → 集号本身就不对（别的季的正片挂到了这条记录下面）
            # 【缺集】missing＝按开播日推算应已播出、库里却一条种子都没见过的集（core.anime.missing_episodes）。
            # 有缺集时分母改成"应有集数"＝库里见过的 + 缺的，这样 7/7 会显示成 7/12——
            # 否则采集停过、锁定源断更漏下的集永远看不出来（比值是满的、还是蓝色）。
            foot, gap = {}, None
            if prog:
                _have, _seen = prog
                _tot = a.total_episodes or 0
                _over = bool(_tot and _seen > _tot)
                _den = _seen + len(missing or ())
                _sub = anime.is_subscribed(a)
                # 红＝集号超出 bgm 记载、橙＝缺集或还有集没到手、蓝＝正常（都到手了）；
                # 没在追的番（待确认/已忽略/已下齐停订）没到手是预期的，不标橙（r37 #18）
                _c = "red" if _over else ("blue" if _have >= _den else "orange" if _sub else "blue-grey")
                if not _sub and _have < _den and not _over:
                    _tip = (f"已下 {_have} 集 / 库里有 {_seen} 集的种子"
                            + (f"；bgm 记 {_tot} 集" if _tot else "")
                            + "。这部番没在追（待确认 / 已忽略 / 已下齐停订），后台不会自动下它；"
                              "要追就进详情页确认或恢复订阅")
                elif missing:
                    # (r39 F8) 槽位被别季旧种子占着的缺集补齐也下不了，单独说、不引导去补齐（见 core.anime.slot_held_gaps）。
                    # 只有带缺集的卡片才多一条 SQL（真库几部），不为它改 progress_and_gaps 的返回形状。
                    _held = anime.slot_held_gaps({a.id: missing}).get(a.id, [])
                    _free = [e for e in missing if e not in _held]
                    _tip = (f"已下 {_have} 集 / 应有 {_den} 集：缺第 {ep_ranges_text(missing)} 集"
                            + ((f"——其中第 {ep_ranges_text(_free)} 集" if _held else "——")
                               + "按 bgm 开播日推算早该播了，库里却一条种子都没有。"
                               "采集停过一阵（RSS 只留最近几天）或锁定的源中途断更都会这样；"
                               "进详情页点『自动补齐』（当前下载源搜不到时会列出别的组有哪些集，挑一个就能补）" if _free else "")
                            + ((f"{'；' if _free else '——'}第 {ep_ranges_text(_held)} 集的槽位被别的季的旧种子占着，"
                                "补齐也下不了：进详情页把占槽的旧种子标为『不属于本季』（文件不动）") if _held else ""))
                else:
                    _tip = (f"已下 {_have} 集 / 库里有 {_seen} 集的种子"
                            + (f"；bgm 记 {_tot} 集" if _tot else "；bgm 未给总集数")
                            + ("。集号超出 bgm 记载——多半有别的季的正片挂到了这条记录下面，"
                               "进详情页看『各源的集号范围』" if _over else
                               ("。还有集号没到手：可能是锁定源锁太死、版本关键词没匹配上，"
                                "或还在缓冲窗口里" if _have < _seen else
                                # 进度分子按 HAVE_STATUSES 数、含 stalled：停滞的集算"交给 qB 了"，不能说都到手了
                                ("。都到手了" if not bad else "。集号都交给 qB 了，但其中有失败/停滞的，见左上角"))))
                # 超出时写明 bgm 的总集数：满格的 14/14 红着没有解释，用户会当成缺集或失败
                # 【分母写 bgm 的总集数】以前写"库里见过几集"：追到第 12 集的 24 集番显示 12/12，看着像追完了
                foot = {"left": (f"{_have}/{_den} · bgm {_tot}" if _over else
                                 f"{_have}/{_tot if _tot >= _den else _den}" if _tot else f"{_have}/?"), "tip": _tip,
                        "pct": _have / max(1, _tot if _tot >= _den else _den),
                        "tone": {"red": "bad", "orange": "warn", "blue-grey": "mute"}.get(_c, "ok" if fin else "")}
                if missing and _sub:
                    gap = (f"缺 {len(missing)} 集", "orange", _tip)
                elif _sub and _have < _den and not _over:
                    gap = (f"差 {_den - _have} 集", "orange", _tip)     # 有种子但没下：锁源、关键词挡住，或还在缓冲窗口
            _p = getattr(a, "platform", None)
            _src = sources or []
            _bits = [fin[0] if fin else "", _p if _p and _p != "TV" else "", f"{len(_src)} 源" if _src else ""]
            foot["right"] = " · ".join(x for x in _bits if x)
            if not foot.get("tip"):
                foot["tip"] = ("来源：" + " · ".join(_src)) if _src else ""
            elif _src:
                foot["tip"] += "\n来源：" + " · ".join(_src)
            if fin:
                foot["tip"] = fin[2] + "\n" + foot["tip"]
            return cover_box(a.cover_url, dim=dim, top_left=[status, gap],
                             top_right=[rating_spec(a.rating),
                                        (sl, "purple", None) if sl and not season_from_name(name_of(a)) else None],
                             foot=foot if foot["right"] or foot.get("left") else None, heart=lambda: favs.heart(a))

        def _card_title(a, struck: bool = False):
            """番剧卡片上的番名（layout.cover_title）。struck：灰色删除线（已忽略）。"""
            return cover_title(name_of(a), struck)

        def _bad_map():
            """{anime_id: 失败/停滞的种子条数}。判据就是 KPI『失败/异常』与 _open_failed 用的那一个
            （failed_rows：status ∈ error/stalled），不另写谓词、不排除退避中的行——否则又是『卡上 0、点开 N 条』。"""
            return Counter(r["anime_id"] for r in anime.failed_rows())

        def _anime_card(a, sources=None, prog=None, missing=None, bad=0, note=None):
            # 一部番一张卡：封面（四角徽标）+ 番名。整张卡可点进详情（徽标的 tooltip 照常悬停可看）。
            # 与详情页、已忽略页同一套词（r37 #18）：超期忽略(rejected 且未确认，按开始使用日自动判) / 已忽略(人工)；
            # 还没识别出 bgm 的叫『待识别』（与剧场版卡片同色），不是『待确认』
            status = ((("超期忽略", "grey", "开播早于『开始使用日』，自动判的忽略。改开始使用日或点『恢复订阅』都能放回来")
                       if not a.confirmed else ("已忽略", "grey", None)) if a.rejected else
                      ("待识别", "red", "bgm 没匹配上，去『待识别』手动绑定") if a.bangumi_id is None else
                      ("待确认", "orange", None) if not a.confirmed else
                      # 在追的番左上角本来是空的：有失败/停滞时标出来，否则它与等缓冲窗口的橙色 5/6、
                      # 甚至蓝色 6/6（停滞算进了分子）分不开
                      (f"失败/停滞 {bad}", "red", "有下载失败或长期停滞的种子（与仪表盘『失败/异常』同一批）。"
                                                  "进详情页重下，或换一个版本") if bad else None)
            with ui.card().tight().classes("cover-card cursor-pointer w-full").props("tabindex=0").on(
                    "click", lambda aid=a.id: open_detail(aid)).on(
                    "keydown.enter", lambda aid=a.id: open_detail(aid)):
                _card_cover(a, dim=a.rejected, status=status, sources=sources, prog=prog, missing=missing,
                            bad=bad)
                with ui.column().classes("px-3 py-2 gap-1 w-full"):
                    _card_title(a, struck=a.rejected)
                    if note:      # (文案, 是不是该留意)，见 core.schedule.card_notes
                        ui.label(note[0]).classes("text-xs num " + ("text-orange-400" if note[1] else "text-gray-400"))

        # ---- 页面布局 ----
        tabs, _set_tab_count = page_tabs(_TABS_DEF)

        def _count_tabs():
            """标签上的小数字：要人动手的两个（待确认 / 待识别）各有几部。"""
            if db.is_data_down():
                return
            n = anime.todo_counts()
            _set_tab_count("confirm", n["confirm"])
            _set_tab_count("fail", n["fail"])
        _count_tabs()

        def _build_overview():
            """仪表盘的摆法：宽屏两栏；手机一列，顺序由各区块的 o2~o7 定（见 theme.css 的 .dash）。
            横幅与运行状态排在变长的列表之前：生产没配推送时，页面是唯一能看到"出事了"的地方。"""
            _ov_snap.clear()
            overview_head()
            alerts_panel()
            fav_strip()
            with ui.element("div").classes("dash"):
                with ui.element("div").classes("dash-side"):
                    overview_tail()
                    inflight_panel()
                    charts_panel()
                    status_panel()
                with ui.element("div").classes("dash-main"):
                    schedule_panel()
                    recent_panel()
            _ov_snap.clear()

        # 懒加载：首屏只构建当前 tab 的内容；切到别的 tab 首次才建（6 个面板 → 1 个，砍首屏构建/推送）。
        # 面板都是 @ui.refreshable，未构建过的 .refresh() 是安全 no-op，所以刷新逻辑无需改动。
        _builders = {
            "overview": _build_overview,
            "manage": _build_manage_tab, "confirm": confirm_panel,
            "fail": fail_panel, "reject": reject_panel,
            # 源组改了，仪表盘上的『订阅源组』要跟着变（它不跟 30 秒定时器）：建过才记，没建过的首次打开自然是新的
            "sources": lambda: render_sources(lambda: "overview" in _built and _dirty.add("overview")),
        }
        _slots: dict = {}
        _built: set = set()

        def _build_tab(key):
            if key in _built or key not in _slots:
                return
            _built.add(key)
            with _slots[key]:
                _builders[key]()

        start = t if t in _TAB_KEYS else (
            config.ANIME_DEFAULT_TAB if config.ANIME_DEFAULT_TAB in _TAB_KEYS else "manage")
        with ui.tab_panels(tabs, value=start).props("keep-alive transition-prev=fade transition-next=fade transition-duration=120").classes("w-full"):
            for _k in _TAB_KEYS:
                _slots[_k] = ui.tab_panel(_k)   # 空面板本身作容器，懒建时直接填入（不套内层 div，保持 tab-panel 原生行距）

        def _on_tab(e):   # 切 tab：写 URL(不重载，刷新后仍停在此 tab) + 首次构建；已建过的切回来刷新显示最新
            ui.run_javascript(f"history.replaceState(null,'','?t='+encodeURIComponent('{e.value}'))")
            already = e.value in _built
            _build_tab(e.value)
            if e.value in _dirty and not db.is_data_down():     # 离开期间有过操作：整页补刷（见 refresh_all）；停摆时留到恢复后
                _dirty.discard(e.value)
                _TAB_REFRESH[e.value]()
            elif already:
                # 待确认/待识别：数据真变了才重建（理由见 _TAB_SIG）；停摆/维护时不撞库
                if (not db.is_data_down() and e.value in _TAB_SIG
                        and _TAB_SIG[e.value]() != _seen.get(e.value)):
                    _TAB_REFRESH[e.value]()
                else:
                    _refresh_live(e.value)
        tabs.on_value_change(_on_tab)
        _build_tab(start)   # 构建首屏 tab

        # 【immediate=False】(R36 体检) NiceGUI 的 ui.timer 默认 immediate=True：回调在浏览器 socket 握手
        # 那一刻就跑一次，而页面内容几十毫秒前刚构建完 —— 实测那一次把 34 条 SQL / 157 ms 的仪表盘
        # 逐字重建了第二遍（前后 DOM 归一后完全相同）。首屏由构建给，定时器只管之后的 30 秒一刷。
        ui.timer(30.0, refresh_timer, immediate=False)  # 只刷当前可见 tab 的实时区（见 refresh_timer）
