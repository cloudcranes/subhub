"""设置 / 自动调度开关 / 应用重启 API。"""

import hmac
import ipaddress
import os
import re
import tempfile
import threading

from core import config, db, log
from core.errtext import safe_err

# .env 读改写串行化 + 原子替换：避免并发保存互相覆盖、避免中断留下半截配置。
# .env 内含全部网盘 Cookie/Token，写坏会导致整个系统不可用且不可自愈。
_ENV_WLOCK = threading.RLock()


def _atomic_write_lines(envfile, out):
    d = os.path.dirname(envfile) or "."
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".env.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write("\n".join(out) + "\n")
            f.flush()
            os.fsync(f.fileno())
        try:
            # A-16：.env 含密钥，固定 0600（不再沿用可能过宽的旧权限）
            os.chmod(tmp, 0o600)
            # A-16：非 app 根的数据目录收紧到 0700；app 根不改（避免破坏 fnOS 网关访问）
            try:
                if os.path.realpath(d) != os.path.realpath(HERE):
                    os.chmod(d, 0o700)
            except Exception:
                pass
        except Exception:
            pass
        os.replace(tmp, envfile)
    except Exception:
        try:
            os.unlink(tmp)
        except Exception:
            pass
        raise
from core.config import CATEGORY_CID, EMBY_CID
from core.state import HERE, AUTO_STATE


def _is_local(h):
    """A-05：仅回环 / unix socket / 空地址 视为本机（不再把 RFC1918 私网整体当本机）。

    用于「仅本机可读访问令牌 / 重置」等敏感操作；绑定 0.0.0.0 后，局域网 IP 访问设置
    敏感接口返回 403，避免令牌与配置泄露。可信代理场景用 SUBHUB_TRUSTED_PROXIES 读取
    X-Forwarded-For / X-Real-IP 还原真实来源。
    """
    ca = getattr(h, "client_address", None)
    # B-3：真正 unix socket（地址为空或 str）才在「空 host」时视为本机。
    _is_unix = (not ca) or isinstance(ca, str)
    try:
        host = ca[0] if isinstance(ca, (tuple, list)) else ("" if not ca else str(ca))
    except Exception:
        host = ""
    host = str(host or "").strip()
    try:
        raw = str(config.g("SUBHUB_TRUSTED_PROXIES", "") or "")
    except Exception:
        raw = ""
    tp = {x.strip().lower() for x in raw.split(",") if x.strip()}
    trusted = ("*" in tp) or (not host and _is_unix and ("unix" in tp)) or (bool(host) and host.lower() in tp)
    if trusted:
        try:
            hdrs = getattr(h, "headers", None) or {}
            xff = str(hdrs.get("X-Forwarded-For") or hdrs.get("X-Real-IP") or "").strip()
        except Exception:
            xff = ""
        if xff:
            host = xff.split(",")[0].strip()
    if not host:
        # B-3：空地址仅当来自 unix socket 时视为本机；TCP 空 ip 不再默认可信。
        return bool(_is_unix)
    if host == "localhost":
        return True
    try:
        return bool(ipaddress.ip_address(host).is_loopback)
    except Exception:
        return False


def _on(v, default="1"):
    return str(v if v not in (None, "") else default).strip().lower() not in ("0", "false", "no", "off")


def _is_loopback_tcp(h):
    """B4-P0-4：仅回环 TCP 直连视为本机（unix 网关路径一律不算）。

    用于「决定 root 通道执行目标与路径白名单根」的键（STRM_ROOT / MIGRATE_PY 等）：
    网关无法证明真实来源，任何已登录 fnOS 账号都能经 app.sock 进来，所以不能凭
    unix 连接获得改写这些键的权限。不采信 X-Forwarded-For（可信代理声明的是转发链，
    不代表终端就是本机）。
    """
    ca = getattr(h, "client_address", None)
    if not ca or isinstance(ca, str):
        return False
    try:
        host = str(ca[0] or "").strip()
    except Exception:
        return False
    if not host:
        return False
    if host == "localhost":
        return True
    try:
        return bool(ipaddress.ip_address(host).is_loopback)
    except Exception:
        return False


_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

# R5-D-09：GET /api/settings 除 config.ENV 外还回显这两个只读展示键（分类/EMBY 目录 ID），
# 整表回写的客户端会把它们一起 POST 回来；它们不是可写配置，明确放行而不是报「未知键」。
_DISPLAY_ONLY_KEYS = frozenset({"CATEGORY_CID", "EMBY_CID"})


def _clean_env_value(k, v):
    """A-33：拒绝可注入 .env 的控制字符（换行/NUL）。返回安全字符串。"""
    s = "" if v is None else str(v)
    for ch, name in (("\n", "换行"), ("\r", "回车"), ("\x00", "NUL")):
        if ch in s:
            raise ValueError("字段 %s 的值包含非法控制字符（%s）" % (k, name))
    return s


def _validate_env_lines(lines):
    """A-33：保存前对整份 .env 做语法校验（非空非注释行必须 key=value 且键名合法）。"""
    for i, ln in enumerate(lines or []):
        st = str(ln).strip()
        if not st or st.startswith("#"):
            continue
        if "=" not in st:
            raise ValueError("第 %d 行缺少 '='：%r" % (i + 1, st[:60]))
        kk = st.split("=", 1)[0].strip()
        if not _ENV_KEY_RE.match(kk):
            raise ValueError("第 %d 行键名非法：%r" % (i + 1, kk[:60]))
    return True


def _write_env_kv(envfile, kv):
    with _ENV_WLOCK:
        # A-33：写值前统一拒绝换行/NUL，避免注入新的 .env 行
        safe_kv = {k: _clean_env_value(k, v) for k, v in (kv or {}).items()}
        lines = []
        if os.path.exists(envfile):
            with open(envfile, "r", encoding="utf-8") as f:
                lines = f.read().splitlines()
        changed = set(safe_kv.keys())
        out, seen = [], set()
        for ln in lines:
            st = ln.strip()
            if st and not st.startswith("#") and "=" in st:
                kk = st.split("=", 1)[0].strip()
                if kk in changed:
                    out.append(kk + "=" + str(safe_kv[kk])); seen.add(kk); continue
            out.append(ln)
        for kk, vv in safe_kv.items():
            if kk not in seen:
                out.append(kk + "=" + str(vv))
        # A-33：落盘前整体语法校验，任一非法行直接抛错（上层回滚）
        _validate_env_lines(out)
        _atomic_write_lines(envfile, out)


# A-17：关键数值型 ENV 的允许范围（越界/非数字时拒绝保存）
_ENV_RANGES = {
    "PORT": (1, 65535),
    "SUBHUB_DL_WORKERS": (1, 64),
    "SUBHUB_RUN_WORKERS": (1, 64),
    "SUBHUB_RUN_QUEUE": (0, 4096),
    "SUB_CYCLE_HOURS": (1, 168),
    "XUNLEI_TRASH_THRESHOLD_GB": (1, 100000),
    "XUNLEI_TRASH_INTERVAL_H": (1, 168),
    "MAGNET_SEARCH_TIMEOUT": (1, 60),
    "XUNLEI_LOCAL_MIN_MBPS": (0, 1000),
    "XUNLEI_LOCAL_SLOW_SEC": (0, 86400),
    "XUNLEI_LOCAL_EXPECT_SEC": (0, 86400),
    # D-10：PAN123_OFFLINE_TIMEOUT / PAN123_OFFLINE_POLL 已随 123 原生离线下线删除。
    "QBT_VPS_SSH_PORT": (1, 65535),
    "QBT_VPS_TIMEOUT": (60, 604800),
    "QBT_VPS_STALL": (60, 604800),
    "QBT_VPS_POLL": (2, 300),
    # v2.27.0：VPS aria2-pro 磁力链路
    "ARIA2_VPS_SSH_PORT": (1, 65535),
    "ARIA2_VPS_TIMEOUT": (60, 604800),
    "ARIA2_VPS_POLL": (1, 300),
    # v2.30.2：CD2 复制上传超时（秒）
    "ARIA2_VPS_CD2_TIMEOUT": (30, 86400),
    # R4：此前只存在于代码 config.g fallback、POST 会被静默忽略的运行参数
    "SUBHUB_BATCH_PLAN_WAIT": (3, 10),
    "SUBHUB_META_WARM_INTERVAL": (60, 86400),
    "STRM_WAIT_TIMEOUT": (30, 3600),
    "SUBHUB_SOCK_TIMEOUT": (5, 300),
    # v2.28.1：教父真实登录最小间隔（秒）；0 = 不限制
    "JIAOFU_LOGIN_MIN_INTERVAL": (0, 86400),
    # v2.29.0：PanSou 健康摘要缓存 TTL（秒）
    "PANSOU_HEALTH_TTL": (0, 3600),
}


# P1-7：导入期固化（core/state.py 里当模块级常量读取）的 ENV 键，改动后必须重启才能生效；
# SUBHUB_AUTO 例外——它可通过 AUTO_STATE 热同步，故不列入。
_RESTART_REQUIRED_KEYS = frozenset({"PORT", "SUBHUB_BIND", "MIGRATE_PY", "CD2_TOKEN", "STRM_ROOT"})

# B4-P0-4：这些键决定 root 通道的执行目标与路径白名单根。
#   STRM_ROOT 同时是 api/reap.py spool_roots 与 tools/migrate.py allow_roots 的来源；
#   MIGRATE_PY 决定 services/reap.py 以 root 身份执行哪个 python 文件（= 任意 root 代码执行）；
#   PORT / SUBHUB_BIND 决定监听面。
#   R5 SEC-R5-01/02：JIAOFU_COOKIE_FILE 决定 root 以何处为落盘目标（jiaofu._LoginFileLock
#   对 dirname 建目录并写 .lock/.login.json，登录成功还会 os.replace 覆盖 cookie JSON），
#   XUNLEI_CD2_MOUNT / XUNLEI_SPOOL 决定本机复制写入的根与 fastlocal 允许根。
# 它们一旦可被远程改写，R3-P0-3 的「API 侧 _deploy_path_allowed + migrate 侧
# _guard_deploy_path」双层白名单即被击穿（STRM_ROOT=/etc → deploy:spool:<src>:/etc/x 两层都放行）。
# 注意 /etc 本身是合法绝对路径，只加 _ENV_ABS_PATHS 挡不住，必须限制「谁能改」。
# 因此：值有变化时只允许回环 TCP 直连修改（unix 网关不算本机）；值未变化则放行，
# 以免设置页整表回写时把其它字段的保存一起拒掉。
_LOCAL_ONLY_KEYS = frozenset({"STRM_ROOT", "MIGRATE_PY", "PORT", "SUBHUB_BIND",
                              # R5-G-06：关掉它会让 unix 网关路径不再验令牌（B4-P0-1），
                              # 与其它安全开关同口径，仅回环直连可改。
                              "SUBHUB_UNIX_REQUIRE_TOKEN",
                              "JIAOFU_COOKIE_FILE", "XUNLEI_CD2_MOUNT", "XUNLEI_SPOOL",
                              # SEC-R5-09：URL 型键决定服务端出站目标，任意令牌持有者改成
                              # http://127.0.0.1:xxx/内网地址即可发起已认证 SSRF，改为仅回环可改。
                              "TMDB_API_BASE", "ARIA2_VPS_RPC_URL", "QBT_VPS_QBT_URL",
                              "ARIA2_VPS_CD2_BASE"})
# 路径形态校验走 _ENV_CHECKS（STRM_ROOT / MIGRATE_PY = _chk_abs_path_opt，见下方登记）；
# 「谁能改」走 _LOCAL_ONLY_KEYS，两者是正交的两道门。


def _num_ok(v, lo, hi):
    if v is None or v == "":
        return True
    try:
        x = float(v)
    except (TypeError, ValueError):
        return False
    return lo <= x <= hi


# R3：保存期语义校验。命中即拒绝并给明确中文错误，绝不静默丢弃。
_ENV_FLAGS = ("SUBHUB_ENABLE_LEGACY_DOWNLOADER", "CD2_OFFLINE_ENABLED",
              "SUBHUB_REQUIRE_AUTH", "SUBHUB_TRUST_LAN_WRITES", "XUNLEI_TRASH_AUTO",
              "ARIA2_VPS_ENABLED", "JIAOFU_LOGIN_DISABLED")
_ENV_ABS_PATHS = ("QBT_VPS_WORKER", "QBT_VPS_DOWNLOAD_ROOT", "QBT_VPS_QBT_SAVE_ROOT",
                  # v2.27.0：VPS aria2-pro 链路的远端路径必须是绝对路径
                  "ARIA2_VPS_SSH_KEY", "ARIA2_VPS_RPC_SECRET_FILE",
                  "ARIA2_VPS_DOWNLOAD_ROOT", "ARIA2_VPS_WORKER",
                  # v2.30.2：CD2 复制目标根目录（123 云盘路径）
                  "ARIA2_VPS_CD2_ROOT",
                  # v2.30.2：CD2 容器内下载挂载路径（本地文件在 CD2 侧的前缀）
                  "ARIA2_VPS_CD2_LOCAL_ROOT")
_ENV_REL_PATHS = ("QBT_VPS_STAGING",)


def _has_bad_char(s):
    """空白或控制字符（换行/回车/NUL/Tab/空格）一律视为非法。"""
    for ch in s:
        if ch.isspace() or ord(ch) < 32 or ord(ch) == 127:
            return True
    return False


def _chk_abs_path(key, sv):
    if not sv:
        return "字段 %s 必须为绝对路径（以 / 开头），不能为空" % key
    if not sv.startswith("/"):
        return "字段 %s 必须为绝对路径（以 / 开头）" % key
    if ".." in sv:
        return "字段 %s 不能包含 ..（禁止路径穿越）" % key
    if _has_bad_char(sv):
        return "字段 %s 不能包含空白或控制字符" % key
    return None


def _chk_rel_path(key, sv):
    if not sv:
        return "字段 %s 不能为空" % key
    if sv.startswith("/"):
        return "字段 %s 不能以 / 开头（必须是 123 云盘内的相对路径）" % key
    if ".." in sv:
        return "字段 %s 不能包含 ..（禁止路径穿越）" % key
    if _has_bad_char(sv):
        return "字段 %s 不能包含空白或控制字符" % key
    return None


def _chk_http_url(key, sv):
    low = sv.lower()
    if not (low.startswith("http://") or low.startswith("https://")):
        return "字段 %s 必须以 http:// 或 https:// 开头" % key
    if _has_bad_char(sv):
        return "字段 %s 不能包含空白或控制字符" % key
    return None


def _chk_host(key, sv):
    if not sv:
        return None  # R2：默认允许留空（未启用 qbt 链路）
    if sv == "localhost":
        return None
    if _has_bad_char(sv) or "@" in sv or "//" in sv or "/" in sv:
        return "字段 %s 必须为合法 IP 或域名（不能含空格、@、/）" % key
    try:
        ipaddress.ip_address(sv)
        return None
    except ValueError:
        pass
    if re.match(r"^[A-Za-z0-9]([A-Za-z0-9\-]*[A-Za-z0-9])?"
                r"(\.[A-Za-z0-9]([A-Za-z0-9\-]*[A-Za-z0-9])?)+$", sv):
        return None
    return "字段 %s 必须为合法 IP 或域名（不能含空格、@、/）" % key


_SOURCE_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")


def _chk_source_list(key, sv):
    """v2.29.0：逗号分隔的源名列表；允许空串；每项限 [A-Za-z0-9_.:-]{1,64}。"""
    if sv is None:
        return None
    s = str(sv).strip()
    if s == "":
        return None
    for part in s.split(","):
        tok = part.strip()
        if tok == "":
            continue
        if not _SOURCE_TOKEN_RE.match(tok):
            return "字段 %s 的源名 %r 非法（仅允许字母数字与 _.:- ，长度 1-64）" % (key, tok)
    return None


def _chk_abs_path_opt(key, sv):
    """v2.28.1：允许留空（留空 = 用默认 Cookie 路径），非空时必须是绝对路径。"""
    if not sv:
        return None
    return _chk_abs_path(key, sv)


_ENV_CHECKS = {}
for _k in _ENV_ABS_PATHS:
    _ENV_CHECKS[_k] = _chk_abs_path
for _k in _ENV_REL_PATHS:
    _ENV_CHECKS[_k] = _chk_rel_path
_ENV_CHECKS["QBT_VPS_QBT_URL"] = _chk_http_url
_ENV_CHECKS["QBT_VPS_SSH_HOST"] = _chk_host
_ENV_CHECKS["SUBHUB_BIND"] = _chk_host
# v2.25.2：TMDB API 地址必须是 http(s) URL（允许 http 以便临时绕开出站 HTTPS 抖动）
_ENV_CHECKS["TMDB_API_BASE"] = _chk_http_url
# v2.27.0：VPS aria2-pro 链路（主机/URL 语义校验，路径类由 _ENV_ABS_PATHS 统一处理）
_ENV_CHECKS["ARIA2_VPS_SSH_HOST"] = _chk_host
_ENV_CHECKS["ARIA2_VPS_RPC_URL"] = _chk_http_url
_ENV_CHECKS["ARIA2_VPS_CD2_BASE"] = _chk_http_url


def _chk_upload_mode(key, sv):
    """v2.30.2：上传方式只允许 cd2 / pan123（留空 = 用默认 cd2）。"""
    v = str(sv or "").strip().lower()
    if v in ("", "cd2", "pan123"):
        return None
    return "字段 %s 只能是 cd2 或 pan123" % key


_ENV_CHECKS["ARIA2_VPS_UPLOAD_MODE"] = _chk_upload_mode


def _chk_user(key, sv):
    """B-1：SSH 用户名只允许字母/数字/下划线/点/连字符，且首字符不能是 - 或 .（防 ssh argv 注入）；
    留空表示用默认。"""
    if not sv:
        return None
    if _has_bad_char(sv) or not re.match(r"^[A-Za-z0-9_][A-Za-z0-9_.\-]{0,31}$", sv):
        return "字段 %s 必须为合法用户名（字母/数字/下划线开头，仅含字母数字._-，≤32 字符）" % key
    return None


# B-1：SSH 用户名与私钥路径此前完全不受校验。
_ENV_CHECKS["QBT_VPS_SSH_USER"] = _chk_user
_ENV_CHECKS["ARIA2_VPS_SSH_USER"] = _chk_user
# SSH 私钥路径（qbt 侧此前未纳入绝对路径校验；aria2 侧已在 _ENV_ABS_PATHS）
_ENV_CHECKS["QBT_VPS_SSH_KEY"] = _chk_abs_path_opt
# v2.28.1：教父 Cookie 文件（允许留空，非空必须是绝对路径）
_ENV_CHECKS["JIAOFU_COOKIE_FILE"] = _chk_abs_path_opt
# v2.29.0：PanSou 排除源列表
_ENV_CHECKS["PANSOU_EXCLUDE_SOURCES"] = _chk_source_list
# B4-P0-4：路径语义校验（允许留空 = 用默认值；非空必须绝对路径、无 ..、无空白控制字符）。
# 「谁能改」由 _LOCAL_ONLY_KEYS 在 POST 循环里另行收紧。
_ENV_CHECKS["STRM_ROOT"] = _chk_abs_path_opt
_ENV_CHECKS["MIGRATE_PY"] = _chk_abs_path_opt


def _env_check_error(key, sv):
    """R3：返回错误文本；通过校验返回 None。"""
    if key in _ENV_FLAGS and sv not in ("0", "1"):
        return "字段 %s 只能是 0 或 1" % key
    fn = _ENV_CHECKS.get(key)
    if fn:
        return fn(key, sv)
    return None


def _token_disclosure_allowed(h):
    """访问令牌明文下发闸门：委托 app._token_disclosure_allowed。

    默认只允许回环 TCP 直连，unix 网关路径拒绝（非管理员 fnOS 账号也能经网关进来）。
    需要桌面端经网关显示令牌时设 SUBHUB_TOKEN_DISCLOSURE=local。
    导入失败时 fail closed。
    """
    try:
        import app as _appmod
        return bool(_appmod._token_disclosure_allowed(
            h, getattr(h, "client_address", None), getattr(h, "headers", None) or {}))
    except Exception as e:
        try:
            log.err("settings.token_gate", e)
        except Exception:
            pass
        return False


def handle(h, path, method, q, body):
    # 局域网访问令牌：仅本机可查看/重置（避免把令牌泄露给局域网他人）。
    if path == "/api/settings/access_token" and method == "GET":
        if not _token_disclosure_allowed(h):
            h._json(403, {"ok": False, "error": "local only"})
            return True
        from core import accesstoken
        tok = accesstoken.get_token()
        masked = ("*" * max(0, len(tok) - 4) + tok[-4:]) if tok else ""
        _req = str(config.g("SUBHUB_REQUIRE_AUTH", "1")).strip().lower() in ("1", "true", "yes", "on")
        # B4-P1-1：可选 masked 模式 —— 只回掩码不回明文（本机低权限进程 curl 127.0.0.1
        # 也拿不到可直接使用的令牌）。默认保持明文（设置页「复制令牌」依赖），不改变现有部署行为。
        # 重置接口仍回明文：它要求提供当前令牌作二次确认，且不给新令牌用户将无法登录。
        _masked_only = str(config.g("SUBHUB_TOKEN_DISCLOSURE", "") or "").strip().lower() == "masked"
        h._json(200, {"ok": True, "token": "" if _masked_only else tok, "masked": masked,
                      "masked_only": _masked_only, "required": _req,
                      "source": "env" if accesstoken.env_locked() else "file"})
        return True
    if path == "/api/settings/access_token/reset" and method == "POST":
        if not _token_disclosure_allowed(h):
            h._json(403, {"ok": False, "error": "local only"})
            return True
        from core import accesstoken
        if accesstoken.env_locked():
            h._json(200, {"ok": False, "source": "env",
                          "error": "令牌由 .env 的 SUBHUB_TOKEN 固定，界面无法重置；请修改 .env 后重启应用"})
            return True
        # A-05：重置令牌必须提供当前令牌作为二次确认，避免本机被借用会话静默换令牌。
        cur = accesstoken.get_token()
        provided = str((body or {}).get("token") or "").strip()
        if not provided:
            try:
                _hdrs = getattr(h, "headers", None) or {}
                provided = str(_hdrs.get("X-SubHub-Token")
                               or str(_hdrs.get("Authorization", "")).replace("Bearer ", "") or "").strip()
            except Exception:
                provided = ""
        # SEC-R5-05：令牌比较必须恒定时间（与 app._token_eq 口径一致）。
        if not (cur and provided and hmac.compare_digest(provided, cur)):
            h._json(403, {"ok": False, "error": "reset 需要提供当前访问令牌作为二次确认（body.token）"})
            return True
        tok, src = accesstoken.reset()
        if not tok:
            h._json(200, {"ok": False, "source": src,
                          "error": "令牌由 .env 的 SUBHUB_TOKEN 固定，界面无法重置；请修改 .env 后重启应用"})
            return True
        try:
            db.add_job("token_reset", accesstoken.TOKEN_FILE, "done", "access token reset")
        except Exception:
            pass
        h._json(200, {"ok": True, "token": tok, "source": src})
        return True
    if path == "/api/settings/categories" and method == "GET":
        if not _is_local(h):
            h._json(403, {"ok": False, "error": "local only"})
            return True
        from core import categories
        cur = categories.paths()
        h._json(200, {"ok": True, "categories": [
            {"name": k, "path": cur.get(k, ""), "default": categories.DEFAULT_PATHS.get(k, "")}
            for k in categories.CATEGORIES]})
        return True
    if path == "/api/settings/categories" and method == "POST":
        if not _is_local(h):
            h._json(403, {"ok": False, "error": "local only"})
            return True
        from core import categories
        ok, err = categories.save((body or {}).get("paths") or {})
        if not ok:
            h._json(200, {"ok": False, "error": err})
            return True
        try:
            db.add_job("category_paths", "settings", "done", "分类位置已更新")
        except Exception:
            pass
        h._json(200, {"ok": True, "categories": [
            {"name": k, "path": categories.paths().get(k, ""), "default": categories.DEFAULT_PATHS.get(k, "")}
            for k in categories.CATEGORIES]})
        return True
    if path == "/api/settings/auth" and method == "GET":
        if not _is_local(h):
            h._json(403, {"ok": False, "error": "local only"})
            return True
        _req = str(config.g("SUBHUB_REQUIRE_AUTH", "1")).strip().lower() in ("1", "true", "yes", "on")
        h._json(200, {"ok": True, "required": _req})
        return True
    if path == "/api/settings/auth" and method == "POST":
        if not _is_local(h):
            h._json(403, {"ok": False, "error": "local only"})
            return True
        enabled = bool((body or {}).get("enabled"))
        _val = "1" if enabled else "0"
        envfile = os.environ.get("SUBHUB_ENV") or os.path.join(HERE, ".env")
        _write_env_kv(envfile, {"SUBHUB_REQUIRE_AUTH": _val})
        config.ENV["SUBHUB_REQUIRE_AUTH"] = _val
        os.environ["SUBHUB_REQUIRE_AUTH"] = _val
        try:
            config.reload()
        except Exception:
            pass
        try:
            db.add_job("auth_toggle", envfile, "done", "require_auth=%s" % _val)
        except Exception:
            pass
        _req = str(config.g("SUBHUB_REQUIRE_AUTH", "1")).strip().lower() in ("1", "true", "yes", "on")
        h._json(200, {"ok": True, "required": _req})
        return True
    if path == "/api/settings" and method == "GET":
        sens = ("TOKEN", "PASS", "KEY", "SECRET", "COOKIE", "WEBHOOK")
        # B-4：URL 型键的值里通常内嵌访问 token（如 NOTIFY_PUSH_URL 的 /api/push/<token>、
        # 飞书 webhook 的 /hook/<uuid>），键名本身不含 TOKEN/PASS 等敏感词却在 GET 明文暴露。
        # 这些键一律按敏感处理，返回 ***（改值走 POST 直接提交新值即可）。
        _SENSITIVE_URL_KEYS = frozenset({"NOTIFY_PUSH_URL", "NOTIFY_FEISHU_WEBHOOK"})
        safe = {}
        for k in config.ENV:
            raw = str(config.g(k) or "")
            if raw and (any(s in k.upper() for s in sens) or k in _SENSITIVE_URL_KEYS):
                safe[k] = "***"
            else:
                safe[k] = raw
        safe.update({"CATEGORY_CID": CATEGORY_CID, "EMBY_CID": config.g("EMBY_CID", EMBY_CID)})
        h._json(200, safe)
        return True
    if path == "/api/settings" and method == "POST":
        envfile = os.environ.get("SUBHUB_ENV") or os.path.join(HERE, ".env")
        # A-17：ENV schema 校验（仅标量、长度受限、关键数值在范围内）
        changed = {}
        unknown = []
        for k, v in (body or {}).items():
            if k not in config.ENV:
                # R5-D-09：未登记的键不再静默丢弃（调用方会误以为已保存）。
                # 只读展示键（CATEGORY_CID/EMBY_CID）属整表回写噪声，跳过不报错。
                if k not in _DISPLAY_ONLY_KEYS:
                    unknown.append(str(k))
                continue
            if v is None:
                continue
            if isinstance(v, (dict, list, tuple, set)):
                h._json(200, {"ok": False, "error": "字段 %s 类型非法（仅支持标量）" % k}); return True
            sv = str(v)
            # B4-P1-2：GET 侧对敏感键回 ***，非官方客户端「GET → 改几个字段 → POST 全量回写」
            # 会把全部凭据（CD2_TOKEN / NOTIFY_FEISHU_WEBHOOK / *_SSH_KEY …）写成字面量 ***，
            # 且成功写入不回滚。值等于 *** 一律视为「未修改」，直接跳过。
            if sv.strip() == "***":
                continue
            if len(sv) > 4096:
                h._json(200, {"ok": False, "error": "字段 %s 过长" % k}); return True
            rng = _ENV_RANGES.get(str(k))
            if rng and not _num_ok(sv, rng[0], rng[1]):
                h._json(200, {"ok": False, "error": "字段 %s 越界(%s-%s)" % (k, rng[0], rng[1])}); return True
            if str(k) == "XUNLEI_TRASH_AUTO" and sv not in ("0", "1"):
                h._json(200, {"ok": False, "error": "字段 XUNLEI_TRASH_AUTO 只能是 0 或 1"}); return True
            if str(k) == "CD2_OFFLINE_ENABLED" and sv not in ("0", "1"):
                h._json(200, {"ok": False, "error": "字段 CD2_OFFLINE_ENABLED 只能是 0 或 1"}); return True
            # R3：路径/URL/主机/开关语义校验，命中即拒绝（不静默丢弃）
            _err = _env_check_error(str(k), sv)
            if _err:
                h._json(200, {"ok": False, "error": _err}); return True
            # B4-P0-4：决定 root 通道执行目标/路径白名单根的键，值有变化时仅回环 TCP 可改
            # （unix 网关不算本机；值未变化则放行，避免设置页整表回写被整体拒绝）。
            if str(k) in _LOCAL_ONLY_KEYS:
                _cur = str(config.g(str(k), "") or "").strip()
                if sv.strip() != _cur and not _is_loopback_tcp(h):
                    h._json(200, {"ok": False,
                                  "error": "字段 %s 仅本机回环可修改（当前来源非本机；"
                                           "如需调整请改 .env 后重启）" % k})
                    return True
            changed[str(k)] = sv
        if unknown:
            h._json(200, {"ok": False, "error": "未知配置键：%s（未登记，已拒绝保存）"
                          % ", ".join(unknown[:8])})
            return True
        _prev_env = dict(config.ENV)
        _prev_os = {kk: os.environ.get(kk) for kk in changed}
        _prev_text = None
        try:
            if os.path.exists(envfile):
                with open(envfile, "r", encoding="utf-8") as _f:
                    _prev_text = _f.read()
        except Exception:
            _prev_text = None
        try:
            _write_env_kv(envfile, changed)
            for kk, vv in changed.items():
                config.ENV[kk] = vv; os.environ[kk] = vv
            config.reload()
            from integrations import pan as _pan, cd2 as _cd2, quark as _quark, pan123 as _p123
            _pan.reload_env(); _cd2.reload_env(); _quark.reload_env(); _p123.reload_env()
            from services import scheduler as _sched
            _sched.refresh_workers()
        except Exception as e:
            # A-17：写入/reload 失败回滚，保证 ENV 与 .env 一致，不再静默吞错
            log.err("settings.save", e, ",".join(changed.keys())[:120])
            try:
                config.ENV.clear(); config.ENV.update(_prev_env)
                for kk, vv in _prev_os.items():
                    if vv is None:
                        os.environ.pop(kk, None)
                    else:
                        os.environ[kk] = vv
                if _prev_text is not None:
                    with _ENV_WLOCK:
                        with open(envfile, "w", encoding="utf-8") as _f:
                            _f.write(_prev_text)
                        try:
                            os.chmod(envfile, 0o600)
                        except Exception:
                            pass
            except Exception:
                pass
            h._json(200, {"ok": False, "error": "保存设置失败并已回滚：" + safe_err(e, 120)})
            return True
        db.add_job("settings_save", envfile, "done", ",".join(changed.keys())[:200])
        # P1-7：SUBHUB_AUTO 改动需同步调度器实际读取的 AUTO_STATE["auto"]，否则接口报成功
        # 但调度行为不变（services/scheduler.py:160 读 AUTO_STATE，非 core.state.AUTO）。
        # 其余导入期固化键（_RESTART_REQUIRED_KEYS）本进程无法即时生效 → 据实标 restart_required。
        if "SUBHUB_AUTO" in changed:
            try:
                AUTO_STATE["auto"] = str(changed["SUBHUB_AUTO"]).strip().lower() in ("1", "true", "yes", "on")
            except Exception as e:
                log.warn("settings.auto_sync", e)
        _restart = any(str(k) in _RESTART_REQUIRED_KEYS for k in changed.keys())
        h._json(200, {"ok": True, "updated": list(changed.keys()),
                      "restart_required": _restart,
                      "hot_reloaded": not _restart})
        return True
    if path == "/api/settings/delete" and method == "POST":
        envfile = os.environ.get("SUBHUB_ENV") or os.path.join(HERE, ".env")
        req = (body or {}).get("keys") or []
        PROTECT = {"PORT", "STRM_ROOT", "SUBHUB_AUTO"}
        keys = [str(k) for k in req if str(k) not in PROTECT]
        # A-33：删除前快照（内存 ENV、相关 os.environ、.env 文本），失败可整体回滚
        _prev_env = dict(config.ENV)
        _prev_os = {kk: os.environ.get(kk) for kk in keys}
        _prev_text = None
        try:
            if os.path.exists(envfile):
                with open(envfile, "r", encoding="utf-8") as _f:
                    _prev_text = _f.read()
        except Exception:
            _prev_text = None
        out, removed = [], []
        try:
            if keys and os.path.exists(envfile):
                with _ENV_WLOCK:
                    with open(envfile, "r", encoding="utf-8") as f:
                        for ln in f.read().splitlines():
                            st = ln.strip()
                            kk = st.split("=", 1)[0].strip() if (st and not st.startswith("#") and "=" in st) else None
                            if kk and kk in keys:
                                removed.append(kk); continue
                            out.append(ln)
                    _validate_env_lines(out)
                    _atomic_write_lines(envfile, out)
            for kk in keys:
                config.ENV.pop(kk, None); os.environ.pop(kk, None)
            config.reload()
            from integrations import pan as _pan, cd2 as _cd2, quark as _quark, pan123 as _p123
            _pan.reload_env(); _cd2.reload_env(); _quark.reload_env(); _p123.reload_env()
        except Exception as e:
            log.err("settings.delete", e, ",".join(keys)[:120])
            try:
                config.ENV.clear(); config.ENV.update(_prev_env)
                for kk, vv in _prev_os.items():
                    if vv is None:
                        os.environ.pop(kk, None)
                    else:
                        os.environ[kk] = vv
                if _prev_text is not None:
                    with _ENV_WLOCK:
                        with open(envfile, "w", encoding="utf-8") as _f:
                            _f.write(_prev_text)
                        try:
                            os.chmod(envfile, 0o600)
                        except Exception:
                            pass
            except Exception:
                pass
            h._json(200, {"ok": False, "error": "删除设置失败并已回滚：" + safe_err(e, 120)})
            return True
        db.add_job("settings_delete", envfile, "done", ",".join(removed)[:200])
        h._json(200, {"ok": True, "removed": removed, "skipped": [k for k in req if str(k) in PROTECT]})
        return True
    if path == "/api/app/restart" and method == "POST":
        import subprocess
        import shutil
        # A-17：重启前先确认命令可用且能正常执行（返回码 0），避免盲发无反馈
        cli = shutil.which("appcenter-cli")
        if not cli:
            log.err("settings.restart", None, "appcenter-cli 未找到")
            h._json(200, {"ok": False, "error": "未找到 appcenter-cli，无法重启"})
            return True
        try:
            chk = subprocess.run([cli, "--version"], stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, timeout=8)
            if chk.returncode != 0:
                log.err("settings.restart", None, "appcenter-cli --version rc=%s" % chk.returncode)
                h._json(200, {"ok": False, "error": "appcenter-cli 执行异常(rc=%s)" % chk.returncode})
                return True
        except Exception as e:
            log.err("settings.restart", e, "version check")
            h._json(200, {"ok": False, "error": "重启前置检查失败：" + safe_err(e, 120)})
            return True
        try:
            _log_dir = os.path.dirname(os.environ.get("SUBHUB_ENV") or os.path.join(HERE, ".env"))
            try:
                os.makedirs(_log_dir, mode=0o700, exist_ok=True)
            except Exception:
                pass
            _restart_log = os.path.join(_log_dir, "subhub-restart.log")
            # R5-D-10：旧实现固定 sleep 1/2 且不检查 stop/start 结果；start 失败时服务停在
            # 停机态而接口已回 ok。改为：等端口释放（最多 30s）→ start → 等端口监听（最多
            # 30s），全过程写 subhub-restart.log。
            import shlex
            try:
                _port = int(str(config.g("PORT", "8788") or "8788").strip().strip("'\""))
            except Exception:
                _port = 8788
            if not (1 <= _port <= 65535):
                _port = 8788
            _lg_path = shlex.quote(_restart_log)
            _script = (
                "sleep 1\n"
                "appcenter-cli stop subhub >>{lg} 2>&1\n"
                "i=0\n"
                "while [ $i -lt 30 ]; do\n"
                "  if ! (exec 3<>/dev/tcp/127.0.0.1/{port}) 2>/dev/null; then break; fi\n"
                "  i=$((i+1)); sleep 1\n"
                "done\n"
                "[ $i -ge 30 ] && echo \"[$(date '+%F %T')] stop 后端口 {port} 仍被占用\" >>{lg}\n"
                "appcenter-cli start subhub >>{lg} 2>&1\n"
                "rc=$?\n"
                "echo \"[$(date '+%F %T')] start rc=$rc\" >>{lg}\n"
                "[ $rc -eq 0 ] || exit 1\n"
                "j=0\n"
                "while [ $j -lt 30 ]; do\n"
                "  if (exec 3<>/dev/tcp/127.0.0.1/{port}) 2>/dev/null; then\n"
                "    echo \"[$(date '+%F %T')] health ok\" >>{lg}; exit 0\n"
                "  fi\n"
                "  j=$((j+1)); sleep 1\n"
                "done\n"
                "echo \"[$(date '+%F %T')] start 后端口 {port} 未监听（健康检查失败）\" >>{lg}\n"
                "exit 1\n"
            ).format(lg=_lg_path, port=_port)
            with open(_restart_log, "ab") as _lg:
                subprocess.Popen(
                    ["setsid", "bash", "-c", _script],
                    stdout=_lg, stderr=subprocess.STDOUT, start_new_session=True)
            # D4-P2：重启属敏感操作，成功触发后记审计（操作者 IP）。
            try:
                _ca = getattr(h, "client_address", None)
                _ip = str(_ca[0] if isinstance(_ca, (tuple, list)) else (_ca or "")) or "-"
                log.info("audit.restart", "ip=%s action=app_restart" % _ip)
            except Exception:
                pass
            h._json(200, {"ok": True, "message": "应用将在数秒后重启"})
            return True
        except Exception as e:
            log.err("settings.restart", e, "spawn")
            h._json(200, {"ok": False, "error": safe_err(e)})
            return True
    if path == "/api/cloudstatus" and method == "GET":
        if not _is_local(h):
            h._json(403, {"ok": False, "error": "local only"})
            return True
        out = {}
        try:
            from integrations import pan123
            tok = pan123.login()
            out["p123"] = {"name": "123云盘", "configured": bool(config.g("PAN123_USER", "") and config.g("PAN123_PASS", "")),
                           "ok": bool(tok), "account": config.g("PAN123_USER", ""), "detail": "SubHub 直连登录正常"}
        except Exception as e:
            out["p123"] = {"name": "123云盘", "configured": bool(config.g("PAN123_USER", "") and config.g("PAN123_PASS", "")),
                           "ok": False, "account": config.g("PAN123_USER", ""), "detail": "登录失败：%s" % e}
        try:
            from integrations import jiaofu
            st = jiaofu.status()
            out["jiaofu"] = {"name": "教父资源站", "configured": st.get("configured"), "ok": st.get("ok"),
                             "account": st.get("account", ""), "detail": st.get("detail", "")}
        except Exception as e:
            out["jiaofu"] = {"name": "教父资源站", "configured": False, "ok": False, "account": "", "detail": "检测失败：%s" % e}
        h._json(200, out)
        return True
    if path == "/api/sources" and method == "GET":
        h._json(200, {"jiaofu": _on(config.g("JIAOFU_ENABLED", "1"))})
        return True
    if path == "/api/sources" and method == "POST":
        envfile = os.environ.get("SUBHUB_ENV") or os.path.join(HERE, ".env")
        kv = {}
        for name, key in (("jiaofu", "JIAOFU_ENABLED"),):
            if name in (body or {}):
                kv[key] = "1" if _on((body or {}).get(name)) else "0"
        if not kv:
            h._json(200, {"ok": False, "error": "no source key"})
            return True
        _write_env_kv(envfile, kv)
        for kk, vv in kv.items():
            config.ENV[kk] = vv; os.environ[kk] = vv
        db.add_job("sources_toggle", envfile, "done", ",".join("%s=%s" % (k, v) for k, v in kv.items()))
        h._json(200, {"ok": True, "jiaofu": _on(config.g("JIAOFU_ENABLED", "1"))})
        return True
    if path == "/api/settings/sub_cycle" and method == "GET":
        try:
            hours = int(float(config.g("SUB_CYCLE_HOURS", "3") or 3))
        except Exception:
            hours = 3
        h._json(200, {"ok": True, "hours": max(1, min(168, hours))})
        return True
    if path == "/api/settings/sub_cycle" and method == "POST":
        try:
            hours = int(float((body or {}).get("hours")))
        except Exception:
            h._json(200, {"ok": False, "error": "请输入 1-168 小时"})
            return True
        if not (1 <= hours <= 168):
            h._json(200, {"ok": False, "error": "请输入 1-168 小时"})
            return True
        envfile = os.environ.get("SUBHUB_ENV") or os.path.join(HERE, ".env")
        _prev_h = config.g("SUB_CYCLE_HOURS", "3")
        try:
            _write_env_kv(envfile, {"SUB_CYCLE_HOURS": str(hours)})
            config.ENV["SUB_CYCLE_HOURS"] = str(hours)
            os.environ["SUB_CYCLE_HOURS"] = str(hours)
            config.reload()
        except Exception as e:
            log.err("settings.sub_cycle", e, "hours=%s" % hours)
            h._json(200, {"ok": False, "error": "保存订阅周期失败：" + safe_err(e, 120)})
            return True
        try:
            n = db.set_all_pan_interval(hours)
        except Exception as e:
            # A-17：DB 更新失败则回滚 .env 与内存，避免二者不一致
            log.err("settings.sub_cycle_db", e, "hours=%s" % hours)
            try:
                _write_env_kv(envfile, {"SUB_CYCLE_HOURS": str(_prev_h)})
                config.ENV["SUB_CYCLE_HOURS"] = str(_prev_h)
                os.environ["SUB_CYCLE_HOURS"] = str(_prev_h)
                config.reload()
            except Exception:
                pass
            h._json(200, {"ok": False, "error": "更新订阅周期失败并已回滚：" + safe_err(e, 120)})
            return True
        try:
            db.add_job("sub_cycle", "settings", "done", "订阅周期=%sh，更新 %d 个订阅" % (hours, n))
        except Exception:
            pass
        h._json(200, {"ok": True, "hours": hours, "updated": n})
        return True
    if path == "/api/auto" and method == "GET":
        h._json(200, {"auto": bool(AUTO_STATE["auto"])})
        return True
    if path == "/api/auto" and method == "POST":
        _prev_auto = AUTO_STATE["auto"]
        enabled = bool((body or {}).get("enabled"))
        val = "1" if enabled else "0"
        try:
            envfile = os.environ.get("SUBHUB_ENV") or os.path.join(HERE, ".env")
            with _ENV_WLOCK:
                lines = []
                if os.path.exists(envfile):
                    lines = open(envfile, encoding="utf-8").read().splitlines()
                lines = [ln for ln in lines if ln.strip().split("=")[0].strip() != "SUBHUB_AUTO"]
                lines.append("SUBHUB_AUTO=%s" % val)
                _atomic_write_lines(envfile, lines)
            config.ENV["SUBHUB_AUTO"] = val
            os.environ["SUBHUB_AUTO"] = val
        except Exception as e:
            # A-17：写 .env 失败则不改状态、如实报错（不再假成功）
            log.err("settings.auto", e, "val=%s" % val)
            AUTO_STATE["auto"] = _prev_auto
            h._json(200, {"ok": False, "error": "保存自动开关失败：" + safe_err(e, 120)})
            return True
        AUTO_STATE["auto"] = enabled
        db.add_job("auto_toggle", "auto", "done", "auto=%s" % val)
        h._json(200, {"ok": True, "auto": AUTO_STATE["auto"]})
        return True
    return False
