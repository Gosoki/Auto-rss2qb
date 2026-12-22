"""网段访问控制：可选的 IP 白名单（CIDR），限定只有指定网段能访问 Web UI。

绑 0.0.0.0 对内网开放时，用它把访问收窄到可信网段（如 192.168.1.0/24）。WEB_ALLOW_CIDRS 为空=不限制。
本机回环（127.0.0.0/8、::1）恒放行，避免误配把自己锁在外面。作用于 HTTP 与 WebSocket 两种连接。
看的是直连对端 IP——经反向代理时对端是代理，此表应留空、改在代理层做鉴权（X-Forwarded-For 可伪造，不采信）。
【这条靠 main.py 的 ui.run(proxy_headers=False) 落实】：uvicorn 默认会把 ProxyHeadersMiddleware 包在本
中间件【外面】，据 XFF 改写 scope['client']，那样本模块看到的就不是直连对端了。改动见 main.py 那处注释。
配置走数据库、即时生效，改白名单无需重启。
"""
import ipaddress
import logging
from functools import lru_cache

import config

log = logging.getLogger("autorss")

_LOOPBACK = (ipaddress.ip_network("127.0.0.0/8"), ipaddress.ip_network("::1/128"))


@lru_cache(maxsize=8)
def _parse(raw: str) -> tuple:
    """逗号分隔的 CIDR 串 → 网络对象元组；逐条容错，坏条目跳过并告警（按 raw 串缓存，改了才重解析）。"""
    nets = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            nets.append(ipaddress.ip_network(part, strict=False))
        except ValueError:
            log.warning("网段白名单：忽略无法解析的 CIDR %r", part)
    return tuple(nets)


def _allowed(ip_str, nets: tuple) -> bool:
    """对端 IP 是否落在回环或白名单内。只比同版本网段，避免 v4/v6 混比。"""
    if not ip_str:
        return False
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    if getattr(ip, "ipv4_mapped", None):          # ::ffff:192.168.x.x → 取内嵌 v4 再比
        ip = ip.ipv4_mapped
    return (any(ip in n for n in _LOOPBACK if n.version == ip.version)
            or any(ip in n for n in nets if n.version == ip.version))


def not_blocked_by(ip: str, raw_cidrs: str) -> bool:
    """给定白名单串，该 IP 会【不会】被它挡在外面——供设置页『存前自锁检测』复用中间件的同一套规则。

    空串=不限制=谁都不挡；否则回环恒放行、白名单内放行。
    【ip 为空(取不到对端)时返回 True】——那是"无法判定"，不是"确定放行"，所以名字用
    not_blocked_by 而不是 would_allow：调用方若要的是"确定能进"，必须自己先确保 ip 非空
    （见 pages/settings.py 的自锁检测：`my_ip and not_blocked_by(...)`）。
    """
    raw = (raw_cidrs or "").strip()
    if not raw or not ip:
        return True
    return _allowed(ip, _parse(raw))


# ---------------- Host 头校验：挡 DNS 重绑定（R21）----------------
#
# 【为什么网段白名单挡不住】攻击者把 rebind.evil.tld 的 A 记录 TTL 设成 1 秒，先解析到自己的
# 服务器，诱导受害者打开 http://rebind.evil.tld:2333/（端口是本项目公开的默认值）；
# 页面 JS 轮询 fetch('/')，攻击者随后把 DNS 改答 127.0.0.1（或面板所在的局域网 IP）。
# 重绑定完成后**浏览器认为该来源与面板同源**，JS 就能读页面 HTML、取 NiceGUI 的 client id、
# 连 /_nicegui_ws/socket.io/，像用户本人一样驱动整个 UI——而这个面板是无鉴权的，
# 设置页上渲染着 qB 的地址与账号密码，下载目录也能改。
# 两道现有防线都不生效：SubnetGuard 看到的对端就是受害者本机（127.0.0.1 恒放行）或
# 白名单网段内的 IP；WEB_HOST=127.0.0.1 也不设防（请求确实来自本机）。
#
# 【Host 头能根治它】浏览器不允许脚本伪造 Host —— 重绑定之后它发的仍是 `Host: rebind.evil.tld`。
# 所以只放行"用户真的会用来访问本机的名字"：
#   · 字面 IP（`http://192.168.1.5:2333` 这种最常见的写法）；
#   · localhost / *.localhost；
#   · 内网后缀 .local / .lan / .internal / .home.arpa（都不是可公开注册的名字）；
#   · 用户在 WEB_ALLOW_HOSTS 里显式列出的域名（走反代/自有域名时填这里）。
#
# 【不会把人锁在外面】按 IP 访问永远放行 —— 域名被拒时用 http://<IP>:<端口> 就能进去改配置。
# 403 的文案里直接写着这句。
_HOST_SUFFIXES = (".local", ".lan", ".internal", ".home.arpa", ".localhost")


def _host_name(netloc: str) -> str:
    """`主机[:端口]` → 小写主机名（去掉端口、IPv6 方括号、末尾的点）；空的回空串。"""
    host = (netloc or "").strip()
    if host.startswith("["):                       # IPv6 字面量 [::1]:2333
        host = host[1:host.find("]")] if "]" in host else host[1:]
    elif ":" in host:
        host = host.rsplit(":", 1)[0]
    return host.strip(".").lower()


def _listed_hosts(raw_hosts: str) -> set:
    return {h.strip().strip(".").lower() for h in (raw_hosts or "").split(",") if h.strip()}


def host_allowed(host_header: str, raw_hosts: str) -> bool:
    """Host 头是否可信。空 Host（HTTP/1.0、部分探针）视作不可信。

    只看主机名部分：端口不参与判定（换端口不改变"是谁在解析这个名字"）。
    """
    host = _host_name(host_header)
    if not host:
        return False
    try:
        ipaddress.ip_address(host)                 # 字面 IP：本项目最常见的访问方式
        return True
    except ValueError:
        pass
    if host == "localhost" or host.endswith(_HOST_SUFFIXES):
        return True
    return host in _listed_hosts(raw_hosts)


# ---------------- Origin 校验：挡别的网站直接连本面板的 WebSocket（2026-12）----------------
#
# Host 校验挡得住"把域名解析到本机"的，挡不住恶意网页直接写死 new WebSocket("ws://<面板IP>:2333/…")：
# 对端是用户自己、Host 是字面 IP，两关都过。WebSocket 不受同源策略限制，NiceGUI 又把 CORS 写死成 '*'，
# 那个网页发的消息会一路送进消息解析。浏览器连 WebSocket 一定带 Origin、且脚本改不了，拿它认人。
_WS_PATH = "/_nicegui_ws/"          # socket.io 的入口：websocket 与 http 轮询两种传输都在这个前缀下


def origin_allowed(origin: str | None, host_header: str, raw_hosts: str) -> bool:
    """这条连接是不是面板自己的页面发起的。没带 Origin 的放行（curl、监控探针不是浏览器，不存在"被网页利用"）。

    只比主机名，不比端口和协议：反代常把 https 域名转到内网 http 端口。Origin 是 `null`（沙箱 iframe、本地文件）
    时取不出主机名，拒绝。反代没有原样转发 Host 时两边对不上 —— 把那个域名填进『允许的访问域名』就放行。"""
    if origin is None:
        return True
    name = _host_name(origin.split("://", 1)[1].split("/", 1)[0]) if "://" in origin else ""
    return bool(name) and (name == _host_name(host_header) or name in _listed_hosts(raw_hosts))


# 【防点击劫持】(2026-12 审计) 网段白名单与 Host 校验都挡不住：恶意网页放一个透明的
# <iframe src="http://<面板IP>:2333/">、把面板的『删除』叠在诱饵按钮下面 —— 对端是用户自己、Host 是字面 IP、
# iframe 里同源的 websocket 照常连上，用户以为点的是诱饵，实际点在面板上。NiceGUI 不发这两个头，
# 这里给每个 HTTP 响应补上；同源嵌套（面板自己嵌自己）照样允许。
_FRAME_HEADERS = ((b"x-frame-options", b"SAMEORIGIN"),
                  (b"content-security-policy", b"frame-ancestors 'self'"))


def _with_frame_guard(send):
    async def wrapped(message):
        if message.get("type") == "http.response.start":
            message = {**message, "headers": [*message.get("headers", ()), *_FRAME_HEADERS]}
        await send(message)
    return wrapped


class SubnetGuard:
    """ASGI 中间件：WEB_ALLOW_CIDRS 非空时，非白名单网段的 HTTP/WS 一律拒；空=网段不设限（Host 头校验照做，见 host_allowed）。

    白名单配了但全解析失败 → nets 为空 → 只有回环能过（fail-closed，但本机仍能进去改回来）。
    配置整个没从库里读出来（建表/迁移失败）→ 同样只放行回环，理由见 __call__ 里的注释。
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket"):
            if not config.loaded_from_db:
                # 【配置根本没从库里读出来】——建表/迁移失败时 main.py 会走停摆分支，
                # 而 load_from_db 恰好在同一个 try 里，一起没跑成。此时内存里是硬编码默认值，
                # WEB_ALLOW_CIDRS 的默认值是空串 = "不限制"，白名单就这么静默失效了：
                # 一个无鉴权、存着 qB 明文密码、能让 qB 往任意目录下载的面板对整个局域网敞开，
                # 而页面上只说"数据库停摆"，一个字不提白名单已经不作数。
                # 本模块 docstring 声明的是 fail-closed，这里把它兑现：读不到配置就只放行回环
                # （本机仍进得去，能到设置页把库修好，锁不死自己）。
                client = scope.get("client")
                if not _allowed(client[0] if client else None, ()):
                    # 【文案必须分开】这一支拒绝的原因是"数据库还没初始化好"，与网段白名单无关。
                    # 用默认那句"你的网段不在允许访问列表内"会把用户支去查路由和防火墙——
                    # 而他可能根本没配过白名单，方向完全错。
                    await self._reject(scope, send, not_ready=True)
                    return
            else:
                raw = (config.WEB_ALLOW_CIDRS or "").strip()
                if raw:
                    client = scope.get("client")
                    if not _allowed(client[0] if client else None, _parse(raw)):
                        await self._reject(scope, send)
                        return
            # 【Host 头校验放在两支【之外】】(R22 修) 挡 DNS 重绑定，理由见上面 host_allowed 处。
            # 第一版把它写进了 `else:`（配置读出来了那一支），于是
            # **`loaded_from_db` 为假时这道防线整个不设防** —— 而那正是重绑定的目标场景：
            # 重绑定之后浏览器发的请求，对端就是受害者本机 127.0.0.1，必然过得了上面那关。
            # 也就是说建表/迁移失败期间（本项目专门为它写了 503 分支和"本机仍进得去改回来"的设计），
            # 攻击页面照样能读页面 HTML、连 /_nicegui_ws/socket.io/。
            # 配置读不出来时 `config.WEB_ALLOW_HOSTS` 取到的是默认空串，
            # 于是只放行字面 IP / localhost / 内网后缀 —— 那正是 fail-closed 该有的样子。
            # 放在网段之后：网段是用户显式配的、更强的意图，先让它给出自己的文案。
            host = next((v.decode("latin-1") for k, v in scope.get("headers") or ()
                         if k == b"host"), "")
            if not host_allowed(host, config.WEB_ALLOW_HOSTS):
                await self._reject(scope, send, bad_host=host)
                return
            if _WS_PATH in scope.get("path", ""):
                origin = next((v.decode("latin-1") for k, v in scope.get("headers") or ()
                               if k == b"origin"), None)
                if not origin_allowed(origin, host, config.WEB_ALLOW_HOSTS):
                    # 反代改写了 Host 时会走到这里：页面能开、却一直显示连接断开，不留一行日志就没处查
                    log.warning("拒绝来自 %r 的 WebSocket 连接（访问用的是 %r）。如果那是你自己的域名，"
                                "用 http://<本机IP>:<端口> 进面板，到设置页把它填进『允许的访问域名』", origin, host)
                    await self._reject(scope, send, bad_origin=origin)
                    return
            if scope["type"] == "http":
                send = _with_frame_guard(send)
        await self.app(scope, receive, send)

    @staticmethod
    async def _reject(scope, send, not_ready: bool = False, bad_host: str = "", bad_origin: str = "") -> None:
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        if bad_host:
            status, body = 403, (
                f"403 Forbidden：不接受 Host 头 {bad_host!r}。\n"
                "这道校验挡的是 DNS 重绑定——把一个域名先解析到攻击者的服务器、"
                "再改答成本机地址，浏览器就会把那个网页当成与本面板同源，"
                "从而在无鉴权的前提下完全接管它。网段白名单挡不住这种攻击（对端确实是你自己）。\n\n"
                f"如果 {bad_host!r} 是你自己的域名：用 http://<本机IP>:<端口> 进面板"
                "（按 IP 访问永远放行），到设置页把它填进『允许的访问域名』。")
        elif bad_origin:
            status, body = 403, (f"403 Forbidden：不接受从 {bad_origin!r} 发起的连接。"
                                 "如果那是你自己的域名，到设置页把它填进『允许的访问域名』。")
        elif not_ready:
            status, body = 503, (
                "503 服务未就绪：数据库初始化失败，安全起见暂时只允许本机访问。\n"
                "这【不是】网段白名单的问题——配置根本没能从数据库读出来，"
                "而白名单的默认值是『不限制』，照原样跑等于把无鉴权面板对整个局域网敞开。\n"
                "排查：journalctl -u autorss -n 50")
        else:
            status, body = 403, "403 Forbidden：你的网段不在允许访问列表内"
        await send({"type": "http.response.start", "status": status,
                    "headers": [(b"content-type", b"text/plain; charset=utf-8")]})
        await send({"type": "http.response.body", "body": body.encode()})


def install(app) -> None:
    """挂到 NiceGUI 的 FastAPI app 上（须在服务器启动前调用）。"""
    app.add_middleware(SubnetGuard)
