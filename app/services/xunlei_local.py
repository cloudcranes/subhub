"""迅雷本机 App API 客户端：SVIP 下载 → 本地 spool → 123 云盘。

本机迅雷 NAS 版在 127.0.0.1:2345 暴露 Web API，认证令牌由首页内联
``function uiauth(value){ return "..." }`` 注入，请求头名为 ``pan-auth``。
这里只封装本机调用，不依赖第三方 Python 包。
"""
import hashlib
import html
import json
import os
import re
import shutil
import threading
import time
import urllib.parse
import urllib.request

from core import config, db, log
from services import common
from core import categories
from services import fast123, normalize, strm
from services.rename_manifest import RenameManifest

BASE = os.environ.get("XUNLEI_LOCAL_BASE") or "http://127.0.0.1:2345/webman/3rdparty/pan-xunlei-com/index.cgi"
DEFAULT_SPOOL = "/vol2/@team/Downloads/action/xunlei"
_TOKEN_LOCK = threading.Lock()
_TOKEN = {"value": "", "ts": 0.0, "base": ""}


def _spool():
    return (config.g("XUNLEI_SPOOL", DEFAULT_SPOOL) or DEFAULT_SPOOL).strip()


def spool_root():
    """迅雷下载目录（spool）的真实路径，用于导入路径白名单校验。"""
    try:
        return os.path.realpath(_spool())
    except Exception:
        return os.path.realpath(DEFAULT_SPOOL)


def resolve_spool_path(path):
    """M-02：把 path 归一为 realpath 并校验其位于 spool 目录下。

    合法（path 等于 spool 或位于 spool 之下）返回真实路径；越界/空/异常返回 None。
    """
    if not path:
        return None
    try:
        rp = os.path.realpath(str(path))
    except Exception:
        return None
    root = spool_root()
    if rp == root or rp.startswith(root + os.sep):
        return rp
    return None


def _timeout():
    try:
        return max(60, int(float(config.g("XUNLEI_TIMEOUT", "21600"))))
    except Exception:
        return 21600


def _http(path, method="GET", data=None, timeout=15):
    url = path if path.startswith("http") else (BASE.rstrip("/") + "/" + path.lstrip("/"))
    body = None
    headers = {"pan-auth": _token_value(), "Device-Space": "", "Accept": "application/json"}
    if data is not None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
    if not raw:
        return {}
    try:
        return json.loads(raw.decode("utf-8", "replace"))
    except Exception:
        return {"_raw": raw.decode("utf-8", "replace")[:2000]}


def _token_value(force=False):
    """从迅雷 Web 首页解析 uiauth 令牌；缓存 5 分钟。"""
    now = time.time()
    with _TOKEN_LOCK:
        if not force and _TOKEN["value"] and _TOKEN["base"] == BASE and now - _TOKEN["ts"] < 300:
            return _TOKEN["value"]
        try:
            with urllib.request.urlopen(BASE.rstrip("/") + "/", timeout=10) as r:
                page = r.read().decode("utf-8", "replace")
            m = re.search(r'function\s+uiauth\s*\(\s*value\s*\)\s*\{\s*return\s*"([^"]+)"', page)
            if not m:
                raise RuntimeError("未找到 xunlei uiauth 令牌")
            _TOKEN.update({"value": html.unescape(m.group(1)), "ts": now, "base": BASE})
            return _TOKEN["value"]
        except Exception as e:
            log.err("xunlei.token", e)
            raise


def _call(path, method="GET", data=None, timeout=20, retry=True):
    """带一次令牌刷新的 API 调用。"""
    try:
        return _http(path, method=method, data=data, timeout=timeout)
    except Exception as e:
        if not retry:
            raise
        # 令牌过期时刷新一次
        _token_value(force=True)
        return _http(path, method=method, data=data, timeout=timeout)


def info():
    return _call("device/info")


def device_config():
    return _call("device/config")


def set_device_config(cfg):
    return _call("device/config", method="POST", data=cfg or {})


def ensure_spool():
    """创建 spool，尽量把迅雷下载目录指到 spool。返回 (spool, config_ok)。"""
    p = _spool()
    os.makedirs(p, exist_ok=True)
    try:
        os.chmod(p, 0o1777)  # B-P2-10：sticky 位，跨用户可写但不可删除/替换他人文件
    except Exception:
        pass
    # 迅雷容器已把 /downloads 映射到 action/xunlei；不要再改 device/config，
    # 否则可能把路径指到容器内不存在的挂载点。spool 只负责读取与建目录。
    return p, True


def add_url_task(url, name=""):
    """创建本机迅雷下载任务。返回 API 原始响应。"""
    url = (url or "").strip()
    if not url:
        raise ValueError("url 为空")
    name = (name or "").strip() or os.path.basename(urllib.parse.urlparse(url).path) or "xunlei_download"
    try:
        target = (info().get("target") or "")
    except Exception:
        target = ""
    body = {
        "type": "user#download-url",
        "name": name,
        "file_name": name,
        "file_size": "0",
        "space": "",
        "params": {
            "target": target,
            "url": url,
            "total_file_count": "0",
            "parent_folder_id": "",
            "mime_type": "",
            "file_id": "",
        },
    }
    return _call("drive/v1/task", method="POST", data=body)


def add_cloud_file_task(file_id, name=""):
    body = {
        "type": "user#download",
        "name": name or file_id,
        "file_name": name or file_id,
        "file_size": "0",
        "space": "",
        "params": {"target": "", "file_id": file_id},
    }
    return _call("drive/v1/task", method="POST", data=body)


_SPACE = {"value": "", "ts": 0.0}


def _space():
    """本机设备空间（user#download-url 任务只在 device space 里可见）。"""
    now = time.time()
    if _SPACE["value"] and now - _SPACE["ts"] < 300:
        return _SPACE["value"]
    try:
        v = (info() or {}).get("target") or ""
        if v:
            _SPACE.update({"value": v, "ts": now})
        return v
    except Exception:
        return _SPACE["value"]


def list_tasks(limit=50):
    q = {"limit": int(limit)}
    sp = _space()
    if sp:
        q["space"] = sp
    r = _call("drive/v1/tasks?" + urllib.parse.urlencode(q))
    return (r or {}).get("tasks") or []


def tasks(limit=50):
    return {"ok": True, "tasks": [{ "id": t.get("id"), "name": t.get("name"), "type": t.get("type"),
                                   "phase": t.get("phase"), "progress": t.get("progress"),
                                   "message": t.get("message"), "file_size": t.get("file_size")}
                                  for t in list_tasks(limit) if t.get("type") in ("user#download-url", "user#download", "offline")]}


def task_progress(task_id):
    for t in list_tasks(100):
        if str(t.get("id")) == str(task_id):
            return t
    return None


def cancel_task(task_id):
    """尽量取消本机迅雷任务；失败只记日志，由调用方继续走回退。"""
    if not task_id:
        return False
    try:
        _call("drive/v1/task/%s" % urllib.parse.quote(str(task_id), safe=""),
              method="DELETE", retry=False)
        return True
    except Exception as e:
        log.err("xunlei.cancel_task", e, str(task_id))
        return False


def _to_int(v, default=0):
    """把迅雷返回的进度/大小（int、float、'12.3%'、'1.5GB'）转成整数。"""
    if v is None:
        return default
    if isinstance(v, (int, float)):
        try:
            return int(v)
        except Exception:
            return default
    s = str(v).strip().replace(",", "")
    try:
        return int(float(s.rstrip("%")))
    except Exception:
        pass
    m = re.match(r"(?i)^([\d.]+)\s*(B|KB|KIB|MB|MIB|GB|GIB|TB|TIB)$", s)
    if not m:
        return default
    try:
        n = float(m.group(1))
    except Exception:
        return default
    unit = m.group(2).lower()
    mult = {"b": 1, "kb": 1024, "kib": 1024, "mb": 1024 ** 2, "mib": 1024 ** 2,
            "gb": 1024 ** 3, "gib": 1024 ** 3, "tb": 1024 ** 4, "tib": 1024 ** 4}
    return int(n * mult.get(unit, 1))


def _task_speed_bps(t, last, started, initial_done):
    """计算任务平均速度；优先使用 API 的 speed/speed_bps 字段。"""
    t = t or {}
    for key in ("speed", "speed_bps", "download_speed"):
        v = t.get(key)
        if v not in (None, ""):
            try:
                n = float(v)
            except Exception:
                n = 0.0
            if n > 0:
                return n
    # 本机迅雷把实时速度放在 params.speed / params.speedup_speed 中，顶层没有。
    params = t.get("params") or {}
    for key in ("speed", "speed_bps", "download_speed", "speedup_speed"):
        v = params.get(key)
        if v not in (None, ""):
            try:
                n = float(v)
            except Exception:
                n = 0.0
            if n > 0:
                return n
    done = _to_int(t.get("downloaded") or t.get("downloaded_bytes") or 0)
    if not done:
        progress = t.get("progress")
        size = _to_int(t.get("file_size") or t.get("size") or 0)
        try:
            pct = float(str(progress or 0).rstrip("%"))
        except Exception:
            pct = 0.0
        if size > 0:
            done = int(size * pct / 100.0)
    elapsed = max(0.001, time.time() - started)
    return max(0.0, (done - initial_done) / elapsed)


def _phase_done(t):
    t = t or {}
    p = str(t.get("phase") or "").upper()
    if p in ("PHASE_TYPE_COMPLETE", "COMPLETE", "DONE"):
        return True
    # T-05：progress 可能是 "100%"/"3.5"/None 等非整数，容错解析，绝不因脏值抛 ValueError。
    try:
        return int(float(t.get("progress") or 0)) >= 100
    except (TypeError, ValueError):
        return False


def _phase_fail(t):
    p = str((t or {}).get("phase") or "").upper()
    return "ERROR" in p or "FAIL" in p


def wait_task(task_id, timeout=None, on_progress=None, cancel=None,
              slow_after=0, min_bps=0, expect_sec=0):
    """等待迅雷任务完成；可选速度慢/超时保护（M-04/T-05）。

    slow_after/min_bps/expect_sec 任一为 0 时对应保护关闭；返回
    {ok, slow=True, speed_bps, elapsed} 时由调用方决定是否回退 CD2。
    """
    deadline = time.time() + (timeout or _timeout())
    started = time.time()
    initial = None
    last = None
    while time.time() < deadline:
        if cancel and cancel():
            return {"ok": False, "cancelled": True, "task": last, "error": "已取消"}
        t = task_progress(task_id)
        if t:
            last = t
            if initial is None:
                initial = _to_int(t.get("downloaded") or t.get("downloaded_bytes") or 0)
                if not initial:
                    size0 = _to_int(t.get("file_size") or t.get("size") or 0)
                    try:
                        pct0 = float(str(t.get("progress") or 0).rstrip("%"))
                    except Exception:
                        pct0 = 0.0
                    initial = int(size0 * pct0 / 100.0) if size0 else 0
            if on_progress:
                try:
                    on_progress(t)
                except Exception:
                    pass
            if _phase_done(t):
                return {"ok": True, "task": t}
            if _phase_fail(t):
                return {"ok": False, "task": t, "error": t.get("message") or "迅雷下载失败"}
            elapsed = time.time() - started
            speed = _task_speed_bps(t, last, started, initial or 0)
            slow = False
            if slow_after and elapsed >= float(slow_after) and min_bps:
                slow = speed < float(min_bps) * 1024 * 1024
            if expect_sec and elapsed >= float(expect_sec):
                slow = True
            if slow:
                return {"ok": False, "slow": True, "task": t,
                        "error": "NAS迅雷下载速度过慢（%.2f MB/s，已等待 %d 秒）" % (
                            speed / 1024 / 1024, int(elapsed)),
                        "speed_bps": speed, "elapsed": elapsed}
        time.sleep(3)
    return {"ok": False, "task": last, "error": "迅雷下载超时"}


def _safe_mtime(p):
    try:
        return os.path.getmtime(p)
    except Exception:
        return 0


# ── A-02/A-04 每任务文件认领：并发任务共享同一 spool，按绝对路径 + 跨进程原子锁
# 认领，避免相互串台。权威状态放在 spool/_claims/<sha1(realpath)>.claim（内容是 job_id），
# 用 O_CREAT|O_EXCL 原子创建实现跨进程互斥；进程内 _CLAIMS 仅作缓存与 TTL 清理用。──
_CLAIM_LOCK = threading.Lock()
_CLAIMS = {}  # realpath -> job_id（进程内缓存，非权威）


def _claims_dir(spool=None):
    d = os.path.join(spool or _spool(), "_claims")
    try:
        os.makedirs(d, exist_ok=True)
        os.chmod(d, 0o700)  # B-P2-10：认领目录仅属主可访问
    except Exception:
        pass
    return d


def _claim_path(spool, realpath):
    h = hashlib.sha1(str(realpath).encode("utf-8", "ignore")).hexdigest()
    return os.path.join(_claims_dir(spool), h + ".claim")


def _claim_owner(spool, realpath):
    """读取该文件的跨进程认领者 job_id；无人认领或读失败返回 None。"""
    try:
        with open(_claim_path(spool, realpath), "r", encoding="utf-8") as f:
            v = (f.read() or "").strip()
        return int(v) if v else None
    except Exception:
        return None


def _reclaim_stale_claims(spool=None):
    """R5C-07：回收认领者 job 已不存在或已非活动态的 .claim 文件。

    进程在 _claim_files 之后、_release_claims 之前崩溃（含升级重启）会永久留下 claim，
    新任务 O_EXCL 失败且 owner≠me → 文件被排除；cleanup_spool_ttl 又见 claim 即跳过，
    导致 spool 文件永久占用且同一资源不可再用。调用方须持有 _CLAIM_LOCK。
    """
    n = 0
    try:
        d = _claims_dir(spool)
        names = os.listdir(d)
    except Exception:
        return 0
    for fn in names:
        if not fn.endswith(".claim"):
            continue
        fp = os.path.join(d, fn)
        try:
            # 读句柄必须先关闭再删除：Windows 下在 with 内 os.remove 会报共享冲突。
            with open(fp, "r", encoding="utf-8") as f:
                raw = (f.read() or "").strip()
            jid = int(raw) if raw else 0
            stale = True
            if jid:
                j = db.get_job(jid)
                if j:
                    stale = str(j.get("status") or "") not in (
                        "queued", "running", "downloading")
                else:
                    # job 行已不存在（历史裁剪/库重建）：给 1 小时宽限，避免把刚
                    # 创建、DB 行尚未落下的认领误删。
                    try:
                        stale = time.time() - os.path.getmtime(fp) > 3600
                    except Exception:
                        stale = False
            if stale:
                os.remove(fp); n += 1
        except Exception:
            continue
    return n


def _claim_files(paths, jid, spool=None):
    """把 paths 中尚未被其它任务（含跨进程）认领的文件归本任务；返回本任务可用文件列表。"""
    got = []
    me = int(jid)
    with _CLAIM_LOCK:
        _reclaim_stale_claims(spool)
        for p in paths or []:
            try:
                rp = os.path.realpath(p)
            except Exception:
                rp = p
            cp = _claim_path(spool, rp)
            ok = False
            try:
                fd = os.open(cp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)  # B-P2-10：claim 文件仅属主可读写
                try:
                    os.write(fd, str(me).encode("utf-8"))
                finally:
                    os.close(fd)
                ok = True
            except FileExistsError:
                # 已被某任务（可能跨进程）认领；仅本人可复用
                if _claim_owner(spool, rp) == me:
                    ok = True
            except Exception as e:
                # D3-P2：认领失败（权限/磁盘满/路径异常）不能直接当「无人认领」放行——
                # 那样两个任务会同时认领同一文件，互相截断对方的写入。只有确认无人认领
                # （进程内缓存也没有其它 owner）才放行，并且必须留痕。
                try:
                    log.warn("xunlei.claim_fail", e, rp)
                except Exception:
                    pass
                owner = _CLAIMS.get(rp)
                if owner is None or owner == me:
                    ok = True
            if ok:
                _CLAIMS[rp] = me
                got.append(p)
    return got


def _release_claims(jid):
    me = int(jid)
    with _CLAIM_LOCK:
        for rp in [k for k, v in list(_CLAIMS.items()) if v == me]:
            _CLAIMS.pop(rp, None)
    # 清理本任务在跨进程锁目录留下的 claim 文件
    try:
        d = _claims_dir(_spool())
        for fn in os.listdir(d):
            if not fn.endswith(".claim"):
                continue
            fp = os.path.join(d, fn)
            try:
                # B-P2-10/Windows：先关闭读句柄再删除（with 内 os.remove 会共享冲突，
                # 异常被吞后 claim 永远留着 → 后续任务无法再认领该文件）。
                with open(fp, "r", encoding="utf-8") as f:
                    _owner = int((f.read() or "0").strip() or 0)
                if _owner == me:
                    os.remove(fp)
            except Exception:
                pass
    except Exception:
        pass


def _under(p, root):
    try:
        rp = os.path.realpath(p); rr = os.path.realpath(root)
        return rp == rr or rp.startswith(rr + os.sep)
    except Exception:
        return False


def cleanup_task_files(paths, spool):
    """A-23：安全删除已成功入库的任务文件（仅限 spool 内），并向上清理空目录。"""
    spool_r = os.path.realpath(spool)
    removed = 0
    for p in paths or []:
        try:
            if not _under(p, spool_r):
                continue
            rp = os.path.realpath(p)
            if os.path.isfile(rp):
                os.remove(rp); removed += 1
                d = os.path.dirname(rp)
                while _under(d, spool_r) and os.path.realpath(d) != spool_r:
                    try:
                        if os.listdir(d):
                            break
                        os.rmdir(d); d = os.path.dirname(d)
                    except Exception:
                        break
        except Exception as e:
            log.err("xunlei.cleanup", e, str(p))
    return removed


class _Cancelled(Exception):
    """D-04：用户主动停止的信号，统一转成结构化 stopped 返回，而非抛裸 RuntimeError。"""


def _spool_cleanable_count(max_age_hours=None):
    """D-23：统计 spool 中超过 TTL 且未被活动任务/跨进程认领的陈旧文件数（只读）。"""
    spool = _spool()
    spool_r = os.path.realpath(spool)
    try:
        hours = float(max_age_hours if max_age_hours is not None
                      else (config.g("XUNLEI_SPOOL_TTL_HOURS", "72") or 72))
    except Exception:
        hours = 72.0
    if hours <= 0:
        return 0
    cutoff = time.time() - hours * 3600
    with _CLAIM_LOCK:
        active = set(_CLAIMS.keys())
    n = 0
    for p2 in _all_files(spool):
        try:
            rp = os.path.realpath(p2)
            if rp in active:
                continue
            if os.path.exists(_claim_path(spool, rp)):
                continue
            if not _under(rp, spool_r):
                continue
            if os.path.getmtime(rp) >= cutoff:
                continue
            n += 1
        except Exception:
            pass
    return n


def cleanup_spool_ttl(max_age_hours=None):
    """A-23：清理 spool 中超过 TTL 且未被活动任务认领的陈旧文件。"""
    spool = _spool()
    spool_r = os.path.realpath(spool)
    try:
        hours = float(max_age_hours if max_age_hours is not None
                      else (config.g("XUNLEI_SPOOL_TTL_HOURS", "72") or 72))
    except Exception:
        hours = 72.0
    if hours <= 0:
        return 0
    cutoff = time.time() - hours * 3600
    with _CLAIM_LOCK:
        active = set(_CLAIMS.keys())
        # R5C-07：先回收无主 claim，否则这些 spool 文件永远不会进入下面的清理分支。
        _reclaim_stale_claims(spool)
    removed = 0
    for p in _all_files(spool):
        try:
            rp = os.path.realpath(p)
            if rp in active:
                continue
            # A-04：跨进程 claim 文件存在 → 视为其它任务在认领，勿清。
            if os.path.exists(_claim_path(spool, rp)):
                continue
            if not _under(rp, spool_r):
                continue
            if os.path.getmtime(rp) >= cutoff:
                continue
            os.remove(rp); removed += 1
        except Exception:
            pass
    return removed


_SIDECAR_SUFFIXES = (".xlinfo", ".sync_info")


def _is_sidecar(name):
    """T-05：迅雷/同步盘生成的侧车文件与非媒体临时文件，不应作为导入目标。"""
    n = str(name or "").strip().lower()
    if not n:
        return True
    base = os.path.basename(n)
    if base in (".ds_store", "thumbs.db"):
        return True
    return n.endswith(_SIDECAR_SUFFIXES)


def _all_files(spool):
    out = []
    try:
        for root, dirs, fns in os.walk(spool):
            # A-04：_claims 目录存跨进程认领锁文件，不属于下载产物。
            dirs[:] = [d for d in dirs if d != "_claims"]
            for fn in fns:
                if _is_sidecar(fn):
                    continue
                out.append(os.path.join(root, fn))
    except Exception:
        pass
    return sorted(set(out))


def files_since(spool, since, name_hint="", before=None, jid=None):
    """找 spool 下 since 之后的文件；优先新出现的文件，其次修改时间，最后任务名。

    A-04：传入 jid 时，跳过已被其它任务（含跨进程）认领的文件，避免把并发任务的
    产出误认成自己的。"""
    old = set(before or [])
    cur = _all_files(spool)
    out = [p for p in cur if p not in old]
    if not out:
        for p in cur:
            try:
                if os.stat(p).st_mtime >= since - 2:
                    out.append(p)
            except Exception:
                pass
    if not out and name_hint:
        p = os.path.join(spool, name_hint)
        if os.path.exists(p):
            out.append(p)
    out = sorted(set(out))
    if jid is not None:
        me = int(jid)
        keep = []
        for p in out:
            try:
                rp = os.path.realpath(p)
            except Exception:
                rp = p
            owner = _claim_owner(spool, rp)
            if owner is None:
                owner = _CLAIMS.get(rp)
            if owner is None or owner == me:
                keep.append(p)
        out = keep
    return out


def _safe_name(name):
    # A-31：收敛到 services.common.safe_name（space 风格，截断 180）。
    return common.safe_name(name, default="xunlei_download", maxlen=180, style="space")


def guess_name(url):
    """M-01：从 magnet/ed2k/普通 URL 推断可读名称，任何输入都不抛异常。

    资源页名称留空时由它兜底，避免调用不存在的函数导致 500。
    """
    u = str(url or "").strip()
    if not u:
        return ""
    try:
        low = u.lower()
        if low.startswith("magnet:"):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(u).query)
            dn = (q.get("dn") or [""])[0]
            if dn:
                return _safe_name(urllib.parse.unquote(dn))
            xt = (q.get("xt") or [""])[0]
            m = re.search(r"btih:([0-9a-zA-Z]+)", xt)
            if m:
                return _safe_name("磁力_" + m.group(1)[:16])
            return "磁力任务"
        if low.startswith("ed2k:"):
            parts = u.split("|")
            if len(parts) >= 3 and parts[2]:
                return _safe_name(urllib.parse.unquote(parts[2]))
            return "ed2k任务"
        base = os.path.basename(urllib.parse.unquote(urllib.parse.urlparse(u).path or ""))
        if base:
            return _safe_name(base)
        return _safe_name("xunlei_download")
    except Exception:
        return ""


def _choose_import_path(files, spool):
    """T-05：多文件时选一个合适的上传根路径。

    - 单文件 → 该文件；
    - 多文件同一父目录 → 该父目录；
    - 多文件不同父目录 → 取公共父目录；若公共父目录即 spool 本身，退回首个文件所在目录。
    """
    files = [f for f in (files or []) if f]
    if not files:
        return None
    if len(files) == 1:
        return files[0]
    dirs = [os.path.dirname(p) or "." for p in files]
    try:
        common = os.path.commonpath(dirs)
    except Exception:
        common = dirs[0]
    try:
        if os.path.realpath(common) == os.path.realpath(spool):
            return dirs[0]
    except Exception:
        pass
    return common



def _upload_via_cd2_mount(local_path, category, nm):
    """CD2 的 123 挂载目录兜底复制（WriteToFile 对大文件不稳定时使用）。"""
    root = str(config.g("XUNLEI_CD2_MOUNT", "/vol02/1000-1-e7c09730/EMBY") or "").strip()
    if not root or not os.path.isdir(root):
        return {"ok": False, "error": "CD2 123 挂载目录不可用：%s" % root}
    dst_root = os.path.join(root, categories.rel(category).strip("/"))
    try:
        os.makedirs(dst_root, exist_ok=True)
        dst = os.path.join(dst_root, nm)
        if os.path.isdir(local_path):
            shutil.copytree(local_path, dst, dirs_exist_ok=True)
        else:
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy2(local_path, dst)
        return {"ok": True, "method": "cd2_mount", "target": dst}
    except Exception as e:
        return {"ok": False, "error": "CD2 挂载复制失败：%s" % e}


def import_to_123(local_path, category, name=None):
    """本地文件/目录 → 123 分类目录，随后规范化并触发 strm。

    M-03：总 ok 需同时满足 上传 + 规范化 + strm 增长；任一步失败即返回 ok=False，
    stage/error 指明失败阶段，避免“显示完成但 strm 未增长”的假成功（job #1268 类型）。
    """
    if not local_path or not os.path.exists(local_path):
        return {"ok": False, "stage": "input", "error": "本地路径不存在：%s" % local_path}
    cat = (category or "").strip()
    if cat not in categories.CATEGORIES:
        return {"ok": False, "stage": "input", "error": "未知分类：%s" % cat}
    nm = _safe_name(name or os.path.basename(local_path.rstrip("/")))
    rel = categories.rel(cat)
    # 单文件时 target_path 是父目录（文件名由 save_local 用 basename）；目录时才是目标目录。
    is_file = os.path.isfile(local_path)
    target = "EMBY/" + rel.strip("/") + ("" if is_file else "/" + nm)
    res = fast123.save_local(local_path, target_path=target)
    if not res.get("ok"):
        # 大文件走 CD2 WriteToFile 可能报 EXC；优先用 CD2 的 123 挂载目录复制。
        mount = _upload_via_cd2_mount(local_path, cat, nm)
        if not mount.get("ok"):
            return {"ok": False, "stage": "upload",
                    "error": res.get("error") or "本地文件上传 123 失败",
                    "upload": res, "mount": mount}
        res = mount
    mf = RenameManifest(kind="auto_transfer", title="%s/%s" % (cat, nm),
                        category=cat, target=nm)
    norm = {}
    try:
        norm = normalize.reorganize_show(cat, nm, recorder=mf.record)
    except Exception as e:
        norm = {"ok": False, "error": str(e)}
    sres = {}
    try:
        sres = strm.trigger_and_wait(cat, nm)  # D-09：超时走 STRM_WAIT_TIMEOUT(默认300s)
    except Exception as e:
        sres = {"ok": False, "error": str(e)}
    norm_ok = bool(norm.get("ok"))
    strm_ok = bool(sres.get("ok"))
    mf.finish(ok=norm_ok and strm_ok)
    display_target = "/123云盘/" + target + (("/" + os.path.basename(local_path)) if is_file else "")
    out = {"ok": norm_ok and strm_ok, "upload": res, "normalize": norm, "strm": sres,
           "target": display_target, "manifest_id": mf.id}
    if not norm_ok:
        out["stage"] = "normalize"
        out["error"] = "规范化失败：%s" % (norm.get("error") or norm.get("msg") or "未知错误")
    elif not strm_ok:
        out["stage"] = "strm"
        out["error"] = "strm 生成失败：%s" % (sres.get("error") or "未增长")
    return out


def status():
    s = {}
    try:
        s["info"] = info()
    except Exception as e:
        return {"ok": False, "error": "迅雷本机 API 不可用：%s" % e}
    try:
        s["config"] = device_config()
    except Exception:
        s["config"] = {}
    try:
        s["tasks"] = list_tasks(30)
    except Exception:
        s["tasks"] = []
    u = s["info"].get("user") or {}
    vip = u.get("vip") or {}
    sp = _spool()
    free = total = 0
    try:
        du = shutil.disk_usage(sp)
        free, total = du.free, du.total
    except Exception:
        try:
            du = shutil.disk_usage(os.path.dirname(sp) or "/")
            free, total = du.free, du.total
        except Exception:
            pass
    # T-05：单次扫描 spool，供文件数与最近文件复用（原来调用两次 _all_files，1210 文件重复遍历）。
    sp_files = _all_files(sp)
    return {
        "ok": True,
        "user": u.get("name") or "",
        "user_id": u.get("id") or "",
        "vip": {"is_vip": bool(vip.get("is_vip")), "level": vip.get("level") or 0,
                "isyear": bool(vip.get("isyear")), "vastype": vip.get("vastype") or ""},
        "task_daily_limit": s["info"].get("task_daily_limit") or {},
        "target": s["info"].get("target") or "",
        "spool": sp,
        "spool_free": free,
        "spool_total": total,
        "spool_files": len(sp_files),
        "spool_cleanable": _spool_cleanable_count(),
        "spool_ttl_hours": float(config.g("XUNLEI_SPOOL_TTL_HOURS", "72") or 72),
        "spool_recent": [os.path.basename(x) for x in sorted(sp_files, key=_safe_mtime, reverse=True)[:10]],
        "config_paths": (s.get("config") or {}).get("download_paths") or [],
        "tasks": [{"id": t.get("id"), "name": t.get("name"), "type": t.get("type"),
                   "phase": t.get("phase"), "progress": t.get("progress"),
                   "message": t.get("message"), "file_size": t.get("file_size")}
                  for t in s["tasks"][:30]],
    }


def run_job(job_id, url, name, category, sid=0, dry_run=False, cancel=None,
            fallback_on_slow=False, slow_after=0, min_bps=0, expect_sec=0):
    """后台任务：下载 → 等待 → 上传 123 → 规范化 → strm。

    cancel：可选 callable() -> bool，返回 True 时尽快中断（M-04）。返回 payload dict
    （ok/msg/error/detail），由调用方据此判定任务终态。
    """
    jid = int(job_id)
    spool = _spool()
    try:
        os.makedirs(spool, exist_ok=True)
        os.chmod(spool, 0o1777)  # B-P2-10：sticky 位
    except Exception:
        pass
    started = time.time()
    before = _all_files(spool)
    # A-23：进入任务时顺带清理 spool 内超过 TTL 的陈旧文件（未被活动任务认领）。
    try:
        cleanup_spool_ttl()
    except Exception:
        pass
    detail = {"phase": "queued", "url": url, "name": name, "category": category,
              "spool": spool, "started": started}

    def _cancelled():
        try:
            return bool(cancel and cancel())
        except Exception:
            return False

    def _fallback_payload(reason, err, task=None):
        """本地阶段失败/过慢时交给上层编排切 CD2；不把 job 标成最终 fail。"""
        d = dict(detail)
        d.update({"phase": "fallback", "fallback": True, "fallback_reason": reason,
                  "fallback_error": str(err)[:480], "task": task or {},
                  "finished": time.time()})
        try:
            db.update_job(jid, "running", "NAS迅雷速度过慢，切换 CD2 离线", d)
        except Exception:
            pass
        return {"ok": False, "fallback": True, "reason": reason,
                "error": str(err), "detail": d}

    try:
        db.update_job(jid, "running", "迅雷下载排队中", detail)
        ensure_spool()
        if _cancelled():
            raise _Cancelled()
        try:
            r = add_url_task(url, name)
            if isinstance(r, dict) and r.get("error"):
                raise RuntimeError(r.get("error_description") or r.get("error") or str(r))
        except Exception as e:
            if fallback_on_slow and not _cancelled():
                return _fallback_payload("local_submit_failed", str(e))
            raise
        task = (r or {}).get("task") or {}
        tid = task.get("id") or ""
        if not tid:
            raise RuntimeError("迅雷未返回任务 id：%s" % str(r)[:300])
        detail.update({"phase": "downloading", "task_id": tid})
        db.update_job(jid, "running", "迅雷下载中", detail)

        def _prog(t):
            d = dict(detail)
            d.update({"phase": "downloading", "progress": t.get("progress") or 0,
                      "speed": t.get("speed") or t.get("speed_bps") or 0,
                      "task_message": t.get("message") or ""})
            try:
                db.update_job(jid, "running", "迅雷下载中（%s%%）" % (t.get("progress") or 0), d)
            except Exception:
                pass

        w = wait_task(tid, on_progress=_prog, cancel=cancel,
                      slow_after=slow_after if fallback_on_slow else 0,
                      min_bps=min_bps if fallback_on_slow else 0,
                      expect_sec=expect_sec if fallback_on_slow else 0)
        if w.get("cancelled"):
            try:
                cancel_task(tid)
            except Exception:
                pass
            raise _Cancelled()
        if not w.get("ok"):
            # D3-P2：旧实现只在 fallback_on_slow 时取消迅雷任务；非回退路径（或超时）直接抛错，
            # 迅雷侧任务继续跑，继续往 spool 写文件，后续任务会把它的文件当自己的认领走。
            try:
                cancel_task(tid)
            except Exception as e:
                try:
                    log.warn("xunlei.cancel_after_fail", e, "task=%s" % tid)
                except Exception:
                    pass
            if fallback_on_slow:
                return _fallback_payload("local_slow" if w.get("slow") else "local_failed",
                                         w.get("error") or "迅雷下载失败", w.get("task"))
            raise RuntimeError(w.get("error") or "迅雷下载失败")
        files = files_since(spool, started, name, before=before, jid=jid)
        # A-02/A-04：仅认领尚未被其它（含跨进程）任务占用的文件，避免多任务共享 spool 串台。
        files = _claim_files(files, jid, spool)
        if not files:
            if fallback_on_slow:
                return _fallback_payload("no_local_files",
                                         "迅雷任务完成但未找到本任务文件", w.get("task"))
            raise RuntimeError("迅雷任务完成但未找到本任务文件（可能被其它任务占用）：%s" % spool)
        detail.update({"files": files[:50], "file_count": len(files)})
        if dry_run:
            detail.update({"phase": "done", "dry_run": True, "finished": time.time()})
            db.update_job(jid, "done", "迅雷下载完成（演练，未导入 123）", detail)
            return {"ok": True, "msg": "迅雷下载完成（演练，未导入 123）", "detail": detail}
        if _cancelled():
            raise _Cancelled()
        detail.update({"phase": "uploading"})
        db.update_job(jid, "running", "上传 123 中", detail)
        # T-05：多文件时按公共父目录/首文件目录选择导入根，避免只取 files[0] 漏传同批其他目录。
        local_path = _choose_import_path(files, spool)
        imp = import_to_123(local_path, category, name)
        detail.update({"import": imp})
        if not imp.get("ok"):
            raise RuntimeError(imp.get("error") or "上传 123 失败")
        detail.update({"phase": "done", "finished": time.time()})
        # A-23：入库成功后清理本任务在 spool 的源文件，避免 spool 无界增长。
        try:
            removed = cleanup_task_files(files, spool)
            detail["cleaned_files"] = removed
        except Exception as e:
            log.err("xunlei.cleanup_after", e, str(jid))
        db.update_job(jid, "done", "迅雷下载并入库完成", detail)
        return {"ok": True, "msg": "迅雷下载并入库完成", "detail": detail}
    except _Cancelled:
        # D-04：主动停止 → 结构化 stopped，不再计为失败污染 jobs_failed。
        detail.update({"phase": "stopped", "finished": time.time()})
        try:
            db.update_job(jid, "stopped", "已停止迅雷下载任务", detail)
        except Exception:
            pass
        return {"ok": False, "stopped": True, "msg": "已停止迅雷下载任务", "detail": detail}
    except Exception as e:
        detail.update({"phase": "failed", "error": str(e), "finished": time.time()})
        try:
            # P1-11：任务页 tasks.js 只把 fail/error/timeout/interrupted 归为失败，旧的 "failed"
            # 会落入 pending。这里统一写标准终态 "fail"，避免失败任务仍显示等待中。
            db.update_job(jid, "fail", "迅雷任务失败：%s" % e, detail)
        except Exception:
            pass
        return {"ok": False, "error": str(e), "detail": detail}
    finally:
        # A-02：任务结束（成功/失败/取消）释放本任务的文件认领。
        try:
            _release_claims(jid)
        except Exception:
            pass
