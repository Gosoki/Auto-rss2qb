"""番剧详情组件：render_anime_detail 渲染进列表页的悬浮框(dialog)，不再有独立页路由。"""
import itertools
import json

from nicegui import ui

from core import anime, engine
import config
from .layout import (SEVERITY_COLOR, WEEKDAY_CN, busy, busy_action, confirm, require_bind_confirm,
                     ep_label, human_size, ep_ranges_text, ep_str, finished_tip, meta_card,
                     name_of, named, page_dialog, parse_bgm_id, wait_dialog,
                     qb_live_text, season_label, source_options, torrent_status_cn,
                     warn_banner)

# 正在补齐的番 id。挂模块级而不是弹窗闭包里：闭包随详情弹窗重建而重置（关掉再打开就绕过了），
# 而补齐是几十秒的多站搜索 + 批量入库。模块级还顺带挡住"多个标签页对同一部番同时点"。
_backfill_running: set = set()


def notify_relocate_anime(rep):
    """把 relocate_anime 的结果转成用户提示（番剧侧唯一一份，两个页面共用）。"""
    if rep.get("error"):
        ui.notify(f"移动失败：{rep['error']}", type="negative")
        return
    parts = []
    if rep.get("moved"):
        parts.append(f"已移动 {rep['moved']} 集到新目录")
    if rep.get("redownload"):
        # (r39 Q2) 不写『连不上』：连不上走上面的 error 分支、一行都不动，这里只可能是 qB 说没有。
        # 也不许诺『待重下到新目录』：flush 只重下在订阅中、符合锁定源和版本关键词的，待确认/已忽略的番不会。
        parts.append(f"{rep['redownload']} 集 qB 里已没有这条种子（多半是下完后被移除）→ 已清成待下"
                     "（在订阅中、符合锁定源和版本关键词的才会自动重下；待确认或已忽略的要先确认或恢复订阅）")
    if rep.get("in_place"):       # (r39 Q2) 文件本就在当前目录：relocate 不碰它们，说一声免得用户以为漏了
        parts.append(f"{rep['in_place']} 集 qB 已不跟踪、文件本就在当前目录，未改动")
    if rep.get("failed"):
        parts.append(f"{rep['failed']} 集移动被拒（{rep.get('fail_code')}：新目录不可写，未改动）")
    if rep.get("stalled_kept"):   # 停滞集有意不动：不降级、不自动重下，但要告诉用户文件没跟着走
        parts.append(f"{rep['stalled_kept']} 集处于停滞、未移动（保留停滞标记，未自动重下）")
    if rep.get("special_kept"):   # 特别篇/未知集：清成待下也没有路径会再下它（E-4），所以不动，要说清
        # 【出路不能是"点『下载』"】(R34 对抗审计) 这些行仍是 sent，force 也被 TRACKED 短路，点了只会
        # 弹"下载失败"。能走通的是：先『删除』（qB 不认识它 → 只标记、文件留在旧目录）再『下载』；
        # 或者手动把文件搬到新目录、状态不动。它们**不进**下面任何一句清理/处理提示——
        # 那是唯一的一份，行还指着它。
        parts.append(f"{rep['special_kept']} 条特别篇/未知集 qB 未跟踪、未移动（这类不会自动重下；"
                     "要搬到新目录：先对准那条点『删除』（只标记，文件留在原处）再点『下载』，"
                     "或手动把文件挪过去、状态不用改）")
    if rep.get("foreign_kept"):   # (E-77 C) 标了『不属于本季』的：自动路径永不下它，清成待下就回不来了，同样不动
        # 与特别篇同理：那是这一条唯一的一份、行还指着它，不进下面任何一句清理提示
        parts.append(f"{rep['foreign_kept']} 条标了『不属于本季』的 qB 未跟踪、未移动（它们不会自动重下；"
                     "要搬就手动把文件挪过去、状态不用改）")
    if rep.get("delivering"):     # 正在交付给 qB 的集：路径在交付前就定死了，搬不了也不能碰
        parts.append(f"{rep['delivering']} 集正在交付给 qB、未移动"
                     "（它会先落到旧目录，交付完成后再点一次『编辑季度』即可搬过来）")
    msg = "；".join(parts) or "无需移动"
    warn = bool(rep.get("redownload") or rep.get("failed")
                or rep.get("stalled_kept") or rep.get("special_kept") or rep.get("foreign_kept")
                or rep.get("delivering"))
    # (r39 Q2) 旧的一句『旧文件在 {old_path} 需你手动清理』有两处会删掉唯一一份：『搬回来』入口里
    # old_path 就是当前目录；而且一个目录里可能还混着停滞/特别篇/移动被拒/交付中的文件，整目录删就全没了。
    # 现在目录只取【实际被清的那几集】所在处（engine 给的 redownload_dirs），并写明下完再删、只删这几集。
    if rep.get("redownload") and rep.get("redownload_dirs"):
        if rep["redownload_dirs"] == ["原目录未记录"]:   # (r39 F4) 全是没记 save_path 的老行：别把这几个字拼得像一个路径
            msg += (f"。⚠️ 这 {rep['redownload']} 集原来放在哪里没有记录，等新目录下完后自行核对"
                    "（下完前旧文件如果还在，那是唯一一份）")
        else:
            msg += (f"。⚠️ 这 {rep['redownload']} 集的旧文件（如果还在）在 {'、'.join(rep['redownload_dirs'])}："
                    "等新目录重新下完再删，下完前那是唯一一份；只删这几集，别整目录删")
        # (r39 F1) 不断言『该目录里』：这几类行在哪个目录没有逐一核对，只提醒它们也没跟着搬
        if any(rep.get(k) for k in ("stalled_kept", "special_kept", "failed", "delivering")):
            msg += "；另有停滞、特别篇、移动被拒或交付中的文件没跟着搬、仍在用，删之前认准是哪几集"
        if rep.get("foreign_kept"):   # (E-77 C) 别季那几条的集号可能与被清的这几集相同，最容易被当成旧文件删掉
            msg += "；标了『不属于本季』的文件也没跟着搬、仍在用，别当成这几集的旧文件删"
    # (r39 F1) 只用停滞行自己的目录（engine 已排除特别篇与当前目录），不用 old_path：那是被清行与停滞行的并集
    if rep.get("stalled_kept") and rep.get("stalled_dirs"):
        msg += f"。⚠️ 停滞的半成品留在 {'、'.join(rep['stalled_dirs'])}，需你手动处理"
    # 带着旧目录、要人自己去处理的：不自动消失（目录只在这条提示里出现，几秒就没了等于没说）
    ui.notify(msg, type="warning" if warn else "positive",
              **(dict(timeout=0, close_button="知道了") if warn else {}))


# 清理清单的两个框在手机上整屏显示（等同 Quasar 的 maximized，但只在窄屏生效；服务端拿不到视口宽度，只能交给 CSS）。
# 卡片撑满后按钮落在最底下，清单在中间滚。
_CLEANUP_DLG_CSS = """
@media (max-width: 599.98px) {
  .cleanup-dlg .q-dialog__inner--minimized { padding: 0; }
  .cleanup-dlg .q-dialog__inner > .q-card { width: 100vw; max-width: 100vw !important; height: 100%;
    max-height: 100% !important; border-radius: 0; }
}
"""
ui.add_css(_CLEANUP_DLG_CSS, shared=True)


def _ep_span_text(eps) -> str:
    """『第 a–b 集』里的 a–b（只有一集时就是那一集）。"""
    eps = sorted(e for e in eps if e is not None)
    if not eps:
        return "?"
    a, b = ep_str(eps[0]), ep_str(eps[-1])
    return a if a == b else f"{a}–{b}"


def _cleanup_tail(kind: str, items: list) -> str:
    """清理框末尾那段（C3 / C3f）。"""
    if kind == "foreign":
        return ("这些已经标了『不属于本季』，是别的季的正片，不占本季的集号；本季每一集照常下、照常补。"
                "删掉后你盘上可能就没有那一季的这几集了。")
    it = items[0]
    return (f"删掉的是『{it['drop_src']}』的第 {_ep_span_text(i['drop_ep'] for i in items)} 集，"
            f"这些内容在『{it['keep_src']}』里是第 {_ep_span_text(i['keep_ep'] for i in items)} 集，留着。"
            f"以后『{it['drop_src']}』这几个号不再自动下；想要回某一份，在那一行点『下载』。")


class _CleanupList:
    """清理清单（勾选 / 删哪份 / 大小 / 留哪份），『看清单并清理』框与『只下 X』框共用这一个组件。

    打开后 probe() 在后台查一次 qB：填大小、把留下那份核不过的锁成不可勾。查完之前与 qB 连不上时 ready=False，
    调用方据此禁用删除按钮。on_change：勾选数或大小变了时回调（调用方用来改按钮文字）。"""

    def __init__(self, kind: str, pv: dict, on_change=None):
        self.kind, self.on_change = kind, on_change
        self.items = [dict(it) for it in pv["items"]]
        self.skipped = list(pv.get("skipped") or [])
        self.on = {it["drop_id"]: bool(it["checked"]) for it in self.items}
        self.qb = None          # None=还在查 / True / False=连不上
        self.warn = list(pv.get("warn") or [])

    @property
    def ready(self) -> bool:
        return self.qb is True

    def picks(self) -> list:
        return [(it["drop_id"], it["drop_hash"], it["keep_id"], it["keep_hash"]) for it in self.items
                if self.on.get(it["drop_id"]) and not it.get("locked")]

    def tail_text(self) -> str:
        """C3 / C3f：『删掉的是第 a–b 集』按此刻勾着且没锁的那几份算（没勾时按全部），和真正要删的对得上。"""
        ids = {p[0] for p in self.picks()}
        return _cleanup_tail(self.kind, [it for it in self.items if it["drop_id"] in ids] or self.items)

    def size_text(self, only_checked: bool = True) -> str:
        sel = [it for it in self.items if not only_checked or (self.on.get(it["drop_id"]) and not it.get("locked"))]
        if self.qb is not True:
            return "大小待查"
        known = [it["size"] for it in sel if it.get("size")]
        return human_size(sum(known)) if known else "—"

    def _changed(self):
        self.summary.refresh()
        if self.on_change:
            self.on_change()

    def _toggle(self, drop_id, v):
        self.on[drop_id] = bool(v)
        self._changed()

    def _toggle_all(self, v):
        for it in self.items:
            if not it.get("locked"):
                self.on[it["drop_id"]] = bool(v)
        self.rows.refresh()
        self._changed()

    def render(self) -> None:
        self.summary()
        self.rows()
        if self.skipped:
            with ui.expansion(f"不删的 {len(self.skipped)} 份", icon="block").classes("w-full text-sm"):
                for sk in self.skipped:
                    ui.label(f"{sk['src'] or '—'} 第 {ep_str(sk['ep'])} 集：{sk['reason']}").classes(
                        "text-xs text-gray-400 break-all")

    @ui.refreshable_method
    def summary(self) -> None:
        n = len(self.picks())
        free = [it for it in self.items if not it.get("locked")]
        with ui.row().classes("items-center gap-2 w-full no-wrap"):
            ui.checkbox("全选", value=bool(free) and n == len(free),
                        on_change=lambda e: self._toggle_all(e.value)).props("dense")
            ui.label(f"已勾 {n} 份 · 共 {self.size_text()}").classes("text-xs text-gray-400")
            if self.qb is None:
                ui.spinner(size="1em").classes("text-gray-400")
        for w in self.warn:
            ui.label(w).classes("text-xs text-amber-400")

    @ui.refreshable_method
    def rows(self) -> None:
        # 超过 8 行时表格内部滚动，按钮留在底下看得见
        box = ui.column().classes("w-full gap-0")
        if len(self.items) > 8:
            box.classes("overflow-y-auto").style("max-height:min(50vh,22rem)")
        with box:
            for it in self.items:
                # 桌面一行四列（勾 / 删 / 大小 / 留）；手机两行：第一行勾+删+大小，第二行缩进写留哪份与提示
                with ui.element("div").classes(
                        "w-full flex flex-col sm:flex-row sm:flex-nowrap sm:items-start gap-x-3 py-1").style(
                        "border-bottom:1px solid rgba(255,255,255,.08)"):
                    with ui.row().classes("items-center gap-2 no-wrap min-w-0 sm:w-1/2"):
                        cb = ui.checkbox(value=self.on.get(it["drop_id"]) and not it.get("locked"),
                                         on_change=lambda e, i=it["drop_id"]: self._toggle(i, e.value)).props("dense")
                        cb.set_enabled(not it.get("locked") and self.qb is not False)
                        ui.label(f"删：{it['drop_src'] or '—'} 第 {ep_str(it['drop_ep'])} 集").classes(
                            "text-sm grow min-w-0 break-all")
                        ui.label(human_size(it["size"]) if it.get("size") else "—").classes(
                            "text-xs text-gray-400 shrink-0 text-right").style("min-width:4.5rem")
                    with ui.column().classes("gap-0 min-w-0 pl-8 sm:pl-0 sm:flex-1"):
                        ui.label(f"留：{it['keep_src']} 第 {ep_str(it['keep_ep'])} 集" if it["keep_id"] is not None
                                 else "别季，本季不受影响").classes("text-sm text-gray-400")
                        if it.get("note"):
                            ui.label(it["note"]).classes("text-xs text-amber-400")

    async def probe(self) -> None:
        r = await anime.cleanup_probe(self.items)
        self.qb = r["qb"]
        self.items = r["items"]
        for it in self.items:
            if it.get("locked"):
                self.on[it["drop_id"]] = False
        self.warn += r["warn"]
        self.rows.refresh()
        self._changed()


def _cleanup_report(kind: str, res: dict) -> tuple[str, str]:
    """执行结果 → (toast 文案, 类型)。qB 里早就没有的那几份不在这里说，由结果视图逐行列路径。"""
    parts = []
    if res["deleted"]:
        parts.append(f"已删掉 {len(res['deleted'])} 份（{human_size(res['bytes'])}）。"
                     + ("每一集都还留着一份。" if kind == "two" else ""))
    by: dict = {}
    for _, why in res["skipped"]:
        by[why] = by.get(why, 0) + 1
    parts += [f"{k} 份没删：{why}。" for why, k in by.items()]
    qb_down = [x for x in res["failed"] if x[1] == "qB 连不上"]
    if qb_down and len(qb_down) == len(res["failed"]) and not res["deleted"] and not res["gone"]:
        parts.append("qB 连不上，一份都没删。")
    elif res["failed"]:
        parts.append(f"{len(res['failed'])} 份 qB 没删成，可以再点一次。")
    bad = res["skipped"] or res["failed"]
    return "".join(parts) or "一份都没删。", ("warning" if bad or not res["deleted"] else "positive")


async def _copy_text(text: str) -> None:
    """带回执的复制（非安全上下文里 navigator.clipboard 不存在，ui.clipboard.write 会静默失败，同设置页那一处）。"""
    try:
        ok = await ui.run_javascript(
            "(async () => { try { await navigator.clipboard.writeText(" + json.dumps(text)
            + "); return true } catch (e) { return false } })()", timeout=3.0)
    except Exception:
        ok = False
    ui.notify("已复制路径" if ok else "浏览器不允许自动复制（局域网 http 属非安全上下文），请手动选中上面的路径复制",
              type="positive" if ok else "warning")


def _gone_view(gone: list, on_close) -> None:
    """qB 里早就没有了的那几份：只改了记录，文件可能还在盘上 —— 逐行给路径，让人自己去删。"""
    ui.label(f"另有 {len(gone)} 份 qB 里早就没有了，只改了记录，文件可能还在盘上：").classes("text-sm")
    paths = "\n".join(p for _, p in gone)
    ui.label(paths).classes("text-xs text-gray-400 select-all").style("white-space:pre-line;word-break:break-all")
    with ui.row().classes("w-full justify-end gap-2 flex-col sm:flex-row"):
        ui.button("复制路径", icon="content_copy", on_click=lambda: _copy_text(paths)).props(
            "flat color=primary").classes("w-full sm:w-auto")
        ui.button("关闭", on_click=on_close).props("flat").classes("w-full sm:w-auto")


async def _show_gone(gone: list) -> None:
    dlg = page_dialog()
    if dlg is None:
        return
    with dlg, ui.card().classes("gap-2").style("max-width:min(92vw,46rem)"):
        _gone_view(gone, lambda: dlg.submit(None))
    try:
        await wait_dialog(dlg)
    finally:
        dlg.delete()


async def run_cleanup(anime_id: int, kind: str, picks: list) -> dict:
    """执行 + 汇报（toast；有 qB 里早没了的另弹一个列路径的框）。『只下 X』框关掉之后用。"""
    res = await anime.cleanup_execute(anime_id, kind, picks)
    msg, typ = _cleanup_report(kind, res)
    ui.notify(msg, type=typ)
    if res["gone"]:
        await _show_gone(res["gone"])
    return res


async def cleanup_dialog(anime_id: int, kind: str, keep_src: str | None = None, after=None) -> dict | None:
    """详情页横幅『看清单并清理』：两套集号的重复份（kind="two"）/ 已标『不属于本季』的别季文件（kind="foreign"）。
    打开先列预览，后台查 qB 填大小与留下那份的核实结果（查完之前删除按钮禁用）；执行中框不关、按钮转圈防连点；
    qB 里早就没有的那几份换成结果视图列路径。after：执行过就调（刷新横幅与外层）。返回执行结果，没执行返回 None。"""
    pv = anime.cleanup_preview(anime_id, kind, keep_src)
    if not pv["items"]:
        ui.notify("没有要清理的了（可能刚被处理过）", type="info")
        return None
    dlg = page_dialog()
    if dlg is None:
        return None
    dlg.classes("cleanup-dlg")   # 手机上整屏（见 _CLEANUP_DLG_CSS），清单不被挤成一条缝
    state: dict = {"res": None, "busy": False}
    n_all = len(pv["items"])
    with dlg, ui.card().classes("gap-2 w-full").style("max-width:min(92vw,46rem)") as card:
        body = ui.column().classes("w-full gap-2 grow")
        with body:
            ui.label(f"删掉 {n_all} 份重复文件？" if kind == "two" else f"删掉 {n_all} 个别季文件？").classes(
                "font-bold")
            ui.label("通过 qB 连同硬盘文件一起删，不能撤销。"
                     + ("每一份右边写着留下的那份。" if kind == "two" else "")).classes("text-xs text-gray-400")
            lst = _CleanupList(kind, pv, on_change=lambda: _sync())
            lst.render()
            tail = ui.label(lst.tail_text()).classes("text-xs text-gray-400")
        acts = ui.row().classes("w-full justify-end gap-2 flex-col sm:flex-row")
        with acts:
            cancel = ui.button("取消", on_click=lambda: dlg.submit(None)).props("flat").classes("w-full sm:w-auto")
            _c = "negative"
            ok = ui.button("", icon="delete_forever").props(f"color={_c} unelevated").classes("w-full sm:w-auto")

    def _sync():
        n = len(lst.picks())
        ok.text = f"删掉勾选的 {n} 份"
        tail.text = lst.tail_text()
        ok.set_enabled(n > 0 and lst.ready and not state["busy"])

    async def _run():
        if state["busy"]:
            return
        state["busy"] = True
        ok.props("loading")
        cancel.set_enabled(False)
        dlg.props("persistent")
        _sync()
        try:
            res = await anime.cleanup_execute(anime_id, kind, lst.picks())
        except Exception as e:       # 库忙 / 删除内核出错：别让框卡在"执行中"关不掉（取消已禁用、persistent）
            state["busy"] = False
            cancel.set_enabled(True)
            dlg.props(remove="persistent")
            _sync()
            if after:
                after()              # 可能已经删了几份：刷新底下的列表，以页面上显示的为准
            ui.notify(f"清理中途出错，已删的以页面为准，可以关掉再看一次清单：{e}", type="negative")
            return
        finally:
            ok.props(remove="loading")
        state["res"] = res
        if after:
            after()
        msg, typ = _cleanup_report(kind, res)
        ui.notify(msg, type=typ)
        if not res["gone"]:
            dlg.submit(res)
            return
        # 框不关，换结果视图：qB 里早就没有的那几份逐行列路径
        body.clear()
        acts.delete()
        with body:
            _gone_view(res["gone"], lambda: dlg.submit(res))

    ok.on_click(_run)
    _sync()
    with card:
        ui.timer(0.05, lst.probe, once=True)
    try:
        await wait_dialog(dlg)
    finally:
        dlg.delete()
    return state["res"]


def _keep_text(opts: dict) -> str:
    """删除确认框里"还要这一集、先不换"（keep）的说法（也用作删完的提示）：照 core.delete_options 给的事实说后台真的会做什么。"""
    lock, kw, nxt = opts["lock"], opts["kw"], opts["auto_next"]
    if not opts["sub"]:
        s = "这部番现在不在订阅中，后台不会自动下；要就在那一行点『下载』"
    elif opts["single"]:
        s = "开着『单部作品自动下』时，后台会再挑一份下"
    elif lock and opts["fallback"]:
        days = config.ANIME_LOCK_FALLBACK_DAYS
        s = f"『{lock}』以后补发这一集会自动下" + (f"；一直不发的话，满 {days} 天后停更兜底会再补一份" if days > 0 else "")
    elif lock and opts["lock_blocked"]:
        days = config.ANIME_LOCK_FALLBACK_DAYS
        s = (f"锁定组没发过这一集：会出现在锁源缺集提醒里；『{lock}』以后发了会自动下"
             + (f"；一直不发，满 {days} 天停更兜底可能用别的组补一份" if days > 0 else ""))
    elif lock:
        s = f"只等『{lock}』以后再发这一集（比如修正版）时自动下；别的组的这一集不会自动下，也不会提醒"
    elif nxt:
        s = f"交给后台：下一轮自动下『{nxt['source'] or '—'}』那份"
    elif opts["cands"]:
        s = "以后有新的版本进来再自动下（库里现有的那几份后台不会自动挑：失败过或不合关键词）"
    else:
        s = "以后有别的版本进来再自动下（现在库里没有别的版本）"
    s += f"（只下含『{kw}』的版本）" if kw and opts["sub"] else ""
    # 已归档：旧文件还在同一目录，以后补下来的那份可能同名，手动清理时删错就是把新的删了
    return s + ("。旧文件还在盘上，" + _SAME_NAME if opts["archived"] else "")


_SAME_NAME = "核对文件名再删——同名的就是新下的那份"


def _drop_text(opts: dict) -> str:
    ak = opts["alias"]
    if ak:
        return (f"只删这一份：这一集另有『{ak['keep_src']}』第 {ep_str(ak['keep_ep'])} 集那份（两套编号，内容相同），"
                f"程序不再按「第 {ep_str(ak['ep'])} 集」补下")
    return "这一集不要了：后台不再自动下这一集的任何版本（要回来就在那一行点『下载』）"


def _cand_text(c: dict, kw: str) -> str:
    tags = (["同组"] if c["same_src"] else []) + (["锁定组"] if c["lock_src"] else []) \
        + ([f"失败过 {c['retry_count']} 次"] if c["status"] == "error" or c["retry_count"] else []) \
        + (["跳过"] if c["status"] == "skipped" else []) + ([] if c["kw_ok"] else [f"不含『{kw}』"])
    # 同组几份往往只差在尾巴上（分辨率 / 封装 / 语言），截中间、留两头
    title = c["title"] if len(c["title"]) <= 64 else c["title"][:30] + "…" + c["title"][-30:]
    return f"{c['source'] or '—'}" + (f"（{'·'.join(tags)}）" if tags else "") + f"　{title}"


_DEL_OK = {"swap": ("删除并下载", "swap_horiz"), "keep": ("删除文件", "delete_forever"),
           "drop": ("删除，不要这一集", "delete_forever")}
_CAND_FOLD = 5   # 候选多于这么多条时先收起，点『还有 N 条』展开


async def _ask_delete(opts: dict, label: str, raw: str, save_path: str):
    """删的是这一集仅剩的一份时的确认框（E-81）。顶层只问一件事：还要这一集 / 这一集不要了；
    "还要"时有候选就列候选（换一份），后台不会自动下这些候选时末尾多一条"先不换"（以后自动补），
    没候选就只说以后怎么补。底层仍是 swap / keep / drop 三种，选项与默认项全由 core.delete_options 定。
    返回 (mode, pick_id)；取消返回 None。模块级是为了让用例能直接打桩。"""
    dlg = page_dialog()
    if dlg is None:
        return None
    arch = opts["archived"]
    has_swap, has_keep = "swap" in opts["options"], "keep" in opts["options"]
    cands = opts["cands"] if has_swap else []
    by_id = {c["id"]: c for c in cands}
    keep_line = _keep_text(opts) if has_keep else ""

    def _picks(n):
        d = {c["id"]: _cand_text(c, opts["kw"]) for c in cands[:n]}
        if has_keep:   # 等待项放候选末尾：少见的选择，不跟"换一份"并列抢注意力
            # 只放短句：完整说法在选中它之后显示在下面，免得这一条比所有候选都长、又跟"换一份"抢注意力
            d["keep"] = f"先不换，等『{opts['lock']}』以后再发" if opts["lock"] else "先不换，以后自动补"
        return d

    with dlg, ui.card().classes("gap-2").style("max-width:min(92vw,40rem)"):
        ui.label(f"{label} 已归档，只能标记已删" if arch else f"删除 {label}？").classes("font-bold")
        second = (f"⚠️ 文件仍在（需你手动删）：{save_path or '（未记录路径，请到下载目录自行查找）'}\n"
                  "它已从 qB 移除，本工具删不到文件，确认后只标记为『已删』。" if arch
                  else "通过 qB 连同硬盘文件一起删除，不可撤销。")
        ui.label(((raw + "\n") if raw else "") + second).classes("text-xs text-gray-400").style(
            "white-space:pre-line;word-break:break-all")
        ui.label("这是这一集仅剩的一份。删完之后：").classes("text-sm")
        mode = ui.radio({"want": "还要这一集", "drop": _drop_text(opts)},
                        value="drop" if opts["default"] == "drop" else "want").props("dense").classes(
            "text-sm del-radio")
        box = ui.column().classes("w-full gap-1 pl-6")
        with box:
            # 准确说法以 sweep_finished 为准：不置 ep_dropped 时 coverage 少这一集，下一轮巡检撤销下齐（停订的番随之恢复订阅）
            fin_note = ui.label("这部已判下齐：下一轮巡检会撤销下齐标记（这一集重新到手后再判回来）"
                                + ("；撤销后它会恢复自动下载新集" if config.ANIME_FINISH_UNSUB else "")
                                ).classes("text-xs text-amber-400")
            fin_note.set_visibility(opts["finished"])
            pick = None
            if has_swap:
                ui.label("换哪一份（或先不换）：" if has_keep else "换哪一份：").classes("text-xs text-gray-400")
                pick = ui.radio(_picks(_CAND_FOLD), value=cands[0]["id"]).props("dense").classes(
                    "text-xs break-all del-radio")
                if len(cands) > _CAND_FOLD:
                    more = ui.button(f"还有 {len(cands) - _CAND_FOLD} 条").props("flat dense color=primary").classes(
                        "btn-sm")

                    def _more():
                        pick.set_options(_picks(len(cands)), value=pick.value)
                        more.set_visibility(False)
                    more.on_click(_more)
                lock_note = ui.label("").classes("text-xs text-amber-400")
                wait_note = ui.label(keep_line).classes("text-xs text-gray-400")
            else:
                ui.label(keep_line).classes("text-xs text-gray-400")

        def _ans():
            if mode.value == "drop":
                return "drop", None
            if pick is None or pick.value == "keep":
                return "keep", None
            return "swap", pick.value

        with ui.row().classes("w-full justify-end gap-2"):
            ui.button("取消", on_click=lambda: dlg.submit(None)).props("flat")
            _c = "negative"
            ok = ui.button("", on_click=lambda: dlg.submit(_ans())).props(f"color={_c} unelevated")

    def _sync():
        m, pid = _ans()
        box.set_visibility(mode.value == "want")
        if pick is not None:
            c = by_id.get(pid)
            lock_note.text = (f"锁着『{opts['lock']}』：只这一集用『{c['source'] or '—'}』，锁不变"
                              if c and opts["lock"] and not c["lock_src"] else "")
            lock_note.set_visibility(bool(lock_note.text))
            wait_note.set_visibility(pid == "keep")
        text, icon = _DEL_OK[m]
        ok.text = {"keep": "标记已删", "drop": "标记已删，不要这一集"}.get(m, text) if arch else text
        ok.props(f"icon={icon}")

    mode.on_value_change(lambda: _sync())
    if pick is not None:
        pick.on_value_change(lambda: _sync())
    _sync()
    try:
        return await wait_dialog(dlg)
    finally:
        dlg.delete()


async def _lock_dialog(title: str, note: str, ok_label: str, pv: dict, src: str, other: str):
    """『只下 X』确认框（有可顺便清理的重复份时）：确认文案 + 勾选项（默认不勾）+ 勾上后内嵌同一份清理清单。
    返回 (是否确认, 要删的 picks)。没勾或 qB 没核实完时 picks 为空。"""
    dlg = page_dialog()
    if dlg is None:
        return False, []
    dlg.classes("cleanup-dlg")
    with dlg, ui.card().classes("gap-2 w-full").style("max-width:min(92vw,46rem)") as card:
        ui.label(title).classes("font-bold")
        ui.label(note).classes("text-xs text-gray-400").style("white-space:pre-line;word-break:break-all")
        n = len(pv["items"])
        also = ui.checkbox("").props("dense")
        box = ui.column().classes("w-full gap-2 pl-6")
        with box:
            lst = _CleanupList("two", pv, on_change=lambda: _sync())
            lst.render()
            tail = ui.label(lst.tail_text()).classes("text-xs text-gray-400")
        ui.space()   # 手机整屏时把按钮顶到最底下
        with ui.row().classes("w-full justify-end gap-2 flex-col sm:flex-row"):
            ui.button("取消", on_click=lambda: dlg.submit(None)).props("flat").classes("w-full sm:w-auto")
            ok = ui.button(ok_label, icon="lock",
                           on_click=lambda: dlg.submit(lst.picks() if also.value else [])).props(
                "unelevated color=primary").classes("w-full sm:w-auto")

    def _sync():
        also.text = f"顺便删掉『{other}』已经下好的 {n} 份重复（{lst.size_text(only_checked=False)}）"
        also.update()
        box.set_visibility(bool(also.value))
        tail.text = lst.tail_text()
        k = len(lst.picks())
        if also.value:
            ok.text = f"只下 {src} 并删掉 {k} 份"
            ok.set_enabled(k > 0 and lst.ready)
        else:
            ok.text = ok_label
            ok.set_enabled(True)

    also.on_value_change(lambda: _sync())
    _sync()
    with card:
        ui.timer(0.05, lst.probe, once=True)
    try:
        picks = await wait_dialog(dlg)
    finally:
        dlg.delete()
    return (picks is not None), (picks or [])


async def lock_two_numbering(anime_id: int, src: str, other: str) -> bool:
    """『两套集号同时在下』横幅上的『只下 X』（仪表盘与详情页共用一份确认文案）。先确认，再走既有的
    set_pref_source；横幅本身只提醒，锁不锁、锁哪个组由人定。返回是否真的锁了。
    『{other}』已经下好、能对上『{src}』同一集的那几份，确认框里可以顺便勾上删掉（默认不勾）；删失败不回滚锁定。"""
    pv = anime.cleanup_preview(anime_id, "two", keep_src=src)
    title = f"只下『{src}』？"
    note = (f"锁定后这部番只自动下『{src}』的种子，『{other}』和别的组的新集都不再自动下，以后每集只下一份。\n"
            + (f"已经下了的文件这一步不动。下面可以顺便删掉『{other}』多出来的那几份——每一份都对得上『{src}』的同一集。\n"
               if pv["items"] else "已经下了的文件这一步不动。\n")
            + f"『{src}』要是停更，别的组的集不会自动补上（两套编号对不上，换源兜底不替它补），要自己来点下载。\n"
            "想改回去：详情页『下载源』选回『按优先级』。")
    if pv["items"]:
        ok, picks = await _lock_dialog(title, note, f"只下 {src}", pv, src, other)
    else:
        ok, picks = await confirm(title, note, ok_label=f"只下 {src}", ok_icon="lock", ok_color="primary"), []
    if not ok:
        return False
    anime.set_pref_source(anime_id, src)
    ui.notify(f"已锁定：之后只下 {src}", type="positive")
    if picks:
        await run_cleanup(anime_id, "two", picks)
    return True


async def subscribe_gated(anime_id: int, action: str, pref_source: str | None = None) -> int | None:
    """让一部番【进入订阅并立刻补下】的唯一入口：先过 E-52 的闸，再做动作、再补下。

    action ∈ {"confirm"（『确认下载』）, "restore"（『恢复订阅』）, "resubscribe"（『继续订阅』）}。
    返回补下的集数；用户在闸上取消则返回 None（调用方据此不弹"已确认/已恢复"）。

    【为什么要闸、为什么三个动作都要】(E-52，2026-09-02 拍板：只报不改 + 按钮上加闸；R34 对抗审计把
    "只有『恢复订阅』一个入口"这句证伪了：改开始日会把同体番打回**待确认**，列表上就是『确认下载』；
    『绑定 bgm』『补齐该源』也把番打回待确认。) 同一部作品可能在番剧表与剧场版表里各有一条记录
    （真库里正好 2 部）。两张种子表各自唯一、**跨表没有**约束。任何一个动作都会立刻补下 —— 两边各自
    交付同一个 info_hash：qB 对已存在的 hash 返回失败，add_to_qb 的幂等兜底查到"它确实在 qB 里"判成功，
    于是**两条记录都显示『已交付』，文件只落在其中一个目录**。仪表盘横幅只是提醒；闸在按钮上。
    程序判不出该留哪一条（剧场版那条通常才是对的，但番剧那条底下可能已经下过东西），所以是确认框
    而不是拒绝：把后果说清楚，让用户自己拍。
    """
    verbs = {"confirm": "确认下载", "restore": "恢复订阅", "resubscribe": "继续订阅"}
    assert action in verbs, action
    twin = anime.movie_twin(anime_id)
    if twin is not None:
        ok = await confirm(
            f"这部番在剧场版里也有一条记录：《{twin['m_name']}》(#{twin['m']})",
            (f"两边有 {twin['shared']} 条种子是同一个文件。" if twin["shared"] else
             "两边目前没有共用的种子，但它们是同一个 bgm 条目、以后会各收一份。")
            + f"『{verbs[action]}』会立刻补下：qB 对同一个种子只收一次，两条记录都会显示『已交付』，"
              "文件却只落在其中一个目录。\n通常剧场版那条才是对的 —— 建议改成删掉番剧这一条。"
              f"仍要{verbs[action]}吗？",
            ok_label=f"仍然{verbs[action]}", ok_icon="undo", ok_color="warning")
        if not ok:
            return None
    if action == "confirm":
        anime.confirm_anime(anime_id, pref_source)
    elif action == "restore":
        anime.restore_anime(anime_id)
    else:
        anime.resubscribe(anime_id)
    return await anime.download_pending_for_anime(anime_id)


async def restore_anime_gated(anime_id: int) -> int | None:
    """『恢复订阅』= subscribe_gated(…, "restore")。留这个名字给两个现有调用点。"""
    return await subscribe_gated(anime_id, "restore")


async def maybe_relocate_anime(anime_id: int, old_path, after=None):
    """改季度/重绑/重识别后：归档目录变了且有已下集就问是否搬迁，并按结果提示。

    【模块级、两个页面共用】详情页和列表页（『待识别』tab 的绑定/重试识别）都要走它——
    早先只有详情页有，列表页那两条路径改完目录既不问也不提，已下的集被静默遗弃在旧目录，
    同一部番裂成两个文件夹。对齐 movies 侧早已模块级的 _maybe_relocate_movie。
    """
    new_path = anime.anime_save_path(anime_id)
    if not new_path:
        return
    # 计数必须与 relocate_anime 的选行【同谓词】：HAVE 且【未归档】。
    # 已归档的早已不在 qB、setLocation 移不动，若算进来就会出现
    #『弹窗说要搬 N 集 → 点确认 → 报"无需移动" → 文件静默留在旧目录』。
    _eps = anime.list_episodes(anime_id)
    dl = [t for t in _eps if t.status in engine.HAVE_STATUSES and not t.archived_at]
    arch = [t for t in _eps if t.status in engine.HAVE_STATUSES and t.archived_at]
    # 【闸的判据是"文件在不在该在的地方"，不是"这次操作改没改记录"】理由见 engine.rows_in_wrong_dir：
    # old_path 与 new_path 都是同一个纯函数算出来的，只比这两个的话，搬迁失败或被拒绝一次之后
    # 就【再没有任何入口】能补搬。
    stale = engine.rows_in_wrong_dir(_eps, new_path)
    if not engine.needs_relocate(_eps, new_path, old_path):
        return   # 路径没变，且盘上文件也都在该在的地方
    if not dl:
        if arch:   # 只有归档文件：搬不了，但必须告诉用户它们留在哪儿
            ui.notify(f"归档目录已更新。但有 {len(arch)} 集已归档（不在 qB，无法代为移动），"
                      f"其文件仍在旧目录 {old_path or '原位置'}，需你手动处理", type="warning",
                      timeout=0, close_button="知道了")
        else:
            ui.notify("归档目录已更新（无已下文件，新集将下到新目录）", type="positive")
        return
    _extra = f"；另有 {len(arch)} 集已归档、无法代为移动（文件留在旧目录）" if arch else ""
    # 【确认框说的集数＝relocate 实际会动的行】(r39 F5) 已在当前目录的它不碰（同 rows_in_wrong_dir 判据）；
    # save_path 为空的老行判不了在哪，relocate 照常让它参与，这里也算上。以前用 len(dl) 把已在位的也算了进去。
    _n = len(stale) + sum(1 for t in dl if not t.save_path)
    if not _n:   # 已下的都已在新目录（例如改走又改回、当时没搬）：别弹『0 集…移到新目录』
        ui.notify(f"归档目录已更新（已下的文件本就在新目录，不用移动{_extra}）",
                  type="warning" if arch else "positive")
        return
    # 两种来路两种话（R36 体检 logic-10）：目录真的变了 → "移到新目录"；目录没变、是盘上有 N 集落在别处
    # （上次搬迁失败/被拒，或改过下载目录设置） → "搬回来"。后者正是 rows_in_wrong_dir 被抽出来的理由，以前算完就丢。
    # 用 same_dir 而不是 !=：只差分隔符/大小写算同一目录，与 needs_relocate 同一谓词 (r39 F5)
    if not engine.same_dir(new_path, old_path):
        _title, _body = "归档目录变了，移动已下文件？", f"{_n} 集已下，移到新目录：{new_path}{_extra}"
    else:
        # 括号里不断言原因 (r39 F35)：设置页目录分裂提示让用户『编辑季度原样保存』，走的正是这一支，
        # 那时文件不在位是因为刚改了设置，不是上次没搬成
        _title, _body = ("有已下文件不在归档目录里，搬回去？",
                         f"{_n} 集的文件落在别处（上次没搬成，或改过下载目录设置），搬回当前归档目录：{new_path}{_extra}")
    if not await confirm(_title, _body,
                         ok_label="移动文件", ok_icon="drive_file_move", ok_color="primary"):
        ui.notify("已更新记录，未移动文件（新集将下到新目录，旧文件留在原处）", type="warning")
        return
    rep = await anime.relocate_anime(anime_id, old_path)
    if after:
        after()
    notify_relocate_anime(rep)


def render_anime_detail(anime_id: int, refresh_outer=None, on_close=None) -> None:
    """把某番详情渲染进当前容器。refresh_outer：改动数据后刷新外层列表（番剧列表/待确认/已忽略 等）。
    on_close：非空则在标题行右侧渲染 X 关闭键（关掉外层 dialog）。"""
    if anime.get_anime(anime_id) is None:
        ui.label("番剧不存在").classes("text-gray-400 p-4")
        return

    @ui.refreshable
    def body():
        cur = anime.get_anime(anime_id)
        if cur is None:
            ui.label("番剧不存在").classes("text-gray-400 p-4")
            return
        eps = anime.list_episodes(anime_id)
        sources = sorted({t.source for t in eps})
        # 标题行：标题+第X季+状态徽章塞进左侧可换行容器（grow/min-w-0），窄屏先把它们挤下去换行；
        # 外层 no-wrap + X 用 shrink-0 → X 永远钉在右上角，不被挤走。items-start 让 X 贴顶。
        with ui.row().classes("items-start gap-2 w-full no-wrap"):
            # 行内排版（不是 flex）：标题很长折行时，✎ 和徽标紧跟在最后一个字后面，不整块掉到下一行
            with ui.element("div").classes("grow min-w-0 title-flow"):
                ui.label(name_of(cur)).classes("text-2xl font-bold inline")
                named(ui.button(icon="edit", on_click=_bind), "改绑 bgm").props(
                    "flat round dense color=primary").classes("btn-sm").tooltip(
                    "认错了？手动绑定正确的 bgm（粘链接或 ID）")
                _sl = season_label(cur)
                if _sl:
                    ui.badge(_sl).props("color=purple")
                if cur.rejected:
                    ui.badge("超期忽略" if not cur.confirmed else "已忽略").props("color=grey")
                elif cur.confirmed:
                    ui.badge("已确认").props("color=green")
                elif cur.bangumi_id is None:
                    # 还没识别出 bgm 的属于『待识别』，原因文案（如"后来才匹配上 bgm"）对它不成立，不带
                    ui.badge("待确认").props("color=orange")
                else:
                    _rs, _rd = anime.confirm_reason_text(cur.confirm_reason)
                    ui.badge(f"待确认 · {_rs}").props("color=orange").tooltip(_rd)
                if cur.finished_at:
                    ui.badge("已下齐").props("color=teal").tooltip(finished_tip(cur, "点下方的『继续订阅』"))
            if on_close:
                named(ui.button(icon="close", on_click=on_close), "关闭").props("flat round dense").classes(
                    "shrink-0")

        # 管理行：标题下、横幅上，一打开就看得见（元信息卡在手机上有一屏多高，放它下面要滚很远才找得到）。
        # 主操作在左，低频的三个常驻排在同一行（不收菜单：收起来就找不到）。.act-grid 手机上是等宽三列、
        # 主操作独占第一行，不会有一个按钮孤零零掉到下一行
        with ui.element("div").classes("act-grid"):
            if cur.rejected:
                ui.button("恢复订阅", icon="undo", on_click=_restore).props(
                    "unelevated color=primary").classes("act-main")
            elif not cur.confirmed:
                ui.button("确认下载", on_click=_approve).props("unelevated color=primary").classes("act-main")
            if not cur.rejected and cur.finished_at:
                ui.button("继续订阅", icon="autorenew", on_click=_resubscribe).props(
                    "unelevated color=primary").classes("act-main").tooltip(
                    "清掉『已下齐』标记并【不再自动判它下齐】。bgm 的总集数少记一集时用这个——"
                    "否则下一轮巡检立刻又会把它判回已下齐。")
            # 与主操作同一行、同 14px（不写 dense：dense 在本项目表示行内 12px，同一行会出两档字号）
            ui.button("重新识别", icon="refresh", on_click=_enrich).props("flat")
            ui.button("编辑季度", icon="event", on_click=_edit_quarter).props("flat").tooltip(
                "手动改归档季度（bgm 定错/无放送日时兜底）。改后可把已下文件移到新目录。")
            if not cur.rejected:
                ui.button("忽略本番", icon="block", on_click=_reject).props("flat color=grey")

        # 【缺集】按开播日推算应已播出、库里却一条种子都没有的集（判据见 core.anime.missing_episodes）
        _miss = anime.episode_gaps([cur]).get(cur.id) or []
        # (r39 F8) 槽位被别季旧种子占着的那几集：补齐拿回来也会被『同集已有』挡住，不能再叫人去点补齐（见 slot_held_gaps）
        _held = anime.slot_held_gaps({cur.id: _miss}).get(cur.id, []) if _miss else []
        _free = [e for e in _miss if e not in _held]
        if _free:
            warn_banner(
                f"缺第 {ep_ranges_text(_free)} 集：按 bgm 开播日推算早该播了，库里却一条种子都没有。"
                "采集停过一阵（RSS 只留最近几天，停久了那几集就滚出去了）或锁定的源中途断更都会这样。"
                "点『自动补齐』去搜（在追的番补到就直接下）：当前下载源搜不到时，会列出别的组有哪些集，挑一个就能补。")
        # (E-77 C) 出路就在横幅上：把占槽的旧行标成『不属于本季』。条数与 mark_slot_impostors_foreign 同一个判据
        # （_foreign_markable）——它会把整部番里认得出的占槽行一次标完，不只是缺的这几集。
        _nmark = sum(1 for t in eps if anime._foreign_markable(cur, t))
        if _held:
            _held_txt = (f"缺第 {ep_ranges_text(_held)} 集：这几集的槽位被别的季的旧种子占着（同集号、发布比本季首播早得多），"
                         "补齐也下不了 —— 补回来的本季这几集会被『同集已有』挡住；删旧种子时选了『这一集不要了』也照样挡着。")
            if _nmark:
                warn_banner(_held_txt + f"点右边把这 {_nmark} 条旧种子标为『不属于本季』：文件不动、可逐条撤销，"
                            "本季这几集就会照常自动下。",
                            action=(f"把占槽的 {_nmark} 条旧种子标为不属于本季", "playlist_remove",
                                    _mark_impostors(_nmark)))
            else:   # 占槽行正在交付中（标不了）：等它落定再来
                warn_banner(_held_txt + "占槽的那条正在交付中，等它落定后再回来把它标为『不属于本季』。")
        else:
            # #6 的真实形状：本季那几集早就入了库（被同集闸压成 skipped / 停在待下），算"见过"、不报缺集，
            # 上面那条横幅就不出 —— 批量按钮在这里同样给一份。只在占槽行【真挡着】某一集时出（_covered 的那种）。
            _block = sorted({int(t.episode) for t in eps if anime._foreign_markable(cur, t) and anime._covered(t)})
            if _block:
                warn_banner(
                    f"第 {ep_ranges_text(_block)} 集的位置被别的季的旧种子占着（同集号、发布比本季首播早得多）："
                    "本季这几集的种子（已经来了的和以后来的）会被『同集已有』挡住、不会自动下；"
                    "删旧种子时选了『这一集不要了』也照样挡着。"
                    f"点右边把这 {_nmark} 条旧种子标为『不属于本季』：文件不动、可逐条撤销。",
                    action=(f"把占槽的 {_nmark} 条旧种子标为不属于本季", "playlist_remove",
                            _mark_impostors(_nmark)))
        # 【锁定源落后】别的组已有后续集、锁定源迟迟不跟（判据见 core.anime.locked_out_episodes）
        _lo = anime.locked_out_episodes([cur]).get(cur.id)
        if _lo:
            # 被哪道闸挡住（与 sweep_lock_lag 的推送同一口径，含"有源在失败"那道整轮闸）
            _fb_why = (anime.lock_fallback_preview()[1].get(cur.id)
                       if config.ANIME_LOCK_FALLBACK_DAYS > 0 else None)
            warn_banner(
                f"锁定的下载源『{cur.pref_source}』停在{anime.lock_at_text(_lo)}，"
                f"{'、'.join(_lo['groups'])} 已经发了第 {ep_ranges_text(_lo['eps'])} 集，"
                + ((anime.lock_fallback_blocked_text(_fb_why) if _fb_why else
                    f"锁定组停更满 {config.ANIME_LOCK_FALLBACK_DAYS} 天、核对无误的会自动用别的组补一份")
                   + "；如果锁定组其实发了（采集漏收），先点『自动补齐』。不想等也"
                   if config.ANIME_LOCK_FALLBACK_DAYS > 0 else "因为锁了源一集都不会下。")
                + "可以只用别的组补上锁定源之后这几集（不改锁），或改回按优先级。",
                action=[("只补这几集", "download", _download_locked_out),
                        ("改回按优先级", "lock_open", _unlock_source)])
        # 跨源集号体系不一致的兜底提示：bgm 记着首集号、或标题写成 '16(88)' 双编号的番已在入库时自动折算，
        # 这里剩下的是推不出、必须人工判断的（同一集会被当成两集，各下一份到同一目录）。
        _conf = anime.episode_numbering_conflict(anime_id)
        # (U1-1) 判据坐实了两套编号【已经各下了一份】：下结论、给锁源按钮，替掉下面那条"请你自己判断"的通用提示。
        # 判据只在在追、没锁源时成立，所以这里不会和下面"已锁定"那一支同时出现
        _two = anime.two_numberings([anime_id]).get(anime_id) if _conf else None
        if _two:
            warn_banner(
                f"两套集号同时在下：{_two['abs_src']} 用全系列编号（第 {ep_ranges_text(_two['abs_eps'])} 集），"
                f"{_two['in_src']} 用季内编号（第 {ep_ranges_text(_two['in_eps'])} 集）；按发布时间对，"
                f"季内第 k 集就是全系列第 k+{_two['offset']} 集，同一集各下了一份到同一个目录。\n"
                "锁定其中一个组，以后每集就只下一份；已经下了的不动。",
                action=[(f"只下 {src}", "lock", _lock_two(src, other))
                        for src, other in ((_two["abs_src"], _two["in_src"]), (_two["in_src"], _two["abs_src"]))])
        elif _conf:
            # 【只陈述事实，不下"这是两套编号"的结论】原文案断言"多半是某个源用绝对集号、
            # 另一个用季内集号，同一集会被下两份"——真库实测它 8 次命中里只有 2 次成立
            # （#6/#60/#25/#47/#23 都是【一个源】用跨季连续编号数过了总集数，每集只有一个号）。
            # 试过四种收紧判据，每种在真库上都有可观误报，与 _foldable 记载的结论一致。
            # 所以改成把【逐源的集号区间】摆出来：区间完全错开 = 真的两套编号；互相重叠 = 只是连续编号。
            _rng = anime.episode_ranges_by_source(anime_id)
            _rng_txt = "；".join(
                f"{src} 第{ep_str(lo)}集" if lo == hi else f"{src} 第{ep_str(lo)}–{ep_str(hi)}集（{n}集）"
                for src, lo, hi, n in _rng)
            if cur.pref_source:
                # 已锁源：别的组不会自动下，这条已经没有要用户做的事，不再占琥珀块（否则做没做都一样黄）。
                # 不写"同一集不会再各下一份"：锁定组自己横跨总集数时（一个组从 1 数到 33）那句话没有依据
                ui.label(f"集号超出 bgm 记载（本番共 {cur.total_episodes} 集；{_rng_txt}）："
                         f"已锁定『{cur.pref_source}』，后台只下这个组，别的组的不会自动下。").classes(
                    "text-xs text-gray-400")
            else:
                warn_banner(
                    f"集号超出 bgm 记载：本番共 {cur.total_episodes} 集，但有种子标着第 "
                    + "、".join(ep_str(e) for e in _conf) + " 集。\n"
                    + f"各源的集号范围：{_rng_txt}\n"
                    + "判断方法：若某两个源的区间【完全错开】（如 A 是 13–19、B 是 1–7），"
                      "那是两套编号并存，同一集会各下一份到同一目录——锁定其中一个源即可避免。"
                      "若各源区间互相重叠（如都落在 1–33 内），那只是这个组用了跨季连续编号，不会重复。"
                    + ("\n本番两套编号的取值范围重叠，系统【不会】自动折算，需要合并请手动改集号。"
                       if (cur.ep_offset and cur.total_episodes and cur.ep_offset < cur.total_episodes)
                       else "\nbgm 记的首集号和这些集号对不上，系统折算不了；标题里出现 “16(88)” 这类双编号时会自动学到。"))
        # 【清理入口】锁了源之后『两套集号同时在下』那条就不出了，已经各下了一份的重复文件靠这里兜底；
        # 没锁源不给（先选只下哪个组）。已标『不属于本季』、还在盘上的别季文件同理给一个入口。删不删、删哪几份由人在清单里勾
        if cur.pref_source:
            _pv2 = anime.cleanup_preview(cur.id, "two")
            if _pv2["items"]:
                _it = _pv2["items"]
                _b1 = (f"有 {len(_it)} 份是另一套编号的重复（『{_it[0]['drop_src']}』第 {_ep_span_text(i['drop_ep'] for i in _it)} 集"
                       f" = 『{_it[0]['keep_src']}』第 {_ep_span_text(i['keep_ep'] for i in _it)} 集）。")
                if any(i["checked"] for i in _it):
                    warn_banner(_b1, action=("看清单并清理", "delete_sweep", _cleanup("two")))
                else:
                    # 全部超出时间窗、默认都不勾：拿不准是不是同一集，不占琥珀块，只留一个入口
                    with ui.row().classes("items-center gap-2 w-full"):
                        ui.label(_b1 + "两份发布时间对不上，可能不是同一集。").classes("text-xs text-gray-400")
                        ui.button("看清单并清理", icon="delete_sweep", on_click=_cleanup("two")).props(
                            "flat dense color=grey").classes("btn-sm")
        _pvf = anime.cleanup_preview(cur.id, "foreign")
        if _pvf["items"]:
            warn_banner(f"有 {len(_pvf['items'])} 份已标『不属于本季』的别季文件也在这部番的目录里，不影响本季；想留就不用管。",
                        action=("看清单并清理", "delete_sweep", _cleanup("foreign")))
        # 【歧义段】前面各季共 O 集(ep_offset)、本季 T 集：绝对编号取值域 [O+1,O+T] 与季内编号
        # [1,T] 在 O<T 时于 [O+1,T] 上重叠，光看集号分辨不出是哪一套，系统一条都不折
        #（折一半会让同一个源的前后半季撞成同一个去重键、静默漏掉半季，见 core.anime._foldable）。
        # 这里只陈述事实、不做猜测：告诉用户这一段可能各下一份、要合并请手动改集号。
        if cur.ep_offset and cur.total_episodes and cur.ep_offset < cur.total_episodes:
            warn_banner(
                f"本番有集号歧义段：前面各季共 {cur.ep_offset} 集、本季 {cur.total_episodes} 集，"
                f"于是第 {cur.ep_offset + 1}~{cur.total_episodes} 集这一段，"
                "『全系列绝对集号』与『季内集号』两种写法的取值范围重叠、分辨不出。"
                "系统对这段【既不自动合并、也不跨源去重】：同一集最多每个源各下一份，宁可多下也不冒险把两集不同内容当成一集而漏下。"
                "如确认某两条其实是同一集，点左边集号手动改成一致即可。")

        # 元信息卡（封面 + bgm 元数据 + 简介）
        _names = anime.names_in(anime_id)
        wd = f"  {WEEKDAY_CN[cur.air_weekday]}" if cur.air_weekday is not None else ""
        meta_card(cur.cover_url, [
            ("日文", cur.jp_name),
            ("集数", cur.total_episodes),
            ("季度", engine.quarter_label(cur.quarter)),
            ("放送", f"{cur.air_date or '—'}{wd}"),
            ("类型", cur.platform),
            ("原作", cur.author),
            ("导演", cur.director),
            ("音乐", cur.music),
            ("声优", cur.cast),
            ("来源", " · ".join(sources) or "—"),
            # 各组译名不同，一部番常收着几个番名；混进了别的作品时，在这里一眼看得出来（拆开在标题旁的 ✎ 里）
            ("收录名", " · ".join(k["key"][0] for k in _names) if len(_names) > 1 else None),
        ], cur.bangumi_id, cur.summary, rating=cur.rating)

        # 下载区：元信息卡下、分集列表上——挑源、补漏都是对着下面的分集做的。
        # 桌面一行（下载源 + 版本在左，三个按钮在右）；手机上下载源与版本一行，三个按钮等宽一行
        with ui.card().classes("w-full gap-2"):
            ui.label("下载").classes("text-sm font-bold")
            # justify-between + 折行：窄的弹窗（平板 / 小窗口）里按钮组掉到第二行时从左缘起，跟下载源对齐
            with ui.row().classes("items-center justify-between gap-2 w-full"):
                if sources:  # 按优先级=多源兜底；选具体组=锁定，之后只下这个组
                    with ui.row().classes("items-center gap-2 no-wrap w-full sm:w-auto"):
                        # 只改显示文字、键（写进 pref_source 的值）不变：锁定后框里写『只下 ANi』，光一个组名看不出这是锁定
                        ui.select({k: (v if not k else f"只下 {v}")
                                   for k, v in source_options(sources, "下载源：按优先级·多源兜底").items()},
                                  value=(cur.pref_source or ""),
                                  on_change=_set_source).classes(
                            "grow min-w-0 sm:grow-0 sm:min-w-52").tooltip(
                            "『按优先级』= 多源自动挑、缺集用别的源兜底；"
                            + (f"选某个组 = 锁定，之后只下这个组；它停更满 {config.ANIME_LOCK_FALLBACK_DAYS} 天、"
                               "核对无误的缺集才自动用别的组补一份，其余缺集自己来点下载"
                               if config.ANIME_LOCK_FALLBACK_DAYS > 0 else
                               "选某个组 = 锁定，之后只下这个组，它缺的集不兜底（自己来点下载）"))
                        _kwin = ui.input(value=(cur.pref_keyword or ""), label="版本",
                                         placeholder="繁日/简日/1080p…").classes(
                            "w-28 shrink-0").tooltip(
                            "版本关键词：在『下载源』基础上，再只下种子原名含此词的版本（繁日/简日/画质等，大小写不敏感）。"
                            "留空=不限；硬过滤、缺此版本的集不兜底。回车或点输入框外生效。")
                        _kwin.on("blur", lambda: _set_keyword(_kwin.value, _kwin))
                        _kwin.on("keydown.enter", lambda: _set_keyword(_kwin.value, _kwin))
                # 三个按钮同为 14px 的 flat（不写 dense，理由同管理行）
                with ui.element("div").classes("act-grid"):
                    _dln = ui.button("下载该源", icon="download", on_click=_download).props("flat")
                    _dln.set_enabled(config.QB_ENABLED)
                    _dln.tooltip("qB 未启用，去设置页开启后可下载" if not config.QB_ENABLED
                                 else "按『下载源』下：锁了某源→下该源缺的每一集；『按优先级』→每集下应下的那份，已下的跳过。"
                                      "只下正集——特别篇/未知集要对准下面那一条点『下载』")
                    _btn_bf_auto = ui.button("自动补齐", icon="auto_awesome", on_click=_backfill_auto).props(
                        "flat")
                    _btn_bf_auto.tooltip("去 nyaa/Mikan 按名搜『当前下载源』的种子补漏收（季度 + 番名过滤）。"
                                         "在追的番补到就直接下（不打回待确认）；没在追的番照旧转『待确认』。")
                    # 『补齐该源』排最后、降灰：它对在追的番会打回待确认、暂停自动下，与『自动补齐』拉开一档
                    _btn_bf_loose = ui.button("补齐该源", icon="playlist_add", on_click=_backfill_loose).props(
                        "flat color=grey")
                    _btn_bf_loose.tooltip("同『自动补齐』，但不做番名过滤、搜得更宽，由你人工审核：入库后转『待确认』，"
                                          "点『确认下载』才下。自动补齐搜不到、或提示有条目没收时再用。")

        ep_section()   # 分集区单独可刷新（改版本关键词只刷它），理由见 ep_section
        if on_close:   # 手机上分集表两三屏长、最新一集在最底、X 在最顶：看完就地能关（桌面不出）
            with ui.row().classes("w-full justify-end sm:hidden"):
                ui.button("关闭", on_click=on_close).props("flat")

    @ui.refreshable
    def ep_section():
        """分集区（标题行 + 逐条种子），单独可刷新。

        各类横幅在 body 里、元信息卡上面（打开就看得见）：判据都不读 pref_keyword，改关键词不用重算
        （锁源落后横幅里『兜底被哪道闸挡住』那半句除外：有源连续失败时它看兜底计划，而兜底计划受关键词影响；
        改关键词后这半句要等下一次整页刷新才更新，可以接受）。
        只有取决于关键词的两条（关键词挡住新集 / 关键词一条都没命中）留在这一段里。

        【为什么从 body 里拆出来】(R39 U10) 改『版本』关键词(_set_keyword)以前是 body.refresh()：
        整块重建会把上面操作行的『确认下载』『下载该源』一起删掉换新 id。用户填完关键词直接去点
        这两个按钮时，浏览器先发 blur、再发 click——click 带的是旧 id，Client.handle_event
        按 id 查不到元素就静默丢弃：点了，什么都没发生，也没有任何提示。
        关键词只影响这一段的标注（将下载/备用项/锁源缺集…），上面那几块除了输入框自己都不读
        pref_keyword，所以改关键词只刷这一段（输入框不重建，回车后焦点也还在）。
        其余改动照旧经 _after() 刷整个 body（会连带重建这一段）。
        自己取 cur/eps：单独刷新时不能用 body 那次的旧快照。
        【残留】逐条的『下载』『排除』等按钮就在这一段里、照样会被重建：填完关键词直接点它们，
        仍会丢一次点击（要再点一下）。
        """
        cur = anime.get_anime(anime_id)
        if cur is None:
            return
        eps = anime.list_episodes(anime_id)
        # 分集 / 种子（每条可单独强制下载）；标题右侧灰字标注会发送给 qB 的保存目录（按规则算出，全番同一目录）
        with ui.row().classes("items-center gap-2 w-full mt-2 flex-wrap"):
            ui.label(f"分集 / 种子（{len(eps)}）").classes("text-sm font-bold shrink-0")
            ui.space()
            _sp = anime.anime_save_path(anime_id)
            _unident = not (cur.jp_name or cur.display_name)   # 无 bgm 规范名/日文名 = 未识别/待绑定，目录名靠种子解析名兜底、可能不准
            if not _sp:
                ui.label("↓ 未配置下载目录").classes("text-gray-500 text-xs break-all min-w-0 text-right")
            elif _unident:
                ui.label(f"⚠️ 未识别，暂用解析名：{_sp}").classes(
                    "text-amber-400 text-xs break-all min-w-0 text-right").tooltip(
                    "该番还没匹配到 bgm，保存目录暂用种子解析名（可能不准）。建议先『绑定 bgm』或『重新识别』再下，"
                    "免得目录名不对、日后改季度/重绑还要搬文件")
            else:
                ui.label(f"↓ {_sp}").classes(
                    "text-gray-500 text-xs break-all min-w-0 text-right").tooltip(
                    "下载时发送给 qB 的保存目录（按 工作目录/季度/番名/Season 规则算出）")
        # 【版本关键词挡住新集】有种子、但没有一条命中关键词（判据见 core.anime.keyword_blocked_episodes）。只报不改
        _kb = anime.keyword_blocked_episodes([cur]).get(cur.id)
        if _kb:
            warn_banner(
                (f"锁定的『{cur.pref_source}』发的" if cur.pref_source else "")
                + f"第 {ep_ranges_text(_kb)} 集有种子，但没有一条命中你设的版本关键词『{cur.pref_keyword}』，"
                f"已经 {config.ANIME_LOCK_LAG_DAYS} 天以上没下；命中『{cur.pref_keyword}』的版本出现之前不会自动下。"
                "看看下面这几集的种子原名，是不是字幕组改了标签写法：改一下『版本』关键词，或对准想要的那条点『下载』。")
        elif cur.pref_keyword:
            # 【关键词一条都没命中】填错写法（繁日 vs CHT）当场就该看见，不等上面那条的 N 天。
            # 两条同时成立时只出上面那条（它带具体集号），免得两块琥珀说同一件事。
            # 只陈述事实加条件句：用户可能是提前为还没出的版本填的词，锁定源兜底（E-74）也可能补到带词的版本
            _hit, _n = _kw_hits(cur, eps, cur.pref_keyword)
            if _n and not _hit:
                warn_banner(
                    f"版本关键词『{cur.pref_keyword}』："
                    f"{'『' + cur.pref_source + '』的' if cur.pref_source else '现有'} {_n} 条种子里没有一条含这个词。"
                    "『版本』是硬过滤、不兜底 —— 以后来的种子也不带它的话，后台一集都不会自动下。"
                    "改成种子原名里的写法，或清空『版本』。")
        if not eps:
            ui.label("（还没有种子）").classes("text-gray-500")
            return
        # 两个问题各查各的：pending 行问『后台自动会下吗』(只算 pending，与 flush 同口径)，
        # error 行问『点补下会挑中吗』(含 error)。混用一个集合会让高优先级的 error 顶掉
        # 同集真正会被自动下的 pending，把『将下载』标到不会下的那条上。
        plan = anime.download_plan(anime_id)
        backfill_plan = anime.download_plan(anime_id, for_backfill=True)
        # 这一集是否『有着落』：将下(plan) 或 已有一份(HAVE_STATUSES：已下/在下/停滞)。与 flush 同口径——
        # stalled 也算有着落(不再误报缺集，B4)；deleted 不在这里算：只删了重复份的同集照常会下，
        # "该集已删"的 pending 行由下面的 _dropped 单独标，走不到用 covered 的那一支（E-73）。
        # 标了『不属于本季』的行（E-77 C）不算这一集有着落，与 core 的 _covered 同口径
        covered = {t.episode for t in eps
                   if t.id in plan or t.id in backfill_plan
                   or (t.status in anime.HAVE_STATUSES and not t.foreign_season)}
        # 【该集已删】(E-73) 组内有"该集已删"(deleted+ep_dropped) 行、且一份都不在盘上的集：后台任何自动路径
        # 都不再为它下别的版本。分组键与 flush / 计划 / 即时同集闸同口径（dedup_key，歧义段带源）。
        _amb = anime.ambiguous_range(cur)
        # 『不属于本季』的行两边都不算（它的标记不起作用、它在盘上也不算本季这一集有货），同 core 的 _covered
        _dropped = ({anime.dedup_key(_amb, 0, t.episode, t.source) for t in eps
                     if t.status == "deleted" and t.ep_dropped and not t.foreign_season}
                    - {anime.dedup_key(_amb, 0, t.episode, t.source) for t in eps
                       if t.status in anime.HAVE_STATUSES and not t.foreign_season})
        # 单部作品（剧场版/WEB 等只有 1 集）的 -2 按特别篇算、标 SP —— 与仪表盘同一判据（engine.is_special_ep）
        _single = engine.is_single_work(cur.platform, cur.total_episodes)

        def _rank(t):   # 同集内：已有一份 → 将下载/失败 → 其余；组内保持原来的入库时间倒序（sorted 稳定）
            if t.status in anime.HAVE_STATUSES and not t.foreign_season:
                return 0
            return 1 if (t.id in plan or t.status == "error") else 2
        # 只在相邻的同集号内重排（list_episodes 已按集号排好），不跨集；covered / _dropped 是集合，不受顺序影响
        groups = [sorted(g, key=_rank) for _, g in itertools.groupby(eps, key=lambda t: t.episode)]
        # 【最新一集在上】点进来多半是看最新集到了没有，以前手机上要滑三四屏。未知集（要人补集号的）和特别篇照旧在最前
        groups = ([g for g in groups if g[0].episode is None or g[0].episode < 0]
                  + [g for g in reversed(groups) if g[0].episode is not None and g[0].episode >= 0])
        eps = [t for g in groups for t in g]
        tail_ids = {g[-1].id for g in groups}        # 每一集的最后一行：只在集与集之间画线，同一集的几个版本看得出是一组
        head_ids = {g[0].id for g in groups}
        # 『非本季 / 撤销』那一格只在这部番至少有一行用得到时才留（各行照旧对齐）；一行都用不到就整列不要，免得每行空一块
        _fs_col = any(t.foreign_season or (t.status != "downloading" and anime.foreign_season_suspect(cur, t))
                      for t in eps)
        for t in eps:
            ep_txt = ep_label(t.episode, _single)
            _sp = engine.is_special_ep(t.episode, _single)
            # 不留顶部内边距：第一行按钮（27px）比文字高，文字居中后上方已经空出约 4px；再加内边距，
            # 文字上方的空白就是下方的两倍，看着像行里多了一条空
            with ui.column().classes("w-full gap-0 pb-1" + (" ep-end" if t.id in tail_ids else "")
                                     + ("" if t.id in head_ids else " ep-alt")):
                # 第一行：集号 · 字幕组 · 时间 同一行居中（天然竖直齐平），状态/按钮整簇推到最右
                with ui.row().classes("items-center gap-x-3 gap-y-1 w-full text-sm flex-wrap"):
                    if t.status in engine.DOWNLOADABLE_STATUSES:  # 待下/失败的集号都可点改：不止 -2，
                        _neg = t.episode == -2 and not _sp                # 解析也可能写错正整数(把分辨率/季号当集号)
                        ui.label(ep_txt).classes(
                            "shrink-0 cursor-pointer hover:underline"
                            + (" text-blue-400" if _neg else "")).on(
                            "click", _set_ep(t.id, t.episode)).tooltip(
                            "集号没解析出来；点这里补集号或设为特别篇" if _neg
                            else "特别篇（SP）；其实是正片？点这里改集号" if _sp else "集号不对？点这里改")
                    else:
                        ui.label(ep_txt).classes("shrink-0")              # 主要信息：集号（已下等不可改）
                    ui.label(t.source or "—").classes("shrink-0")         # 主要信息：字幕组（同色）
                    if t.lock_fallback:   # 锁定源停更时后台替你补的那一份（E-74）：让人事后找得到、删得掉
                        ui.badge("兜底").props("color=teal outline").tooltip(
                            "锁定的组停更了一阵，后台用这个组给这一集补了一份。锁定组以后补发这一集会再自动下它的版本；"
                            "这一份不会自动删，不要了点右边删除；删除时可以选：还要这一集（换一份或等以后补）/ 这一集不要了")
                    if t.foreign_season:   # (E-77 C) 别的季的，不占本季的集号
                        ui.badge("不属于本季").props("color=grey").tooltip(
                            ("字幕组把上一季的旧集补发了进来，这一条是自动认出来的。" if t.foreign_auto else "你标过，这一条是别的季的。")
                            + "它不占本季这一集的位置（本季那一集照常自动下），"
                            "文件不动、还在原目录；后台不会自动下它、不会拿它做修正版替换，搬迁时也不会清它的状态。"
                            "标错了点右边的『撤销』")
                    ui.label(engine.torrent_time(t)).classes(
                        "shrink-0 text-gray-500 text-xs")                 # 次要：时间(12px)
                    # 右簇：徽标 + 固定三格操作。手机上整簇独占第二行（徽标靠左、按钮靠右），桌面贴右；行内只有这一处会折行。
                    # 徽标和按钮若各自参与折行，窄屏上同一部番的行会有三四种形态、『下载』的横坐标各不相同；
                    # 按钮格数若随条件变，桌面上徽标右缘就成锯齿
                    with ui.row().classes("items-center gap-2 no-wrap ml-auto max-sm:w-full"):
                        live = qb_live_text(t)
                        # 原因行：只在『重试中』『失败』『停滞』三个分支里赋值，不按字段（fail_reason/retry_at）判断——
                        # 排在『重试中』之前的几个闸分支（不属于本季/待确认/已忽略/已停订/该集已删）有意不承诺"X 之后自动重发"
                        _why_line = ""
                        if live:  # qB 实时态：完成(做种/100%)才绿，下载中用蓝
                            _done = (t.qb_progress or 0) >= 1
                            ui.badge(live).props(f"color={'green' if _done else 'blue'}").tooltip(
                                "qB 实时状态")
                        elif t.status == "pending":  # 待下：未知集 / 重试中 / 将下载 / 备用
                            # 重试信息挂在各自徽标的 tooltip 里，让【集号状态】始终占着徽标位。
                            _retry_tip = ("" if not t.retry_at else
                                          f"；上次失败：{t.fail_reason or '暂时性失败'}"
                                          f"（{t.retry_at.strftime('%m-%d %H:%M')} 后重试）")
                            # 【-1/-2 后台永远不自动下】这条最要紧，不能被别的徽标盖掉。
                            # 它们连"排队重试"都不会有（见 core.anime.auto_downloadable_ep 与 _retry），
                            # 所以措辞里绝不能出现"会自动重试"——那是我们做不到的承诺。
                            if t.episode is not None and t.episode < 0:
                                # 特别篇不用处理（中性色），未知集才要人工补集号（紫色）——与仪表盘两个桶同口径
                                _neg_lab, _neg_col, _neg_tip = (
                                    ("特别篇", "blue-grey",
                                     ("bgm 判定这部是单部作品（剧场版/WEB 等，总共 1 集），这条标题里本来就没有集号，按特别篇算。"
                                      if t.episode == -2 else "特别篇/OVA。")
                                     + "后台不自动下（多组多版本，自动挑一份常挑错），不用处理；要它就点右边『下载』")
                                    if _sp else
                                    ("未知集", "purple",
                                     "批量/集号没解析出来，后台不自动下。点左边『第?集』补集号或设为特别篇，或点右边『排除』"))
                                ui.badge(_neg_lab).props(f"color={_neg_col}").tooltip(
                                    _neg_tip
                                    + (_retry_tip.replace("后重试", "后仍不会自动重发，需人工下")
                                       if t.retry_at else ""))
                            elif t.foreign_season:
                                # 【要排在 retry / plan / covered 之前】(E-77 C) 任何自动路径都不下它：落进『重试中』会承诺
                                # "X 之后自动重发"，落进『备用项』/『锁源缺集』则说的是本季这一集的事 —— 都不对
                                ui.badge("不自动下").props("color=grey").tooltip(
                                    "标了『不属于本季』，后台任何自动路径都不会下它；要就点右边『下载』")
                            elif not cur.confirmed and not cur.rejected:
                                # 【subscribed_where 的第三半】flush 的判据是"已确认 且 未忽略 且
                                # （开停订时）未判完结"。下面那条完结分支与 download_plan 里的 rejected
                                # 闸各补了一半，只有 confirmed 这一半没跟上——于是"待确认"番的每一条
                                # pending 都会拿到 plan、被标成蓝色『将下载』，tooltip 还写着"补下/自动下会下它"。
                                # 而 flush 一条都不挑，点『下载该源』也直接返回 0：
                                # 同一行在仪表盘『新入库』里显示的是橙色『待确认』，两个界面结论相反。
                                # 判序与 core.anime.pending_breakdown 对齐（未知 → 未确认 → 已完结 → 计划）。
                                ui.badge("待确认·不自动下").props("color=orange").tooltip(
                                    "这部番还没确认，后台不会自动下它的任何一集。"
                                    "点上方的『确认下载』放行，或点右边『下载』只要这一集。")
                            elif cur.rejected:
                                # 同理：『超期忽略』(apply_start_date_filter 置 rejected 但不动种子状态)
                                # 的番，pending 行还在，落进下面的 else 会被说成"锁定源过滤光了"——同一句错话。
                                ui.badge("已忽略·不自动下").props("color=grey").tooltip(
                                    "这部番在『已忽略』里，后台不会自动下它。"
                                    "到上方点『恢复订阅』，或点右边『下载』只要这一集。")
                            elif cur.finished_at and config.ANIME_FINISH_UNSUB:
                                # 【要排在 retry / plan / covered 【全部】之前】这部番已判完结且开了停订 ⇒
                                # 它整个掉出 subscribed_where，flush 一条都不会挑，所以：
                                #  · 落进下面的 else 会被解释成"锁定源/版本过滤光了"——用户多半两样都没设过；
                                #  · 落进上面的『重试中·第N次』会承诺"X 时之后自动重发"——那次重发【永不发生】，
                                #    因为整部番不在候选里。这条假承诺比前一条更糟：它让人干等。
                                # 判序与 core.anime.pending_breakdown 的『已完结』单列一档对齐（那边是对的）。
                                ui.badge("已停订·不自动下").props("color=teal").tooltip(
                                    "这部番已按 bgm 总集数下齐，且设置页开着『下齐后停止自动下新集』，所以它的新集"
                                    "一律不自动下（含失败后的自动重发）。要这一集就点右边『下载』；"
                                    "若其实还没播完，点上方的『继续订阅』。")
                            elif anime.dedup_key(_amb, 0, t.episode, t.source) in _dropped:
                                # 【要排在 retry / plan / covered 之前】(E-73) 删除时这一行可能正在退避队列里（retry_at 非空），
                                # 落进下面的『重试中』会承诺"X 之后自动重发"——flush 与同集闸都认这一集有着落，永不重发。
                                ui.badge("该集已删·不自动下").props("color=grey").tooltip(
                                    "你删掉了这一集的最后一份，后台不会再自动下它的其它版本；要就点右边『下载』")
                            elif t.retry_at:   # 暂时性失败排队中：它仍是待下，但要让人看见"为什么还没下"
                                _why_line = (f"上次失败：{t.fail_reason or '暂时性失败'} · "
                                             f"{t.retry_at.strftime('%m-%d %H:%M')} 之后自动重发")
                                ui.badge(f"重试中·第{t.retry_count}次").props("color=orange").tooltip(
                                    f"{t.fail_reason or '暂时性失败'} · "
                                    f"{t.retry_at.strftime('%m-%d %H:%M')} 之后自动重发"
                                    "（等不及就点右边『下载』立刻重试）")
                            elif t.id in plan:
                                ui.badge("将下载").props("color=blue").tooltip(
                                    "这一集的首选版本，补下/自动下会下它")
                            elif t.episode in covered:
                                ui.badge("备用项").props("color=blue-grey").tooltip(
                                    "同集已有『将下载/已下』的更优版本；要这条就点右边下载")
                            else:  # 该集没有任何将下/已下版本——被锁定源/版本过滤光了=真·缺集
                                # 与仪表盘/新入库同一个词（r37 #2：那两处以前叫它『备用项』，说法正好相反）
                                ui.badge("锁源缺集").props("color=orange").tooltip(
                                    "这一集在当前锁定源/版本下没有可下的，只剩被过滤掉的版本；"
                                    "要它就点右边下载，或用上方横幅的『只补这几集』")
                        elif t.status == "error":
                            # error 行问的是『点补下会不会挑它』——后台自动下从不重试 error，
                            # 故这里必须用 backfill_plan，不能用只含 pending 的 plan
                            _bf = t.id in backfill_plan
                            _why = f"{t.fail_reason}；" if t.fail_reason else ""
                            _tried = f"（已自动重试 {t.retry_count} 次仍不行）" if t.retry_count else ""
                            if t.fail_reason:
                                _why_line = f"失败原因：{t.fail_reason}{_tried}"
                            if not anime.is_subscribed(cur):
                                # 【E-54，2026-09-02 拍板选 C：契约不动、改显示】download_plan 按契约只排除
                                # rejected + 停订，`confirmed` 由调用方过滤 —— 于是待确认番的 error 行也在
                                # backfill_plan 里，上面会把它标成『失败·可补下』、tooltip 让人去点『下载该源』，
                                # 而 download_pending_for_anime 第一行就是 `if not is_subscribed(a): return 0`。
                                # 同一行在仪表盘『新入库』里（先过 confirmed_anime_ids）显示的是红色『失败』。
                                # 这里按 is_subscribed 分叉，判据与 pending 分支那三条（待确认/已忽略/已停订）同源；
                                # 已忽略/已停订的番 _bf 本来就是 False，也走这里 —— 让 tooltip 说清是哪道闸，
                                # 而不是一句"下载失败过"。
                                _gate = ("这部番还没确认" if not cur.confirmed else
                                         "这部番在『已忽略』里" if cur.rejected else "这部番已下齐并停订")
                                ui.badge("失败").props("color=red").tooltip(
                                    _why + f"{_gate}，『补下』不会挑它；要这一集就点右边『下载』{_tried}")
                            else:
                                ui.badge("失败·可补下" if _bf else "失败").props(
                                    f"color={'orange' if _bf else 'red'}").tooltip(
                                    _why + (f"点右边『下载』或『下载该源』手动重试{_tried}"
                                            if _bf else f"下载失败过{_tried}"))
                        elif t.status == "stalled":
                            if t.fail_reason:
                                _why_line = f"停滞原因：{t.fail_reason}（不会自动重下，要重试点右边『下载』）"
                            # 【停滞要说清为什么、以及它不会自己动】(E-3) 三个来源（qB 报错 / 长期无推进 /
                            # 从 qB 消失但盘上有半成品）都把原因写进 fail_reason；stalled 有意不进补下、
                            # 不自动换源，所以要告诉用户出路在右边的按钮上。
                            ui.badge("停滞").props(f"color={SEVERITY_COLOR['stalled']}").tooltip(
                                (f"{t.fail_reason}；" if t.fail_reason else "")
                                + "半成品文件在下载目录里。停滞集不会自动重下/换源："
                                  "要重试点右边『下载』；要换源：在同集别的版本那一行点『下载』；"
                                  "点『删除』时可以选：还要这一集（换一份或等以后补）/ 这一集不要了")
                        else:  # 无 qB 实时态：刚交付未同步→下载中；其余(已下完/跳过/已删/已排除)按状态
                            # 【严重度色取公共表】写死 blue-grey 会让同一条 stalled/error 在仪表盘是
                            # 橙红、在详情页是中性灰——而两边渲染的是同一列 status。
                            _b = ui.badge(torrent_status_cn(t.status, t.qb_progress, t.qb_synced_at)).props(
                                f"color={SEVERITY_COLOR.get(t.status, 'blue-grey')}")
                            if t.status == "skipped":   # 置 skipped 的两处：即时下载的同集闸、reject_anime
                                _b.tooltip("同集已经有一份（或这一集被你删了、或是忽略本番时压下的），"
                                           "后台不会下这一条；要它就点右边『下载』")
                        ui.space()
                        # 别用 ui.column：测试按最近的 ui.column 认种子行。三格宽度固定（见 layout.py 的 .ep-acts），空格也要占位
                        with ui.element("div").classes("ep-acts" if _fs_col else "ep-acts ep-acts-2"):
                            # 格1「非本季」：『不属于本季』/『撤销』二选一常驻在这一格。放最左：这一格多数行是空的，空在中间不显眼，
                            # 『下载』才能贴住行尾、跟上面的保存路径右缘对齐。手机上看不到气泡，标上之前确认框会说清是什么。
                            # (E-77 C)『不属于本季』只由这里和缺集横幅上的批量按钮产生；后台只认一种：字幕组补发的上一季旧集（anime._set_aside_last_season）。
                            # 只对看着像别季的正集给按钮（判据见 anime.foreign_season_suspect）。交付中的不给（set_foreign_season 也不改它）：等它落定。
                            if not _fs_col:
                                pass
                            elif t.foreign_season:
                                ui.button("撤销", icon="undo", on_click=_set_foreign(t.id, False, t.episode)).props(
                                    "flat dense color=primary").classes("btn-sm").tooltip(
                                    "撤销『不属于本季』：这一条重新占用本季这一集的位置")
                            elif t.status != "downloading" and anime.foreign_season_suspect(cur, t):
                                ui.button("非本季", icon="playlist_remove",
                                          on_click=_set_foreign(t.id, True, t.episode)).props(
                                    "flat dense color=grey").classes("btn-sm").tooltip(
                                    "不属于本季：这一条是别的季的（同集号的旧正片），标记后不再占用本季这一集的位置，文件不动，可撤销")
                            else:
                                ui.element("div")
                            # 格2「处置」：恢复 / 排除 / 🗑 三者按状态互斥，一格放得下
                            if t.status == "excluded":  # 已排除：给『恢复』放回待下
                                ui.button("恢复", icon="undo", on_click=_unexclude(t.id)).props(
                                    "flat dense color=primary").classes("btn-sm").tooltip(
                                    "放回待下，重新参与下载/去重")
                            elif t.status in engine.DOWNLOADABLE_STATUSES:  # 未下载的才可直接排除
                                ui.button("排除", icon="block", on_click=_exclude(t.id, t.source)).props(
                                    "flat dense color=grey").classes("btn-sm").tooltip(
                                    "不想要这条：从待下直接排除（不删文件，只改状态；可撤销）")
                            # 下过/在下/停滞(盘上有文件)都可删（delete 函数亦接受 stalled）。交付中的占位行不给按钮：
                            # delete_anime_torrent 对 downloading 直接返回 False，而它身上可能还挂着旧的 archived_at，
                            # 会被渲染成"已归档：只能标记已删"这种错话（E-49 后占位段不清归档标记）。
                            elif t.status in engine.HAVE_STATUSES and t.status != "downloading":
                                named(ui.button(icon="delete_forever",
                                                on_click=_del_one(t.id, t.save_path,
                                                                  label=f"{ep_txt}（{t.source or '—'}）",
                                                                  raw=t.raw_title or "")), f"删除{ep_txt}").props(
                                    "flat dense color=negative").classes("btn-sm").tooltip(
                                    "已归档：不在 qB，只能标记已删，文件需你手动清理" if t.archived_at
                                    else "删除这一集的文件（qB+硬盘，不可撤销）")
                            else:
                                ui.element("div")
                            # 格3「下载」：已在 qB 里（在下 / 已下且未归档）：core 对 force 也是幂等短路（逐字对应
                            # _download_anime_torrent_inner 开头两道闸；交付中的占位行可能还挂着旧 archived_at，同样被拒）。
                            # 置灰不隐藏：各行『下载』要落在同一列
                            _in_qb = t.status == "downloading" or (t.status in engine.TRACKED_STATUSES and not t.archived_at)
                            _dlb = ui.button("下载", icon="download", on_click=_force(t.id, t.archived_at)).props(
                                "flat dense").classes("btn-sm")
                            _dlb.set_enabled(config.QB_ENABLED and not _in_qb)
                            _dlb.tooltip("qB 未启用，去设置页开启后可下载" if not config.QB_ENABLED
                                         else "已经在下载或已经下好了，不用再点" if _in_qb
                                         else "已归档：文件还在盘上，点这里把这一条重新交回 qB" if t.archived_at
                                         else "强制下这一条到文件夹（无视去重/优先级）")
                # 第二行：种子原名（次要，同时间灰）——隐形『第N集』占位精确对齐字幕组（任意集号宽度都准）
                with ui.row().classes("items-start gap-3 w-full text-sm no-wrap"):
                    ui.label(ep_txt).classes("shrink-0").style("visibility:hidden")
                    # 原名默认只占一行（手机上 3 行 × 几十条种子把弹窗拉到 5000px+），点一下展开全文
                    _raw = ui.label(t.raw_title or "—").classes(
                        "text-gray-500 break-all min-w-0 text-xs line-clamp-1 cursor-pointer")
                    _raw.tooltip(t.raw_title or "—")
                    _raw.on("click", lambda _raw=_raw: _raw.classes(toggle="line-clamp-1"))
                # 第三行（只给要处理的行）：原因印在行上——气泡要逐行悬停、手机上基本按不出来。
                # gray-400 比原名亮一档；不用 amber：qB 掉线时一串行同时在重试中，整屏发黄
                if _why_line:
                    with ui.row().classes("items-start gap-3 w-full text-sm no-wrap"):
                        ui.label(ep_txt).classes("shrink-0").style("visibility:hidden")
                        ui.label(_why_line).classes("text-gray-400 break-all min-w-0 text-xs")

    def _after():
        body.refresh()
        if refresh_outer:
            refresh_outer()

    def _kw_hits(cur, eps, kw):
        """(命中条数, 参与比较的条数)，提示与横幅共用。与 download_plan 同一道过滤：先锁定源、再 _kw_match；
        只数会被自动下的正集，不属于本季的不算。不按锁定源先筛的话，锁了 ANi、词只命中别的组时会数出命中，
        而实际一集都不下。"""
        pool = [t for t in eps if not t.foreign_season and engine.auto_downloadable_ep(t.episode)
                and (not cur.pref_source or (t.source or "") == cur.pref_source)]
        return sum(1 for t in pool if anime._kw_match(kw, t.raw_title)), len(pool)

    # ---- 事件 ----
    def _set_source(e):
        anime.set_pref_source(anime_id, e.value or "")
        # 【连外层一起刷】(r37 #11) 待确认卡片上的『下载源』下拉是建面板时的快照：只刷详情的话，回到卡片
        # 点『确认下载』会把卡片上那个旧值（往往是"按优先级"）带回去，把刚锁的源静默解掉。
        _after()
        if e.value:
            ui.notify(f"已锁定：之后只下 {e.value}（它停更满 {config.ANIME_LOCK_FALLBACK_DAYS} 天、"
                      "核对无误的缺集才自动用别的组补）" if config.ANIME_LOCK_FALLBACK_DAYS > 0 else
                      f"已锁定：之后只下 {e.value}（缺集不兜底，自己来点下载）", type="warning")
        else:
            ui.notify("已改回『按优先级』：多源自动挑、缺集用别的源兜底", type="positive")

    def _set_keyword(val, inp):
        v = (val or "").strip()
        # 【回写 strip 后的值】(r39 F37) 输入框不再随 body.refresh() 重建，不回写的话填『 繁日 』后
        # 库里是『繁日』、框里还是『 繁日 』。放在『没改』判断之前：库里已是『繁日』时再填带空格的也要规整。
        # 值相同时 NiceGUI 不发更新，回车那一路焦点/光标不受影响
        inp.value = v
        # 【没改就什么都不做】blur 每次失焦都触发——点一下输入框再点别处，本来什么都没改，
        # 却会写一次库、重建一遍分集区（正在滚动/展开的状态全丢）、还弹一条橙色警告。
        cur_kw = getattr(anime.get_anime(anime_id), "pref_keyword", "") or ""
        if v == cur_kw:
            return
        anime.set_pref_keyword(anime_id, v)
        # 【只刷分集区，不刷 body】理由见 ep_section：body.refresh() 会删掉同一行的按钮，
        # 紧跟在 blur 后面到达的那次点击就被吞了。
        ep_section.refresh()
        hit = n = 0
        if v:   # 填错写法一集都不会下：当场说出命中几条，0 条用红色
            _c = anime.get_anime(anime_id)
            hit, n = _kw_hits(_c, anime.list_episodes(anime_id), v)
            _scope = f"『{_c.pref_source}』的" if _c.pref_source else "现有"
        if v and n and hit:
            ui.notify(f"版本限定『{v}』：{_scope} {n} 条种子里 {hit} 条含此词，只下这些版本（缺此版本的集不兜底）",
                      type="warning")
        elif v and n:
            ui.notify(f"版本限定『{v}』已保存，但{_scope} {n} 条种子里没有一条含这个词 —— "
                      "以后来的种子也不带它的话，一集都不会自动下。检查写法（不分大小写，要和种子原名里的一致，如 CHT / 1080P）",
                      type="negative")
        else:   # 清空，或库里还没有可比的正集
            ui.notify(f"版本限定『{v}』：只下原名含此词的版本（缺此版本的集不兜底）" if v
                      else "已取消版本限定", type="warning" if v else "positive")

    async def _enrich(e):
        # 识别成功会写入 bgm 名/季号 → 归档目录随之改变，必须和绑定(_bind)、列表页那两条路径
        # 一样问一句要不要搬迁。剧场版侧的同名 _enrich 本来就是这么写的（pages/movies.py）；
        # 番剧详情页这条一直漏着，已下的集会被静默遗弃在旧目录、同一部番裂成两个文件夹。
        # 【走 busy_action】识别的时间预算是 120 秒（enrich._RESOLVE_BUDGET）——
        # 期间按钮毫无反应，用户会连点，于是并发跑好几轮、重复弹搬迁确认框。
        async def _go():
            old_path = anime.anime_save_path(anime_id)
            before = anime.get_anime(anime_id)
            ok = await anime.manual_enrich(anime_id)   # 含清零后台重试计数（三个入口同口径）
            _after()
            now = anime.get_anime(anime_id)
            same = ok and before and now and before.bangumi_id and before.bangumi_id == now.bangumi_id
            ui.notify("还是原来那个 bgm 条目，资料已刷新。绑错了的话用『绑定 bgm』填对的" if same else "识别成功" if ok else
                      "未识别到（Mikan/bgm 没有、查不到，或者查到的名字对不上）",
                      type="info" if same else "positive" if ok else "warning")
            if ok:
                await maybe_relocate_anime(anime_id, old_path, _after)
        await busy_action(e.sender, f"enrich:{anime_id}", _go, fail="识别失败")

    async def _split():
        """把并错进来的番名拆成另一部番，见 anime.split_anime。"""
        names = anime.names_in(anime_id)
        dlg = page_dialog()
        if dlg is None:
            return
        picked: set = set()

        def _pick(key, on):
            picked.add(key) if on else picked.discard(key)
            ok.set_enabled(0 < len(picked) < len(names))

        with dlg, ui.card().classes("gap-2 w-full max-w-xl"):
            ui.label("拆成另一部番").classes("font-bold")
            ui.label("勾上不属于这部番的番名。它们的种子会搬到一条新的番，停在『待识别』等你绑定 bgm，以后的种子也归那边；"
                     "本番被它们挡住的集会放回待下。文件不动，绑定后再问你要不要搬。").classes("text-xs text-gray-400")
            for d in names:
                title, season = d["key"]
                with ui.row().classes("items-start gap-2 w-full no-wrap"):
                    named(ui.checkbox(on_change=lambda e, k=d["key"]: _pick(k, e.value)), f"拆出 {title}").props("dense")
                    with ui.column().classes("gap-0 grow min-w-0"):
                        ui.label(title + (f"（第{season}季）" if season > 1 else "")).classes("text-sm break-all")
                        ui.label(" · ".join(filter(None, [
                            f"{d['torrents']} 条种子" if d["torrents"] else "还没有种子",
                            f"第 {ep_ranges_text(d['eps'])} 集" if d["eps"] else "",
                            f"已下 {d['have']} 份" if d["have"] else "",
                            "、".join(d["groups"])]))).classes("text-xs text-gray-400 break-all")
            with ui.row().classes("gap-2 justify-end w-full"):
                ui.button("取消", on_click=lambda: dlg.submit(False)).props("flat")
                ok = ui.button("拆出去", icon="call_split", on_click=lambda: dlg.submit(True)).props(
                    "unelevated color=primary")
                ok.set_enabled(False)
        try:
            go = await wait_dialog(dlg)
        finally:
            dlg.delete()
        if not go:
            return
        res = anime.split_anime(anime_id, picked)
        _after()
        if res is None:
            ui.notify("没拆成：番名对照刚刚变了，刷新后再试", type="warning")
            return
        ui.notify(f"已拆出『{res['title']}』（{res['moved']} 条种子），去『待识别』给它绑定 bgm"
                  + (f"；本番有 {res['freed']} 条种子放回待下" if res["freed"] else ""), type="positive")

    async def _bind():
        dlg = page_dialog()
        if dlg is None:
            return
        with dlg, ui.card().classes("gap-2"):
            ui.label("绑定 bgm").classes("font-bold")
            ui.label("自动认错了就把正确的 bgm 链接或 ID 填这——直接取权威元数据覆盖。").classes(
                "text-xs text-gray-400")
            inp = ui.input(placeholder="bgm.tv/subject/464376 或 464376").props("autofocus").classes("w-80 min-w-0 max-sm:w-full")
            inp.on("keydown.enter", lambda: dlg.submit(inp.value))   # 有 autofocus 就该能回车提交
            if len(anime.names_in(anime_id)) > 1:
                ui.button("只是混进了别的番？拆出去", icon="call_split", on_click=lambda: dlg.submit(_split)).props(
                    "flat dense color=primary").classes("btn-sm")
            with ui.row().classes("gap-2 justify-end w-full"):
                ui.button("取消", on_click=lambda: dlg.submit(None)).props("flat")
                ui.button("绑定", icon="link",
                          on_click=lambda: dlg.submit(inp.value)).props("unelevated color=primary")
        try:
            val = await wait_dialog(dlg)
        finally:
            dlg.delete()
        if not val:
            return
        if val is _split:
            await _split()
            return
        bid = parse_bgm_id(val)
        if not bid:
            ui.notify("没认出 bgm ID（粘 bgm.tv/subject/数字 或纯数字）", type="warning")
            return
        # 【弹窗关掉之后这一段才是长操作】bind 会走 fetch_by_id（预算 120 秒），
        # 期间页面没有任何反馈，用户会以为没点上而再点一次。走 busy_action 去重。
        # 【回显闸也在里面】(R27) `require_bind_confirm` 第一句就是同一个
        # `fetch_by_id`（同样 120 秒预算），把它留在 busy_action 外面等于这道防抖
        # 只覆盖了整条链路的后一半。
        async def _go():
            # 【绑定前回显】可能删掉另一条番记录 —— 闸门与列表页共用一份，见 layout.require_bind_confirm
            if not await require_bind_confirm(anime_id, bid):
                return
            old_path = anime.anime_save_path(anime_id)   # 重绑前的归档路径（bind 可能改名/季度/季号）
            _rep: dict = {}    # 收『这次绑定冻结了哪些字段』，见 core 里 report 出参的说明
            ok = await anime.bind_anime_bgm(anime_id, bid, report=_rep)
            _after()
            # 冻结了就别报绿，理由同 pages/anime.py 那一处
            _msg = ("绑定失败：ID 不存在或取不到 bgm 数据" if not ok
                    else ("已绑定，但这一部有【已归档】的文件搬不动 —— 片名/目录保持原样，只换了 bgm 与封面简介。要一并改名：先在 qB 里重新添加那些种子（或手动移动文件），再绑一次" if _rep.get("frozen")
                          else "已绑定并识别 ✓（回到待确认，去点确认下载）"))
            ui.notify(_msg, type=("negative" if not ok
                                  else "warning" if _rep.get("frozen") else "positive"))
            if ok:
                await maybe_relocate_anime(anime_id, old_path, _after)
        await busy_action(None, f"bind:{anime_id}", _go, fail="绑定失败")

    async def _edit_quarter():
        cur = anime.get_anime(anime_id)
        dlg = page_dialog()
        if dlg is None:
            return
        with dlg, ui.card().classes("gap-2"):
            ui.label("编辑归档季度").classes("font-bold")
            ui.label("内部键 = 两位年 + 季母（A冬 B春 C夏 D秋），如 26A=2026年冬。"
                     "改后可把已下文件移到新目录。").classes("text-xs text-gray-400")
            inp = ui.input("季度键", value=(cur.quarter if cur else "")).props("autofocus").classes("w-60 min-w-0 max-sm:w-full")
            prev = ui.label().classes("text-sm text-blue-400")

            def _pv():
                q = (inp.value or "").strip().upper()
                good = len(q) == 3 and q[:2].isdigit() and q[2] in "ABCD"
                prev.text = ("预览：" + engine.quarter_label(q)) if good else "格式：26A / 26B / 26C / 26D"

            inp.on_value_change(lambda: _pv())
            _pv()
            with ui.row().classes("gap-2 justify-end w-full"):
                ui.button("取消", on_click=lambda: dlg.submit(None)).props("flat")
                ui.button("保存", icon="save",
                          on_click=lambda: dlg.submit(inp.value)).props("unelevated color=primary")
        try:
            val = await wait_dialog(dlg)
        finally:
            dlg.delete()
        if val is None:
            return
        old_path = anime.anime_save_path(anime_id)
        if not anime.set_quarter(anime_id, val):
            ui.notify("季度格式不对（应为 26A/26B/26C/26D）", type="warning")
            return
        _after()
        ui.notify(f"季度已改为 {engine.quarter_label((val or '').strip().upper())}", type="positive")
        await maybe_relocate_anime(anime_id, old_path, _after)


    async def _approve():
        n = await subscribe_gated(anime_id, "confirm")     # E-52 的闸：『确认下载』也是入口之一
        if n is None:
            return
        _after()
        ui.notify(f"已确认，补下 {n} 集", type="positive")
    _approve = busy(f"anime-dl:{anime_id}", _approve, fail="确认下载失败")

    def _reject():
        anime.reject_anime(anime_id)
        _after()
        ui.notify("已忽略，移到『已忽略』页", type="positive")

    async def _restore():
        n = await restore_anime_gated(anime_id)
        if n is None:
            return          # 用户在 E-52 的闸上取消了
        _after()
        ui.notify(f"已恢复到『订阅中』，补下 {n} 集", type="positive")
    _restore = busy(f"anime-dl:{anime_id}", _restore, fail="恢复订阅失败")

    async def _resubscribe():
        """继续订阅：清完结标记 + 记下别再自动判它完结，顺手把攒下的待下补一遍。"""
        n = await subscribe_gated(anime_id, "resubscribe")  # E-52 的闸
        if n is None:
            return
        _after()
        ui.notify(f"已继续订阅，补下 {n} 集（此后不再自动判它下齐）" if n
                  else "已继续订阅（此后不再自动判它下齐）", type="positive")
    _resubscribe = busy(f"anime-dl:{anime_id}", _resubscribe, fail="继续订阅失败")

    async def _download():
        """『下载该源』：把这部番下的 pending/error 补一遍。

        【0 集不能报绿】(R31) `download_pending_for_anime` 第一行就是
        `if not is_subscribed(a): return 0` —— 而当时这一页对**待确认**的番照样把 error 行
        标成橙色『失败·可补下』（标注侧用的 `download_plan` 只排除 rejected、
        **不看 confirmed**，那是 D9 记录在案的契约，不在这里改；E-54 选 C 之后这类 error 行
        已改标红色『失败』，但这个按钮对待确认的番照样点得动、照样返回 0）。
        于是用户按提示点下去，什么都没发生，却收到一句绿色的"已触发下载 0 集"。
        全站的口径是"提示只描述【已经发生的事实】"，所以这里要说清楚**为什么**是 0。
        """
        n = await anime.download_pending_for_anime(anime_id)
        _after()
        if n:
            ui.notify(f"已触发下载 {n} 集", type="positive")
            return
        cur = anime.get_anime(anime_id)
        if cur is not None and not anime.is_subscribed(cur):
            why = ("这部番还在【待确认】，批量补下只对已确认的番生效 —— "
                   "先点『确认』，或对准某一条点右边的『下载』（单条下载不受此限）"
                   if not cur.confirmed else
                   "这部番已被【忽略】，先『恢复订阅』"
                   if cur.rejected else
                   "这部番已【下齐】且开着停订，先点『继续订阅』")
            ui.notify(f"没有触发下载：{why}", type="warning")
        elif anime.download_plan(anime_id, for_backfill=True):
            # 【0 集还有第三种成因，别都说成"没得下"】(R31) 闸没挡住、候选也确实存在，
            # 那就是这一轮没放行 —— 最常见的是 qB 连不上
            # （`download_pending_for_anime` 那边会写一行 WARNING）。
            # 说成"该下的都下过了"是假话，而用户看不到日志。
            ui.notify("有待补的集，但这一轮一条都没放行 —— 多半是 qB 此刻连不上，"
                      "去 /logs 看最近一条 WARNING；qB 恢复后会自动继续", type="warning")
        else:
            ui.notify("没有可补下的集（该下的都下过了，或都被锁定源/版本关键词挡住）",
                      type="info")
    _download = busy(f"anime-dl:{anime_id}", _download, fail="下载失败")

    async def _run_backfill(name_filter):
        # 防抖挂在【番 id】上而不是弹窗闭包里：闭包随详情弹窗重建而重置，关掉再打开就绕过去了，
        # 而补齐是几十秒的多站并发搜索 + 批量入库，重入会重复打站点、并把番反复踢回待确认。
        # 挂在模块级集合上还顺带挡住"两个标签页对同一部番同时点"。
        if anime_id in _backfill_running:
            ui.notify("正在补齐中，请稍候…", type="info")
            return
        # 【先占位再问】下面的确认框是个 await，会让出事件循环等用户点按钮：若等确认之后才占位，
        # 双击的两次点击都能在占位前通过检查、各弹一个框，两个都确认就并发跑两轮。
        _backfill_running.add(anime_id)
        try:
            return await _run_backfill_inner(name_filter)
        finally:
            _backfill_running.discard(anime_id)

    async def _run_backfill_inner(name_filter):
        cur = anime.get_anime(anime_id)
        # 『自动补齐』对在追的番补到就直接下、不打回待确认（core.anime._backfill_source_inner），不必问
        if cur is not None and not name_filter and cur.confirmed and not cur.rejected:
            # 已确认番：补齐入库新种子会把整部番退回『待确认』，后台从此暂停自动下新集，直到重新确认——先告知
            if not await confirm(
                    "补齐会暂停这部番的自动下载",
                    "这部番当前『已确认』、正在自动追。补齐入库新种子后会把它退回『待确认』，"
                    "后台将暂停自动下新集，直到你去『待确认』页重新点确认。继续？",
                    ok_label="继续补齐", ok_icon="playlist_add", ok_color="primary"):
                return
        ui.notify("正在搜索补齐…（去 nyaa/Mikan 按名搜，请稍候）", type="info")
        try:
            res = await anime.backfill_source(anime_id, name_filter)
        except Exception as e:            # 兜住 fetch 之外的意外，别逃逸崩掉处理器
            ui.notify(f"补齐出错：{e}", type="negative")
            return
        _after()
        # (r39 DEC1x) 自动补齐不收没有发布时间的目标组结果（判断不了是不是前几季的同号集）：入库与没入库都要说一句
        _nt = (f"；另有 {res['no_time']} 条没有发布时间、判断不了是不是本季的，自动补齐没收；"
               "要的话用『补齐该源』（会转待确认人工过目）" if res.get("no_time") else "")
        if res.get("error"):
            ui.notify(res["error"], type="warning")
        elif res["ingested"]:
            if res.get("direct"):
                n = res.get("downloaded", 0)
                ui.notify((f"补入库 {res['ingested']} 条（搜到 {res['found']}），已下发 {n} 集"
                           if n else
                           f"补入库 {res['ingested']} 条（搜到 {res['found']}），但没有新下发："
                           "补到的集已经有了、是特别篇，或不合『版本』关键词；qB 连不上时也会这样") + _nt,
                          type="positive" if n else "info")
            elif res.get("to_confirm"):
                ui.notify(f"补入库 {res['ingested']} 条（搜到 {res['found']}）→ 已转『待确认』，去点『确认下载』" + _nt,
                          type="positive")
            else:   # rejected 番：入库了但订阅态没变，不会自动下
                ui.notify(f"补入库 {res['ingested']} 条（搜到 {res['found']}），但本番仍在『已忽略』；"
                          "需先『恢复订阅』这些才会下载" + _nt, type="warning")
        else:
            # 归属检查跳掉的那些要单独说：它与两个补齐按钮的松紧【无关】，换另一个按钮再点结果一样，
            # 不点明的话用户只会以为"过滤太严"而白试一遍。
            _st = (f"；其中 {res['stolen']} 条对照表显示属于别的番（详见 /logs）" if res.get("stolen") else "") + (
                f"；另有 {res['too_old']} 条发布时间不在本季播出期（多半是前几季的同号集），没收" if res.get("too_old") else "") + (
                f"；另有 {res['unlike']} 条名字和本番不像，没收" if res.get("unlike") else "")
            ui.notify(f"当前下载源没有新种子可补（搜到 {res['found']}，都已有或被季号/名字过滤{_st}）"
                      + _nt + ("；别的组有，见弹出的列表" if res.get("others") else ""), type="info")
        if res.get("others"):
            await _offer_other_groups(res["others"])

    async def _download_locked_out():
        plan = anime.locked_out_candidates(anime_id)
        if not plan:
            ui.notify("没有可补的集（别的组的那几集已经下过了，或都不在待下里）", type="info")
            return
        if not await confirm(
                "用别的组补锁定源之后的集？",
                f"第 {ep_ranges_text(sorted(int(e) for e in plan))} 集各下一份（每集按源优先级挑："
                + "、".join(sorted({ts[0].source for ts in plan.values()})) + "）。"
                "下载源仍锁着，以后的新集还是只下锁定的组。",
                ok_label="补这几集", ok_icon="download", ok_color="primary"):
            return
        n = await anime.download_locked_out(anime_id)
        _after()
        ui.notify(f"已下发 {n} 集" if n else "一集都没放行——多半是 qB 此刻连不上，去 /logs 看最近的 WARNING",
                  type="positive" if n else "warning")
    _download_locked_out = busy(f"anime-dl:{anime_id}", _download_locked_out, fail="补下失败")

    def _lock_two(src, other):
        async def h():
            if await lock_two_numbering(anime_id, src, other):
                _after()
        return h

    def _cleanup(kind):
        async def h():
            await cleanup_dialog(anime_id, kind, after=_after)
        return h

    def _unlock_source():
        anime.set_pref_source(anime_id, "")
        _after()
        ui.notify("已改回『按优先级』：多源自动挑、缺集用别的源兜底；下一轮采集就会补下被挡住的集",
                  type="positive")

    async def _offer_other_groups(others):
        """补齐后：别的组还有本番没下过的集 → 列出来让用户挑一个补（r37 #10）。

        【必须建在 client.layout 里、用完销毁】理由同 layout.confirm：调用方刚 _after()（body.refresh）过，
        刷新排在下一个挂起点才真正执行 —— 对话框若建在点击按钮所在的槽位里，`await dlg` 那一刻
        槽位被整块清掉，对话框还没显示就被销毁（第一版就是这样：补齐跑完、列表根本没弹出来）。"""
        dlg = page_dialog()
        if dlg is None:
            return
        with dlg, ui.card().classes("gap-2 w-full max-w-xl"):
            ui.label("别的组还有本番没下过的集").classes("font-bold")
            ui.label("这些是搜索时顺带看到的别的组，没有入库。挑一个组：只把它这几集入库、各下一份，"
                     "不改下载源，也不把番打回待确认。看一眼原名再挑——同名的别的作品偶尔也会混进来。").classes(
                "text-xs text-gray-400")
            for o in others:
                with ui.row().classes("items-center gap-2 w-full no-wrap"):
                    with ui.column().classes("gap-0 min-w-0 grow"):
                        ui.label(f"{o['group']} · {o['site']} · 第 {ep_ranges_text(o['eps'])} 集").classes(
                            "text-sm")
                        ui.label(o["sample"]).classes("text-xs text-gray-500 break-all")
                    _b = ui.button("补这个组", on_click=lambda o=o: dlg.submit(o)).props(
                        "flat dense color=primary").classes("btn-sm shrink-0")
                    _b.set_enabled(config.QB_ENABLED)
            with ui.row().classes("justify-end w-full"):
                ui.button("关闭", on_click=lambda: dlg.submit(None)).props("flat")
        try:
            pick = await wait_dialog(dlg)
        finally:
            dlg.delete()
        if not pick:
            return
        ui.notify(f"正在补 {pick['group']}…", type="info")
        # 这里还在外层 _run_backfill 的占位里（_backfill_running 持着本番 id），不必再占一次
        res = await anime.backfill_source(anime_id, group=pick["group"], site=pick["site"])
        _after()
        if res.get("error"):
            ui.notify(res["error"], type="warning")
        elif res.get("downloaded"):
            ui.notify(f"{pick['group']}：入库 {res['ingested']} 条，已下发 {res['downloaded']} 集", type="positive")
        elif res.get("ingested"):
            ui.notify(f"{pick['group']}：入库 {res['ingested']} 条，但一集都没放行——多半是 qB 此刻连不上",
                      type="warning")
        else:
            ui.notify(f"{pick['group']}：没有可补的（那几集已下过，或刚被别处补上）", type="info")

    async def _backfill_loose():
        await _run_backfill(False)

    async def _backfill_auto():
        await _run_backfill(True)

    def _force(torrent_id, archived=None):
        async def h():
            ok = await anime.download_anime_torrent(torrent_id, force=True)
            _after()
            if ok:
                ui.notify("已强制下载到文件夹", type="positive")
            elif not config.QB_ENABLED:
                ui.notify("未启用 qB（设置页『发送种子到 qB』关着），无法真正下载", type="warning")
            elif not archived and anime.torrent_status(torrent_id) in engine.TRACKED_STATUSES:
                # 幂等短路（已在下/已下、或连点了两次）不是失败，日志里也不会有东西。
                # 已归档的行 force 是『重新交回 qB』，失败会原样还原成 sent —— 那是真失败，不走这句
                ui.notify("这一条已经在下载或已经下好了", type="info")
            else:
                ui.notify("下载失败，看日志", type="negative")
        return busy(f"anime-tor:{torrent_id}", h, fail="下载失败")

    def _del_one(torrent_id, save_path="", label="", raw=""):
        """label：「第6集（ANi）」，raw：种子原名。删除不可撤销、图标又小，确认框要说清删的是哪一行。
        是哪一种删除（别季 / 特别篇 / 重复份 / 这一集最后一份）、给哪几个选项，一律问 core.delete_options
        （与真正写库的 _is_last_copy 同一个判据），别按页面上已渲染的行自己数。"""
        async def h():
            opts = anime.delete_options(torrent_id)
            if opts is None:   # 双击、或别处已删 / 正在交付
                _after()
                ui.notify("这一条已经删过或正在交付，刷新后再看", type="info")
                return
            arch = opts["archived"]
            if opts["kind"] == "last":
                # (E-81) 这一集仅剩的一份：还要（换一份 / 以后自动补）/ 这一集不要了，由人选
                ans = await _ask_delete(opts, label, raw, save_path)
                if ans is None:
                    return
                mode, pick = ans
            else:
                # 别季 / 特别篇 / 重复份：删它都不是"这一集不要了"，不给选择、一律不置 ep_dropped
                _what = {"special": "特别篇 / 未知集后台本来就不自动下，只删这一份。",
                         "foreign": "这一条标了『不属于本季』：只删这一份，不影响本季这一集（本季那一集照常自动下）。",
                         "dup": "同集还留着别的版本，只删这一份；留下那份以后若失败，后台照常会补。"}[opts["kind"]]
                _head = (raw + "\n") if raw else ""
                if arch:   # 已归档：种子早已移出 qB，删不到文件 → 明确告知路径与后果，让用户自己清理
                    if not await confirm(
                            f"{label} 已归档，只能标记已删",
                            _head + f"它已从 qB 移除，本工具删不到文件。确认后仅标记为『已删』。\n\n"
                            f"⚠️ 文件仍在（需你手动删）：{save_path or '（未记录路径，请到下载目录自行查找）'}\n\n"
                            f"{_what}请尽快自行删除上面的文件。\n"
                            f"想连文件一起删：先点『下载』把它重新挂回 qB，再删。",
                            ok_label="标记已删", ok_icon="delete_forever"):
                        return
                elif not await confirm(f"删除 {label} 的文件？",
                                       _head + "通过 qB 连同硬盘文件一起删除，不可撤销。\n" + _what,
                                       ok_label="删除文件", ok_icon="delete_forever"):
                    return
                mode, pick = "dup", None
            if mode == "swap":
                await _swap_report(await anime.delete_and_replace(torrent_id, pick), opts, pick, save_path)
                return
            ok = await anime.delete_anime_torrent(torrent_id, drop=(mode == "drop"))
            _after()
            if not ok:
                ui.notify("没删成（qB 未连上或该集无文件）", type="warning")
                return
            _ak = opts["alias"]
            _tail = ("" if mode == "dup" else "；" + _keep_text(opts) if mode == "keep"
                     else f"；这一集还有『{_ak['keep_src']}』第 {ep_str(_ak['keep_ep'])} 集那份。" if _ak
                     else "；同集其它版本不会再自动下")
            if arch or ok == "gone":
                # 已归档的、或早就在 qB 里被手动移除的：本工具删不到文件，只标记了已删
                # 已归档的：确认框里刚写过路径，提示照常几秒消失；qB 里早没有这条的：路径只有这里说，留到点『知道了』
                ui.notify(f"这一集已经不在 qB 里，只标记为已删；文件仍在 {save_path or '下载目录'}，需手动清理{_tail}",
                          type="warning", **({} if arch else dict(timeout=0, close_button="知道了")))
            else:
                ui.notify("已删除该集文件" + _tail, type="positive")
        return h

    async def _swap_report(res, opts, pick, save_path):
        """『删除并下载』的结果。下没下成都要说清：删成了、新的没下成时这一集一份都没有，提示不自动消失。"""
        _after()
        c = next((c for c in opts["cands"] if c["id"] == pick), None)
        y = f"『{(c['source'] or c['title'][:30]) if c else '选中的那份'}』"
        got = res["picked"]
        if not res["deleted"]:
            ui.notify("没删成（qB 未连上或该集无文件），也没下新的", type="warning")
        elif got == "stale":
            ui.notify(f"原来那份已删；{y}已经在下或状态变了，没再下第二份", type="info")
        elif got is True and res["deleted"] == "gone":
            ui.notify(f"原来那份早就不在 qB 里（只标了已删，文件可能还在 {save_path or '下载目录'}，"
                      f"核对文件名再删——同名的就是新下的那份）；已改下{y}", type="warning", timeout=0, close_button="知道了")
        elif got is True:
            ui.notify(f"已删除原来那份，正在下{y}", type="positive")
        else:
            ui.notify(f"原来那份已删，{y}没下成（{res['reason'] or 'qB 未连上或种子取不到'}）。"
                      "这一集现在一份都没有，在那一行点『下载』重试或换一条", type="warning", timeout=0, close_button="知道了")

    def _set_ep(torrent_id, cur_ep=None):
        async def h():
            dlg = page_dialog()
            if dlg is None:
                return
            with dlg, ui.card().classes("gap-2"):
                ui.label("改集号").classes("font-bold")
                ui.label("填对集号，它就进正常下载+去重流程，支持 .5（如 12.5）。"
                         "是特别篇/OVA/总集篇就点『设为特别篇』：不再挂在未知集，也不会自动下。").classes(
                    "text-xs text-gray-400")
                # 默认填当前集号（没解析出来的才填 1）：以前恒为 1，误按回车就把集号改成了 1
                num = ui.number("集号", value=(cur_ep if cur_ep is not None and cur_ep >= 0 else 1),
                                min=0, step=1, format="%g").props("autofocus")
                num.on("keydown.enter", lambda: dlg.submit(num.value))
                with ui.row().classes("gap-2 justify-end w-full"):
                    ui.button("设为特别篇", on_click=lambda: dlg.submit(-1)).props("flat color=primary")
                    ui.space()
                    ui.button("取消", on_click=lambda: dlg.submit(None)).props("flat")
                    ui.button("确定", on_click=lambda: dlg.submit(num.value)).props("unelevated color=primary")
            try:
                val = await wait_dialog(dlg)
            finally:
                dlg.delete()
            if val is None:
                return
            if val < 0 and val != -1:   # -1 只能经『设为特别篇』按钮来；输入框里的负数一律不收
                ui.notify("集号要 ≥ 0", type="warning")
                return
            ok = anime.set_torrent_episode(torrent_id, float(val))
            _after()
            ui.notify(("已设为特别篇（SP）" if val == -1 else f"已改为第 {ep_str(float(val))} 集") if ok
                      else "改不了（已下载的种子不改集号）",
                      type="positive" if ok else "warning")
        return h

    def _exclude(torrent_id, source=""):
        async def h():
            if not await confirm("排除这一条？",
                                 "从待下里排除：不再自动下、不再挂在未知集，RSS 再遇到同种子也不重收；"
                                 "排除后可随时点『恢复』放回待下。",
                                 ok_label="排除", ok_icon="block", ok_color="primary"):
                return
            ok = anime.exclude_torrent(torrent_id)
            _after()
            # 排除了锁定组的这一集：别的组的这一集被锁挡着不会自动下，锁源落后提醒和兜底也都当它"处理过了"
            # 不再管 —— 这是唯一能造出这种状态的入口，就在这里当场说清出路。
            # 同集已有一份（同组另一版本下好了、只是清掉失败的那条）就不缺，别多说；"有没有一份"问 core，
            # 与删除确认框同一个判据（delete_drops_episode：除这条之外同集还剩不剩 HAVE 的一份）。
            lock = (getattr(anime.get_anime(anime_id), "pref_source", "") or "") if ok else ""
            if lock and lock == (source or "") and anime.delete_drops_episode(torrent_id):
                ui.notify(f"已排除。这部番锁着『{lock}』，别的组的这一集不会自动下，要就点别的组那一行的『下载』",
                          type="info")
            else:
                ui.notify("已排除" if ok else "排除失败（已下载的用『删除文件』）",
                          type="positive" if ok else "warning")
        return h

    def _unexclude(torrent_id):
        def h():
            ok = anime.unexclude_torrent(torrent_id)
            _after()
            ui.notify("已放回待下" if ok else "取消失败", type="positive" if ok else "warning")
        return h

    async def _ask_foreign_extra(title, note, sib, only_label):
        """标『不属于本季』会让出某几集的位置，而那几集里还有别的看着也像别季的行（sib，core 当场查的）：不一起标的话，
        它们里待下的会被当成本季的候选自动下。逐条列出标题让人自己看 —— 判据认得出的也可能是先行配信的本季正片，
        所以不替人选。返回 None=取消 / []=只标原来那些 / [id…]=连它们一起标。"""
        dlg = page_dialog()
        if dlg is None:
            return None
        with dlg, ui.card().style("max-width:92vw"):
            ui.label(title).classes("font-bold")
            ui.label(note + f"\n\n让出的位置上还有 {len(sib)} 条看着也像别的季的（发布比本季首播早）：\n"
                     + "\n".join(f"· {r['raw_title']}（{torrent_status_cn(r['status'])}"
                                 + (f"，{r['release_time']:%Y-%m-%d} 发布" if r['release_time'] else "") + "）"
                                 for r in sib)
                     + "\n\n不一起标的话，它们会被当成本季的种子（待下的可能直接被自动下载）。"
                     ).classes("text-xs text-gray-400").style("white-space:pre-line;word-break:break-all")
            with ui.row().classes("w-full justify-end gap-2"):
                ui.button("取消", on_click=lambda: dlg.submit(None)).props("flat")
                ui.button(only_label, on_click=lambda: dlg.submit([])).props("flat color=primary")
                ui.button(f"连同这 {len(sib)} 条一起标", icon="playlist_remove",
                          on_click=lambda: dlg.submit([r["id"] for r in sib])).props("unelevated color=primary")
        try:
            return await wait_dialog(dlg)
        finally:
            dlg.delete()

    async def _ask_freed(title, note, cands):
        """锁了源时标『不属于本季』的守卫：让出来的那几集没有锁定组的版本，标完不会自动下、也没有任何提示（静默漏集）。
        确认框里写明，并每集给一个勾选项（默认勾那一集按自动挑版本排第一的那条），标完立刻下载勾着的。
        返回 None=取消 / [种子 id…]=确认（可以是空：都不勾）。"""
        dlg = page_dialog()
        if dlg is None:
            return None
        pref = (getattr(anime.get_anime(anime_id), "pref_source", "") or "")
        picks = {}
        with dlg, ui.card().style("max-width:min(92vw,40rem)"):
            ui.label(title).classes("font-bold")
            ui.label(note).classes("text-xs text-gray-400").style("white-space:pre-line;word-break:break-all")
            ui.label(f"这部番锁定了『{pref}』，标完后第 {ep_ranges_text(sorted(int(e) if float(e).is_integer() else e for e in cands))} 集没有锁定组的版本，不会自动下。"
                     "下面勾着的会在标完后立刻下载；不勾就要你以后自己点『下载』。").classes(
                "text-sm text-amber-400").style("white-space:pre-line")
            for e, cs in cands.items():
                first = cs[0]
                picks[e] = ui.checkbox(f"第 {ep_str(e)} 集：{first['source'] or '—'}　{first['title']}",
                                       value=True).props("dense").classes("text-sm break-all")
            with ui.row().classes("w-full justify-end gap-2"):
                ui.button("取消", on_click=lambda: dlg.submit(None)).props("flat")
                ui.button("不属于本季", icon="playlist_remove",
                          on_click=lambda: dlg.submit([cands[e][0]["id"] for e, cb in picks.items() if cb.value])).props(
                    "unelevated color=primary")
        try:
            return await wait_dialog(dlg)
        finally:
            dlg.delete()

    async def _download_freed(dl, base_msg):
        """标完之后把勾着的那几条强制下（越过锁定，与在那一行点『下载』同一个入口）；结果并进同一条 toast。"""
        if not dl:
            ui.notify(base_msg, type="positive")
            return
        n = 0
        for tid in dl:
            if await anime.download_anime_torrent(tid, force=True):
                n += 1
        _after()
        ui.notify(base_msg + (f"；顺带下载了 {n} 集" if n == len(dl) else
                              f"；顺带下载 {n}/{len(dl)} 集，其余没下成（qB 没连上或种子取不到），在那一行点『下载』重试"),
                  type="positive" if n == len(dl) else "warning")

    def _set_foreign(torrent_id, flag, episode):
        """(E-77 C) 那一条的『不属于本季』/『撤销』。标上要先确认（会放行本季那一集的自动下载），撤销直接做。
        同集还有别的看着像别季的行时，确认框把它们列出来、由人选要不要一起标（名单以 core 当场查的为准）。
        锁了源、让出来的这一集没有锁定组版本时，再问一次要不要顺带下（_ask_freed）。"""
        async def h():
            also, dl, freed = [], [], {}
            if flag:
                title = "这一条不属于本季？"
                note = (f"标记后这一条不再占用本季第 {ep_str(episode)} 集的位置，本季那一集会照常自动下载；"
                        "文件不动、还在原目录；它不会被自动下载、替换或搬迁清状态；可以撤销。")
                sib = anime.foreign_suspect_siblings(torrent_id)
                if sib:
                    also = await _ask_foreign_extra(title, note, sib, "只标这一条")
                    if also is None:
                        return
                freed = anime.locked_freed_candidates(anime_id, [torrent_id, *also])
                if freed:
                    dl = await _ask_freed(title, note.replace("本季那一集会照常自动下载；", ""), freed)
                    if dl is None:
                        return
                elif not sib and not await confirm(title, note, ok_label="不属于本季", ok_icon="playlist_remove",
                                                   ok_color="primary"):
                    return
            ok = anime.set_foreign_season(torrent_id, flag, also=also)
            _after()
            if ok and flag:
                await _download_freed(dl, ("已把这一条和同集一起选的几条标为『不属于本季』" if also
                                           else "已标为『不属于本季』") + ("" if freed else "：本季这一集照常自动下"))
            elif ok:
                ui.notify("已撤销：这一条重新占用本季这一集的位置", type="positive")
            else:
                ui.notify("没改成（这一条正在交付中，或状态已经变了），刷新后再试", type="warning")
        return h

    def _mark_impostors(n):
        """(E-77 C) 缺集横幅上的批量按钮：把整部番里认得出的占槽旧行一次标成『不属于本季』。
        让出的那几集里还有批量判据认不出、只是看着像别季的行时，确认框把它们列出来、由人选要不要一起标。"""
        async def h():
            title = f"把 {n} 条占槽的旧种子标为『不属于本季』？"
            note = ("这些是集号落在本季范围内、发布却比本季首播早得多的旧种子（多半是前一季的正片）。"
                    "标记后它们不再占用本季的集号，本季那几集会照常自动下载；文件不动、还在原目录；"
                    "它们不会被自动下载、替换或搬迁清状态；每一条都可以在下面单独撤销。")
            also, dl = [], []
            left = anime.foreign_suspect_leftovers(anime_id)
            if left:
                also = await _ask_foreign_extra(title, note, left, f"只标占槽的 {n} 条")
                if also is None:
                    return
            _cur = anime.get_anime(anime_id)
            _ids = [t.id for t in anime.list_episodes(anime_id) if _cur and anime._foreign_markable(_cur, t)]
            freed = anime.locked_freed_candidates(anime_id, _ids + list(also))
            if freed:
                dl = await _ask_freed(title, note.replace("本季那几集会照常自动下载；", ""), freed)
                if dl is None:
                    return
            elif not left and not await confirm(title, note, ok_label="全部标记", ok_icon="playlist_remove",
                                                ok_color="primary"):
                return
            k = anime.mark_slot_impostors_foreign(anime_id, also=also)
            _after()
            if k:
                await _download_freed(dl, f"已把 {k} 条旧种子标为『不属于本季』" + ("" if freed else "：本季那几集照常自动下"))
            else:
                ui.notify("没有可标的了（可能已经标过，或正在交付中）", type="info")
        return h

    body()
