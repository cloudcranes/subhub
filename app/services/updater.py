"""应用内更新（2.38.0）。

发布链路：GitHub Actions（.github/workflows/release.yml）在 main 推送后构建
`subhub.fpk`，并以 `v<version>` 发布 Release，附带 `version.json`（版本、SHA256、
更新日志）与 `subhub.fpk.sha256`。

更新链路：
1. `check()` 读取
   `https://github.com/<repo>/releases/latest/download/version.json`；
2. `install()` 下载对应 tag 的 `subhub.fpk`，校验 SHA256；
3. 解包 fpk（外层 tar + app.tgz），校验版本与敏感文件；
4. 把 `cmd/self_update` 复制到持久化目录后以独立会话启动：停服 → 备份 →
   覆盖代码 → 起服 → 健康/版本校验，失败自动回滚。

安全边界：
- 仓库名来自配置且必须匹配 `owner/repo`；下载地址只由「仓库 + 严格版本号」拼接，
  不采信 version.json 里的任意 URL，避免把更新接口变成 SSRF。
- 只接受普通文件成员，拒绝绝对路径、`..`、符号链接/硬链接。
- 安装包必须与 version.json 的 SHA256 一致，且内含的 VERSION/manifest 与目标版本一致。
"""

import fnmatch
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import threading
import time

import requests

from core import config, log
from core.state import HERE, PERSIST_DIR
from core.version import VERSION

_VERSION_RE = re.compile(r"^\d+(?:\.\d+){1,3}$")
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")

_MAX_FPK_BYTES = 64 * 1024 * 1024
_MAX_EXTRACT_BYTES = 256 * 1024 * 1024
_MAX_NOTES = 4000

UPDATE_DIR = os.path.join(PERSIST_DIR, "updates")
STATUS_FILE = os.path.join(PERSIST_DIR, "self-update-status.json")
LOG_FILE = os.path.join(PERSIST_DIR, "self-update.log")

# 检查结果短缓存，避免设置页反复刷新时打满 GitHub。
_CACHE = {"ts": 0.0, "data": None}
_LOCK = threading.Lock()
_BUSY = {"on": False}

# 安装包内绝不允许出现的文件（构建期已剔除，这里是纵深防御）。
_FORBIDDEN_FILES = (
    ".env", "*token*.json", "*cookie*.json", "pan123_token.json",
    "access_token.txt", "aliyun_token.json", "jiaofu_cookies.json",
    "subhub.db", "*.db", "*.db-wal", "*.db-shm", "*.db-*", "*.sqlite",
    "*.sqlite3", "app.log*", "*.log", "*.log.lock", "*.pyc", "*.pyo",
    "*.sock", "*.lock", "*.pem", "*.key", "*.p12", "id_rsa*", "*.bak",
    "*login.json", "*.crt", "*.cer",
)
_FORBIDDEN_DIRS = {"__pycache__", ".pytest_cache", "tests", "data",
                   "reports", ".git", ".gitea", ".github"}


def _int(v, default):
    try:
        return int(str(v).strip())
    except Exception:
        return default


def _repo():
    """GitHub 仓库（owner/repo）；非法配置回落官方仓库。"""
    raw = str(config.g("UPDATE_GH_REPO", "cloudcranes/subhub") or "").strip()
    return raw if _REPO_RE.fullmatch(raw) else "cloudcranes/subhub"


def _ver_tuple(s):
    """版本号 → 数字元组；非数字后缀（如 -rc1）被忽略。"""
    nums = re.findall(r"\d+", str(s or ""))
    return tuple(int(x) for x in nums[:4]) or (0,)


def is_newer(latest, current):
    """latest 是否比 current 新（按数字段比较，容忍 v 前缀/段数不同）。"""
    a, b = _ver_tuple(latest), _ver_tuple(current)
    n = max(len(a), len(b))
    return a + (0,) * (n - len(a)) > b + (0,) * (n - len(b))


def _asset_url(name, version=None):
    repo = _repo()
    if version:
        return "https://github.com/%s/releases/download/v%s/%s" % (repo, version, name)
    return "https://github.com/%s/releases/latest/download/%s" % (repo, name)


def _headers():
    return {
        "User-Agent": "SubHub/%s" % VERSION,
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
    }


def _fetch_json(url, timeout=10):
    try:
        r = requests.get(url, timeout=timeout, headers=_headers(), allow_redirects=True)
    except Exception as e:
        return None, "网络请求失败：%s" % str(e)[:160]
    if r.status_code != 200:
        return None, "HTTP %s" % r.status_code
    try:
        data = r.json()
    except Exception:
        return None, "返回内容不是合法 JSON"
    if not isinstance(data, dict):
        return None, "返回内容格式不正确"
    return data, ""


def _normalize_check(data):
    """校验并裁剪 version.json。"""
    ver = str(data.get("version") or "").strip().lstrip("v")
    if not _VERSION_RE.fullmatch(ver):
        return None, "发布信息里的版本号不合法"
    sha = str(data.get("sha256") or "").strip().lower()
    if not _SHA_RE.fullmatch(sha):
        return None, "发布信息缺少有效的 SHA256"
    notes = str(data.get("notes") or "").strip()[:_MAX_NOTES]
    notes_en = str(data.get("notes_en") or "").strip()[:_MAX_NOTES]
    return {
        "version": ver,
        "sha256": sha,
        "notes": notes,
        "notes_en": notes_en,
        "tag": "v" + ver,
    }, ""


def check(force=False):
    """检查最新 Release；失败返回 ok=False，不写缓存。"""
    now = time.time()
    ttl = _int(config.g("UPDATE_CHECK_TTL", "600"), 600)
    if ttl < 60:
        ttl = 60
    if not force and _CACHE["data"] and now - _CACHE["ts"] < ttl:
        out = dict(_CACHE["data"])
        out["cached"] = True
        return out
    # GitHub 的 latest/download 重定向会被 CDN 缓存数分钟；新 Release 发布后
    # 直接请求常拿到上一版 version.json。追加时间戳绕开缓存（tag 级下载不受影响）。
    raw, err = _fetch_json(_asset_url("version.json") + "?t=%d" % int(now))
    if raw is None:
        return {"ok": False, "current": VERSION, "error": err}
    meta, err = _normalize_check(raw)
    if meta is None:
        return {"ok": False, "current": VERSION, "error": err}
    out = {
        "ok": True,
        "current": VERSION,
        "latest": meta["version"],
        "update_available": is_newer(meta["version"], VERSION),
        "notes": meta["notes"],
        "notes_en": meta["notes_en"],
        "sha256": meta["sha256"],
        "checked_at": int(now),
        "cached": False,
    }
    _CACHE["ts"] = now
    _CACHE["data"] = out
    return out


def _read_status():
    try:
        with open(STATUS_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
    except Exception:
        return None
    if not isinstance(d, dict):
        return None
    state = str(d.get("state") or "")
    if state not in ("downloading", "extracting", "installing", "restarting",
                     "rolling_back", "success", "failed"):
        return None
    d["state"] = state
    return d


def _write_status(state, version, message=""):
    try:
        os.makedirs(PERSIST_DIR, exist_ok=True)
        tmp = STATUS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"state": state, "version": version,
                       "message": message, "ts": int(time.time())},
                      f, ensure_ascii=False)
        os.replace(tmp, STATUS_FILE)
    except Exception as e:
        try:
            log.warn("update.status", e)
        except Exception:
            pass


def status():
    """当前版本 + 最近一次更新任务状态。"""
    st = _read_status()
    return {"ok": True, "current": VERSION, "install": st}


def _install_active():
    st = _read_status()
    # 执行器已给出终态（失败/成功）时释放内存锁，允许用户修正后重试；
    # 否则停服前就失败的场景会一直卡在「已有更新任务在运行」。
    if st and st.get("state") in ("failed", "success"):
        _BUSY["on"] = False
        return False
    if _BUSY["on"]:
        return True
    if not st:
        return False
    try:
        age = time.time() - float(st.get("ts") or 0)
    except Exception:
        age = 9999
    return st.get("state") in ("downloading", "extracting", "installing",
                               "restarting", "rolling_back") and age < 900


def install(version):
    """下载并启动更新；立即返回，进度写入 status 文件。"""
    ver = str(version or "").strip().lstrip("v")
    if not _VERSION_RE.fullmatch(ver):
        return {"ok": False, "error": "版本号不合法"}
    if not is_newer(ver, VERSION):
        return {"ok": False, "error": "当前已是最新版本（%s）" % VERSION}
    chk = check(force=True)
    if not chk.get("ok"):
        return {"ok": False, "error": "检查更新失败：%s" % chk.get("error")}
    if str(chk.get("latest") or "") != ver:
        return {"ok": False, "error": "远端最新版本为 %s，请刷新后重试"
                % chk.get("latest")}
    with _LOCK:
        if _install_active():
            return {"ok": False, "error": "已有更新任务在运行"}
        _BUSY["on"] = True
    t = threading.Thread(target=_do_install, args=(ver, chk["sha256"]),
                         name="self-update", daemon=True)
    t.start()
    return {"ok": True, "state": "downloading", "version": ver}


def _do_install(ver, sha):
    try:
        _write_status("downloading", ver, "正在下载 v%s…" % ver)
        fpk = _download(ver, sha)
        _write_status("extracting", ver, "正在校验并解包…")
        stage = _extract_and_validate(fpk, ver)
        runner = _prepare_runner(ver)
        _write_status("installing", ver, "正在停止服务并替换文件…")
        _spawn_runner(runner, stage, ver)
        log.info("update.install", "已启动更新执行器：v%s stage=%s" % (ver, stage))
    except Exception as e:
        msg = str(e)[:300] or e.__class__.__name__
        _write_status("failed", ver, msg)
        _BUSY["on"] = False
        try:
            log.err("update.install", e, "version=%s" % ver)
        except Exception:
            pass


def _download(ver, sha):
    work = os.path.join(UPDATE_DIR, ver)
    shutil.rmtree(work, ignore_errors=True)
    os.makedirs(work, exist_ok=True)
    part = os.path.join(work, "subhub.fpk.part")
    final = os.path.join(work, "subhub.fpk")
    h = hashlib.sha256()
    total = 0
    try:
        with requests.get(_asset_url("subhub.fpk", ver), stream=True,
                          timeout=(10, 300), headers=_headers(),
                          allow_redirects=True) as r:
            if r.status_code != 200:
                raise RuntimeError("下载安装包失败：HTTP %s" % r.status_code)
            with open(part, "wb") as f:
                for chunk in r.iter_content(256 * 1024):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > _MAX_FPK_BYTES:
                        raise RuntimeError("安装包超过大小上限")
                    f.write(chunk)
                    h.update(chunk)
    except Exception:
        try:
            os.remove(part)
        except OSError:
            pass
        raise
    if total <= 0:
        raise RuntimeError("下载到的安装包为空")
    got = h.hexdigest()
    if got != str(sha).lower():
        try:
            os.remove(part)
        except OSError:
            pass
        raise RuntimeError("SHA256 校验失败（期望 %s，实际 %s）" % (sha[:12], got[:12]))
    os.replace(part, final)
    return final


def _safe_name(name):
    """tar 成员名归一化；拒绝绝对路径、..、盘符与空名。"""
    n = str(name or "").replace("\\", "/")
    while n.startswith("./"):
        n = n[2:]
    if not n or "\x00" in n or n.startswith("/"):
        raise RuntimeError("安装包含非法路径：%r" % name)
    parts = [p for p in n.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        raise RuntimeError("安装包含非法路径：%r" % name)
    if ":" in parts[0]:
        raise RuntimeError("安装包含非法路径：%r" % name)
    return "/".join(parts)


def _extract_member(tf, m, base):
    name = _safe_name(m.name)
    if m.isdir():
        return name, 0
    if not m.isfile() or m.issym() or m.islnk():
        raise RuntimeError("安装包含不支持的成员类型：%s" % name)
    if m.size < 0 or m.size > _MAX_EXTRACT_BYTES:
        raise RuntimeError("安装包成员过大：%s" % name)
    dst = os.path.join(base, *name.split("/"))
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    src = tf.extractfile(m)
    if src is None:
        raise RuntimeError("无法读取安装包成员：%s" % name)
    with src, open(dst, "wb") as out:
        shutil.copyfileobj(src, out)
    return name, m.size


def _extract_and_validate(fpk, ver):
    work = os.path.join(UPDATE_DIR, ver)
    stage = os.path.join(work, "stage")
    root = os.path.join(stage, "root")
    app = os.path.join(stage, "app")
    shutil.rmtree(stage, ignore_errors=True)
    os.makedirs(root, exist_ok=True)
    os.makedirs(app, exist_ok=True)
    total = 0
    app_tgz = None
    try:
        with tarfile.open(fpk, "r:*") as tf:
            for m in tf.getmembers():
                if m.name.replace("\\", "/") in (".", "./") and m.isdir():
                    continue
                name = _safe_name(m.name)
                if name == "app.tgz":
                    if not m.isfile() or m.issym() or m.islnk():
                        raise RuntimeError("app.tgz 不是普通文件")
                    if m.size < 0 or m.size > _MAX_EXTRACT_BYTES:
                        raise RuntimeError("app.tgz 超过大小上限")
                    app_tgz = tf.extractfile(m)
                    if app_tgz is None:
                        raise RuntimeError("无法读取 app.tgz")
                    app_tgz = app_tgz.read()
                    continue
                _, size = _extract_member(tf, m, root)
                total += size
                if total > _MAX_EXTRACT_BYTES:
                    raise RuntimeError("安装包解压后超过大小上限")
        if not app_tgz:
            raise RuntimeError("安装包缺少 app.tgz")
        with tarfile.open(fileobj=io.BytesIO(app_tgz), mode="r:*") as tf:
            for m in tf.getmembers():
                if m.name.replace("\\", "/") in (".", "./") and m.isdir():
                    continue
                _, size = _extract_member(tf, m, app)
                total += size
                if total > _MAX_EXTRACT_BYTES:
                    raise RuntimeError("安装包解压后超过大小上限")
    except tarfile.TarError as e:
        raise RuntimeError("安装包格式错误：%s" % str(e)[:160])

    _validate_version(app, root, ver)
    _validate_no_secrets(root)
    _validate_no_secrets(app)
    return stage


def _read_version_py(path):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            text = f.read(200000)
    except OSError:
        return ""
    m = re.search(r"(?m)^\s*VERSION\s*=\s*[\"']([^\"']+)[\"']", text)
    return m.group(1) if m else ""


def _read_manifest_version(path):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                m = re.match(r"\s*version\s*=\s*([0-9][0-9A-Za-z.\-]*)", line)
                if m:
                    return m.group(1)
    except OSError:
        pass
    return ""


def _validate_version(app, root, ver):
    for need in ("app.py", "core/version.py", "static/index.html"):
        if not os.path.isfile(os.path.join(app, *need.split("/"))):
            raise RuntimeError("安装包缺少必需文件：app/%s" % need)
    got = _read_version_py(os.path.join(app, "core", "version.py"))
    if got != ver:
        raise RuntimeError("安装包 app 版本为 %s，与目标 %s 不一致" % (got or "未知", ver))
    mver = _read_manifest_version(os.path.join(root, "manifest"))
    if mver != ver:
        raise RuntimeError("安装包 manifest 版本为 %s，与目标 %s 不一致" % (mver or "未知", ver))
    try:
        with open(os.path.join(app, "static", "index.html"), "r",
                  encoding="utf-8", errors="replace") as f:
            html = f.read(300000)
    except OSError:
        html = ""
    if ("V='%s'" % ver) not in html and ('V="%s"' % ver) not in html:
        raise RuntimeError("安装包 index.html 版本标记与目标 %s 不一致" % ver)


def _validate_no_secrets(base):
    for dirpath, dirnames, filenames in os.walk(base):
        for d in list(dirnames):
            if d in _FORBIDDEN_DIRS:
                raise RuntimeError("安装包含禁用目录：%s" % d)
        rel = os.path.relpath(dirpath, base).replace(os.sep, "/")
        for fn in filenames:
            if any(fnmatch.fnmatch(fn, pat) for pat in _FORBIDDEN_FILES):
                raise RuntimeError("安装包含敏感/禁用文件：%s/%s"
                                   % ("" if rel == "." else rel + "/", fn))


def _prepare_runner(ver):
    """把执行器复制到持久化目录，避免覆盖 APPDEST/cmd 时截断正在运行的脚本。

    优先使用本次安装包自带的执行器（与目标版本配套），并统一转为 LF：
    Windows 检出或手工部署的旧执行器可能是 CRLF，bash 会直接语法报错。
    """
    work = os.path.join(UPDATE_DIR, ver)
    candidates = (os.path.join(work, "stage", "root", "cmd", "self_update"),
                  os.path.join(HERE, "cmd", "self_update"),
                  os.path.join(os.path.dirname(HERE), "cmd", "self_update"))
    src = ""
    for p in candidates:
        if os.path.isfile(p):
            src = p
            break
    if not src:
        raise RuntimeError("安装包缺少 cmd/self_update 执行器")
    os.makedirs(work, exist_ok=True)
    dst = os.path.join(work, "self_update.sh")
    with open(src, "rb") as f:
        data = f.read()
    data = data.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    with open(dst, "wb") as f:
        f.write(data)
    os.chmod(dst, 0o755)
    if shutil.which("bash"):
        try:
            chk = subprocess.run(["bash", "-n", dst], capture_output=True,
                                 timeout=10)
        except Exception as e:
            raise RuntimeError("更新执行器校验失败：%s" % e)
        if chk.returncode != 0:
            msg = (chk.stderr or b"").decode("utf-8", "replace").strip()
            raise RuntimeError("更新执行器语法错误：%s" % msg[:300])
    return dst


def _spawn_runner(runner, stage, ver):
    port = str(_int(config.g("PORT", "8788"), 8788))
    py = sys.executable or "python3"
    os.makedirs(PERSIST_DIR, exist_ok=True)
    logf = open(LOG_FILE, "ab", buffering=0)
    kw = {}
    if os.name == "posix":
        kw["start_new_session"] = True
    else:
        kw["creationflags"] = getattr(subprocess, "DETACHED_PROCESS", 0)
    try:
        subprocess.Popen(
            ["bash", runner, stage, ver, HERE, PERSIST_DIR, port, py,
             STATUS_FILE, LOG_FILE],
            stdin=subprocess.DEVNULL, stdout=logf, stderr=subprocess.STDOUT,
            close_fds=True, cwd=PERSIST_DIR, **kw)
    finally:
        try:
            logf.close()
        except Exception:
            pass
