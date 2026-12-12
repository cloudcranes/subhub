"""统一订阅控制台 · 后端入口（零依赖 http.server）。端口默认 8788。

仅保留：HTTP handler(H)、__main__、unix socket 服务器、SUBHUB_PREFIX 前缀剥离；
_dispatch 只按顺序调用各 api 组的 handle()。
"""
import gzip
import hmac, ipaddress, json, os, re, secrets, sys, threading, time, urllib.parse, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import socketserver

from core import config, db, state, log
from core.state import HERE, STATIC, PORT, AUTO
from services.scheduler import _scheduler
from api import overview, subs, search, cloud, cd2api, tasks, settings, dashboard, feiniu, downloads, review, runtime, xunlei, library
from api import reap as reap_api
from services import downloader, xunlei_trash

# D4-P2：/__auth 登录失败限速（内存滑动窗口，按来源 IP）。
# 5 分钟内失败 >10 次则拒绝该 IP 的后续登录尝试（429），成功即清零。
_AUTH_FAIL = {}
_AUTH_FAIL_LOCK = threading.Lock()
_AUTH_FAIL_WIN = 300.0
_AUTH_FAIL_MAX = 10


def _auth_fail_hit(ip):
    """记录一次失败，返回该 IP 当前窗口内失败次数。"""
    now = time.time()
    with _AUTH_FAIL_LOCK:
        arr = _AUTH_FAIL.get(ip) or []
        arr = [t for t in arr if now - t < _AUTH_FAIL_WIN]
        arr.append(now)
        _AUTH_FAIL[ip] = arr
        return len(arr)


def _auth_fail_blocked(ip):
    now = time.time()
    with _AUTH_FAIL_LOCK:
        arr = [t for t in (_AUTH_FAIL.get(ip) or []) if now - t < _AUTH_FAIL_WIN]
        _AUTH_FAIL[ip] = arr
        return len(arr) >= _AUTH_FAIL_MAX


def _auth_fail_clear(ip):
    with _AUTH_FAIL_LOCK:
        _AUTH_FAIL.pop(ip, None)


# D1-P2-13：先初始化统一日志，再执行 db.init()（迁移/WAL/回填会落日志），
# 否则 import 期的 DB 初始化日志会写到默认 sink、丢失。幂等，__main__ 再调无害。
try:
    log.setup_logging()
except Exception:
    pass
db.init()
# P0-3：把旧 APPDEST/data 迁到持久化目录（升级即丢的 manifest/overrides/缓存）。
try:
    state.migrate_legacy_data()
except Exception as _e:
    try:
        log.err("app.migrate_legacy_data", _e)
    except Exception:
        pass
# R4-D P1-9 / §6-9：migrate.py 通道缺失自检（live 未设 MIGRATE_PY 时 /api/reap/* 全部失效且无告警）。
try:
    from services import reap as _reap_boot
    _ra_boot = _reap_boot.available() or {}
    if not _ra_boot.get("ok"):
        log.warn("reap.unavailable", "本地清理通道不可用：%s（/api/reap/* 将全部失败）"
                 % _ra_boot.get("reason"))
except Exception as _e:
    try:
        log.warn("reap.selfcheck", _e)
    except Exception:
        pass
# R4-C P1-12：启动期回收上次崩溃遗留的 running manifest（否则 rollback 永久拒绝）。
# 只在进程启动时跑一次；单进程部署下不会误伤本进程正在执行的 apply。
try:
    from services import library_apply as _la_boot
    _la_boot.recover_stale_manifests()
except Exception as _e:
    try:
        log.warn("app.recover_stale_manifests", _e)
    except Exception:
        pass

_API_GROUPS = (cd2api, overview, search, subs, cloud, feiniu, tasks, settings, reap_api, dashboard, downloads, review, runtime, xunlei, library)

# M-11：请求体上限，防止超大 body 打满内存/阻塞处理线程。
_MAX_BODY = 8 * 1024 * 1024  # 8MB


def _sock_timeout():
    """A-40：单连接读写 socket 超时（秒）。防止慢/僵死连接长期占用处理线程。"""
    try:
        v = float(config.g("SUBHUB_SOCK_TIMEOUT", "30") or 30)
        return v if v > 0 else 30.0
    except Exception:
        return 30.0


def _tcp_backlog():
    """P3：TCP listen backlog（默认 128）。"""
    try:
        v = int(config.g("SUBHUB_TCP_BACKLOG", "128") or 128)
        return v if v > 0 else 128
    except Exception:
        return 128


def _tcp_max_conns():
    """P3：并发处理线程数上限（默认 64）。防止海量慢连接堆出无限多线程打爆进程。"""
    try:
        v = int(config.g("SUBHUB_TCP_MAX_CONNS", "64") or 64)
        return v if v > 0 else 64
    except Exception:
        return 64


def _is_local_addr(client_address):
    """判断连接来源是否本机可信（TCP 回环 / unix socket）。

    - unix socket：client_address 为空字符串/None 或本身就是 str → 视为可信。
    - TCP：首元素为 127.0.0.1 / ::1 / 127.x → 可信。
    """
    if not client_address:
        return True
    if isinstance(client_address, str):
        return True
    try:
        ip = str(client_address[0])
    except Exception:
        return True
    if not ip:
        # B-3：TCP 连接拿到空 ip 属异常来源，不能默认本机可信（真正的 unix socket
        # 已在上面 `not client_address` / isinstance(str) 分支处理）。
        return False
    if ip in ("127.0.0.1", "::1", "localhost", "::ffff:127.0.0.1"):
        return True
    return ip.startswith("127.")


def _token_value():
    """访问令牌：委托 core.accesstoken（SUBHUB_TOKEN 或应用目录 access_token.txt）。"""
    from core import accesstoken
    return accesstoken.get_token()


def _cookie_token(headers):
    try:
        c = str(headers.get("Cookie") or "")
    except Exception:
        return ""
    for part in c.split(";"):
        k, _, v = part.strip().partition("=")
        if k.strip() == "subhub_token":
            return v.strip()
    return ""


def _auth_required():
    """是否要求局域网访问令牌（SUBHUB_REQUIRE_AUTH，默认 1=开启）。"""
    return str(config.g("SUBHUB_REQUIRE_AUTH", "1")).strip().lower() in ("1", "true", "yes", "on")


def _unix_requires_token():
    """B4-P0-1：unix 网关路径是否也要求访问令牌（SUBHUB_UNIX_REQUIRE_TOKEN，默认 1=要求）。

    trim_http_cgi 网关无法证明真实来源：任何已登录 fnOS 的账号（含非管理员）都能经
    APPDEST/app.sock 进来，因此默认不再把 unix 连接当「本机可信」——原先
    `_is_local_addr` 对空/str 地址一律放行，使 SUBHUB_REQUIRE_AUTH=1 对网关路径完全失效
    （无需令牌即可 POST /api/settings、/api/reap/preview、读全部订阅与任务）。

    设为 0 可恢复旧行为（仅在确认网关只对管理员开放时使用）。
    """
    try:
        return str(config.g("SUBHUB_UNIX_REQUIRE_TOKEN", "1") or "1").strip().lower() \
            not in ("0", "false", "no", "off")
    except Exception:
        return True


def _cookie_path():
    """Cookie 作用域：只覆盖 SubHub 自己的路径，避免同源 fnOS 应用收到令牌。"""
    prefix = str(os.environ.get("SUBHUB_PREFIX", "/app/subhub") or "").strip()
    if not prefix or prefix == "/":
        return "/"
    if not prefix.startswith("/"):
        prefix = "/" + prefix
    return prefix.rstrip("/") or "/"


def _cookie_secure(headers):
    """HTTPS 下加 Secure；反代需传 X-Forwarded-Proto=https。"""
    try:
        if str(config.g("SUBHUB_COOKIE_SECURE", "0")).strip().lower() in ("1", "true", "yes", "on"):
            return True
    except Exception:
        pass
    try:
        return str(headers.get("X-Forwarded-Proto") or "").strip().lower() == "https"
    except Exception:
        return False


def _auth_cookie_header(token, headers):
    attrs = ["subhub_token=%s" % token, "Path=%s" % _cookie_path(),
             "Max-Age=2592000", "HttpOnly", "SameSite=Lax"]
    if _cookie_secure(headers):
        attrs.append("Secure")
    return "; ".join(attrs)


def _token_eq(provided, token):
    """B4-P2-1：令牌比较走常量时间，避免逐字节比较带来的时序侧信道。"""
    try:
        return bool(provided) and hmac.compare_digest(str(provided).encode("utf-8"),
                                                      str(token).encode("utf-8"))
    except Exception:
        return bool(provided) and str(provided) == str(token)


def _req_authed(client_address, headers, token, query_token="", allow_query=True, unix=False):
    """请求是否通过访问校验：本机回环恒放行；否则要求请求头/Cookie 令牌匹配。

    query_token 仅用于根页面首次登录兼容；API/管理接口必须传 allow_query=False，
    避免令牌进入浏览器历史、反代日志和 Referer。

    B4-P0-1：unix=True（网关转发路径且 SUBHUB_UNIX_REQUIRE_TOKEN 未关）时不再走
    「本机恒放行」捷径，必须出示有效令牌——网关无法证明真实来源是本机。
    """
    if not _auth_required():
        return True
    if not unix and _is_local_addr(client_address):
        return True
    token = str(token or "").strip()
    if not token:
        # M-05：要求鉴权但服务端未配置令牌时，非本机来源必须拒绝（原实现空 token 直接放行，
        # 等于鉴权被静默旁路）。本机回环/unix 已在上方放行，走到这里一定是非本机。
        return False
    provided = ""
    try:
        provided = str(headers.get("X-SubHub-Token") or "")
        if not provided:
            auth = str(headers.get("Authorization") or "")
            if auth.lower().startswith("bearer "):
                provided = auth[7:].strip()
        if not provided and allow_query:
            provided = str(query_token or "").strip()
        if not provided:
            provided = _cookie_token(headers)
    except Exception:
        provided = ""
    return _token_eq(provided, token)


# ── A-01 管理面访问控制 ────────────────────────────────────────────────────────
# 目标：默认不把管理/敏感接口暴露给公网来源；同时不破坏现有局域网访问。
# 策略：管理接口仅允许「私有/本机来源」直连，或携带正确访问令牌；公网来源无令牌一律 403。
# 反代场景可用 SUBHUB_TRUSTED_PROXIES 声明可信代理(逗号分隔IP/`unix`/`*`)，此时读取 X-Forwarded-For。

def _peer_ip(client_address):
    if not client_address:
        return ""
    if isinstance(client_address, str):
        return client_address
    try:
        return str(client_address[0] or "")
    except Exception:
        return ""


def _trusted_proxies():
    try:
        raw = str(config.g("SUBHUB_TRUSTED_PROXIES", "") or "")
    except Exception:
        raw = ""
    return {x.strip().lower() for x in raw.split(",") if x.strip()}


def _effective_client_ip(client_address, headers):
    peer = _peer_ip(client_address)
    tp = _trusted_proxies()
    # B-P2-11：不再支持 "*"（否则任意来源可伪造 X-Forwarded-For: 127.0.0.1 绕过管理面鉴权）；
    # 仅当发起方 peer 显式在 SUBHUB_TRUSTED_PROXIES 列表中，或无 peer 且显式登记 unix 时，
    # 才采信其 XFF。删除死的 `"" in tp` 条件（集合永远不含空串）。
    trusted = (not peer and ("unix" in tp)) or (bool(peer) and peer.lower() in tp)
    if trusted:
        xff = ""
        try:
            xff = str(headers.get("X-Forwarded-For") or headers.get("X-Real-IP") or "").strip()
        except Exception:
            xff = ""
        if xff:
            # SEC-R5-06：XFF 是「客户端, 代理1, 代理2…」逐跳追加的，最左段由客户端自填。
            # 取最左段可被 `X-Forwarded-For: 127.0.0.1` 直接伪造成回环。改为从右向左
            # 剥离已登记的可信代理，返回第一个不可信跳。
            hops = [x.strip() for x in xff.split(",") if x.strip()]
            for hop in reversed(hops):
                if hop.lower() not in tp:
                    return hop
            return hops[0]
    return peer


def _ip_is_private(ip):
    """私有/本机判断：localhost/回环/RFC1918/链路本地 视为可信内网来源。

    B-3：空 ip 不再判可信（unix socket 已在 `_is_local_effective` 前置短路，不依赖此函数）。
    """
    ip = str(ip or "").strip()
    if ip == "localhost":
        return True
    try:
        a = ipaddress.ip_address(ip)
        return bool(a.is_private or a.is_loopback or a.is_link_local)
    except Exception:
        return False


def _ip_is_loopback(ip):
    """A-05/D-01：仅回环/unix 视为本机可信；不再把 RFC1918 私网整体当本机。"""
    ip = str(ip or "").strip()
    if ip == "localhost":
        return True
    try:
        return bool(ipaddress.ip_address(ip).is_loopback)
    except Exception:
        # B-3：空 ip（异常客户端地址）不再返回 True；空/无法解析一律判非本机。
        return False


def _is_local_effective(client_address, headers):
    """A-05/D-01：经可信代理解析后的真实来源，仅回环/unix 视为本机可信。"""
    # B-3：真正的 unix socket（地址为空或 str）才算本机；TCP 链路的空 ip 不再默认可信。
    if not client_address or isinstance(client_address, str):
        return True
    return _ip_is_loopback(_effective_client_ip(client_address, headers))


def _is_unix_conn(handler):
    """请求是否来自 APPDEST/app.sock（fnOS trim_http_cgi 网关转发路径）。

    网关路径无法证明真实来源是本机：任何已登录 fnOS 的账号（含非管理员）都会经它进来，
    所以它不能当作「本机可信」来发放访问令牌。
    """
    try:
        return bool(getattr(getattr(handler, "server", None), "is_unix", False))
    except Exception:
        return False


def _token_disclosure_allowed(handler, client_address, headers):
    """访问令牌明文下发闸门。

    默认（SUBHUB_TOKEN_DISCLOSURE=loopback）只允许回环 TCP 直连；unix 网关路径一律拒绝，
    避免非管理员 fnOS 账号经网关拿到令牌后越权。
    飞牛桌面端提示依赖网关路径时，可设 SUBHUB_TOKEN_DISCLOSURE=local 恢复旧行为。
    """
    try:
        mode = str(config.g("SUBHUB_TOKEN_DISCLOSURE", "loopback") or "loopback").strip().lower()
    except Exception:
        mode = "loopback"
    if mode in ("local", "1", "true", "yes", "on"):
        # 恢复旧行为：unix 网关与回环都放行。B-3 收紧的只是「空 ip 的异常 TCP 来源」，
        # 真 unix 网关由 _is_unix_conn 识别后在此显式放行。
        if _is_unix_conn(handler):
            return True
        return _is_local_effective(client_address, headers)
    if _is_unix_conn(handler):
        return False
    return _is_local_effective(client_address, headers)


_LAN_WRITE_PATHS = frozenset({
    "/api/pan/subscriptions/batch/run",
    "/api/pan/subscriptions/stop",
    "/api/pan/subscriptions/cancel",
    "/api/pan/transfer/stop",
    "/api/pan/transfer/cancel",
})
_LAN_WRITE_RUN_RE = re.compile(r"^/api/pan/subscriptions/\d+/run$")


def _is_lan_write_path(path):
    p = str(path or "")
    return p in _LAN_WRITE_PATHS or bool(_LAN_WRITE_RUN_RE.fullmatch(p))


def _is_trusted_lan_write(client_address, headers, path):
    """显式开启 SUBHUB_TRUST_LAN_WRITES=1 时，允许 RFC1918/链路本地来源执行订阅执行/停止。

    只覆盖 run/stop 精确路径；创建、更新、删除订阅以及 /api/settings、/api/reap、/api/cloud
    等管理/破坏性路径仍由原令牌校验与 _mgmt_allowed 保护。
    """
    if not _is_lan_write_path(path):
        return False
    try:
        if str(config.g("SUBHUB_TRUST_LAN_WRITES", "0") or "0").strip() != "1":
            return False
    except Exception:
        return False
    return _ip_is_private(_effective_client_ip(client_address, headers))


def handler_mgmt_denied(h):
    """A-01：供 api 子模块在 handler 内做兜底管理面鉴权（直接调用 handler 绕过 _dispatch 时）。

    非回环来源且无有效访问令牌 → True（应拒绝）。回环/unix/空地址或携带正确令牌 → False。
    """
    ca = getattr(h, "client_address", None)
    headers = getattr(h, "headers", {}) or {}
    try:
        tok = _token_value()
    except Exception:
        tok = ""
    try:
        # B4-P0-1：unix 网关路径同样要求令牌（网关无法证明真实来源是本机）
        return not _mgmt_allowed(ca, headers, tok, "",
                                 unix=bool(_is_unix_conn(h)) and _unix_requires_token())
    except Exception:
        # D4-P2：鉴权判定异常时 fail-closed（视为应拒绝），避免异常绕过管理面。
        return True


def _provided_token(headers, query_token="", allow_query=True):
    provided = ""
    try:
        provided = str(headers.get("X-SubHub-Token") or "")
        if not provided:
            auth = str(headers.get("Authorization") or "")
            if auth.lower().startswith("bearer "):
                provided = auth[7:].strip()
        if not provided and allow_query:
            provided = str(query_token or "").strip()
        if not provided:
            provided = _cookie_token(headers)
    except Exception:
        provided = ""
    return provided


# 管理/敏感接口前缀（匹配模块或子路径）
_MGMT_PREFIXES = ("/api/settings", "/api/app/restart", "/api/cloudstatus", "/api/auto", "/api/sources",
                  "/api/xunlei/trash", "/api/cd2", "/api/reap", "/api/cloud")

# 只读预演用的 POST 路径白名单：这里只放「真正无副作用」的路径。
# Phase4：batch/plan 与 batch/plan/cancel 并非只读——batch/plan 会写 DB job 并异步
# 扫 123 目录 + TMDB（打上游配额），cancel 会按 job id 改任意任务状态（无归属校验）。
# 因此把二者移出免令牌白名单，改由常规令牌/本地回环校验保护（登录浏览器带
# subhub_token Cookie 仍可用；纯 LAN 无令牌写请求被拒）。
# 免鉴权的只读探针：/api/health 只回 ok/db/uptime/version，无敏感信息。
# R4-P0-1 把 unix 网关也纳入令牌校验后，应用中心/网关经 app.sock 探活会拿到 401 而误判
# 服务异常，故显式豁免（仅 GET，不影响其它 /api/* 读闸）。
_PUBLIC_API_PATHS = frozenset({"/api/health"})
_READONLY_POST_PATHS = frozenset()


def _is_readonly_post(path):
    return str(path or "") in _READONLY_POST_PATHS


def _is_mgmt_path(path):
    for pfx in _MGMT_PREFIXES:
        if path == pfx or path.startswith(pfx + "/"):
            return True
    return False


def _mgmt_allowed(client_address, headers, token, query_token="", allow_query=True, unix=False):
    if _auth_required():
        return _req_authed(client_address, headers, token, query_token,
                           allow_query=allow_query, unix=unix)
    if not unix and _is_local_effective(client_address, headers):
        return True
    tok = str(token or "").strip()
    if tok:
        provided = _provided_token(headers, query_token, allow_query=allow_query)
        return _token_eq(provided, tok)
    return False


def _login_page():
    # R5E-05：action 必须是带前缀的绝对路径。旧实现用相对 "__auth"，以
    # http://host:8788/app/subhub（无尾斜杠）打开时浏览器解析成 /app/__auth，
    # 不命中前缀内的登录分支，提交即失败。
    action = (_cookie_path().rstrip("/") or "") + "/__auth"
    return ("""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>SubHub · 访问校验</title>
<style>body{font-family:system-ui,-apple-system,"PingFang SC",sans-serif;background:#0b0f16;color:#e6edf3;
display:flex;min-height:100vh;align-items:center;justify-content:center;margin:0}
.card{background:#141b25;border:1px solid #263241;border-radius:14px;padding:28px 26px;width:320px;box-shadow:0 8px 30px rgba(0,0,0,.4)}
h1{font-size:16px;margin:0 0 6px}p{color:#8b98a9;font-size:12px;margin:0 0 16px}
input{width:100%;box-sizing:border-box;padding:10px 12px;border-radius:9px;border:1px solid #2d3a4b;background:#0f1620;color:#e6edf3;font-size:14px}
button{margin-top:12px;width:100%;padding:10px;border:0;border-radius:9px;background:#3b82f6;color:#fff;font-size:14px;cursor:pointer}
.err{color:#f87171;font-size:12px;margin-top:10px;display:none}</style></head>
<body><form class="card" method="post" action="__SUBHUB_AUTH_ACTION__">
<h1>SubHub 访问校验</h1><p>请输入访问令牌（在飞牛桌面端设置中查看，或查看应用目录 access_token.txt）。</p>
<input name="token" type="password" autofocus autocomplete="off" placeholder="访问令牌">
<button type="submit">进入</button><div class="err">令牌不正确</div></form></body></html>""".replace("__SUBHUB_AUTH_ACTION__", action), "text/html; charset=utf-8")


class _BodyError(Exception):
    """请求体解析错误：畸形 Content-Length→400；超过上限→413。"""

    def __init__(self, code, msg):
        super().__init__(msg)
        self.code = code
        self.msg = msg


def _redact_path(path):
    """D4-P2：访问日志脱敏——把 query 里的 token/token 类参数打码，避免明文令牌落盘。"""
    try:
        s = str(path or "")
        if "?" not in s:
            return s
        base, _, qs = s.partition("?")
        parts = urllib.parse.parse_qsl(qs, keep_blank_values=True)
        out = []
        for k, v in parts:
            if k.lower() in ("token", "access_token", "auth", "jwt", "key", "api_key"):
                out.append("%s=***" % k)
            else:
                out.append("%s=%s" % (k, v))
        return base + "?" + "&".join(out)
    except Exception:
        return str(path or "")


def _access_log(reqid, method, path, status, ms):
    """M-10+A-22：结构化访问日志（reqid/方法/路径/状态码/耗时），写 stderr 与 app.log。"""
    path = _redact_path(path)
    line = "%s %s -> %s %dms reqid=%s" % (method, path, status, int(ms), reqid)
    try:
        sys.stderr.write("[access] %s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), line))
        sys.stderr.flush()
    except Exception:
        pass
    try:
        log.info("access", line)
    except Exception:
        pass


_GZ_CACHE = {}
_GZ_LOCK = threading.Lock()


def _gzip_cached(path, st, raw):
    """P2-26：静态资源 gzip 结果按 (路径, mtime, 大小) 缓存，避免每次请求重压。"""
    key = (path, st.st_mtime_ns, st.st_size)
    with _GZ_LOCK:
        hit = _GZ_CACHE.get(key)
    if hit is not None:
        return hit
    try:
        out = gzip.compress(raw, compresslevel=6)
    except Exception:
        return None
    with _GZ_LOCK:
        if len(_GZ_CACHE) >= 256:
            _GZ_CACHE.clear()
        _GZ_CACHE[key] = out
    return out


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _accepts_gzip(self):
        try:
            return "gzip" in (self.headers.get("Accept-Encoding") or "").lower()
        except Exception:
            return False

    def _json(self, code, obj):
        b = json.dumps(obj, ensure_ascii=False).encode()
        self._status = code
        self._resp_started = True
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        # P2-26：JSON 响应按 Accept-Encoding 压缩（≥1KB 才压，小响应压了反而更大）
        gz = False
        if len(b) >= 1024 and self._accepts_gzip():
            try:
                b = gzip.compress(b, compresslevel=6)
                gz = True
            except Exception:
                pass
        if gz:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(b)))
        self.send_header("X-Request-Id", getattr(self, "_reqid", "") or "")
        self.end_headers()
        try:
            self.wfile.write(b)
        except (BrokenPipeError, ConnectionResetError):
            # 客户端已断开（关页面/切路由）属正常现象：吞掉，别在 500 处理里再抛一次。
            self.close_connection = True

    def _html(self, code, html, ctype="text/html; charset=utf-8"):
        b = (html or "").encode("utf-8", "ignore")
        self._status = code
        self._resp_started = True
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.send_header("X-Request-Id", getattr(self, "_reqid", "") or "")
        self.end_headers()
        try:
            self.wfile.write(b)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def _file(self, rel, ctype):
        # M-01(P0)：静态资源目录穿越防护。
        # 先做 URL 解码，再拒绝 NUL / 绝对路径 / 任意 `..` 段；
        # 最终 realpath 必须落在 STATIC 目录内（含末尾分隔符），否则一律 404。
        base = os.path.realpath(STATIC)
        rel = urllib.parse.unquote(rel or "")
        segs = re.split(r"[\\/]+", rel)
        unsafe = ("\x00" in rel) or os.path.isabs(rel) or rel.startswith(("/", "\\")) \
            or any(seg == ".." for seg in segs)
        p = os.path.realpath(os.path.join(base, rel))
        if unsafe or not (p == base or p.startswith(base + os.sep)):
            return self._json(404, {"error": "not found"})
        if not os.path.isfile(p):
            return self._json(404, {"error": "not found"})
        try:
            st = os.stat(p)
        except OSError:
            return self._json(404, {"error": "not found"})
        with open(p, "rb") as f:
            b = f.read()
        if ctype is None:
            ctype = "text/html" if rel.endswith(".html") else (
                "application/javascript" if rel.endswith(".js") else (
                    "text/css" if rel.endswith(".css") else "application/octet-stream"))
        # P2-26：.js / .css 走 gzip + 缓存校验。
        #   带 ?v=版本 的地址（index.html 加载器生成）URL 唯一 → 一年强缓存 immutable；
        #   不带版本的手输地址 → no-cache，每次用 ETag 协商，避免升级后拿到旧文件。
        is_asset = os.path.splitext(rel)[1].lower() in (".js", ".css")
        cc = None
        etag = None
        if rel == "index.html":
            cc = "no-cache, no-store, must-revalidate"
        elif is_asset:
            try:
                _has_v = bool(urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get("v"))
            except Exception:
                _has_v = False
            cc = "public, max-age=31536000, immutable" if _has_v else "no-cache"
            etag = 'W/"%x-%x"' % (st.st_mtime_ns, st.st_size)
            try:
                inm = self.headers.get("If-None-Match") or ""
            except Exception:
                inm = ""
            if inm == "*" or etag in [x.strip() for x in inm.split(",")]:
                self._status = 304
                self._resp_started = True
                self.send_response(304)
                self.send_header("ETag", etag)
                self.send_header("Cache-Control", cc)
                self.send_header("Vary", "Accept-Encoding")
                self.end_headers()
                return
        body = b
        gz = False
        if is_asset and self._accepts_gzip():
            z = _gzip_cached(p, st, b)
            if z is not None:
                body, gz = z, True
        self._status = 200
        self._resp_started = True
        self.send_response(200)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        if cc:
            self.send_header("Cache-Control", cc)
        if is_asset:
            self.send_header("ETag", etag)
            self.send_header("Vary", "Accept-Encoding")
        if gz:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Request-Id", getattr(self, "_reqid", "") or "")
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        # M-11：Content-Length 解析、长度上限、读取全部纳入受控异常，避免裸 int()/read 崩溃。
        cl = self.headers.get("Content-Length")
        try:
            n = int(cl) if cl not in (None, "") else 0
        except (TypeError, ValueError):
            raise _BodyError(400, "invalid Content-Length")
        if n < 0:
            raise _BodyError(400, "invalid Content-Length")
        if n > _MAX_BODY:
            raise _BodyError(413, "request body too large")
        raw = self.rfile.read(n) if n else b""
        if not raw:
            return {}
        try:
            return json.loads(raw)
        except Exception:
            # 非 JSON（如登录表单 application/x-www-form-urlencoded）保留原始字节供上层解析
            ct = str(self.headers.get("Content-Type") or "")
            if "application/x-www-form-urlencoded" in ct or "text/plain" in ct:
                return {"_raw": raw}
            return {}

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_DELETE(self):
        self._dispatch("DELETE")

    def do_PUT(self):
        # M-12：补齐 PUT（订阅更新 handler 已支持 POST/PUT，此前因缺 do_PUT 成死分支）。
        self._dispatch("PUT")

    def _dispatch(self, method):
        p = urllib.parse.urlparse(self.path)
        path = p.path
        _prefix = os.environ.get("SUBHUB_PREFIX", "/app/subhub")
        if path == _prefix or path.startswith(_prefix + "/"):
            path = path[len(_prefix):] or "/"
        q = urllib.parse.parse_qs(p.query)
        # M-10：每个请求分配 reqid，记录耗时/状态码，便于串联日志与前端报错。
        reqid = uuid.uuid4().hex[:12]
        self._reqid = reqid
        self._status = None
        # D4-P2：标记响应是否已开始写，避免异常兜底再写一份 500 破坏响应流。
        self._resp_started = False
        _t0 = time.time()
        try:
            _tok = _token_value()
            _ca = getattr(self, "client_address", None)
            _qtok = ""
            try:
                _qtok = (q.get("token") or [""])[0]
            except Exception:
                _qtok = ""
            _need = _auth_required()
            # B4-P0-1：unix 网关路径默认不再当「本机可信」，必须出示有效令牌
            # （SUBHUB_UNIX_REQUIRE_TOKEN=0 可恢复旧行为）。
            _unix = bool(_is_unix_conn(self)) and _unix_requires_token()
            # A-01/D-01：非回环来源的写请求一律要求有效访问令牌（即便 SUBHUB_REQUIRE_AUTH 默认关闭）。
            # 回环直连不受影响；绑定 0.0.0.0 时局域网写操作必须带 X-SubHub-Token/Bearer。
            if method in ("POST", "PUT", "DELETE") and path not in ("/__auth",) and not _is_readonly_post(path):
                _local_ok = (not _unix) and _is_local_effective(_ca, self.headers)
                if not _local_ok and not _is_trusted_lan_write(_ca, self.headers, path):
                    _prov = _provided_token(self.headers, _qtok, allow_query=False)
                    if not (_tok and _token_eq(_prov, _tok)):
                        return self._json(401, {"ok": False, "error": "unauthorized", "reqid": reqid})
            # A-01：管理/敏感接口对公网来源默认拒绝（私有/本机或正确令牌才放行）。
            if _is_mgmt_path(path) and not _mgmt_allowed(_ca, self.headers, _tok, _qtok,
                                                         allow_query=False, unix=_unix):
                return self._json(403, {"ok": False, "error": "forbidden", "reqid": reqid})
            # 默认要求鉴权；写请求 + 全部 /api/* 读请求需要访问令牌（本机回环免鉴权）。
            if _need and method in ("POST", "PUT", "DELETE") and path not in ("/__auth",):
                if not _req_authed(_ca, self.headers, _tok, _qtok, allow_query=False, unix=_unix):
                    return self._json(401, {"ok": False, "error": "unauthorized", "reqid": reqid})
            # 请求体读取移入 try：畸形 Content-Length/超限由 _BodyError 统一转成 4xx。
            body = self._body() if method != "GET" else {}
            # 访问校验页：POST /__auth 校验令牌并下发 Cookie（供局域网浏览器免每次输入）。
            if _need and path == "/__auth" and method == "POST":
                _aip = str((_ca[0] if isinstance(_ca, (tuple, list)) else _ca) or "")
                if _auth_fail_blocked(_aip):
                    return self._json(429, {"ok": False, "error": "too many attempts, retry later", "reqid": reqid})
                provided = ""
                try:
                    ct = str(self.headers.get("Content-Type") or "")
                    if "application/json" in ct:
                        provided = str((body or {}).get("token") or "").strip()
                    else:
                        raw = body if isinstance(body, (bytes, bytearray)) else b""
                        if isinstance(body, dict) and body.get("_raw"):
                            raw = body["_raw"]
                        fs = urllib.parse.parse_qs((raw or b"").decode("utf-8", "ignore"))
                        provided = (fs.get("token") or [""])[0].strip()
                    if not provided:
                        provided = str(self.headers.get("X-SubHub-Token") or "").strip()
                except Exception:
                    provided = ""
                if _tok and _token_eq(provided, _tok):
                    _auth_fail_clear(_aip)
                    self.send_response(303)
                    self.send_header("Set-Cookie", _auth_cookie_header(_tok, self.headers))
                    self.send_header("Location", (_cookie_path().rstrip("/") or "") + "/")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    self._status = 303
                    return True
                _auth_fail_hit(_aip)
                # R5E-06：登录失败要回登录页（401），旧实现丢弃 html、回裸 JSON，
                # 页面里的「令牌不正确」永远不显示。
                html, ctype = _login_page()
                return self._html(401, html)
            # 本机可查询访问令牌（供飞牛桌面端提示，不对外暴露）。
            # 网关（unix socket）路径默认拒绝：非管理员 fnOS 账号也能经网关进来。
            if method == "GET" and path == "/api/access_token":
                if not _token_disclosure_allowed(self, _ca, self.headers):
                    return self._json(403, {"ok": False, "error": "local only", "reqid": reqid})
                return self._json(200, {"ok": True, "token": _tok})
            if method == "GET" and path in ("/", "/index.html"):
                if _need and not _req_authed(_ca, self.headers, _tok, _qtok, allow_query=True, unix=_unix):
                    html, ctype = _login_page()
                    return self._html(200, html)
                # 首次用 ?token= 访问：校验通过后下发 Cookie 并重定向到无 token 的地址
                if ((not _is_local_addr(_ca)) or _unix) and _qtok and _tok and _token_eq(_qtok, _tok):
                    loc = p.path or "/"
                    self.send_response(303)
                    self.send_header("Set-Cookie", _auth_cookie_header(_tok, self.headers))
                    self.send_header("Location", loc)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    self._status = 303
                    return True
                return self._file("index.html", "text/html")
            if method == "GET" and path.startswith("/static/"):
                return self._file(path[len("/static/"):], None)
            if _need and path.startswith("/api/") and path not in _PUBLIC_API_PATHS \
                    and not _req_authed(_ca, self.headers, _tok, _qtok,
                                        allow_query=False, unix=_unix):
                return self._json(401, {"ok": False, "error": "unauthorized", "reqid": reqid})
            for grp in _API_GROUPS:
                if grp.handle(self, path, method, q, body):
                    return
            return self._json(404, {"error": "no route"})  # B-P2-13：不回显请求 path
        except _BodyError as e:
            try:
                log.warn("http.body", e, "reqid=%s %s %s code=%s" % (reqid, method, path, e.code))
            except Exception:
                pass
            return self._json(e.code, {"ok": False, "error": e.msg, "reqid": reqid})
        except (BrokenPipeError, ConnectionResetError) as e:
            # 客户端提前断开不该产生完整 traceback（历史日志里 236 条 Traceback 绝大多数是它）。
            try:
                log.info("http.abort", "reqid=%s %s %s: %s" % (reqid, method, path, e.__class__.__name__))
            except Exception:
                pass
            return True
        except Exception as e:
            # M-10+A-22：对外仅返回通用错误码，细节（含 reqid + traceback）进 stderr 与 app.log。
            import traceback
            sys.stderr.write("[error] reqid=%s %s %s: %s\n" % (reqid, method, path, e))
            traceback.print_exc()
            try:
                log.err("http.500", e, "reqid=%s %s %s" % (reqid, method, path))
            except Exception:
                pass
            # D4-P2：响应已开始写出时不再补写 500（会拼出第二份响应/破坏帧），仅关闭连接。
            if getattr(self, "_resp_started", False):
                self.close_connection = True
                return True
            return self._json(500, {"ok": False, "error": "internal server error", "reqid": reqid})
        finally:
            _access_log(reqid, method, self.path, self._status or 0,
                        (time.time() - _t0) * 1000.0)


class _UnixHTTPServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True
    # 供 _is_unix_conn 识别网关转发路径（令牌下发闸门用）
    is_unix = True


class _TcpHTTPServer(ThreadingHTTPServer):
    """P3：TCP 前置服务器。

    - request_queue_size 默认 5 太小，突发连接会被内核拒绝；放大到 128。
    - ThreadingHTTPServer 会为每个连接开线程且无上限，海量慢连接可把进程打爆；
      这里用信号量约束并发处理线程数（超出则阻塞 accept，交由 request_queue 排队）。
    """
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, *a, **kw):
        ThreadingHTTPServer.__init__(self, *a, **kw)
        self.request_queue_size = _tcp_backlog()
        self._conn_sem = threading.BoundedSemaphore(_tcp_max_conns())

    def process_request(self, request, client_address):
        if not self._conn_sem.acquire(blocking=True, timeout=30):
            # 30s 仍拿不到处理线程：直接拒绝该连接，避免无限堆积线程。
            try:
                self.shutdown_request(request)
            except Exception:
                pass
            return
        try:
            ThreadingHTTPServer.process_request(self, request, client_address)
        except Exception:
            self._conn_sem.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            ThreadingHTTPServer.process_request_thread(self, request, client_address)
        finally:
            try:
                self._conn_sem.release()
            except Exception:
                pass


def _serve_unix():
    """在 APPDEST/app.sock 上提供 HTTP，供 fnOS trim_http_cgi 网关转发 /app/subhub/*。"""
    sock = os.path.join(HERE, "app.sock")
    try:
        if os.path.exists(sock):
            os.unlink(sock)
        usrv = _UnixHTTPServer(sock, H)
        try:
            os.chmod(sock, 0o660)
        except Exception:
            pass
        print("subhub unix socket on %s" % sock, flush=True)
        usrv.serve_forever()
    except Exception as e:
        print("unix socket serve failed: %s" % e, flush=True)


def _runtime_cleanup_loop():
    """D-06/D-22/D-23：启动后周期性清理运行时残留：qbt 暂存孤儿目录、CD2 中转槽、
    spool 陈旧文件。无论对应下载开关是否启用都执行（历史 spool 也需回收），
    首次延迟以避开启动期网络/配置初始化，之后每 6 小时一次。"""
    time.sleep(120)
    while True:
        try:
            from services import qbt_vps as _qbt
            _qbt.cleanup_staging_ttl()
        except Exception as e:
            try:
                log.err("app.cleanup.qbt_staging", e)
            except Exception:
                pass
        try:
            from services import cd2x as _cd2x
            _cd2x.clean_root()
        except Exception as e:
            try:
                log.err("app.cleanup.cd2_root", e)
            except Exception:
                pass
        try:
            from services import xunlei_local as _xl
            _xl.cleanup_spool_ttl()
        except Exception as e:
            try:
                log.err("app.cleanup.spool", e)
            except Exception:
                pass
        time.sleep(6 * 3600)


def _db_backup_loop():
    """P0-4：每日在线备份 + 完整性检查 + 只保留最近 7 份。

    首次延迟 10 分钟（避开启动高峰），之后每 24 小时一次。备份失败只记日志，
    不阻塞主流程；完整性检查非 ok 时按 err 记日志便于告警。
    """
    time.sleep(600)
    while True:
        try:
            res = db.backup()
            if res.get("ok"):
                try:
                    db.prune_backups(7)
                except Exception:
                    pass
                # D6-P2：顺带裁剪历史 job/notif，防止无界增长。
                try:
                    pr = db.prune_history()
                    log.info("db.prune_history", "jobs=%s notifs=%s" % (pr.get("jobs"), pr.get("notifs")))
                except Exception:
                    pass
                log.info("db.backup", "ok path=%s bytes=%s" % (res.get("path"), res.get("bytes")))
            else:
                log.err("db.backup.fail", None, "path=%s err=%s integrity=%s" % (
                    res.get("path"), res.get("error"), res.get("integrity")))
                # 备份失败此前只写日志、无人知晓；补告警（带冷却，24h 循环不会刷屏）。
                try:
                    from core import alert as _alert
                    _alert.fire("db.backup",
                                "SubHub 数据库备份失败",
                                "path=%s\nerr=%s\nintegrity=%s\n连续失败会导致回滚点缺失，请尽快处理。" % (
                                    res.get("path"), res.get("error"), res.get("integrity")))
                except Exception:
                    pass
        except Exception as e:
            try:
                log.err("db.backup.loop", e)
            except Exception:
                pass
            try:
                from core import alert as _alert
                _alert.fire("db.backup.loop", "SubHub 备份循环异常", str(e)[:300])
            except Exception:
                pass
        time.sleep(24 * 3600)


if __name__ == "__main__":
    # A-26：启动时显式初始化统一日志（幂等；轮转/级别可配置）
    try:
        log.setup_logging()
    except Exception:
        pass
    # A-40：为所有连接设置 socket 读写超时，避免慢/僵死连接长期占用处理线程；
    # 进程退出时恢复原值（便于测试/嵌入复用）。
    _prev_sock_timeout = getattr(H, "timeout", None)
    try:
        H.timeout = _sock_timeout()
    except Exception:
        pass
    # A-01/D-01：默认只绑回环；需局域网访问时显式设置 SUBHUB_BIND=0.0.0.0。
    _bind = (config.g("SUBHUB_BIND", "127.0.0.1") or "127.0.0.1").strip() or "127.0.0.1"
    if _bind not in ("127.0.0.1", "localhost", "::1"):
        if not _auth_required():
            print("[security] WARNING: SUBHUB_BIND=%s 绑定非回环地址但 SUBHUB_REQUIRE_AUTH 未开启；"
                  "建议设置 SUBHUB_REQUIRE_AUTH=1，且所有非回环写请求仍需有效访问令牌。" % _bind, flush=True)
        if not _token_value():
            print("[security] WARNING: 未配置访问令牌（SUBHUB_TOKEN / access_token.txt），非回环写请求将被拒绝。", flush=True)
    # FIX-P0-1/D1-P1-4：先绑定端口、再降权限、最后才启动任何后台线程。
    # 原实现把 _scheduler/downloader/xunlei 等线程在 setuid/setgid 之前启动，
    # 降权后这些已运行线程无法再变更属主上下文，且 setuid 前创建的线程仍持有 root
    # 能力——与"运行期降权"的意图相悖。这里调整为「绑定 → 降权 → 起线程」。
    srv = _TcpHTTPServer((_bind, int(PORT)), H)
    _drop_gid = (config.g("SUBHUB_DROP_GID", "") or "").strip()
    _drop_uid = (config.g("SUBHUB_DROP_UID", "") or "").strip()
    if _drop_gid:
        try:
            os.setgroups([])   # 先清空附加组，避免降权后仍残留 root 的附加组权限
        except Exception:
            pass
        try:
            os.setgid(int(_drop_gid))
            print("dropped gid -> %s" % _drop_gid, flush=True)
        except Exception as _e:
            print("setgid failed: %s" % _e, flush=True)
    if _drop_uid:
        try:
            os.setuid(int(_drop_uid))
            print("dropped uid -> %s" % _drop_uid, flush=True)
        except Exception as _e:
            print("setuid failed: %s" % _e, flush=True)
    # ——— 降权之后才启动后台线程 ———
    threading.Thread(target=_scheduler, daemon=True).start()
    # D-29：meta 预热/刷新统一由 api.subs 的单一调度器负责（已与旧 _warm_meta_loop 合并）。
    try:
        subs._start_meta_warm()
    except Exception:
        pass
    threading.Thread(target=_runtime_cleanup_loop, daemon=True).start()
    threading.Thread(target=_db_backup_loop, daemon=True).start()

    def _cd2_probe():
        """启动自检：CD2 鉴权失效会让所有 cs 转存/空间检查静默降级，必须留痕。"""
        try:
            from integrations import cd2 as _cd2
            _ok, _msg = _cd2.auth_ok()
            if not _ok:
                log.err("cd2.auth", None, _msg + "（CD2_BASE=%s）" % (config.g("CD2_BASE", "") or ""))
            else:
                log.info("cd2.auth", "CD2 鉴权正常（CD2_BASE=%s）" % (config.g("CD2_BASE", "") or ""))
        except Exception as e:
            log.err("cd2.auth", e, "CD2 启动自检失败")

    threading.Thread(target=_cd2_probe, daemon=True).start()
    # D-24：旧 qBittorrent 式下载器默认关闭，仅在显式开启时启动其后台工作线程。
    _legacy_dl = str(config.g("SUBHUB_ENABLE_LEGACY_DOWNLOADER", "0") or "0").strip().lower() in ("1", "true", "yes", "on")
    if _legacy_dl:
        downloader.start()
    xunlei_trash.start()
    threading.Thread(target=_serve_unix, daemon=True).start()
    print("subhub on %s:%d (AUTO=%s, token=%s, auth=%s)" % (_bind, PORT, AUTO, "on" if _token_value() else "off", "required" if _auth_required() else "off"), flush=True)
    try:
        srv.serve_forever()
    finally:
        # A-40：进程结束时恢复 socket 超时设置
        try:
            H.timeout = _prev_sock_timeout
        except Exception:
            pass
