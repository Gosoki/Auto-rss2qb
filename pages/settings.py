"""设置页 `/settings`：读当前配置、改、即时生效。

绝大多数项写进数据库 settings 表并热更新内存（config.set_many），保存即生效、不必重启。
仅 WEB_PORT 这类绑定项仍走 .env（_RESTART_ONLY），改了要重启。数字项做校验，避免写入非数字。
"""
import ipaddress
import json
import logging
import os
import shlex

from nicegui import context, run, ui

from core import anime, digest, engine, ipfilter, movies, netguard, worker
from urllib.parse import quote

import config
from db import backup, schema as db_schema
from services import notify
from db.dialect import BINARY_COLLATION
from db.models import AnimeTorrent, MovieTorrent
from sources.parse import format_quarter
from .layout import busy_action, clickable, confirm, frame, named, reload_other_tabs, require_config_loaded, warn_banner

_NUMERIC = {"BACKUP_INTERVAL_HOURS", "BACKUP_KEEP",
            "NOTIFY_MAX_PER_HOUR", "NOTIFY_BACKLOG_MIN", "ANIME_IDLE_DAYS", "ANIME_SCHEDULE_LATE_H", "ANIME_GAP_SLACK_WEEKS",
            "ANIME_GAP_MAX_EPISODES", "ANIME_LOCK_LAG_DAYS", "SWEEP_INTERVAL_MIN", "ANIME_RERELEASE_WEEKS",
            "ALERT_POLL_STALL_MIN", "ALERT_POLL_PAUSED_HOURS", "ALERT_SOURCE_FAIL_ROUNDS",
            "ANIME_POLL_INTERVAL", "ANIME_DOWNLOAD_GRACE_MIN", "WEB_PORT", "QB_SYNC_INTERVAL",
            "QB_SYNC_BACKSTOP_MIN", "QB_ACTIVE_FLOOR_KBPS", "QB_SLOW_ROUNDS",
            "QB_IDLE_RECHECK_MIN", "QB_STALL_TIMEOUT_MIN", "QB_ARCHIVE_AFTER_DAYS",
            "ANIME_PAGE_YEARS", "MOVIE_PAGE_YEARS",
            "ENRICH_RETRY_TIMES", "REENRICH_RETRY_BASE", "REENRICH_RETRY_MAX", "REENRICH_MAX_TRIES",
            "ANIME_META_REFRESH_EPS", "IPFILTER_DAYS", "IPFILTER_GAP_FILL", "ANIME_BACKFILL_PREAIR_DAYS",
            "ENRICH_TIMEOUT", "NOTIFY_TIMEOUT", "DB_MYSQL_PORT",
            # r39：带合法范围的新阈值（config._RANGE），保存时越界拒收
            "ANIME_BACKFILL_EXTRA_EPS", "ANIME_LOCK_SYNC_DAYS", "ANIME_IDLE_WINDOW_X",
            "ANIME_IGNORED_AIRING_DAYS", "ALERT_REPEAT_HOURS", "ALERT_REPEAT_DAYS",
            "ANIME_LOCK_FALLBACK_DAYS", "ANIME_REPLACE_MAX_GAP_DAYS", "ANIME_GAP_AUTOFILL_DAYS",
            "NOTIFY_DIGEST_HOURS", "NOTIFY_DIGEST_AT", "BGM_ROUND_BREAKER", "BGM_NAME_MATCH",
            "ANIME_TWO_NUMBERING_DAYS", "ANIME_TWO_NUMBERING_PAIRS", "ANIME_TWO_NUMBERING_TIE_DAYS",
            "ANIME_LOCK_LAG_EPS", "ANIME_FINISH_RUN_EARLY_DAYS", "ANIME_FINISH_RUN_LATE_DAYS", "ANIME_CONTINUE_GAP_WEEKS"}
_PASSWORD = {"QB_PASSWORD", "PROXY_PASS", "DB_MYSQL_PASSWORD"}
# 绑监听地址/端口：仍走 .env、改了要重启；其余设置都进 DB 即时生效
_RESTART_ONLY = {"WEB_HOST", "WEB_PORT"}
# 改了这几项才在保存时测一次 qB 连接（r37 #5）
_QB_CONN_KEYS = {"QB_ENABLED", "QB_URL", "QB_USERNAME", "QB_PASSWORD"}
# 决定归档目录的键（r39 U7）：改了它们，已下的文件留在原目录、之后的新集落到新目录。DOWN_PATH 两侧都管
_ANIME_PATH_KEYS = {"DOWN_PATH", "ANIME_DOWN_PATH", "QUARTER_FMT", "ANIME_SEASON_SUBFOLDER"}
_MOVIE_PATH_KEYS = {"DOWN_PATH", "MOVIE_DOWN_PATH", "MOVIE_QUARTER_FMT"}

log = logging.getLogger("autorss")


def _split_notice(snaps: dict) -> str:
    """改完下载目录规则后的『目录分裂』提示；这次改动没让任何已下文件掉队就返回空串。(r39 U7)

    snaps 是 _save 在 set_many 之前按旧规则拍的快照 {"anime"/"movie": 快照或 None}。只读、只提示、不改任何行。
    哪一侧快照为 None 或计数出错就当那一侧没有——告警宁可漏报不误报。
    """
    parts, has_anime = [], False
    if snaps.get("anime"):
        try:
            n, m, k = anime.anime_split_count(snaps["anime"])
        except Exception:
            log.warning("目录分裂计数失败（番剧），这次不提示", exc_info=True)
            m = 0
        if m:
            parts.append(f"{n} 部番 {m} 集（其中在追 {k} 部）")
            has_anime = True
    if snaps.get("movie"):
        try:
            p, q = movies.movie_split_count(snaps["movie"])
        except Exception:
            log.warning("目录分裂计数失败（剧场版），这次不提示", exc_info=True)
            q = 0
        if q:
            parts.append(f"剧场版 {p} 部 {q} 个版本")   # q 是 MovieTorrent 行数＝版本数，与 relocate_movie 同说法(r39 F36)
    if not parts:
        return ""
    # 『要搬』只给番剧：编辑季度原样保存会触发搬迁（U7a 之后闸按盘上实际位置判）；季度为空的番 set_quarter 拒收。
    # 剧场版的『编辑年份』原样保存也会搬，但会顺带置年份锁，方案没定，不往文案里写
    # 『之后新下的』而不是『之后的新集』：只有剧场版分裂时也是这句，剧场版没有『新集』(r39 F36)
    return (f"下载目录规则改了：{' / '.join(parts)} 的已下文件还在改之前的目录，之后新下的会落到新目录，"
            "同一部会分在两个文件夹。误改的话把设置改回原值再保存即可。"
            + ("要搬，进该番详情点『编辑季度』原样保存（季度为空的番不适用）。" if has_anime else ""))


def _first_run_poll_groups(was_on: bool, now_on: bool, start_date: str,
                           auto_groups: list, has_confirmed: bool) -> list:
    """打开采集前要不要先问一句：返回要在确认框里点名的自动下载源组，空列表=不用问。

    只在【首次使用】时问：采集开关这次从关变开、开始使用日空着、有启用的自动下载源组、
    库里还没有任何已确认的番。这时第一轮采集会把这些源组 feed 里的每一部都当新番自动确认并下载
    （ANi 一个 feed 实测 50 多部、30 GiB）。已经确认过番的是在用的库，开始使用日空着是用户自己的选择，不问。
    """
    if was_on or not now_on or start_date.strip() or has_confirmed:
        return []
    return list(auto_groups)


def qb_callback_curl(tok: str, port: int) -> str:
    """qB『Torrent 完成时运行外部程序』要填的那条命令。**页面与用例共用这一份。**

    【token 必须 URL 编码】它是用户自己填的任意串，而 `openssl rand -base64` 产出的
    token 带 `+` `/` `=` 是最现实的情形。原样拼进 query 的后果实测过：
      A1b2+C3d4/e5=  → `+` 被解成空格 → bad token
      tok&admin      → `&` 截断参数    → bad token
      tok#1          → `#` 起是 fragment，服务端根本收不到
      my token       → curl 退出码 3，请求压根没发出去
    而且配了 token 反而更糟：pages/api.py 设了 token 就整体跳过"本机免鉴权"那一支，
    于是回调一条路都走不通，且全程静默（curl -s、qB 不显示外部程序输出）。
    库里存原样，只编码渲染进命令的这一份。

    **抽成函数是为了让用例能测到它**：原先用例自己调 `quote()` 拼同一条命令、
    从不 import 本模块——把上面那句 `quote(...)` 换回裸 `tok`，全量用例照样全绿。
    """
    q = f'&t={quote(tok, safe="")}' if tok else ''
    return f'curl -s -X POST "http://127.0.0.1:{port}/api/qb/done?hash=%I{q}"'


def _env_values() -> dict:
    """读 .env 的当前值（供 _RESTART_ONLY 那两项渲染用）。文件不在/读不动就回空，调用方自行回落。"""
    try:
        from dotenv import dotenv_values
        return {k: v for k, v in dotenv_values(config.ENV_PATH).items() if v is not None}
    except Exception:
        return {}


def _valid_host(v: str) -> bool:
    """绑定地址：合法 IP（含 0.0.0.0 / ::）或 localhost 才算有效。"""
    if v == "localhost":
        return True
    try:
        ipaddress.ip_address(v)
        return True
    except ValueError:
        return False


def _bad_proxy(v: str) -> str:
    """代理地址不合法时返回一句人话，合法（或留空）返回空串。(R22)

    【为什么必须在保存前拦】httpx 是在**建 AsyncClient 那一步**校验 proxy URL 的：
    `PROXY_URL=127.0.0.1:7890`（最常见的手填法 —— 占位符只写了 "http://… 或 https://…"）
    会让 `config.http_client_kwargs` 的**每一个**消费者在建 client 时抛
    `ValueError: Unknown scheme for proxy URL` —— 取源、bgm 识别、通知、qB 全线断，
    而日志里那一行指向的是各自的 URL，方向全错。
    本函数所在的 `_save` 对 WEB_PORT / WEB_HOST / WEB_ALLOW_CIDRS / 下载目录 /
    ANIME_START_DATE 都有保存前校验，唯独 PROXY_URL 是裸的 —— 第①号形状。
    """
    v = (v or "").strip()
    if not v:
        return ""
    from urllib.parse import urlsplit
    u = urlsplit(v)
    if u.scheme not in ("http", "https", "socks5", "socks5h"):
        return (f"代理地址 {v!r} 缺少协议头。要写成 http://主机:端口 "
                "（或 https:// / socks5:// / socks5h://）")
    if not u.hostname:
        return f"代理地址 {v!r} 解析不出主机名"
    if u.scheme.startswith("socks5"):
        try:
            import socksio  # noqa: F401
        except ImportError:
            return ("socks5 代理需要额外装 socksio（pip install httpx[socks]）；"
                    "没装的话每个出站客户端在建连接那一步就抛 ImportError，"
                    "而各处只接 httpx.HTTPError 的 except 都拦不住它")
    return ""


def _bad_cidrs(v: str) -> list:
    """返回无法解析的 CIDR 条目（空列表=全合法）。与 netguard._parse 同源规则。"""
    bad = []
    for part in v.split(","):
        part = part.strip()
        if part:
            try:
                ipaddress.ip_network(part, strict=False)
            except ValueError:
                bad.append(part)
    return bad


# 各页标签表【从页面模块直接引用】，不再在这里抄一份——抄一份就得靠人记得同步，
# 而它是"改了也不报错、只是下拉里少一项"的那种静默失配。
from .anime import ANIME_TAB_LABELS   # noqa: E402
from .movies import MOVIE_TAB_LABELS  # noqa: E402

_QUARTER_PRESETS = {
    "{yyyy}": "年份  → 2026",
    "{yy}{q}": "字母  → 26C",
    "{yy}{season}": "季节  → 26夏",
    "{yy}年{m}月": "月份  → 26年7月",
    "{yy}{q} · {m}月 · {season}": "组合  → 26C · 7月 · 夏",
}


def _raw_text(key: str) -> str:
    """某个配置项当前的值，写成表单提交用的字符串（与 _save 收集控件值的写法一致）。"""
    v = config.raw(key)
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (list, tuple, set)):
        return ",".join(str(x).strip() for x in v if str(x).strip())
    return "" if v is None else str(v).strip()


def _help(text: str) -> None:
    """标题旁的帮助 ⓘ：点击弹出说明（替代常驻灰色说明文，让页面更清爽）。"""
    with named(ui.button(icon="help_outline"), "说明").props("flat round dense color=grey").classes("btn-sm"):
        with ui.menu():
            ui.label(text).classes("text-xs p-3").style(   # 帮助气泡里的是正文，不着灰
                "max-width:26rem;white-space:pre-line;line-height:1.6")


def _section(title: str, help: str = "") -> None:
    """小节标题；有 help 就在标题右侧放帮助 ⓘ（点击弹出），替代常驻说明文。"""
    with ui.row().classes("items-center gap-1 no-wrap"):
        ui.label(title).classes("font-bold text-sm")
        if help:
            _help(help)


def _quarter_setting(f: dict, key: str, title: str, note: str, value: str,
                     empty_hint: str = "留空＝用默认", tpl_label: str = "命名模板") -> None:
    """模板设置块：标题(带帮助 ⓘ) + 模板输入 + 实时预览 + 预设下拉。控件写入 f[key]。
    empty_hint：模板留空时预览处显示什么（文件夹项=不分类；季度显示项=跟随）。
    tpl_label：模板输入框标签（文件夹命名用『命名模板』；季度显示项传『季度模板』）。"""
    ui.separator()
    _section(title, note + "\n\n占位：{yy}=26  {yyyy}=2026  {q}=C  {season}=夏  {m}=7")
    inp = ui.input(tpl_label, value=value).classes("w-full")
    f[key] = inp
    preview = ui.label().classes("text-sm text-blue-400")

    def _prev():
        if not (inp.value or "").strip():
            preview.text = "预览： " + empty_hint
            return
        preview.text = "预览： " + " ／ ".join(
            format_quarter("26" + c, inp.value) for c in "ABCD")

    inp.on_value_change(lambda e: _prev())

    def _pick(e):
        if e.value:
            inp.value = e.value  # 触发 on_value_change 刷新预览
            _prev()

    ui.select(_QUARTER_PRESETS, label="预设（选中填入上面，可再改）",
              on_change=_pick).classes("w-full")
    _prev()


# 模块级表单助手：settings() 里那几个同名闭包只在页面函数内可见，_db_panel 在模块级，
# 需要自己的一份。语义与闭包版一致（写进同一个 f 字典，由统一的 _save 收集）。
def _text_into(f: dict, key: str, label: str, val, ph: str = "") -> None:
    f[key] = ui.input(label, value=str(val), placeholder=ph).classes("w-full")
    if ph:   # Quasar 对带标签、未浮起的空框把 placeholder 设成透明；stack-label 让示例空着时也看得见
        f[key].props("stack-label")


def _num_into(f: dict, key: str, label: str, val) -> None:
    f[key] = ui.number(label, value=val, format="%d").classes("w-full")


def _pw_into(f: dict, key: str, label: str) -> None:
    f[key] = ui.input(label, value="", password=True).classes("w-full")


def restore_commands() -> tuple[str, str]:
    """恢复步骤第 2、3 步的命令行（改名留底 / 拷回备份）。

    用绝对路径而不是 `cd data`：DB_PATH 可被 .env 改到别处，备份目录却恒在 data/backups，
    相对写法在两者不同处或人不在程序目录敲时会挪错文件、甚至挪空。shlex.quote 防目录名带空格。"""
    db_path = os.path.abspath(config.DB_PATH)
    files = " ".join(shlex.quote(db_path + sfx) for sfx in ("", "-wal", "-shm"))
    step2 = f"for x in {files}; do [ -e \"$x\" ] && mv \"$x\" \"$x.before-restore\"; done"
    step3 = f"cp {shlex.quote(os.path.abspath(backup.BACKUP_DIR))}/<选中的那份> {shlex.quote(db_path)}"
    return step2, step3


def _backup_panel(f: dict) -> None:
    """『备份』分栏：开关/间隔/保留份数 + 立刻备份 + 现有备份列表。

    这是全项目唯一"出事就没救"的空白的补丁。刻意做得朴素：只做【备份】不做【恢复】——
    恢复是一次性、要停服、要看清楚的操作，做成一个网页按钮反而危险（点错了就把现在的库盖了）。
    页面上直接给出恢复用的命令，人照着敲一次即可。
    """
    import db          # 局部导入：本模块用的是 `from db import backup, ...`，
                       # 没有 db 这个名字（_db_panel 里那处也是这么写的）
    _section("自动备份", "整库快照（VACUUM INTO，不是拷文件——本项目的 SQLite 开着 WAL，"
                         "直接拷主文件会拿到一份看着正常、其实缺最近写入的库）。"
                         "业务库切到 MySQL 时这里备的是【本地库】——里面往往还留着切换前的旧业务数据，"
                         "下面每一份都按实际数出来的行数标注，不要按文件名猜。"
                         "数据库升级前程序会自动留一份（列表里标『升级前』），这批与日常备份分开数、也留『保留份数』这么多份。")
    with ui.element("div").classes("field-grid w-full"):
        f["BACKUP_ENABLED"] = ui.switch("开启自动备份", value=config.BACKUP_ENABLED)
        _num_into(f, "BACKUP_INTERVAL_HOURS", "间隔（小时）", config.BACKUP_INTERVAL_HOURS)
        _num_into(f, "BACKUP_KEEP", "保留份数（0=不清理）", config.BACKUP_KEEP)

    @ui.refreshable
    def _list():
        items = backup.list_backups()
        if not items:
            ui.label("还没有备份。点『立刻备份』，或等自动备份到点。").classes(
                "text-xs text-gray-500")
            return
        ui.label(f"共 {len(items)} 份 · 目录 {backup.BACKUP_DIR}").classes("text-xs text-gray-400 break-all")
        for d in items[:10]:
            # flex-wrap 不是 no-wrap：两枚徽标 + 文件名 + 大小在手机上排不下一行（390px 实测撑到 484px）
            with ui.row().classes("items-center gap-2 w-full flex-wrap"):
                # 【徽标按【文件里实际有什么】走，不按文件名里的 scope】scope 是导出那一刻的
                # 配置推出来的标签，回答不了"这份救不救得回我的番"：一个刚建好、还没跑过业务的
                # 库照样标 full，里面一行数据都没有；而切了 MySQL 之后标 meta 的那份里
                # 往往还躺着整套旧数据。把一份【无业务数据】的备份盖到有 99 部番的库上，
                # verify 说可用、quick_check 说 ok、启动日志正常，而番全没了——
                # 这道徽标是那条路上唯一有机会拦住人的地方。
                ui.badge("配置+业务" if d["has_data"] else "仅配置").props(
                    "color=green" if d["has_data"] else "color=orange")
                # 【这份备份把业务库指向哪】(R28) 备份是对本地文件整个快照，`setting` 表
                # 原样进去 —— **DB_BACKEND 与 DB_MYSQL_* 都在里面**。恢复一份切库【之前】
                # 做的备份，重启后 apply_configured_backend 读到的就是 DB_BACKEND=sqlite：
                # 系统静默跑在另一份数据集上，MySQL 上的真数据既看不见也不再更新。
                # 而上面那个绿徽标只数【本地文件里】的行数，切 MySQL 并不会删掉本地旧表 ——
                # 于是 MySQL 用户的每一份备份都是绿的，恰恰把人往那份旧备份上引。
                # 指向与当前不一致时降级成警告色：这是唯一能让人当场看出来的东西。
                _bk = d.get("backend")
                if _bk:
                    _same = _bk == db.data_backend()
                    ui.badge("→ " + (d.get("mysql_db") or "本地 SQLite")).props(
                        f"color={'blue-grey' if _same else 'orange'}").tooltip(
                        "恢复这份之后，业务库会指向这里"
                        + ("" if _same else "——与你【现在】用的那个不是同一个库！"))
                if d.get("pre_upgrade"):
                    ui.badge("升级前").props("color=purple").tooltip(
                        "数据库升级前自动留的一份；升级出问题或要退回旧版程序时用它恢复")
                ui.label(d["name"]).classes("text-xs text-gray-400 shrink-0")
                ui.label(d["detail"]).classes("text-xs text-gray-500 grow break-all min-w-0")
                ui.label(f"{d['bytes'] / 1024:.0f} KB").classes("text-xs text-gray-500 shrink-0")

    async def _now():
        btn.props("loading")
        try:
            res = await run.io_bound(backup.backup_now, config.BACKUP_KEEP)
            ok, why = backup.verify(res["path"])
            _list.refresh()
            ui.notify(f"已备份 {res['bytes'] / 1024:.0f} KB —— {res['note']}"
                      if ok else f"备份文件自检未通过：{why}",
                      type="positive" if ok else "negative")
        except Exception as e:
            ui.notify(f"备份失败：{type(e).__name__}: {str(e)[:160]}", type="negative")
        finally:
            btn.props(remove="loading")

    step2, step3 = restore_commands()
    with ui.row().classes("gap-2 items-center mt-2"):
        btn = ui.button("立刻备份", icon="backup", on_click=_now).props("unelevated color=primary")
        _help("恢复步骤（顺序不能乱）：\n"
              "0. 先看清楚要恢复的那份上面的【两个】徽标：\n"
              "   · 写着【仅配置】＝它里面【没有番剧数据】，盖上去等于把现在的番全清空——"
              "而之后每一项检查都会是绿的（见下）；\n"
              "   · 第二个徽标是【业务库指向】。备份里含 DB_BACKEND 与 MySQL 连接参数，"
              "恢复一份切库【之前】做的备份，会把业务库指回它当时那个库——"
              "你现在 MySQL 上的数据既看不见也不再更新，而页面照常打开、显示的是切换前的旧番剧。"
              "橙色就表示它与你现在用的不是同一个库。恢复后第一件事是回设置页确认"
              "『当前业务数据库』是不是你要的那个。\n"
              "1. systemctl stop autorss\n"
              "2. 现役库【改名留底】，连 -wal/-shm 一起（不是删）：\n"
              f"   {step2}\n"
              "3. 把选中的那份拷成现役库（<选中的那份> 换成列表里的文件名）：\n"
              f"   {step3}\n"
              "4. systemctl start autorss —— 打开首页确认番剧数目对，再删那几个 .before-restore\n\n"
              "第 2 步为什么必须连 -wal 一起挪走：本库开着 WAL，最近的写入躺在 -wal 里。"
              "只覆盖主文件的话，SQLite 启动时会把【事故现场那份 -wal】重放到你刚恢复的库上——"
              "你拿回的是出事后的数据，而 `pragma quick_check` 照样返回 ok。\n"
              "为什么是 mv 不是 rm：这是全流程唯一不可逆的一步，而选错备份是最容易犯的错。"
              "改名留底之后，第 4 步发现不对就能原样挪回来。\n\n"
              "【最要命的那种失败】恢复一份没有业务数据的备份，`quick_check` 说 ok、"
              "程序启动日志正常、页面也打得开，只是一部番都没有了——"
              "所有自动检查都验不出这件事，只有第 0 步的徽标和第 4 步用眼睛看能挡住。")
    _list()


def _db_panel(f: dict) -> None:
    """『数据库』分栏：MySQL 连接参数 + 两个互不相同的动作（切换 / 迁移）。

    这两件事最容易被搞混，UI 上必须写死区别：
      · 切换 = 只改连接，一行数据都不动（用于"目标库里已经有数据了"）
      · 迁移 = 复制数据过去，连接不变（搬完想用新库还得再点切换）
    配置本身恒存本地 SQLite，所以 MySQL 连不上时这个面板照样打得开、改得了。
    """
    import db
    from db import transfer
    from db.dialect import driver_missing

    _section("业务数据库",
             "配置（本页所有设置）恒存在本地 SQLite，不随业务数据走——否则 MySQL 连不上时就再也"
             "读不到『该怎么连 MySQL』。可迁到 MySQL 的是业务表：番剧 / 剧场版 / 种子 / 源组 / 番名对照。")

    @ui.refreshable
    def _status():
        with ui.row().classes("items-center gap-2 flex-wrap"):
            ui.label("当前业务数据库：").classes("text-sm")
            # 徽标默认不换行：手机上一条长路径 / MySQL 主机串会把整页横向撑出去（实测 996px），点击落点跟着错位
            ui.badge(db.data_target_desc()).props(
                f"color={'purple' if db.data_backend() == 'mysql' else 'blue-grey'}").classes(
                "whitespace-normal break-all max-w-full")
            # 【必须兜住】这是页面【构建期】对业务库发的查询。业务库若是运行中掉线的 MySQL，
            # 异常会从构建函数冒出去让 /settings 整页 500——而『切回本地 SQLite』按钮和底部
            # 『保存』都排在本面板之后，用户就再也没有页面入口能自救了，
            # 正好违背本面板 docstring 承诺的"MySQL 连不上时照样打得开、改得了"。
            try:
                cnt = transfer.count_rows(db.engine)
                ui.label(f"（{sum(cnt.values())} 行业务数据）").classes("text-xs text-gray-400")
            except Exception as e:
                ui.label(f"（连不上：{type(e).__name__}）").classes("text-xs text-red-400")
        ui.label(f"配置库（不参与迁移）：本地 SQLite {config.DB_PATH}").classes("text-xs text-gray-500 break-all")

    _status()
    if miss := driver_missing():
        warn_banner(miss)

    with ui.element("div").classes("field-grid w-full"):
        _text_into(f, "DB_MYSQL_HOST", "MySQL 地址", config.DB_MYSQL_HOST, "如 10.0.0.230")
        _num_into(f, "DB_MYSQL_PORT", "端口", config.DB_MYSQL_PORT)
        _text_into(f, "DB_MYSQL_USER", "用户名", config.DB_MYSQL_USER)
        _pw_into(f, "DB_MYSQL_PASSWORD", "密码（留空=不修改）")
        _text_into(f, "DB_MYSQL_NAME", "库名", config.DB_MYSQL_NAME, "不存在可用下面的『创建数据库』建")
        _text_into(f, "DB_MYSQL_CHARSET", "字符集", config.DB_MYSQL_CHARSET or "utf8mb4")
    ui.label("连接参数改完要先点页面底部的『保存』才会生效。库可以用下面的按钮直接建"
             "（需要该账号有 CREATE 权限），表由本工具自动建。"
             "字符集保持 utf8mb4，否则日文番名和 emoji 存不进去。").classes("text-xs text-gray-500")

    def _unsaved() -> bool:
        """表单上的连接参数和【已保存】的不一样 → 提示并返回 True。

        下面四个按钮（测试/建库/切换/迁移）全按已保存的参数连。不拦的话：改了地址没保存就点
        『切到 MySQL』，切去的是旧地址那个库，确认框上也看不出来 —— 等于对着一个看不见的目标做不可逆操作。"""
        diff = []
        for key, label in (("DB_MYSQL_HOST", "地址"), ("DB_MYSQL_PORT", "端口"), ("DB_MYSQL_USER", "用户名"),
                           ("DB_MYSQL_PASSWORD", "密码"), ("DB_MYSQL_NAME", "库名"),
                           ("DB_MYSQL_CHARSET", "字符集")):
            ctrl = f.get(key)
            if ctrl is None:
                continue
            v, cur = ctrl.value, getattr(config, key)
            if key == "DB_MYSQL_PASSWORD":
                same = not str(v or "").strip() or str(v).strip() == (cur or "")   # 留空=不改
            elif key == "DB_MYSQL_PORT":
                try:
                    same = int(v) == int(cur)
                except (TypeError, ValueError):
                    same = False
            elif key == "DB_MYSQL_CHARSET":
                same = (str(v or "").strip() or "utf8mb4") == ((cur or "").strip() or "utf8mb4")
            else:
                same = str(v or "").strip() == (cur or "").strip()
            if not same:
                diff.append(label)
        if diff:
            ui.notify(f"连接参数改了还没保存（{'、'.join(diff)}）—— 这几个按钮按【已保存】的参数连，"
                      "先点页面底部的『保存』", type="warning")
        return bool(diff)

    async def _test():
        if _unsaved():
            return
        url = db.configured_mysql_url()
        if url is None:
            ui.notify("MySQL 地址与库名都要填", type="warning")
            return
        # 【丢进线程】(E-36) 建连接与查询都是【同步】调用：主机关机或被防火墙 DROP 时，
        # 它们会把整个事件循环冻住——界面、下载、qB 同步一起停。
        # 六个碰 MySQL 的处理器里备份/建库/迁移三个早就走了 run.io_bound，这三个是漏下的。
        # 【单靠超时不够，两件事要一起做】此前依赖的"建连接有 5 秒上界"只覆盖 TCP 握手；
        # 连上之后查询没有上界，那正是 MYSQL_READ_TIMEOUT 这一轮补的。
        def _probe():
            eng = db.make_mysql_engine(url)
            try:
                with eng.connect() as c:
                    return c.exec_driver_sql("SELECT VERSION()").scalar(), transfer.count_rows(eng)
            finally:
                eng.dispose()
        try:
            ver, cnt = await run.io_bound(_probe)
            ui.notify(f"连接成功：MySQL {ver}；该库现有业务数据 {sum(cnt.values())} 行", type="positive")
        except Exception as e:
            # 库不存在是最常见的一种失败，单独认出来给出下一步动作，别让用户对着
            # "Unknown database 'xxx'" 的英文原文猜。用错误码判，不匹配报错文本（会随版本/语言变）。
            if db.mysql_errno(e) == db.MYSQL_ERR_NO_DB:
                ui.notify(f"服务器连上了，但库 `{config.DB_MYSQL_NAME}` 不存在 —— "
                          "点右边的『创建数据库』即可", type="warning")
            else:
                ui.notify(f"连不上：{type(e).__name__}: {str(e)[:160]}", type="negative")

    async def _create_db():
        if _unsaved():
            return
        name = (config.DB_MYSQL_NAME or "").strip()
        host = (config.DB_MYSQL_HOST or "").strip()
        if not host or not name:
            ui.notify("MySQL 地址与库名都要填，并先点页面底部的『保存』", type="warning")
            return
        if not await confirm(
                f"在 {host} 上创建数据库 `{name}`？",
                f"会执行：CREATE DATABASE `{name}` CHARACTER SET "
                f"{config.DB_MYSQL_CHARSET or 'utf8mb4'}"
                # 排序规则必须跟 create_mysql_database 实跑的一致（那边用 BINARY_COLLATION）：
                # 写 _unicode_ci 而实跑 _bin，用户按确认框的文字去核对库属性会对不上。
                # 非 utf8mb4 时那边不带 COLLATE（交给服务端默认），这里也照样不写。
                + (f" COLLATE {BINARY_COLLATION}"
                   if (config.DB_MYSQL_CHARSET or "utf8mb4") == "utf8mb4" else "") + "\n"
                "只建空库、不建表也不写数据（表会在你『切换』过去时自动建）。\n"
                "库已存在则什么都不做。需要该账号有 CREATE 权限。",
                ok_label="创建", ok_icon="add", ok_color="primary"):
            return
        try:
            msg = await run.io_bound(
                db.create_mysql_database, host, config.DB_MYSQL_PORT, config.DB_MYSQL_USER,
                config.DB_MYSQL_PASSWORD, name, config.DB_MYSQL_CHARSET or "utf8mb4")
        except ValueError as e:            # 库名/字符集非法
            ui.notify(str(e), type="negative")
            return
        except Exception as e:
            ui.notify(f"创建失败：{type(e).__name__}: {str(e)[:160]}"
                      "（该账号可能没有 CREATE 权限）", type="negative")
            return
        ui.notify(msg + "。接下来可以点『切到 MySQL』建表，或先『迁移数据』把现有数据搬过去。",
                  type="positive")

    async def _switch_backend(to_mysql: bool):
        """只切连接、不动数据。"""
        if to_mysql and _unsaved():
            return
        url = db.configured_mysql_url() if to_mysql else None
        if to_mysql and url is None:
            ui.notify("MySQL 地址与库名都要填，并先点页面底部的『保存』", type="warning")
            return
        target = "MySQL" if to_mysql else "本地 SQLite"
        # 确认框写明【具体是哪台、哪个库】：只写"MySQL"时，用户核对不了自己要切去的是不是那个库
        where = (f"MySQL {config.DB_MYSQL_HOST.strip()}:{config.DB_MYSQL_PORT} 上的库 "
                 f"`{config.DB_MYSQL_NAME.strip()}`" if to_mysql else f"本地 SQLite {config.DB_PATH}")
        # 【切之前先确认没有协程跨 await 持着旧库的主键】理由见 core.engine.maintenance_blockers：
        # 交付协程回来后按整数主键回写，而两个库里同一个 id 是两条毫不相干的种子。
        # 【这一次只是提前告诉用户，别让他填完确认框才被拒】真正把关的是下面
        # db.maintenance(blocked_by=...) 那一处——它与置位之间没有 await，才是原子的。
        if (busy := await run.io_bound(engine.maintenance_blockers)):
            ui.notify("现在不能切库：" + "；".join(busy) + "。等它跑完（最多几分钟）再来。",
                      type="warning")
            return
        if not await confirm(
                f"把业务数据库切到 {target}？",
                f"目标：{where}\n"
                "【只改连接，不搬任何数据】。切过去之后你看到的就是那个库里已有的内容——\n"
                "如果目标库是空的，页面上会变成一部番都没有（数据仍在原库、切回来就还在）。\n"
                "想把数据带过去，请先用下面的『迁移数据』。",
                ok_label=f"切到 {target}", ok_icon="swap_horiz", ok_color="primary"):
            return
        try:
            # 【丢进线程】(E-36) switch_data_engine 内部走 upgrade_data_schema → alembic
            # → engine.connect()，全是同步调用；对着一台关机的主机点这个按钮，
            # 整个事件循环会被冻住到 connect_timeout 到点为止。
            # 与 pages/layout.py 的『立即重连』同款写法。
            # 【维护窗口】期间 get_session() 一律拒绝：后台循环按停摆跳过本轮，
            # 页面上那几个写入口（补齐/新增源组/绑定 bgm）也一并被挡住。
            # 理由与"为什么闸装在 get_session 上"写在 db/__init__.py 的 maintenance() 处。
            # 【先有界地等，等不到再拒】(R33, E-46) R22 把语义定成"正忙就拒绝"，理由是
            # 一轮采集可能跑几分钟、按钮转几分钟的圈比一句清楚的拒绝更糟 —— 成立。
            # 但最常见的"忙"是一个几秒钟的取种/识别正在半途，为它让用户手动重试很傻。
            # 所以等 30 秒：盖住那类，盖不住的（整轮采集/延迟重识别）照旧拒绝并列出理由。
            # 真正的把关仍在下面 db.maintenance(blocked_by=...) —— 它与切换之间没有 await，才是原子的。
            _left = await engine.wait_until_quiet(30)
            if _left:
                ui.notify("等了 30 秒仍有工作在途，没有切库：" + "；".join(_left)
                          + " —— 等它跑完再点一次", type="warning")
                return
            with db.maintenance(f"正在把业务数据库切到 {target}",
                                blocked_by=engine.maintenance_blockers):
                await run.io_bound(db.switch_data_engine, url)
        except Exception as e:
            if db.mysql_errno(e) == db.MYSQL_ERR_NO_DB:
                ui.notify(f"库 `{config.DB_MYSQL_NAME}` 不存在，已留在原库 —— 先点『创建数据库』",
                          type="warning")
            else:
                ui.notify(f"切换失败，已留在原库：{type(e).__name__}: {str(e)[:160]}", type="negative")
            return
        config.set_many({"DB_BACKEND": "mysql" if to_mysql else "sqlite"})
        # 【新库要补业务初始化】switch_data_engine 只负责建表/升版本。切到一个全新空库后
        # sourcegroup 是空的 → build_sources() 返回空列表 → 采集循环每轮抓 0 个源、
        # 一条日志都不报，用户只会觉得"切完就再也不更新了"，重启进程才恢复。
        # 清扫遗留 downloading 的条件严格按 _stale_sweep_pending 走（理由见 worker.init_business_state）：
        #   · 常态（运行中切库）标志是 False → 不复位。可能有交付协程正卡在 await，把它的 downloading
        #     占位打回 pending 会当场解除集去重。
        #   · 『启动时库就不可用、用户到这里补全参数才恢复』标志是 True → 必须在这里【就地消费掉】。
        #     否则它一直挂着，而 run_db_watch 的 was_down 也仍是 True，下一次 30 秒心跳探通时会补做
        #     一次复位——那已是系统恢复运行【之后】，采集/UI 都可能有交付在途，正好踩中上面那个坑。
        try:
            # 【必须走 io_bound】(R27) 此刻 db.engine 已经指向新库，而这个函数做的全是
            # 同步库往返：seed_source_groups（SELECT + 可能的两次 INSERT）、
            # backfill_legacy_progress_once（对两张种子表各一次全表扫 + 逐行 UPDATE）。
            # 裸调用会把整个事件循环冻到它跑完 —— 界面、交付协程、qB 同步一起停。
            # 真库规模（1679+569 行、局域网 MySQL）实测 78ms，但 sent 是只增不减的终态、
            # 行数随挂机线性长；真正的风险是刚切过去的 MySQL 立刻变慢/不可达，
            # 业务引擎带 read_timeout=15 + connect_timeout=5，最坏能把整站冻几十秒。
            # 上面那句 switch_data_engine 早就是 io_bound 了 —— 同一个处理器里
            # 一句包了、下一句没包，正是 E-36 那条守卫要防的事（守卫为什么没报，见用例）。
            await run.io_bound(worker.init_business_state, worker._stale_sweep_pending)
            await worker.sweep_leftovers_if_pending()   # 清扫要 await 问 qB，不能在上面那个线程里做（E-57）
        except Exception as e:
            ui.notify(f"已切库，但业务初始化失败（源组可能为空）：{type(e).__name__}: {str(e)[:120]}",
                      type="warning")
        _status.refresh()
        # 【不能无条件报成功】switch_data_engine 在"切回本地却仍然迁移失败"这条路径上是
        # **保留 fatal 并静默 return** 的（见 db/__init__.py 那段说明）——此时系统仍然停摆，
        # 而这里却弹一句绿色的"已切到 本地 SQLite（数据未改动）"，用户会以为救回来了。
        # 全站的口径是：提示只描述【已经发生的事实】。
        # 【其他标签页整个刷掉】(E-55) 它们闭包里的主键是旧库的，见 layout.reload_other_tabs。
        # 当前这个标签页不刷：用户正在看切换结果，下面那句提示要留得住。
        _n = reload_other_tabs()
        _tail = f"；已刷新另外 {_n} 个标签页" if _n else ""
        if db.is_data_down():
            ui.notify(f"连接已切到 {db.data_target_desc()}，但系统仍在停摆："
                      f"{db.data_down_reason()}{_tail}", type="warning")
        else:
            ui.notify(f"已切到 {db.data_target_desc()}（数据未改动）。刷新页面看新库内容{_tail}。",
                      type="positive")

    async def _migrate(to_mysql: bool):
        """复制数据；连接不变。"""
        if _unsaved():
            return
        url = db.configured_mysql_url()
        if url is None:
            ui.notify("MySQL 地址与库名都要填，并先点页面底部的『保存』", type="warning")
            return
        # 【引擎建在这一层，别搬进 _ping】它下面还要当 src/dst 用（见 `src, dst = ...`）。
        # 我第一版把 `other = ...` 一起搬进了嵌套函数，于是它成了 _ping 的局部变量，
        # 而外面那句 `src, dst = (…, other)` 变成 LOAD_GLOBAL —— **两个迁移按钮当场 NameError 全死**，
        # 顺带把 E-17 新加的 dst_before 回滚提示变成了到不了的代码。
        # 889 条用例全绿，因为没有一条走页面这一层。第 20 轮的审计端到端复现了它。
        #
        # 【迁移本体的引擎不带查询超时】query_timeout=False：整库复制的单条 chunk 可能远超 15 秒，
        # 而那是"已清空目标、写到一半"最不能被打断的地方。
        other = db.make_mysql_engine(url, query_timeout=False)
        # 【一个 finally 罩住整段，别在每条出口各写一次 dispose】(R21)
        # 原来四条退出路径里有三条写了 dispose，唯独"用户在确认框点【取消】"那条直接 return ——
        # 而那正是最常见的操作（用户就是来看两端行数的）。`_ping()` 真建过连接、
        # `count_rows` 又对每张业务表各发一条 COUNT(*)，连接归池但仍是活的：
        # 每取消一次就在 MySQL 服务端留下一个不会被回收的会话（pool_size=5 + max_overflow）。
        # 逐出口写 dispose 是典型的"约束的作用域大于验证的作用域"，将来再加分支还会漏。
        # 【为什么不拆成 _migrate_body】拆出去之后 `_migrate` 里就只剩 make_mysql_engine
        # 而没有 io_bound，`test_the_settings_page_never_touches_mysql_on_the_event_loop`
        # 当场判红 —— 那条守卫是对的，别为了绕过它去改守卫。
        try:
            try:
                # 连通性预检丢进线程：建连接是同步调用，对着一台关机的主机点这个按钮会冻住事件循环。
                def _ping():
                    with other.connect():
                        pass
                await run.io_bound(_ping)
            except Exception as e:
                ui.notify(f"连不上 MySQL：{type(e).__name__}: {str(e)[:160]}", type="negative")
                return
            # 【本地那一端恒取 meta_engine，绝不能用 db.engine】。db.engine 是"当前在用的业务库"——
            # 已经切到 MySQL 之后它就是那个 MySQL，拿它当"本地"会让源和目标指向同一个物理库：
            # 两个不同的 Engine 对象、`is` 判等不出来，于是 overwrite 先把它清空、再从空库读出 0 行，
            # 最后 verify 拿"删完之后"的两边行数比 0==0，弹一句绿色的『迁移完成并校验一致』——
            # 用户的数据就这么没了。meta_engine 恒指向 DB_PATH 那个本地文件，两种后端下都对。
            src, dst = (db.meta_engine, other) if to_mysql else (other, db.meta_engine)
            # count_rows 也要丢线程：它对每张业务表各发一条 COUNT(*)，其中一端是 MySQL。
            s_cnt, d_cnt = await run.io_bound(lambda: (transfer.count_rows(src), transfer.count_rows(dst)))
            arrow = "本地 SQLite → MySQL" if to_mysql else "MySQL → 本地 SQLite"
            # 把两端【具体是哪个库】写进确认框：只写"本地/MySQL"时，用户无从发现方向算错了
            note = (f"{arrow}\n"
                    f"源：{db.engine_desc(src)}（{sum(s_cnt.values())} 行）\n"
                    f"目标：{db.engine_desc(dst)}（现有 {sum(d_cnt.values())} 行）\n"
                    "【只复制业务数据，配置不动】。主键(id)原样保留，跨表关联不会断。\n")
            over = any(d_cnt.values())
            if over:
                note += "⚠️ 目标库【非空】，继续会先清空它的业务表再写入——那些数据将不可恢复。\n"
            # 【目标正是当前在用的业务库】这是最危险的一种：清空+逐批写入是在【线程】里跑的，
            # 而后台采集/同步/页面还在读同一个库，中间态（anime 全在、animetorrent 还空）是可见的，
            # 集去重的 have_eps 会漏判，于是同一集被重下一份。下面的 db.maintenance() 把采集/同步/页面的业务读写
            # 一并挡住（理由见 db/__init__.py 的 maintenance()），维护期间页面读不出数据，所以这里必须把话说清楚。
            live_target = transfer.same_database(dst, db.engine)
            if live_target:
                note += ("⚠️ 目标就是【当前正在使用】的业务库。迁移期间采集与剧场版扫描会被暂停，"
                         "但页面上看到的数据会在清空→写入之间短暂不完整；请迁完再操作。\n")
            note += "迁移完成后连接【仍在原库】，想改用新库请再点『切换』。"
            # 同上：提前提示而已，真正把关在 db.maintenance(blocked_by=...)。
            if (busy := await run.io_bound(engine.maintenance_blockers)):
                ui.notify("现在不能迁移：" + "；".join(busy) + "。等它跑完再来。", type="warning")
                return
            if not await confirm("开始迁移数据？", note,
                                 ok_label="清空目标库并迁移" if over else "开始迁移",
                                 ok_icon="content_copy", ok_color="negative" if over else "primary"):
                return
            try:
                # 【拿住两把轮次锁】迁移是"清空目标 → 逐批写入"，而后台采集正在往同一个库写：
                # 复制出的会是撕裂快照（可产生 anime_id 指向不存在父行的孤儿种子，或静默丢行）。
                # 两把锁正是 worker 用来串行化采集轮与剧场版扫描轮的那两把，这里借用它们把两条线挡在门外。
                # 【不再自己拿两把轮次锁】(R22) 它们现在是 `maintenance_blockers()` 的判据之一 ——
                # 自己拿了反而会被自己判成"采集轮正在跑"，维护永远开不起来。
                # 语义是"**有界地等**、等不到再拒"(R33 修订 R22 的"正忙就拒绝")：一轮采集可能跑几分钟，
                # 按钮转几分钟的圈比一句"现在不能迁移：采集轮正在跑"更糟 —— 所以只等 30 秒，
                # 够盖住"一个取种/识别正在半途"这种最常见的忙，盖不住的照旧拒绝并列出理由。
                _left = await engine.wait_until_quiet(30)
                if _left:
                    ui.notify("等了 30 秒仍有工作在途，没有迁移：" + "；".join(_left)
                              + " —— 等它跑完再点一次", type="warning")
                    return
                # db.maintenance() 挡住其余全部业务读写（页面上的补齐/新增源组/绑定 bgm
                # 以前完全不受约束，实测能撞出 `IntegrityError: UNIQUE constraint failed`，
                # 而目标库停在"清空 + 写了一半"）。理由见 db/__init__.py 的 maintenance()。
                with db.maintenance("正在迁移数据", blocked_by=engine.maintenance_blockers):
                    # 【先把源库升到 head】(R22) R21 之后 `init_db()` 只升 meta，data 链交给
                    # `apply_configured_backend()` —— 于是 `DB_BACKEND=mysql` 时**没有任何路径**
                    # 再升本地那份 SQLite，它冻结在用户最后一次以 SQLite 为业务库时的版本。
                    # 而『本地 → MySQL』恒取 `db.meta_engine` 当源，`migrate_data` 是按 head 的列去读它的：
                    # 实测报 `源库的表 anime 读不出来…no such column: anime.finished_at`
                    # （目标库未被改动，失败是安全的），提示说"用本程序打开它跑一次升级后再迁" ——
                    # 可对 MySQL 用户来说那条路已经没有了。所以在这里、在用户明确要读它的这一刻升一次。
                    # （不放回启动期：那正是 R21 摘掉它的理由 —— 链里两条【改数据】的 revision
                    #   会在每次启动时动那份灾备副本。这里是用户显式要迁移它，动它是本意。）
                    await run.io_bound(db_schema.upgrade, src, "data")
                    res = await run.io_bound(transfer.migrate_data, src, dst, overwrite=over)
                moved = res["moved"]
                # 用【迁前】的源快照校验：现查源库有个自证陷阱——万一两端其实是同一个库，
                # 清空之后现查两边都是 0，反而"校验通过"。
                bad = await run.io_bound(
                    lambda: transfer.verify(src, dst, res["src_before"], res.get("dst_before")))
            except Exception as e:
                ui.notify(f"迁移失败：{type(e).__name__}: {str(e)[:200]}", type="negative")
                return
            detail = "、".join(f"{k} {v}" for k, v in moved.items() if v)
            if bad:
                # 文案不能只说"行数对不上"：E-17 补的那一条报的是"目标库比迁移前少了行"，
                # 那不是对不上，是【方向可能点反了】——用户要看的是这句，不是行数表。
                ui.notify("迁移完成，但有要你看一眼的地方：\n" + "\n".join(bad), type="warning")
            else:
                ui.notify(f"迁移完成并校验一致：{detail or '（源库为空）'}。"
                          "连接仍在原库，要用新库请点『切换』。", type="positive")
            _status.refresh()
        finally:
            other.dispose()

    # 这两个按钮属于【上面那组连接参数】——它们只验证/准备连接，不改变当前用哪个库，
    # 所以放在字段正下方，别混进下面的『切换』分区惹人误会。
    # 代码位置必须在 _test/_create_db 定义之后；这中间没有别的 UI 元素，渲染出来仍紧贴字段。
    with ui.row().classes("gap-2 flex-wrap"):
        ui.button("测试连接", icon="network_check",
                  on_click=lambda e: busy_action(e.sender, "db-op", _test,
                                                 fail="测试连接失败")).props(
            "flat color=primary").tooltip("只连一下看通不通，不改变当前在用的库")
        # 【五个按钮共用一个去重键 "db-op"】它们全都动同一个 engine：切库跑到一半时再点迁移，
        # 或者连点两次『切到 MySQL』，都会让连接层与 alembic 在半途互相打断。
        # 共用键 = 天然互斥；而 busy_action 顺带给了 loading（切库与迁移都【没有时间上界】：
        # connect + 完整 alembic + 整库复制，此前全程零反馈）。
        ui.button("创建数据库", icon="add",
                  on_click=lambda e: busy_action(e.sender, "db-op", _create_db,
                                                 fail="创建数据库失败")).props(
            "flat color=primary").tooltip(
            "在 MySQL 服务器上建一个空库（CREATE DATABASE，utf8mb4）。只建库不建表，"
            "表在你『切到 MySQL』时自动建。库已存在则什么都不做。")

    ui.separator().classes("my-2")
    ui.label("① 切换数据库（只改连接，不动数据）").classes("text-sm font-bold")
    ui.label("用于目标库里已经有数据、或想先切到空库再迁。切错了再切回来即可，数据不会丢。").classes(
        "text-xs text-gray-500 mb-1")
    with ui.row().classes("gap-2 flex-wrap"):
        ui.button("切到 MySQL", icon="storage",
                  on_click=lambda e: busy_action(e.sender, "db-op",
                                                 lambda: _switch_backend(True),
                                                 fail="切换失败")).props(
            "unelevated color=primary")
        # 【两个方向用同一个次级角色】它们是对等操作（本节标题就写着"切错了再切回来即可"）。
        # 早先这个用 flat color=grey，而词表里 grey 是"忽略 / 重试识别 / 删除源"那一档 ——
        # 拿到那个权重的偏偏是往【本地库】走的方向，读起来像"这条路不太正经"。
        # 下面『迁移』那一对同理，两个方向也用同一个角色。
        ui.button("切回本地 SQLite", icon="undo",
                  on_click=lambda e: busy_action(e.sender, "db-op",
                                                 lambda: _switch_backend(False),
                                                 fail="切换失败")).props(
            "flat color=primary")

    ui.separator().classes("my-2")
    ui.label("② 迁移数据（复制数据，连接不变）").classes("text-sm font-bold")
    ui.label("把业务数据整体复制到另一个库，两个方向都支持。保留主键、迁完自动校验行数；"
             "目标库非空时会要你确认清空。迁移期间建议先在上面『番剧』里关掉后台采集，避免边搬边写。").classes(
        "text-xs text-gray-500 mb-1")
    with ui.row().classes("gap-2 flex-wrap"):
        ui.button("本地 SQLite → MySQL", icon="upload",
                  on_click=lambda e: busy_action(e.sender, "db-op", lambda: _migrate(True),
                                                 fail="迁移失败")).props(
            "unelevated color=primary")
        ui.button("MySQL → 本地 SQLite", icon="download",
                  on_click=lambda e: busy_action(e.sender, "db-op", lambda: _migrate(False),
                                                 fail="迁移失败")).props(
            "flat color=primary")


@ui.page("/settings")
def settings():
    with frame("settings") as header_right:
        with header_right:   # 顶栏右侧快捷保存：功能同页面底部『保存』（_save 在下方定义，lambda 延迟到点击时解析）
            dirty_hdr = ui.label("未保存").classes("text-xs text-amber-400")
            dirty_hdr.set_visibility(False)
            named(ui.button(icon="save", on_click=lambda: _save()), "保存设置").props(
                "flat round dense color=white").tooltip("保存设置（同页面底部的『保存』按钮）")
        ui.label("全局设置").classes("text-2xl font-bold")
        if not config.loaded_from_db:
            warn_banner("配置没能从数据库读出来，下面显示的全部是【硬编码默认值】，不是你设过的。"
                        "此时保存会被拦下（否则会把原有设置整体覆盖掉）。先修好数据库再来。")
        ui.label("保存即时生效（各后台间隔从各自下一轮起按新值）、页面刷新可见；仅 Web 绑定地址/端口改动需重启。").classes(
            "text-xs text-gray-400 mb-2")

        f: dict = {}  # 表单控件，key = 配置键名

        # 目录 + 分区：宽屏时目录钉在左边，手机上是顶上一排可横滑的胶囊。点一下＝展开那个分区并滚过去
        shell = ui.element("div").classes("set-wrap")
        with shell:
            nav = ui.element("nav").classes("set-nav")
            main = ui.column().classes("w-full min-w-0 gap-4")

        def _group(title, icon, value):
            """一个分区：卡片 + 折叠面板，并在目录里登记一项（名字取标题第一个全角括号前）。返回折叠面板（当 with 用）。"""
            with main, ui.card().classes("w-full") as card:
                exp = ui.expansion(title, icon=icon, value=value).classes("w-full")

            def _go():
                exp.value = True
                ui.run_javascript(f"setTimeout(()=>getHtmlElement({card.id})?.scrollIntoView({{behavior:'smooth',block:'start'}}),60)")
            with nav:
                with clickable(ui.element("div").classes("set-link"), _go):
                    ui.icon(icon, size="18px")
                    ui.label(title.split("（")[0])
            return exp

        def _switch_field(key, label, val):
            f[key] = ui.switch(label, value=val)

        def _text(key, label, val, ph=""):
            f[key] = ui.input(label, value=str(val), placeholder=ph).classes("w-full")
            if ph:   # 理由同 _text_into：不加 stack-label，空框的示例只有点进去才出现
                f[key].props("stack-label")

        def _select(key, label, options, val):
            # 下拉单选：options={键:显示名}，存的是键；当前值不在选项里时回落到第一个键
            v = val if val in options else next(iter(options))
            f[key] = ui.select(options, label=label, value=v).classes("w-full")

        def _num(key, label, val, mn=None, mx=None):
            # 数字项：标签在框内浮动，框占满所在栅格格（配合 field-grid 即 1/3 宽）。窄框放不下的长标签会截断成 …
            kw = {}
            if mn is not None:
                kw["min"] = mn
            if mx is not None:
                kw["max"] = mx
            f[key] = ui.number(label, value=val, format="%d", **kw).classes("w-full")

        def _password(key, label):
            f[key] = ui.input(label, value="", password=True).classes("w-full")  # 不回填现值

        _sub_ph = ("留空=直接落工作目录；或填相对目录名（如 番剧）" if config.DOWN_PATH
                   else "工作目录未设，此处须填绝对路径")

        # ========== 折叠 ① 下载 / qB（默认展开）==========
        with _group("下载 / qB（工作目录 / qB 连接 / IP 过滤）", "download", True):
            _section("保存 & 命名",
                     "有工作目录时，番剧/剧场版目录按【相对】拼在它下面：留空=直接落工作目录（不额外分类），"
                     "填相对名（如 番剧 / 剧场版）则各建子目录。没设工作目录时，番剧/剧场版须各填【绝对】路径（可不同盘）。"
                     "两侧都空又无工作目录=无处下载、保存拦下。")
            _text("DOWN_PATH", "工作目录（下载根）", config.DOWN_PATH,
                  "必填，如 /mnt/media —— 留空则下载会被拒绝（不会乱下到系统目录）")
            _text("ANIME_DOWN_PATH", "番剧下载目录", config.ANIME_DOWN_PATH, _sub_ph)
            _text("MOVIE_DOWN_PATH", "剧场版下载目录", config.MOVIE_DOWN_PATH, _sub_ph)
            if config.QB_ENABLED and not engine.qb_is_local():
                warn_banner("qB 在远程主机（非 127.0.0.1）：以上路径是【qB 主机上】的绝对路径，不是本机路径。"
                            "本机不会真的建这些目录，由 qB 在它那侧建/写；请确保该路径在 qB 主机上存在且可写。")
            _quarter_setting(f, "QUARTER_FMT_UI", "季度显示",
                             "页面上季度怎么显示：番剧表季度标题 / 仪表盘 / 详情。留空＝跟随番剧的下载文件夹命名。",
                             # 【渲染原始值，不是派生值】config.QUARTER_FMT_UI 走 __getattr__，
                             # 返回的是 `_v["QUARTER_FMT_UI"] or _v["QUARTER_FMT"]` —— 也就是说
                             # "跟随"这个状态（原始值为空串）在框里被渲染成 QUARTER_FMT 当下的字面量，
                             # 而保存链路又原样把框里的值写回原始键：读派生、写原始，两端不对称，
                             # 一次保存就把"跟随"塌缩成"钉死在当时那个字面量"。
                             # 之后用户改『下载文件夹命名』，目录跟着变、页面上的季度标题却不动。
                             config.raw("QUARTER_FMT_UI"),
                             empty_hint="留空＝跟随番剧下载文件夹命名", tpl_label="季度模板")

            ui.separator()
            _section("下载 / qBittorrent",
                     "开=跟 qB 实时进度：交付即跟、活跃时高频轮询、有未完成但不活跃时按『中档自查』兜、全下完休眠；"
                     "『慢速地板+判慢轮次』判定是否还在真下。关=发送即当『已下』、完全不查 qB。"
                     "『停滞 / 死种超时』：进度连续这么久没动 → 下了一部分的标『停滞』（不自动换源，盘上有半成品；之后又动了会自己回到在下）；"
                     "一个字节都没下到的（死种）转『失败』——番剧同集有别的版本时后台会换一个下（锁了源 / 设了版本关键词的番不换），"
                     "剧场版要自己在版本列表里另点一个。设成 0 两样都不做：死种会一直占着这一集。"
                     "『完成归档』：完成超这么多天→从 qB 移除【留文件】、标『已归档』、不再跟踪。\n"
                     "它依赖上面的『读取 qB 实时状态』——关掉跟踪时我们不知道种子有没有真下完，归档会整个停用（否则会把还在下的种子从 qB 摘掉、只留半成品）。")
            _switch_field("QB_ENABLED", "发送种子到 qB（关=只采集不下载）", config.QB_ENABLED)
            _switch_field("QB_SYNC_STATUS", "读取 qB 实时状态（关=发送过去即『已下』，完全不轮询 qB）",
                    config.QB_SYNC_STATUS)
            with ui.element("div").classes("field-grid w-full"):
                _num("QB_SYNC_INTERVAL", "活跃轮询间隔（秒）", config.QB_SYNC_INTERVAL)
                _num("QB_IDLE_RECHECK_MIN", "中档自查间隔（分钟）", config.QB_IDLE_RECHECK_MIN)
                _num("QB_SYNC_BACKSTOP_MIN", "保底自查间隔（分钟）", config.QB_SYNC_BACKSTOP_MIN)
                _num("QB_ACTIVE_FLOOR_KBPS", "慢速地板（KB/s）", config.QB_ACTIVE_FLOOR_KBPS)
                _num("QB_SLOW_ROUNDS", "判慢轮次", config.QB_SLOW_ROUNDS)
                _num("QB_STALL_TIMEOUT_MIN", "停滞 / 死种超时（分钟，0=关）", config.QB_STALL_TIMEOUT_MIN)
                _num("QB_ARCHIVE_AFTER_DAYS", "完成归档（天，0=关）", config.QB_ARCHIVE_AFTER_DAYS)

            ui.separator()
            with ui.element("div").classes(   # qB 连接 与 完成回调 左右并排两列，窄屏自动堆叠
                    "grid grid-cols-1 md:grid-cols-2 gap-x-6 gap-y-2 w-full items-start"):
                with ui.column().classes("gap-2 min-w-0"):   # 左列：qB 连接
                    _section("qB 连接")
                    _text("QB_URL", "qB 地址", config.QB_URL)
                    _text("QB_USERNAME", "qB 用户名", config.QB_USERNAME)
                    _password("QB_PASSWORD", "qB 密码（留空=不修改）")
                    # 分类名：三条投递路径各一个。只影响【之后】发出去的种子，
                    # qB 里已有的老种子保留老分类（本项目从不按分类回查 qB，回查一律按 info_hash）。
                    _section("qB 分类名",
                             "发到 qB 时打的分类，用来在 qB 里归大类；标签另有含义（番剧=季度、"
                             "剧场版=年份、手动=Manual），不随这里改。"
                             "只影响之后发的种子，qB 里已有的保持原样。留空=不设分类。")
                    with ui.element("div").classes("field-grid w-full"):
                        _text("QB_CATEGORY_ANIME", "番剧分类", config.QB_CATEGORY_ANIME)
                        _text("QB_CATEGORY_MOVIE", "剧场版分类", config.QB_CATEGORY_MOVIE)
                        _text("QB_CATEGORY_MANUAL", "手动下载分类", config.QB_CATEGORY_MANUAL)
                with ui.column().classes("gap-2 min-w-0"):   # 右列：完成回调（可选兜底）
                    _section("完成回调（可选·精确兜底）",
                             "可选兜底：慢速种子在休眠期间下完、又被 qB『完成即删种』删掉，会被误标『失败』；"
                             "配了它就精确标『已下』。不配也行（少见）。下面这条命令按同机写（127.0.0.1）；"
                             "qB 在另一台机器时必须填 token，并把 127.0.0.1 换成 qB 能访问到的本程序地址"
                             "（本程序须绑非回环地址；设了允许网段要放行 qB 那台）。")
                    _text("QB_CALLBACK_TOKEN", "回调 token（可选，命令自动带 &t=）",
                          config.QB_CALLBACK_TOKEN)

                    @ui.refreshable
                    def _cb_cmd():
                        tok = (f["QB_CALLBACK_TOKEN"].value or "").strip()   # 读输入框实时值，不是已保存值
                        # 【token 要 URL 编码】它是用户自己填的任意串，而 `openssl rand -base64`
                        # 产出的 token 带 `+` `/` `=` 是最现实的情形。原样拼进 query 的后果实测过：
                        #   A1b2+C3d4/e5=  → `+` 被解成空格 → bad token
                        #   tok&admin      → `&` 截断参数    → bad token
                        #   tok#1          → `#` 起是 fragment，服务端根本收不到
                        #   my token       → curl 退出码 3，请求压根没发出去
                        # 而且配了 token 反而更糟：pages/api.py 设了 token 就整体跳过"本机免鉴权"
                        # 那一支，于是回调一条路都走不通，且全程静默（curl -s、qB 不显示外部程序输出）。
                        # 库里存原样，只编码渲染进命令的这一份。
                        cmd = qb_callback_curl(tok, config.WEB_PORT)

                        async def _copy(c=cmd):
                            # ui.clipboard.write 是【单向】的 run_javascript：非安全上下文（局域网
                            # http:// 而非 https/localhost）里 navigator.clipboard 压根不存在，浏览器
                            # 只在 console 里报一句，Python 侧收不到任何失败信号——于是恒弹绿色『已复制』
                            # 而剪贴板里什么都没有。改成自己发一段【带回执】的 JS，按真实结果提示；
                            # 复制不了也不是死路：左边那个只读输入框本来就能手动全选复制。
                            try:
                                ok = await ui.run_javascript(
                                    "(async () => { try { await navigator.clipboard.writeText("
                                    + json.dumps(c) + "); return true } catch (e) { return false } })()",
                                    timeout=3.0)
                            except Exception:      # 客户端没回应/已断开
                                ok = False
                            if ok:
                                ui.notify("已复制命令到剪贴板", type="positive")
                            else:
                                ui.notify("浏览器不允许自动复制（局域网 http 属非安全上下文）—— "
                                          "请手动全选左边那行命令复制", type="warning")

                        with ui.row().classes("items-center gap-2 w-full no-wrap"):
                            ui.input(value=cmd).props("readonly").classes(
                                "grow font-mono min-w-0").style("font-size:var(--text-xs)")
                            # 与 anime_detail / movies 里那两个同 props 的行内编辑图标同档（12px）
                            named(ui.button(icon="content_copy", on_click=_copy), "复制命令").props(
                                "flat round dense color=primary").classes("btn-sm").tooltip("复制命令")

                    _cb_cmd()
                    f["QB_CALLBACK_TOKEN"].on_value_change(lambda: _cb_cmd.refresh())   # token 改则命令跟着变
                    ui.label("↑ 复制这行填进 qB → Options → Downloads →『Run external program on torrent "
                             "finished』（%I=种子 hash）").classes("text-xs text-gray-500")

            ui.separator()
            _section("qB 的 IP 过滤：屏蔽指定国家的 IP（自动更新）",
                     "定期重新生成屏蔽这些国家/地区 IP 的规则（.p2p，默认日本），包成一个种子交给 qB，"
                     "让 qB 自己下到下面的目录——qB 在别的机器上也能用，不用共享文件夹。"
                     "宁可误杀、不许漏：规则取几十个来源的并集——五大 RIR 注册数据、ipdeny/ipverse、"
                     "GeoLite2/DB-IP 等 6 个地理与 ASN 库、Linode/Vultr/DigitalOcean 的地理表、"
                     "AWS/GCP/Azure/Oracle 在该国的机房区段，相邻小缝也一并填平；"
                     "任何一个源取不到就不更新、旧规则照用（少一个源就少一片覆盖）。"
                     "『通用反 P2P 名单』不分国家，挡在境外开机器的监控方，条数多、误杀也多。\n"
                     "下好后自动在 qB 里打开 IP 过滤并指向下面显示的文件（原来指向别的文件会被换掉，状态里会写明）；"
                     "之后每次更新都是同一个文件（换国家也不变），qB 会自动重新加载。\n"
                     "qB 要能访问本程序：自动推算的地址不对（比如本程序在反代后面）就手动填；"
                     "设了『允许访问的网段』的话，要把 qB 那台放进去。")
            f["IPFILTER_COUNTRIES"] = ui.select(
                {k: f"{v}（{k}）" for k, v in ipfilter.COUNTRY_CHOICES.items()} | {
                    c: c for c in config.IPFILTER_COUNTRIES if c not in ipfilter.COUNTRY_CHOICES},
                value=list(config.IPFILTER_COUNTRIES or []), multiple=True,
                new_value_mode="add-unique",
                label="屏蔽哪些国家/地区（可多选；列表里没有的直接输入两位代码回车）").classes("w-full")
            _switch_field("IPFILTER_ANTIP2P", "另外并上通用反 P2P 名单（约 41 万条）", config.IPFILTER_ANTIP2P)
            with ui.element("div").classes("field-grid w-full"):
                _num("IPFILTER_DAYS", "每隔几天更新（0=关）", config.IPFILTER_DAYS, 0, 365)
                _num("IPFILTER_GAP_FILL", "填平小于几个地址的缝", config.IPFILTER_GAP_FILL, 0, 1048576)
            _text("IPFILTER_DIR", "qB 那台上的存放目录", config.IPFILTER_DIR,
                  f"空=工作目录下的 IPBlocker（{ipfilter.default_dir() or '工作目录还没填'}）")
            _text("IPFILTER_SEED_URL", "qB 访问本程序的地址", config.IPFILTER_SEED_URL,
                  f"空=自动（{ipfilter.auto_seed_base() or '按 qB 地址的主机名解析出的本机地址'}）")

            @ui.refreshable
            def _ipf_status():
                st = ipfilter.run_state()
                ui.label(st.get("status") or "还没更新过").classes("text-sm")
                path = ipfilter.qb_file_path()
                if path:
                    ui.label(f"qB 里 IP 过滤要填的路径：{path}").classes("text-xs text-gray-400 break-all")

            async def _ipf_now(e):
                async def _go():
                    ui.notify("正在取数据源、生成规则并交给 qB…（几十个源，可能要一两分钟）", type="info")
                    res = await ipfilter.run_once()
                    _ipf_status.refresh()
                    ui.notify(res, type="positive" if res.startswith(("已更新", "已交给")) else "warning")
                await busy_action(e.sender, "ipfilter-now", _go, fail="更新 IP 屏蔽规则失败")

            with ui.row().classes("items-center gap-3 w-full"):
                with ui.column().classes("gap-0 grow min-w-0"):
                    _ipf_status()
                ui.button("立即更新", icon="shield", on_click=_ipf_now).props(
                    "flat dense color=primary").classes("btn-sm").tooltip("用已保存的设置马上更新一次")

        # ========== 折叠 ② 网络 / 通知 ==========
        with _group("网络 / 通知（代理 / 推送）", "notifications", False):
            _section("网络 / 通知",
                     "代理支持 http:// / https://；socks5:// 需另装 socksio 包（未装时保存会被拦下）。"
                     "代理账号/密码仅『需认证的代理』才填，留空=不认证。通知 URL：留空=关闭推送。")
            _switch_field("OPEN_PROXY", "启用代理", config.OPEN_PROXY)
            _switch_field("PROXY_SKIP_INTERNAL",
                          "内网/本机地址不走代理（qB、自建镜像、局域网 webhook）",
                          config.PROXY_SKIP_INTERNAL)
            ui.label("默认开。关掉之前请想清楚：qB 通常就在 127.0.0.1 或局域网上，"
                     "一旦被代理走，登录请求里的账号密码是【明文】发给那个代理的。"
                     "本项同时也压过环境变量里的 HTTP_PROXY —— 那条路径不经过上面那个开关。").classes(
                "text-xs text-gray-500 -mt-1 mb-1")
            with ui.element("div").classes("field-grid w-full"):
                _text("PROXY_URL", "代理地址", config.PROXY_URL, "http://… 或 https://…（socks5 需装 socksio）")
                f["PROXY_URL"].classes(add="col-span-2")   # 代理地址跨 2 格
                _text("PROXY_USER", "代理账号", config.PROXY_USER, "留空=不认证")
                _password("PROXY_PASS", "代理密码（留空=不改）")
            # 【必须给出格式示例】程序只发 GET：地址里有 {msg} 就把正文填在那里，没有就接在路径后面
            # （见 services/notify._send_once），与 webhook 的 POST-JSON 完全不同。
            # 没有示例时最常见的错法是把 Server酱/钉钉的完整接口地址粘进来（那要 POST），
            # 或者漏掉 https:// —— 后者的报错只出现在日志里，页面上一点提示都没有。
            # 三个例子都是实测通的写法；ntfy 只写到主题会 404（它要 /publish?message=）。
            _text("NOTIFY_URL", "通知 URL（空=关闭）", config.NOTIFY_URL,
                  "https://api.day.app/<你的key>  （ntfy / Telegram 的写法见下方）")
            ui.label("例：Bark  https://api.day.app/<你的key> ；"
                     "ntfy  https://ntfy.sh/<主题>/publish?message={msg} ；"
                     "Telegram  https://api.telegram.org/bot<token>/sendMessage?chat_id=<id>&text={msg} 。"
                     "地址里写 {msg} 的地方会被换成消息正文；不写就按 Bark 的习惯接在地址后面。"
                     "程序只发 GET，需要 POST JSON 的（钉钉、企业微信机器人）填在这里不会工作。"
                     "填完点『发送测试通知』试一条。").classes(
                "text-xs text-gray-500 -mt-1")

            async def _test_notify():
                """发一条真的通知，把结果原样说出来。

                【为什么值得有这个按钮】通知是全项目唯一【没有任何页面反馈】的功能：
                填错地址的表现是"什么都不发生"，而唯一的线索是 data/autorss.log 里
                一行脱敏过的 warning。用户根本无从判断是"没事发生"还是"配置错了"。
                这里直接调 notify.notify（不走 event 层）：绕开订阅勾选与限流，
                测的就是"这个地址通不通"这一件事。
                """
                url = (f["NOTIFY_URL"].value or "").strip()
                if not url:
                    ui.notify("先填一个通知 URL", type="warning")
                    return
                # 【只传参，不改全局】早先是把 config._v["NOTIFY_URL"] 临时换掉、await 完再换回来，
                # 而那段窗口最长有 NOTIFY_TIMEOUT，期间任何后台协程发出的通知都会被送到
                # 这个还没保存、可能填错的地址上。
                # 【只清熔断，不清冷却】reset_state 会连 failed/stalled 的 6 小时窗口一起清掉，
                # 点一下测试按钮就可能让下一轮巡检把同样的告警再推一遍。
                notify.clear_mute()                # 上一次填错触发的熔断不该挡住这次重试
                ok = await notify.notify("Auto-rss2qb 测试通知", url_override=url)
                ui.notify("已发出，去你的推送 App 里看看收到没有"
                          if ok else
                          "没发出去。具体原因看『日志』页最后一条 warning"
                          "（那里会写清是地址格式不对、连不上、还是对端返回了 4xx/5xx）",
                          type="positive" if ok else "negative")

            # 与『数据库』分栏的『测试连接』同一个角色（只验证、不改变任何状态），故用同一套写法：
            # flat + no-caps + tooltip，并走 busy_action（去重键独立，它和 db-op 互不相干）。
            with ui.row().classes("gap-2 flex-wrap"):
                ui.button("发送测试通知", icon="send",
                          on_click=lambda e: busy_action(e.sender, "notify-test", _test_notify,
                                                         fail="测试通知失败")).props(
                    "flat color=primary").tooltip(
                    "用上面输入框里【当前】填的地址发一条，绕开事件勾选与限流——只测这个地址通不通")
            _section("通知事件",
                     "勾了哪些就只收哪些。【留空＝一条都不发】——注意这与『订阅源』页上"
                     "『留空＝不限』（字幕组白名单、标题关键词）的含义相反。\n"
                     "『qB 连不上』『数据库停摆』『待识别积压』『采集停摆』『源抓取失败』是状态型：只在状态【翻转】的那一刻"
                     "各发一条（进一条、出一条），不会每轮重复轰炸；『源抓取失败』在又有新的源挂掉时也会再推一条。\n"
                     f"『下载失败』『停滞异常』『绑定看着不对』由后台巡检合并上报，同一批 {config.ALERT_REPEAT_HOURS} 小时内"
                     "只说一次（有新成员立刻再说）；改这一项不会清掉正在计的冷却。"
                     "『绑定看着不对』『同一个 bgm 被拆成两条』『混进了别的作品』不是下拉里的单独一项，它们跟着『待识别积压』这个勾走"
                     "（关掉积压，这三类提醒也一并没有了）。\n"
                     f"『已下齐』『缺集』『锁定源落后』『混进了别的作品』：同一部番的同一件事 {config.ALERT_REPEAT_DAYS} 天内只推一次"
                     "（又缺了别的集、锁定源又被甩开一集、又混进一个番名，算新的一件事）。")
            f["NOTIFY_EVENTS"] = ui.select(
                {k: f"{icon} {cn}" for k, (cn, icon) in notify.EVENTS.items()},
                value=list(config.NOTIFY_EVENTS or []), multiple=True,
                # 【不用 use-chips】(R21) 它把选中项渲染成 `<q-chip>` —— 全站第二种标签控件，
                # 而项目里没有任何 `.q-chip` 规则，它吃的是 Quasar 原样式（16px 圆角、14px、
                # 深底白字），与徽标那套 4px 直角 + oklch 色底完全是两种东西。
                # 多选默认的逗号串够用，也不会多出一种标签形状。
                label="推送这些事件").classes("w-full")
            with ui.element("div").classes("field-grid w-full"):
                _num("NOTIFY_MAX_PER_HOUR", "每小时最多几条（0=不限）", config.NOTIFY_MAX_PER_HOUR)
                _num("NOTIFY_BACKLOG_MIN", "待识别积压到几部才提醒", config.NOTIFY_BACKLOG_MIN)
                _num("ALERT_REPEAT_HOURS", "失败/停滞/绑定可疑 重复提醒间隔（小时）", config.ALERT_REPEAT_HOURS,
                     *config._RANGE["ALERT_REPEAT_HOURS"])
                _num("ALERT_REPEAT_DAYS", "同番同一提醒间隔（天）", config.ALERT_REPEAT_DAYS,
                     *config._RANGE["ALERT_REPEAT_DAYS"])
            _section("每日摘要",
                     "每天这个点之后发一条：下了什么、有什么等你处理、系统是否正常。"
                     "哪天没收到，就是推送或程序出了问题。时间按本机时区。\n"
                     "要在上面的事件里勾着『每日摘要』才发；间隔填 0 = 关。"
                     "间隔一般填 24（每天）或 168（每周）；填别的数时，『几点之后』之前的那几个小时不发。")
            with ui.element("div").classes("field-grid w-full"):
                _num("NOTIFY_DIGEST_HOURS", "摘要间隔（小时，0=关）", config.NOTIFY_DIGEST_HOURS,
                     *config._RANGE["NOTIFY_DIGEST_HOURS"])
                _num("NOTIFY_DIGEST_AT", "几点之后发（0~23）", config.NOTIFY_DIGEST_AT,
                     *config._RANGE["NOTIFY_DIGEST_AT"])

        # ========== 折叠 ③ 巡检 / 健康 ==========
        with _group("巡检 / 健康（下齐 / 断更 / 缺集 / 采集停摆）", "monitor_heart", False):
            _section("下齐 / 断更巡检",
                     "下齐判定：bgm 给出总集数、且 1~总集数【每一集都在手】才算已下齐（有集号歧义段的番一律不判）。"
                     "系统确认不了一部番是不是真的播完了，所以只叫『已下齐』不叫『完结』。\n"
                     "用全系列号的番（第二季从 13 数起）换一个判法：同一个组连着下完一整季的集数，"
                     "而且这一段的第 1 集发布日在首播日前后几天内。这种只打标记；开了『下齐后停止自动下新集』就不用它。\n"
                     "『下齐后停止自动下新集』默认关——判据虽保守，但 bgm 的总集数少记一集是真实存在的，"
                     "那会让最后一集永远下不下来。建议先让它跑一阵、看『已下齐』标得对不对再开。\n"
                     "断更提醒：一部追番中的番多少天没有新种子就说一声——那是发现『源失效/字幕组停更』的"
                     "唯一自动手段（那类故障不报错，表现只是『好几天没更新了』）。\n"
                     "断更提醒窗口：一段静默里每满一个阈值提醒一次，静默超过『阈值×倍数』天就不再提醒，"
                     "即最多提醒『倍数−1』次（默认 4：阈值 14 天时在第 14、28、42 天各一次）；"
                     "从没成功提醒过的番不受这个限制，一定会先提醒一次。最小 2。\n"
                     "每日放送·还没到：仪表盘的放送表里，过了这部番平时到的时刻这么多小时还没有种子，才标成『还没到』。")
            with ui.element("div").classes("field-grid w-full"):
                f["ANIME_FINISH_ENABLED"] = ui.switch(
                    "判定已下齐（只标记+通知）", value=config.ANIME_FINISH_ENABLED)
                f["ANIME_FINISH_UNSUB"] = ui.switch(
                    "下齐后停止自动下新集", value=config.ANIME_FINISH_UNSUB)
                _num("ANIME_FINISH_RUN_EARLY_DAYS", "全系列号下齐·最早在首播前（天）", config.ANIME_FINISH_RUN_EARLY_DAYS,
                     *config._RANGE["ANIME_FINISH_RUN_EARLY_DAYS"])
                _num("ANIME_FINISH_RUN_LATE_DAYS", "全系列号下齐·最晚在首播后（天）", config.ANIME_FINISH_RUN_LATE_DAYS,
                     *config._RANGE["ANIME_FINISH_RUN_LATE_DAYS"])
                _num("ANIME_IDLE_DAYS", "断更提醒阈值（天，0=关）", config.ANIME_IDLE_DAYS)
                _num("ANIME_SCHEDULE_LATE_H", "每日放送·还没到（小时）", config.ANIME_SCHEDULE_LATE_H,
                     *config._RANGE["ANIME_SCHEDULE_LATE_H"])
                _num("ANIME_IDLE_WINDOW_X", "断更提醒窗口（×阈值）", config.ANIME_IDLE_WINDOW_X,
                     *config._RANGE["ANIME_IDLE_WINDOW_X"])
                # 【给下限】这一项没有"0=关"的语义（关完结/断更各有自己的开关），
                # 而 run_sweep 里每轮是 max(300, ...) 秒——填 0 会变成每 5 分钟来一次全表扫描。
                _num("SWEEP_INTERVAL_MIN", "巡检间隔（分钟，最少 5）", config.SWEEP_INTERVAL_MIN, 5, 1440)

            ui.separator()
            _section("缺集提示",
                     "缺集提示：按开播日、每周一集推算到今天应已播到第几集，库里没见过的集在番剧卡片上标橙色。"
                     "余量＝推算时少算几周，休播一周或字幕组晚发几天都不误报；调大更不容易误报，但发现得更晚。"
                     "应播集数超过『长番上限』的不判（航海王这类只收最近几集，报缺上千集是噪音）。"
                     "缺集自动补：缺集出现满这么多天，后台自己去搜原来那个组把它补回来"
                     "（只补缺的那几集，发布时间要对得上）。版本按番的版本关键词和『补齐同集优先含此词』挑，不看源组的标题过滤。"
                     "0=关，只提醒不补。")
            with ui.element("div").classes("field-grid w-full"):
                _num("ANIME_GAP_SLACK_WEEKS", "缺集提示余量（周）", config.ANIME_GAP_SLACK_WEEKS, 0, 8)
                _num("ANIME_GAP_MAX_EPISODES", "缺集提示长番上限（集）", config.ANIME_GAP_MAX_EPISODES, 1, 10000)
                _num("ANIME_GAP_AUTOFILL_DAYS", "缺集自动补（天，0=关）", config.ANIME_GAP_AUTOFILL_DAYS,
                     *config._RANGE["ANIME_GAP_AUTOFILL_DAYS"])

            ui.separator()
            _section("锁定源",
                     "锁定源落后：锁了下载源的番，别的组已经发了锁定源之后的集、锁定源过了这么多天还没跟上，"
                     "就在详情页和仪表盘提醒（只提醒，不改下载行为；0=关）。"
                     "同步窗口：锁定组在别组发某集的前后这么多天内也在发、而集号差得远（季内号对绝对号）时，"
                     "当成两套编号同步在发，不算落后；只对锁定组最新一集之后的集生效，调大提醒更少。\n"
                     "锁定源停更兜底：锁定组所有种子里最新一条入库已满这么多天、别的组的某一集也已入库满这么多天，"
                     "且下面几道闸全过，才用别的组给这一集补一份（0=关）：bgm 总集数已知、这一集不超过它；"
                     "没有集号歧义段、编号冲突、绑定可疑；锁定组至少发过一集正片，补的那个组也发过锁定组最新那一集；"
                     "两组共有的每一集发布时间相差不超过这么多天，这一集的发布时间不早于该组发的锁定组最新那一集"
                     "（锁定组中间跳过的集，比的是该组前一集）；"
                     "这一集没被排除过、也没被你删成『该集已删』（只删了重复份的不算）。"
                     "版本关键词是硬条件：别的组没有这个版本就不补、继续提醒。"
                     "锁定组静默期间有没点『知道了』的 RSS 断档时不补（可能是采集漏收，不是它停更）；"
                     "有订阅源抓取失败时不兜底（分不清是锁定组停更还是没抓到）。"
                     "锁定组以后补发了这一集，会再自动下它的版本（多一份；兜底那份不会自动删，到详情页删）。"
                     "锁定组补发之前删兜底那份，这一集就一份都没有了；删时选了『这一集不要了』，它的版本也不会再自动下。"
                     "设成 0 只停新的兜底；已经兜底过的集，锁定组补发后仍会下它的版本。"
                     "建议不小于『锁定源落后提醒』的天数，好让提醒先到、你来得及介入。")
            with ui.element("div").classes("field-grid w-full"):
                _num("ANIME_LOCK_LAG_DAYS", "锁定源落后 / 版本关键词挡住提醒（天，0=关）", config.ANIME_LOCK_LAG_DAYS, 0, 90)
                _num("ANIME_LOCK_LAG_EPS", "锁定源落后几集才提醒", config.ANIME_LOCK_LAG_EPS,
                     *config._RANGE["ANIME_LOCK_LAG_EPS"])
                _num("ANIME_LOCK_SYNC_DAYS", "锁定源同步窗口（天）", config.ANIME_LOCK_SYNC_DAYS,
                     *config._RANGE["ANIME_LOCK_SYNC_DAYS"])
                _num("ANIME_LOCK_FALLBACK_DAYS", "锁定源停更兜底（天，0=关）", config.ANIME_LOCK_FALLBACK_DAYS,
                     *config._RANGE["ANIME_LOCK_FALLBACK_DAYS"])

            ui.separator()
            _section("其它提示（只报不改）",
                     "同号新集：在追的番新来的种子，集号与已经下好的那一集相同、发布却晚了这么多周以上，就在仪表盘提示（只报不改；0=关）。"
                     "多半是新一季沿用季内编号、标题又没写第几季，被当成『这一集已有』而不会下；也可能只是很晚的重发版（如 BD 版）。\n"
                     "下一部分接着编号：分段放送的番停了几周后，字幕组接着原来的号往下数、标题又不写第几部分，"
                     "新集会落进前半季那条记录。隔了这么多周以上就在仪表盘提示，并照样检查这一段中间有没有漏集（0=关）。\n"
                     "超期忽略·仍在更新：被自动判成超期忽略的番，最近这么多天里还收到正片新集，就在仪表盘提示（只报不改）。\n"
                     "两套集号同时在下：在追、没锁下载源的番，一个组用全系列编号（集号全部超过总集数）、另一个组用季内编号，"
                     "两边都已经在下，同一集各下了一份。季内组第 k 集和全系列组对应那一集发布相差不超过这么多天算对上，"
                     "至少对上这么多集才提醒（只提醒，锁哪个组由你点）。调大天数、调小集数更容易提醒，也更容易说错。"
                     "两个组的时差接近半周时，差一集也对得上；两种对法的时间差不到『分不清的界限』这么多天就算没把握，"
                     "清理重复份时整批默认不勾，由你核对。")
            with ui.element("div").classes("field-grid w-full"):
                _num("ANIME_RERELEASE_WEEKS", "同号新集晚几周算可疑（0=关）", config.ANIME_RERELEASE_WEEKS, 0, 520)
                _num("ANIME_CONTINUE_GAP_WEEKS", "下一部分接着编号：隔几周算（0=关）", config.ANIME_CONTINUE_GAP_WEEKS,
                     *config._RANGE["ANIME_CONTINUE_GAP_WEEKS"])
                _num("ANIME_IGNORED_AIRING_DAYS", "超期忽略·仍在更新（天）", config.ANIME_IGNORED_AIRING_DAYS,
                     *config._RANGE["ANIME_IGNORED_AIRING_DAYS"])
                _num("ANIME_TWO_NUMBERING_DAYS", "两套集号：发布相差几天内算对上", config.ANIME_TWO_NUMBERING_DAYS,
                     *config._RANGE["ANIME_TWO_NUMBERING_DAYS"])
                _num("ANIME_TWO_NUMBERING_PAIRS", "两套集号：至少对上几集", config.ANIME_TWO_NUMBERING_PAIRS,
                     *config._RANGE["ANIME_TWO_NUMBERING_PAIRS"])
                _num("ANIME_TWO_NUMBERING_TIE_DAYS", "两套集号：配对分不清的界限（天）", config.ANIME_TWO_NUMBERING_TIE_DAYS,
                     *config._RANGE["ANIME_TWO_NUMBERING_TIE_DAYS"])

            ui.separator()
            _section("不再收的番名",
                     "RSS 里番名和这里某一条【完全相同】的种子直接跳过，不入库；写成『番名 S2』只挡第 2 季，不写季号每一季都挡。已忽略的番在详情里点『删除记录』时会自动加进来；"
                     "想重新收，把它从这里去掉再保存，下一轮采集就会收到还挂在 RSS 里的那些。")
            f["ANIME_BLOCKED_NAMES"] = ui.select(
                list(config.ANIME_BLOCKED_NAMES), value=list(config.ANIME_BLOCKED_NAMES), multiple=True,
                new_value_mode="add-unique", label="番名（点开可取消勾选；输入后回车可手动添加）").classes("w-full")

            ui.separator()
            _section("采集健康",
                     "采集停了、暂停太久、某个源连着抓不到、两轮之间有一段发布滚出了 RSS —— 这些都会在每个页面顶上挂一条，"
                     "并推送（通知事件里的『采集停摆』『源抓取失败』『RSS 断档』）。RSS 只保留最近一段"
                     "（Mikan 约 1 天、nyaa 约一周），所以停久了就是在静默漏集。\n"
                     "停摆阈值实际取它与 3 个轮询间隔中的较大者。\n"
                     "外部心跳：整台机器或容器停了的时候程序自己什么都做不了（2026-09 停过 15 天，全程没有任何提醒），"
                     "只有外部监控收不到心跳才会响。填 Uptime Kuma 的『推送』监控地址或 healthchecks.io 的 ping 地址，"
                     "每轮采集成功后 GET 一次；空=不发。")
            _text("HEARTBEAT_URL", "外部心跳地址（空=不发）", config.HEARTBEAT_URL,
                  "https://uptime.example.com/api/push/<token>  或  https://hc-ping.com/<uuid>")
            with ui.element("div").classes("field-grid w-full"):
                _num("ALERT_POLL_STALL_MIN", "停摆提醒（分钟没动静）", config.ALERT_POLL_STALL_MIN, 10, 10080)
                _num("ALERT_POLL_PAUSED_HOURS", "暂停提醒（小时，0=不提醒）", config.ALERT_POLL_PAUSED_HOURS, 0, 720)
                _num("ALERT_SOURCE_FAIL_ROUNDS", "源连续失败几轮提醒", config.ALERT_SOURCE_FAIL_ROUNDS, 1, 100)

        # ========== 折叠 ④ 站点 / Web 访问 / 高级 ==========
        with _group("站点 / Web 访问 / 高级", "tune", False):
            _section("站点", "显示在顶栏左上角与浏览器标签页标题。保存后刷新页面即变。")
            with ui.element("div").classes("field-grid w-full"):
                _text("SITE_NAME", "站点名", config.SITE_NAME, "空=autorss")

            ui.separator()
            _section("Web 访问",
                     "绑定地址：127.0.0.1=仅本机；0.0.0.0=整个局域网可访问。改绑定地址/端口写 .env、需重启；"
                     "非法地址保存时会被拦下，留空=回落 127.0.0.1。")
            # 【这两项要读 .env 的当前值，不能读内存】它们是 _RESTART_ONLY：保存只写 .env，
            # 而 config.WEB_HOST/WEB_PORT 是进程启动时读的、代表"现在实际绑着的"，不会跟着变。
            # 若表单渲染内存值：改成 8081 保存 → .env=8081、内存仍 8080 → 页面重新渲染后框里又是 8080
            # → 再点一次保存就把 .env 悄悄写回 8080，用户的改动【静默丢失】。
            # 反过来也不能把 .env 的值灌回 config：那会让 config.WEB_PORT 从"实际绑着的端口"
            # 变成"重启后才生效的端口"，而上面那条 qB 完成回调命令正是拿它拼的，
            # 改完没重启就会给出一条指向【没人监听的端口】的命令。两个语义必须分开。
            # 【.env 里的值必须先过校验再往框里放】否则会把用户锁死：_save 对绑定地址只认 IP/localhost，
            # 而 .env 里完全可能是主机名（uvicorn 收得下 'nas.local'）。框里一旦渲染出这种值，
            # 保存时校验不过 →『已取消保存』→ 这一页【任何】设置都再也存不下去，
            # 而用户根本想不到是绑定地址那一栏在作梗。校验不过就回落到运行值，并在下面单独提示。
            _env_now = _env_values()
            _env_raw_host = _env_now.get("WEB_HOST") or ""
            _env_host = _env_raw_host if _valid_host(_env_raw_host) else config.WEB_HOST
            _bad_env_host = bool(_env_raw_host) and not _valid_host(_env_raw_host)
            try:
                _env_port = int(_env_now.get("WEB_PORT") or config.WEB_PORT)
                if not 1 <= _env_port <= 65535:
                    raise ValueError
            except (TypeError, ValueError):     # .env 被手改成非数字/越界：回落到运行值，别让整页 500
                _env_port = config.WEB_PORT
            with ui.element("div").classes("field-grid w-full"):
                _text("WEB_HOST", "绑定地址", _env_host)
                _num("WEB_PORT", "Web 端口", _env_port)
                _text("WEB_ALLOW_CIDRS", "允许网段(CIDR)", config.WEB_ALLOW_CIDRS)
                _text("WEB_ALLOW_HOSTS", "允许的访问域名", config.WEB_ALLOW_HOSTS)
            ui.label("『允许的访问域名』：按 IP / localhost·*.localhost / .local·.lan·.internal·.home.arpa "
                     "访问永远放行，不必填。只有走自有域名或反向代理时才需要把那个域名填进来 —— "
                     "这道校验挡的是 DNS 重绑定（把域名先解析到攻击者的服务器、再改答成本机地址，"
                     "浏览器就把那个网页当成与本面板同源，从而在无鉴权的前提下完全接管它；"
                     "网段白名单挡不住，因为对端确实是你自己）。填错了也锁不死：按 IP 进来改回即可。"
                     ).classes("text-xs text-gray-400")
            if _bad_env_host:
                warn_banner(f".env 里的 WEB_HOST 是 {_env_raw_host!r}，本页只接受 IP 或 localhost，"
                            f"已用当前实际绑定值 {config.WEB_HOST} 填入。"
                            "直接保存会把 .env 里那个值覆盖掉；要保留它请手改 .env、别在这里存。")
            elif (_env_host, _env_port) != (config.WEB_HOST, config.WEB_PORT):
                warn_banner(f"这两项已改成 {_env_host}:{_env_port}，但当前进程仍绑着 "
                            f"{config.WEB_HOST}:{config.WEB_PORT} —— 重启后才生效。")
            warn_banner("本工具无鉴权、本页含 qB 密码。绑 0.0.0.0 时用『允许网段』把访问限定在可信内网（如 "
                        "192.168.1.0/24，多个用逗号），即时生效、留空=不限制。本机恒放行；若新网段会把你当前访问挡在门外，"
                        "保存时会被拦下。经反向代理时对端是代理 IP，此项应留空、鉴权交给代理。")

            ui.separator()
            _section("高级（超时 / 站点地址 · 一般不用动）",
                     "一般不用改。超时：网络慢可调大。站点地址：换镜像时才改，改错会导致识别/抓取全挂，结尾别带 /。")
            with ui.element("div").classes("field-grid w-full"):
                _num("ENRICH_TIMEOUT", "Bangumi 请求超时（秒）", config.ENRICH_TIMEOUT)
                _num("NOTIFY_TIMEOUT", "通知推送超时（秒）", config.NOTIFY_TIMEOUT)
            _text("MIKAN_BASE", "Mikan 站点根地址", config.MIKAN_BASE)
            _text("BGM_API", "Bangumi API 根地址", config.BGM_API)

        # ========== 折叠 ⑤ 番剧 ==========
        with _group("番剧", "movie", True):
            _section("采集",
                     "Bangumi 识别恒开：规范名/季度/日文名统一取自 bgm。源组（feed/策略/优先级/字幕组）在『订阅源』tab 配置。")
            _switch_field("ANIME_POLL_ENABLED", "启用后台采集（关=暂停抓取；首次配置好前可先关着）",
                    config.ANIME_POLL_ENABLED)
            with ui.element("div").classes("field-grid w-full"):
                _num("ANIME_POLL_INTERVAL", "轮询间隔（秒）", config.ANIME_POLL_INTERVAL)
                _num("ANIME_DOWNLOAD_GRACE_MIN", "下载缓冲窗口（分钟，多源等偏好组补齐）",
                     config.ANIME_DOWNLOAD_GRACE_MIN)
            # 渲染【实际生效】的表而不是库里的原始值：原始值坏了还原样渲染的话，_save 的强校验会让这一页
            # 任何设置都存不下去（与 WEB_HOST 那条"校验不过就回落到运行值"同一个规矩）
            _text("ANIME_RETRY_BACKOFF_MIN", "取种失败重试间隔（分钟，逗号分隔）",
                  ",".join(map(str, engine.retry_backoff_min())), "1,5,30,180,720,1440")
            if engine.parse_retry_backoff(config.raw("ANIME_RETRY_BACKOFF_MIN")) is None:
                ui.label("库里的值无效，正按默认表执行，保存会写回上面这张表").classes("text-xs text-amber-400")
            ui.label("取种失败（源站超时/502/DNS）或重启打断交付时，按这张表依次等这么多分钟再试；用完转『失败』，"
                     "失败不会自动重试。默认合计约 40 小时，断网更久就往后加（如 …,1440,2880,2880）。"
                     "所有源都连不上（整机断网）期间用满不转失败，按最后一档继续排队，网络恢复后自动接上。"
                     "实际间隔按轮询周期取整。").classes("text-xs text-gray-500")
            _switch_field("ANIME_TOP_PRIORITY_INSTANT", "最高优先级组入库即下（跳过缓冲窗口）",
                    config.ANIME_TOP_PRIORITY_INSTANT)
            with ui.element("div").classes("field-grid w-full"):
                _num("ANIME_BACKFILL_PREAIR_DAYS", "补齐不收开播前几天以前的（0=不限）",
                     config.ANIME_BACKFILL_PREAIR_DAYS, 0, 3650)
                _num("ANIME_BACKFILL_EXTRA_EPS", "补齐按集补搜最多几集", config.ANIME_BACKFILL_EXTRA_EPS,
                     *config._RANGE["ANIME_BACKFILL_EXTRA_EPS"])
                _text("ANIME_BACKFILL_PREFER", "补齐同集优先含此词", config.ANIME_BACKFILL_PREFER, "1080；空=不偏好")
            ui.label("补齐搜不全时，对还缺的集再按『番名 集号』补搜，最多这么多集（每集 2 个站 × 2 个名字各搜一次，"
                     "同时发出；0=不补搜）。同一集有多个版本时，先试本番『版本』关键词，再试含『优先词』的。"
                     ).classes("text-xs text-gray-500")
            _switch_field("ANIME_SINGLE_WORK_AUTO",
                    "在追的单部作品（bgm 只有 1 集的网络番/OVA）一份都没下时，自动挑一份下（种子没标集号也下；像剧场版的先进待确认，你确认了才下）",
                    config.ANIME_SINGLE_WORK_AUTO)
            _switch_field("ANIME_REPLACE_VERSIONS",
                    "同一个组发了修正版（v2…）就替换：先下好新版，再删掉旧版的种子和文件",
                    config.ANIME_REPLACE_VERSIONS)
            with ui.element("div").classes("field-grid w-full"):
                _num("ANIME_REPLACE_MAX_GAP_DAYS", "修正版与旧版发布时间最多相差（天）",
                     config.ANIME_REPLACE_MAX_GAP_DAYS, *config._RANGE["ANIME_REPLACE_MAX_GAP_DAYS"])
            ui.label("超过这个天数的 v2 不当修正版（多半是别季同集号挂错了番）：不自动下它、旧版不动"
                     "（人工下的 v2 也不会顶掉旧版）。"
                     ).classes("text-xs text-gray-500")
            _switch_field("ANIME_MULTIBRACKET_PARSE",
                    "多括号命名回退捕获（识别 [组][番名][集] 格式）",
                    config.ANIME_MULTIBRACKET_PARSE)
            ui.label("默认关：认不出番名的种子直接进『待识别』。开=尝试从括号块猜名（可能猜错，拿不准自动跳过；"
                     "大组不受影响），可在『解析测试』页验证。").classes("text-xs text-gray-500")

            ui.separator()
            _section("开始使用日 · 老番过滤",
                     "排除开播早于此日的老番、不自动下（种子照常入库，『已忽略』页可看/恢复）。"
                     "新入库的老番建库时即自动判超期忽略（不分自动源/人工审核源）；对【已有】的番不自动动，需点右侧『应用』——"
                     "它会先存下这个日期、再按它重算【含当前正在追(已确认)的老番也会被判超期忽略】。\n\n"
                     "反悔：把开始日清空（或调很早）再点『应用』，就把超期忽略的番全放回待确认。")

            async def _apply_filter():   # 应用：先存下输入框里的开始日（免得还得先去点下面『保存』），再按它重算
                # 【与『保存』同一道闸】那道闸的理由是"配置没从库里读出来时表单上全是硬编码默认值，
                # 一按就把库里已有配置整体改写成默认，全程零报错还弹一句绿色的『已保存』"——
                # 而这个按钮做的是一模一样的事：它写 ANIME_START_DATE，值取自一个用
                # config.ANIME_START_DATE 渲染的框（读不出来时就是默认的空串）。
                # 于是页面顶部正红着那条 banner、用户点保存被拦下，点这个按钮却能把库里真实的
                # '2026-04-01' 覆盖成 ''，紧接着 apply_start_date_filter 把全部超期忽略的番
                # 放回待确认，最后弹一条【绿色】的『已保存并应用』。闸只装在 _save 一处是不够的。
                if not require_config_loaded():
                    return
                sd = (f["ANIME_START_DATE"].value or "").strip()
                if sd and anime._parse_date(sd) is None:   # 空=不限（合法）；非空则须能解析
                    ui.notify("开始使用日格式不对（应为 YYYY-MM-DD，如 2026-07-01）", type="negative")
                    return
                # 不拦空开始日：空=没有番算超期→apply_start_date_filter 会把所有超期忽略放回待确认（=释放/反悔）
                # 【确认框报这次具体会动哪几部】停掉的在追番反悔时只回到『待确认』、要逐部重新确认；
                # 日期显示解析后的值（填『2026』显示 2026-01-01），年份填错一位当场就看得出来。
                pv = anime.start_date_preview(sd)
                stop = pv["stop"]
                lines = [f"开始使用日：{anime._parse_date(sd) or '（空＝不限）'}"]
                if stop:
                    lines.append(f"· 正在追的 {len(stop)} 部会停掉、移到『已忽略』：{'、'.join(stop[:8])}"
                                 f"{' 等' if len(stop) > 8 else ''}")
                if pv["ignored"]:
                    lines.append(f"· 待确认里 {pv['ignored']} 部判为超期忽略")
                if pv["released"]:
                    lines.append(f"· {pv['released']} 部超期忽略的放回『待确认』")
                if stop:
                    lines.append("停掉的番以后把日期改回去也只会回到『待确认』，要逐部重新确认。")
                if not (stop or pv["ignored"] or pv["released"]):
                    lines.append("没有番会受影响，只保存这个日期。")
                if not await confirm("保存并应用开始使用日？", "\n".join(lines),
                                     ok_label="保存并应用", ok_icon="filter_alt",
                                     ok_color="negative" if stop else "primary"):
                    return
                config.set_many({"ANIME_START_DATE": sd})   # 存 DB + 热更内存，下面重算即读它
                base["ANIME_START_DATE"] = f["ANIME_START_DATE"].value
                _mark()
                n = anime.apply_start_date_filter() + anime.ignore_confirmed_before_start()  # 待确认↔超期 + 追番中→超期
                ui.notify(f"已保存并应用：{n} 部番状态变更" if n else "已保存；没有需要变更的番", type="positive")

            with ui.row().classes("items-stretch gap-3"):   # 日期框 + 应用按钮同一行、等高，按钮在右
                _text("ANIME_START_DATE", "开始使用日", config.ANIME_START_DATE, "YYYY-MM-DD，空=不限")
                f["ANIME_START_DATE"].classes(remove="w-full", add="w-56")   # 收窄到定宽，给右侧按钮腾位
                ui.button("应用开始使用日过滤", icon="filter_alt", on_click=_apply_filter).props(
                    "unelevated color=primary").classes("btn-sm")   # 不加 dense → 随行拉伸到与输入框等高

            ui.separator()
            _section("Bangumi 重试与刷新",
                     "认不到 bgm 的番进『待识别』：先即时重试挡抖动，再指数退避后台重试（每失败翻倍、封顶 24h），"
                     "满次数就停；之后每来一个新集号再试一次，也可以到详情页点『重新识别』清零重来。"
                     "后台查到 bgm：自动源发现的直接转『订阅中』开始自动下（绑定看着不对、绑到只有 1 集的条目、像剧场版、"
                     "早于开始使用日、已经下过、另有一条番绑着同一个 bgm 的留在『待确认』）；人工审核源发现的进『待确认』。\n"
                     "已绑好的番每收录 N 集（按不同集号数）自动刷一次 bgm 资料：评分、总集数、封面跟着播出更新。"
                     "只刷资料、不改绑定，也不改已下番的归档目录。\n"
                     "一轮采集里接连几部新番都因为 bgm 连不上（超时、断线、限流）没认出来，这一轮剩下的新番就先不去认、"
                     "直接进『待识别』交给后台重试，种子照常入库——免得 bgm 挂着时每部都干等两分钟、一轮拖上一两个小时。"
                     "bgm 明确回答『查不到这部番』不算连不上。填 0 关掉，每部都照常去认。\n"
                     "番名相似度下限：标题里的名字要和 bgm 条目的中文名、原名或别名像到这个程度才自动绑定；够不上的，"
                     "要 Mikan 按种子查到的也是同一个条目才绑，否则进『待识别』等你来认——免得别的作品混进来，把同集号的真集挡在外面。"
                     "仪表盘的『混进了别的作品』也用这个数。调高会多几部要手动绑，调低会放进不相干的；0 是不核对。")
            with ui.element("div").classes("field-grid w-full"):
                _num("ENRICH_RETRY_TIMES", "bgm 请求最多尝试几次（含首次）", config.ENRICH_RETRY_TIMES)
                _num("REENRICH_RETRY_BASE", "延迟重试基准等待（分钟，失败后翻倍）", config.REENRICH_RETRY_BASE)
                _num("REENRICH_RETRY_MAX", "延迟重试等待上限（分钟，翻倍封顶）", config.REENRICH_RETRY_MAX)
                _num("REENRICH_MAX_TRIES", "每番最多重试几次", config.REENRICH_MAX_TRIES)
                _num("BGM_ROUND_BREAKER", "接连几部连不上 bgm 就本轮停认（0=关）", config.BGM_ROUND_BREAKER,
                     *config._RANGE["BGM_ROUND_BREAKER"])
                _num("BGM_NAME_MATCH", "番名相似度下限（%，0=不核对）", config.BGM_NAME_MATCH,
                     *config._RANGE["BGM_NAME_MATCH"])
                _num("ANIME_META_REFRESH_EPS", "每几集刷新 bgm 资料（0=关）",
                     config.ANIME_META_REFRESH_EPS, 0, 100)

            ui.separator()
            _section("归档")
            _switch_field("ANIME_SEASON_SUBFOLDER",
                    "番名目录下再建『Season N』二级子目录（关=番剧文件直接放番名目录）",
                    config.ANIME_SEASON_SUBFOLDER)
            ui.label("开：… / 番剧 / 26C · 7月 · 夏 / 番名 / Season 3 / 番剧.mp4"
                     "　｜　关：… / 番剧 / … / 番名 / 番剧.mp4").classes("text-xs text-gray-500")
            _quarter_setting(f, "QUARTER_FMT", "下载文件夹命名（默认按季度）",
                             "番剧按季度建下载文件夹时，季度目录名怎么写；留空＝不建季度目录、直接放番名。",
                             config.QUARTER_FMT, empty_hint="留空＝不建季度目录，直接 …/番剧/番名/")

            ui.separator()
            _section("番剧表显示",
                     "番剧表恒显示订阅中的番；下面两个开关决定带不带『待确认/已忽略』（默认都带）。默认标签页=进番剧页先落哪个标签"
                     "（地址带 ?t= 时以其为准）。分页：1 年=4 个季度。")
            _switch_field("ANIME_SHOW_PENDING", "番剧表里也显示『待确认』的番", config.ANIME_SHOW_PENDING)
            _switch_field("ANIME_SHOW_REJECTED", "番剧表里也显示『已忽略』的番", config.ANIME_SHOW_REJECTED)
            with ui.element("div").classes("field-grid w-full"):
                _select("ANIME_DEFAULT_TAB", "默认标签页", ANIME_TAB_LABELS, config.ANIME_DEFAULT_TAB)
                _num("ANIME_PAGE_YEARS", "分页 · 每页年数", config.ANIME_PAGE_YEARS, 1, 5)

        # ========== 折叠 ⑥ 剧场版 ==========
        with _group("剧场版", "theaters", True):
            _section("列表显示",
                     "默认标签页=进剧场版页先落哪个标签。分页按年。"
                     "自动扫描开关/间隔在『剧场版页 → 订阅源』里。")
            with ui.element("div").classes("field-grid w-full"):
                _select("MOVIE_DEFAULT_TAB", "默认标签页", MOVIE_TAB_LABELS, config.MOVIE_DEFAULT_TAB)
                _num("MOVIE_PAGE_YEARS", "分页 · 每页年数", config.MOVIE_PAGE_YEARS, 1, 5)
            _quarter_setting(f, "MOVIE_QUARTER_FMT", "下载文件夹命名（默认按年份）",
                             "剧场版按此建下载文件夹（默认年份，如 2026；同年归一个文件夹）；留空＝不分类、直接放片名。",
                             config.MOVIE_QUARTER_FMT, empty_hint="留空＝不建年份目录，直接 …/片名/")

        # ========== 折叠 ⑦ 数据库 ==========
        with _group("数据库", "storage", False):
            _db_panel(f)

        # ========== 折叠 ⑧ 备份 ==========
        with _group("备份", "backup", False):
            _backup_panel(f)

        # 【未保存标记】按与已保存基线的比较判，不是"碰过就标"：改回原值标记自动消失，
        # 『应用开始使用日』单独存了那一项之后也不会假脏。不挂 onbeforeunload——切库成功后
        # reload_other_tabs 要靠无确认地刷新别的标签页生效，弹浏览器确认等于给那条防线开口子。
        base = {k: c.value for k, c in f.items()}

        def _mark(*_):
            d = any(c.value != base.get(k) for k, c in f.items())
            dirty_hdr.set_visibility(d)
            dirty_btm.set_visibility(d)
        for c in f.values():
            c.on_value_change(_mark)

        _asking = {"v": False}     # 首次打开采集的确认框正挂着

        def _label_of(k):
            """配置键 → 页面上的字段名（取控件自己的标签，截到第一个全角括号前）。提示里一律用它，不把内部键名甩给人看。"""
            c = f.get(k)
            raw = ((c.props.get("label") or getattr(c, "text", "")) if c is not None else "") or k
            raw = raw.split("（")[0].strip() or k
            # 这三个标签番剧 / 剧场版两边同名，不加前缀就看不出改的是哪一边
            if k.startswith("MOVIE_") and raw in {"默认标签页", "分页 · 每页年数", "命名模板"}:
                raw = "剧场版·" + raw
            return raw

        def _resync():
            """保存之后把【没碰过、但在别处改过】的控件更新成当前配置：不更新的话页面仍显示旧值，
            想把它改回来时会得到『没有改动』。只处理开关 / 数字 / 文本这三种直接对应配置值的控件。"""
            for k, c in f.items():
                if (k in _PASSWORD or k in _RESTART_ONLY or c.value != base.get(k) or k not in config._SPEC
                        or config._SPEC[k][0] not in (bool, int, str)):
                    continue
                now = config.raw(k)
                if config._coerce(config._SPEC[k][0], "" if c.value is None else str(c.value)) != now:
                    base[k] = now
                    c.value = now

        async def _save():
            if not config.loaded_from_db:
                # 【配置根本没从库里读出来时，绝不能保存】此刻表单上显示的每一个值都是【硬编码默认值】，
                # 不是用户设过的。一按保存就会把库里全部已有配置改写成默认——其中
                # WEB_ALLOW_CIDRS 会被清空，而空串在 netguard 里的含义是【放行一切】：
                # 一个无鉴权、存着 qB 密码的面板重新对整个局域网敞开，NOTIFY_URL 的推送密钥也被抹掉，
                # 而全程零报错、还弹一句绿色的"已保存"。
                ui.notify("数据库没读出来，当前显示的是默认值——现在保存会覆盖掉你原有的全部设置，已拦下。"
                          "请先修好数据库（journalctl -u autorss -n 50）", type="negative")
                return
            updates = {}
            for key, ctrl in f.items():
                v = ctrl.value
                if key in _PASSWORD:
                    if v is None or str(v).strip() == "":
                        continue  # 留空=不改密码，不把空值写回覆盖
                    updates[key] = str(v).strip()
                elif isinstance(v, bool):
                    updates[key] = "true" if v else "false"
                elif isinstance(v, (list, tuple, set)):
                    # 【list 型配置】config 那边用逗号分隔的字符串存（见 config._to_raw），
                    # NOTIFY_EVENTS 是第一个走这条路的表单项。不加这一支的话，
                    # str(v) 会把整个 Python 列表字面量（含中括号和引号）原样写进库。
                    updates[key] = ",".join(str(x).strip() for x in v if str(x).strip())
                elif key in _NUMERIC:
                    try:
                        updates[key] = str(int(v))
                    except (ValueError, TypeError):
                        ui.notify(f"『{_label_of(key)}』需要是整数，已取消保存", type="negative")
                        return
                else:
                    updates[key] = str(v).strip()
            # 基线必须是【这一刻收进 updates 的值】：下面要等确认框、qB 登录（连不上时好几秒），
            # 其间用户再改的项没存进库，若按保存结束时的控件值记基线，『未保存』标记会把它们一起收起
            snap = {k: c.value for k, c in f.items()}
            # 【只写真改过的项】表单是打开页面那一刻的快照：没碰过的项原样写回去，会把这期间在别处（/parse 的多括号开关、
            # 剧场版的扫描设置、另一个标签页）改过的值静默盖回旧的。没碰过的一律换成当前配置的值 —— 下面的跨字段校验
            # （目录、网段）要看全表，写库时 set_many 只落真的变了的键，于是它们等于没提交。
            for k in updates:
                if k in _PASSWORD or k in _RESTART_ONLY or snap[k] != base.get(k):
                    continue
                updates[k] = _raw_text(k)
            for k, (lo, hi) in config._RANGE.items():
                if k in updates and not lo <= int(updates[k]) <= hi:
                    ui.notify(f"『{_label_of(k)}』需在 {lo}~{hi} 之间，已取消保存", type="negative")
                    return
            if "ANIME_RETRY_BACKOFF_MIN" in updates:
                parsed = engine.parse_retry_backoff(updates["ANIME_RETRY_BACKOFF_MIN"])
                if parsed is None:
                    ui.notify("取种失败重试间隔要写成逗号分隔的正整数分钟，1~20 项、每项不超过 10080，已取消保存",
                              type="negative")
                    return
                updates["ANIME_RETRY_BACKOFF_MIN"] = ",".join(map(str, parsed))
            # 保存前校验绑定项：非法值提前拦下，别写进 .env/库导致启动失败或静默锁死
            port = updates.get("WEB_PORT")
            if port is not None and not (1 <= int(port) <= 65535):
                ui.notify("Web 端口需在 1~65535 之间，已取消保存", type="negative")
                return
            host = updates.get("WEB_HOST", "")
            if host and not _valid_host(host):
                ui.notify(f"绑定地址 {host!r} 不是合法 IP（如 127.0.0.1 / 0.0.0.0），已取消保存",
                          type="negative")
                return
            if (why := _bad_proxy(updates.get("PROXY_URL", ""))):
                ui.notify(why + "，已取消保存", type="negative")
                return
            bad = _bad_cidrs(updates.get("WEB_ALLOW_CIDRS", ""))
            if bad:
                ui.notify(f"允许网段无法解析：{', '.join(bad)}（示例 192.168.1.0/24），已取消保存",
                          type="negative")
                return
            # 存前自锁检测：设了网段限制时，拿不到你的 IP 或你的 IP 不在网段内 → 一律拦下保存
            # （fail-closed，别让人把自己锁死；回环恒放行，本机保存不受影响。空网段=不限制、无自锁风险）
            new_cidrs = updates.get("WEB_ALLOW_CIDRS", "").strip()
            if new_cidrs:
                try:
                    my_ip = context.client.ip
                except Exception:
                    my_ip = ""
                if not (my_ip and netguard.not_blocked_by(my_ip, new_cidrs)):
                    where = f"你正从 {my_ip} 访问，该地址不在" if my_ip else "无法确认你当前访问 IP 是否在"
                    ui.notify(f"{where}要保存的允许网段内——保存后可能把你自己挡在门外，已取消保存。"
                              f"请把你所在网段一并加入（或留空=不限制）。", type="negative")
                    return
            # 路径防呆：每侧有效根 =(该侧目录 or 工作目录)不能为空，否则无处下载
            work = updates.get("DOWN_PATH", "")
            for side, key in (("番剧", "ANIME_DOWN_PATH"), ("剧场版", "MOVIE_DOWN_PATH")):
                if not (updates.get(key, "") or work):
                    ui.notify(f"{side}下载目录与工作目录都为空——无处下载。请填工作目录，或填这一侧的绝对路径。",
                              type="negative")
                    return
            sd = updates.get("ANIME_START_DATE", "").strip()
            if sd and anime._parse_date(sd) is None:
                ui.notify("开始使用日格式不对（应为 YYYY-MM-DD，如 2026-07-01），已取消保存", type="negative")
                return
            poll_on = updates.get("ANIME_POLL_ENABLED") == "true"
            # 只在开关真要从关变开时才查库：保存别的设置不多花查询，业务库停摆时也照样存得进去
            # （查不出来就不问——宁可漏报，那时采集本来也跑不动）。
            if poll_on and not config.ANIME_POLL_ENABLED:
                try:
                    autos = [g.name for g in anime.list_source_groups(enabled_only=True) if g.policy == "auto"]
                    has_conf = anime.has_confirmed_anime()
                except Exception:
                    log.warning("打开采集前的首次使用检查失败，这次不提示", exc_info=True)
                    autos, has_conf = [], True
                names = _first_run_poll_groups(config.ANIME_POLL_ENABLED, poll_on, sd, autos, has_conf)
                if names:
                    # 防重入：连点两下会同时挂两个确认框，一个"继续"一个"取消"时最后那句提示就是假话
                    if _asking["v"]:
                        return
                    _asking["v"] = True
                    try:
                        go = await confirm(
                            "开始使用日还空着，确定打开采集？",
                            f"打开采集后，自动下载的源组（{'、'.join(names)}）当前 feed 里的所有番都会被当成新番"
                            "自动确认并开始下载，可能是几十部、几十 GB。\n"
                            "只想从现在起追新番：点取消，在本页『番剧』一栏填好『开始使用日』"
                            "（早于这天开播的番判『超期忽略』）再保存。",
                            ok_label="继续打开")
                    finally:
                        _asking["v"] = False
                    if not go:
                        # 整次保存都不落：与上面各项校验"已取消保存"同一个口径，表单上改的内容都还在，填好再点保存即可
                        ui.notify("已取消保存（采集仍关着，其余改动也没存，表单上的内容还在）", type="warning")
                        return
            # 【关跟踪先说影响面】下面的 settle_inflight_off 会把在下的种子当场记成已下完、不再跟踪，
            # 重新打开也不恢复——卡住或失败的那一集已算到手、不会换源。这一步必须留（否则永久卡『正在下载』），
            # 而整页一起提交，误触这个开关会被别的改动带进来，所以有在途种子时先问；没有就不打扰。取消＝整次不存。
            if config.QB_SYNC_STATUS and updates.get("QB_SYNC_STATUS") == "false":
                try:
                    n = engine.inflight_count(AnimeTorrent) + engine.inflight_count(MovieTorrent)
                except Exception:
                    # 与上面首次开采集同一口径：查不出来就不问，别让业务库停摆把整次保存一起拖垮
                    log.warning("关跟踪前数在途失败，这次不问", exc_info=True)
                    n = 0
                if n and not await confirm(
                        "关闭『读取 qB 实时状态』？",
                        f"现在有 {n} 条种子还在下载。关掉之后它们会直接记成『已下完』，不再跟踪进度；"
                        "之后卡住或失败都不会再提醒，重新打开也不会恢复。\n"
                        "只是 qB 临时维护的话，关上面那个『发送种子到 qB』就够了，它不改已有种子的状态。",
                        ok_label="关闭并记为已下完"):
                    ui.notify("已取消保存（跟踪仍开着，其余改动也没存，表单上的内容还在）", type="warning")
                    return
            db_updates = {k: v for k, v in updates.items() if k not in _RESTART_ONLY}
            # 【只收【真的变了】的那几项】表单收的是全量而不是差量，而 WEB_HOST/WEB_PORT 的控件
            # 恒存在于 f 里，所以按"在不在 _RESTART_ONLY 里"筛出来的 env_updates 【永远非空】。
            # 两个后果：① 改个站点名也要把 .env 整个重写一遍（mkstemp + fsync + os.replace）；
            # ② 成功提示尾巴上那句「（Web 绑定地址/端口改动需重启）」恒出现，
            #    而它本来是用来提醒"你刚改的这一项要重启才生效"的——每次都出现就等于把它训练成噪声，
            #    真的改了端口那一次用户也不会多看一眼。
            # 顺带把 ③ 缩小了：update_env 排在 set_many 之后，.env 不可写时异常会在配置
            # 【已经写进库】之后抛出，页面上什么都不会显示——现在只有真改绑定地址/端口才可能撞上。
            env_updates = {k: v for k, v in updates.items()
                           if k in _RESTART_ONLY and v != (_env_now.get(k) or "")}
            changed = {}
            if db_updates:
                sync_was_on = config.QB_SYNC_STATUS   # 捕获切换前旧值（set_many 即时改内存），供下面判 on→off
                # 【目录分裂提示】(r39 U7) 改下载目录规则只影响之后的新集，已下的文件留在原目录——同一部会分在两个文件夹，
                # 而保存时只有一句绿色『已保存』。要报的是【这次改动造成的】增量，旧目录只能在 set_many 之前算，
                # 所以先预判哪些键会变（比较式与 set_many 内部一致），路径键真的会变才拍快照（生产库约 73ms）。
                # 快照出错只记日志、那一侧不提示（宁可漏报），保存照常。
                going = {k for k in db_updates if k in config._SPEC
                         and config._coerce(config._SPEC[k][0], db_updates[k]) != config.raw(k)}
                snaps = {}
                for side, keys, take in (("anime", _ANIME_PATH_KEYS, anime.anime_path_snapshot),
                                         ("movie", _MOVIE_PATH_KEYS, movies.movie_path_snapshot)):
                    if going & keys:
                        try:
                            snaps[side] = take()
                        except Exception:
                            # warning 而非 error：坏的只是一条提示，保存本身没出错
                            log.warning("目录分裂快照失败（%s），这次不提示", side, exc_info=True)
                            snaps[side] = None
                changed = config.set_many(db_updates)   # 写数据库 + 更新内存，即时生效；返回真的变了的键
                if snaps and (split_msg := _split_notice(snaps)):
                    ui.notify(split_msg, type="warning", timeout=0, close_button="知道了")
                # 通知的冷却/状态记忆是【进程内】的：不清的话，用户刚把某个事件勾上，
                # 还要等冷却过期或状态再翻转一次才看得到效果——那看起来就像"设置没生效"。
                # 【只在真的改了 NOTIFY_* 时才清】(R36 体检) 以前保存任何一项（改个轮询间隔）都会把
                # failed/stalled 的 6 小时冷却整个清掉 —— 下一轮巡检把同一批告警原样再推一遍。
                # 同文件的『发送测试通知』按钮早就为此专门避开了 reset_state（见 clear_mute）。
                if any(k.startswith("NOTIFY_") for k in changed):
                    notify.reset_state()
                    digest.reset_retry()
                # 注：改开始使用日【不】自动重算已有番——由用户在设置里点『应用』按钮显式触发（更可控）
                # 【只在真改了 qB 连接设置时才测一次连接，连不上也【不】自动关开关】(r37 #5)
                # 以前是：qB 发送开着 → 保存【任何一项】（改个站点名、轮询间隔）都测一次，测失败就把
                # QB_ENABLED 永久写成 false。qB 恰好在重启就被关了；之后 qb_down 永远不触发（开关关着），
                # 种子静默堆在待下，唯一的信号是保存那一刻的一条 toast。
                # 现在：开关保持用户设的值，连不上只弹一条常驻警告；之后的状态由 qb_down 通知与仪表盘负责。
                if config.QB_ENABLED and any(k in changed for k in _QB_CONN_KEYS):
                    # 【先解除登录冷却】用户刚改完账号密码，不该还被自己上一次失败的负缓存挡着——
                    # 那会让"密码明明改对了"的这次保存照样报连不上。
                    # 冷却是为了别把 qB 的失败登录封禁计数撞满，不是惩罚用户的显式操作。
                    await engine.qb.reset_cooldown()
                    client = await engine.qb._login()
                    if client is None:
                        ui.notify("已保存，但现在连不上 qB（检查地址/端口/账号密码，或 qB 正在重启）。"
                                  "『发送种子到 qB』仍开着：种子留在待下，qB 一恢复就自动继续。",
                                  type="warning", timeout=0, close_button="知道了")
                    else:
                        await client.aclose()
                        engine.qb_kick.set()      # 连上了：立即唤醒同步循环自查，别等一个保底周期
                # 关跟踪 → 落定切换时刻仍在下的旧种子，否则它们再无路径推进、永久卡『正在下载』、has_inflight 恒真。
                # 只对用户显式关闭落定（探测失败不再自动关开关，见上，所以这里关掉的一定是用户自己关的）。
                #
                # 【关『发送到 qB』不落定】(r38) 那通常是临时的（qB 维护、换机器），重新打开后同步会接着跟这些种子。
                # 以前这里也落定：关的那一刻所有在下的种子被永久记成已下完 100%，再打开已不在跟踪范围，
                # 没下完的一直显示已完成、停滞检测也查不到，全程没有任何提示。
                explicit_off = sync_was_on and not config.QB_SYNC_STATUS
                if explicit_off:
                    engine.settle_inflight_off()
            if env_updates:
                config.update_env(env_updates)  # WEB_PORT 等结构项仍走 .env
            # 【说出这次真改了哪几项】整页约百项一起提交，误触一个开关会被别的改动带进来；
            # 提示里点名改了什么，误触当场就看得见。名字取控件自己的标签，截到第一个全角括号前。
            names = [_label_of(k) for k in list(changed) + list(env_updates)]
            tail = (f"（改了 {len(names)} 项：{'、'.join(names[:6])}{' 等' if len(names) > 6 else ''}）"
                    if names else "（没有改动）")
            msg = "已保存，即时生效" + tail + ("（Web 绑定地址/端口改动需重启）" if env_updates else "")
            ui.notify(msg, type="positive")
            base.update(snap)
            _resync()
            _mark()

        _reactivate_busy = {"v": False}

        async def _reactivate():
            if _reactivate_busy["v"]:
                return                       # 防抖：跑着时连点直接忽略，别叠多轮并发抓源
            if not await confirm("重新激活全部任务？",
                                 "立刻抓一遍所有源、把到点的下载发往 qB、按需扫剧场版，并唤醒 qB 状态检查"
                                 "（约等于重启一次服务，但不重启进程）。源多时要一会儿。",
                                 ok_color="primary"):
                return
            _reactivate_busy["v"] = True
            reactivate_btn.props("loading")
            try:
                # 结果文案与成败都由 worker 出：它才知道这一轮到底做没做（库停摆/已有一轮在跑都会跳过），
                # 跳过时必须用警告色——否则『其实什么都没做』会被显示成绿色的成功。
                ok, msg = await worker.run_all_once()
                ui.notify(msg, type="positive" if ok else "warning")
            except Exception as e:
                ui.notify(f"重新激活异常：{e}", type="negative")
            finally:
                _reactivate_busy["v"] = False
                reactivate_btn.props(remove="loading")

        # 钉在窗口底部：页面很长，改完哪一项都能马上保存
        with ui.row().classes("items-center gap-2 set-save"):
            ui.button("保存", icon="save", on_click=_save).props("unelevated color=primary")
            reactivate_btn = ui.button("重新激活全部任务", icon="restart_alt",
                                       on_click=_reactivate).props("flat")
            dirty_btm = ui.label("有未保存的改动").classes("text-xs text-amber-400")
            dirty_btm.set_visibility(False)
