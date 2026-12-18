"""NAS 本机迅雷下载服务（死磁力兜底）。

定位：本机 qBittorrent 在 `QBT_LOCAL_META_TIMEOUT` 内拿不到磁力元数据（判定死链）后，
改由 NAS 上的迅雷容器（cnk3x/xunlei，本机 2345 端口）尝试下载。链路：

  解析本机迅雷 Web 令牌（首页 uiauth）→ 提交 magnet（`user#download-url`）
  → 轮询任务进度 → 下载完成后按命名计划把文件移入转移专用目录
  （`QBT_LOCAL_TRANSFER_DIR`，由 CD2 监视并上传 123）→ 删除迅雷任务并清理 spool 残留。

边界：
- 只调用本机迅雷容器 API，不使用迅雷云盘作为来源/中转；文件仍经转移目录由 CD2 上传 123；
- 每日免费任务额度横幅（`device/info.task_daily_limit`）可能滞后：不按横幅预先拦截，
  只有接口真正返回额度错误时才识别为 `quota` 失败并给出可读提示；
- 令牌只在内存缓存（5 分钟），不落盘，不出现在消息、detail 或日志中。
"""
import html
import json
import os
import re
import shutil
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from core import config, db, log
from services import common, qbt_local

DEFAULT_BASE = "http://127.0.0.1:2345/webman/3rdparty/pan-xunlei-com/index.cgi"
DEFAULT_SPOOL = "/vol2/@team/Downloads/action/xunlei"
_IGNORE_DIRS = frozenset(("_claims", "subhub_tmp", "云盘缓存文件", ".bt"))
_SIDECAR_SUFFIXES = (".xlinfo", ".sync_info")
# 任务 params.real_path 的根前缀（都映射到 spool 下的相对子路径）：
# 旧容器版为 /downloads/...；fnOS 原生应用版为 /var/apps/xunlei/shares/downloads/...
_REAL_PATH_PREFIXES = ("/downloads/", "/var/apps/xunlei/shares/downloads/")
_QUOTA_RE = re.compile(
    r"(今日|每日|当天|免费).{0,12}(任务|下载|额度|次数)|"
    r"任务数.{0,8}(用完|上限|限制)|额度.{0,8}(用完|不足|上限|限制)|"
    r"开通会员|不限次数|daily.?limit|quota", re.I)

_TOKEN_LOCK = threading.Lock()
_TOKEN = {"value": "", "ts": 0.0, "base": ""}
_SPACE = {"value": "", "ts": 0.0}
# 迅雷下载共用同一个 spool，且任务名/文件识别依赖提交前后的快照：
# 同一进程内串行执行，避免两个兜底任务互相认领对方的文件。
_RUN_LOCK = threading.Lock()


class _XunleiError(Exception):
    """迅雷业务层错误（响应异常等），消息可直接展示给用户。"""


def enabled():
    """XUNLEI_LOCAL_ENABLED=1 才启用；默认关闭。"""
    return str(config.g("XUNLEI_LOCAL_ENABLED", "0") or "0").strip() == "1"


def _base():
    return str(config.g("XUNLEI_LOCAL_BASE", DEFAULT_BASE) or DEFAULT_BASE).strip().rstrip("/")


def _spool():
    return str(config.g("XUNLEI_LOCAL_SPOOL", DEFAULT_SPOOL) or DEFAULT_SPOOL).strip()


def _num(key, default):
    try:
        return int(float(str(config.g(key, str(default)) or default).strip()))
    except Exception:
        return int(default)


def _dir_writable(path):
    try:
        return bool(path) and os.path.isdir(path) and os.access(path, os.W_OK)
    except OSError:
        return False


def _update(jid, status, message, detail=None):
    """写任务状态；detail 传副本，避免后续就地更新污染已落库的快照。"""
    try:
        return db.update_job(jid, status, str(message)[:480],
                             dict(detail) if isinstance(detail, dict) else detail)
    except Exception as e:
        log.warn("xunlei_local.update_job", e, "job=%s status=%s" % (jid, status))
        return False


def _fail(jid, detail, msg, phase, infra=False, dead=False, quota=False, extra=None):
    d = dict(detail or {})
    d.update({"phase": phase})
    if extra:
        d.update(extra)
    if dead:
        d["dead"] = True
    if quota:
        d["quota"] = True
    _update(jid, "fail", msg, d)
    out = {"ok": False, "infra": bool(infra), "error": msg, "detail": d}
    if dead:
        out["dead"] = True
    if quota:
        out["quota"] = True
    return out


# ── 本机迅雷 Web API ──────────────────────────────────────────────────────
def _token_value(force=False):
    """从迅雷 Web 首页解析 uiauth 令牌；缓存 5 分钟。"""
    base = _base()
    now = time.time()
    with _TOKEN_LOCK:
        if not force and _TOKEN["value"] and _TOKEN["base"] == base and now - _TOKEN["ts"] < 300:
            return _TOKEN["value"]
        with urllib.request.urlopen(base + "/", timeout=10) as r:
            page = r.read().decode("utf-8", "replace")
        m = re.search(r'function\s+uiauth\s*\(\s*value\s*\)\s*\{\s*return\s*"([^"]+)"', page)
        if not m:
            raise _XunleiError("未找到迅雷本机 uiauth 令牌")
        _TOKEN.update({"value": html.unescape(m.group(1)), "ts": now, "base": base})
        return _TOKEN["value"]


def _http(path, method="GET", data=None, timeout=20):
    base = _base()
    url = path if str(path).startswith("http") else (base + "/" + str(path).lstrip("/"))
    headers = {"pan-auth": _token_value(), "Device-Space": "", "Accept": "application/json"}
    body = None
    if data is not None:
        if isinstance(data, (bytes, bytearray)):
            body = bytes(data)
        else:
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


def _call(path, method="GET", data=None, timeout=20, retry=True):
    """带一次令牌刷新的 API 调用。"""
    try:
        return _http(path, method=method, data=data, timeout=timeout)
    except Exception as e:
        if not retry:
            raise
        # 令牌过期时刷新一次；刷新失败保留原始异常，便于区分「连不上」与「令牌解析失败」。
        try:
            _token_value(force=True)
        except Exception:
            raise e
        return _http(path, method=method, data=data, timeout=timeout)


def info():
    r = _call("device/info")
    return r if isinstance(r, dict) else {}


def _space():
    """本机设备空间（user#download-url 任务只在 device space 里可见）。"""
    now = time.time()
    if _SPACE["value"] and now - _SPACE["ts"] < 300:
        return _SPACE["value"]
    try:
        v = str(info().get("target") or "")
        if v:
            _SPACE.update({"value": v, "ts": now})
        return v
    except Exception:
        return _SPACE["value"]


def _guess_name(url):
    try:
        u = str(url or "").strip()
        if u.lower().startswith("magnet:"):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(u).query)
            dn = str((q.get("dn") or [""])[0] or "").strip()
            if dn:
                return common.safe_name(urllib.parse.unquote(dn), default="", maxlen=120, style="space")
        base = os.path.basename(urllib.parse.unquote(urllib.parse.urlparse(u).path or ""))
        if base:
            return common.safe_name(base, default="", maxlen=120, style="space")
    except Exception:
        pass
    return ""


def _task_name(name, url):
    nm = common.safe_name(str(name or "").strip(), default="", maxlen=120, style="space")
    if not nm:
        nm = _guess_name(url)
    return nm or "xunlei_download"


def add_url_task(url, name=""):
    """创建本机迅雷下载任务。返回 API 原始响应（含 task 或 error）。"""
    url = str(url or "").strip()
    if not url:
        raise ValueError("url 为空")
    nm = _task_name(name, url)
    target = _space()
    body = {
        "type": "user#download-url",
        "name": nm,
        "file_name": nm,
        "file_size": "0",
        # 与网页端 addUrlTask 一致：space 与 params.target 同为设备 target
        "space": target,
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


def list_tasks(limit=50):
    q = {"limit": int(limit)}
    sp = _space()
    if sp:
        q["space"] = sp
    r = _call("drive/v1/tasks?" + urllib.parse.urlencode(q))
    if isinstance(r, dict):
        tasks = r.get("tasks")
        if isinstance(tasks, list):
            return [t for t in tasks if isinstance(t, dict)]
    return []


def task_progress(task_id):
    for t in list_tasks(100):
        if str(t.get("id")) == str(task_id):
            return t
    return None


def delete_task(task_id):
    """删除本机迅雷任务（DELETE /drive/v1/tasks?space=...&task_ids=...）。"""
    if not task_id:
        return False
    try:
        q = {"task_ids": str(task_id)}
        sp = _space()
        if sp:
            q["space"] = sp
        _call("drive/v1/tasks?" + urllib.parse.urlencode(q), method="DELETE", data=b"", retry=False)
        return True
    except Exception as e:
        log.warn("xunlei_local.delete_task", e, "task=%s" % task_id)
        return False


def _submit_error(resp):
    """从 add_url_task 响应中提取可读错误；无错误返回空串。"""
    if not isinstance(resp, dict):
        return "迅雷返回了无法解析的响应"
    err = resp.get("error")
    if err:
        if isinstance(err, dict):
            msg = err.get("error_description") or err.get("message") or json.dumps(
                err, ensure_ascii=False)
        else:
            msg = resp.get("error_description") or resp.get("message") or str(err)
        return str(msg)[:300]
    hs = resp.get("HttpStatus")
    if hs not in (None, 0, "0"):
        msg = resp.get("error_description") or resp.get("message") or ("迅雷接口返回 HttpStatus=%s" % hs)
        return str(msg)[:300]
    if not resp.get("task") and resp.get("_raw"):
        return str(resp.get("_raw"))[:300]
    return ""


def _is_quota_msg(msg):
    return bool(_QUOTA_RE.search(str(msg or "")))


def _to_int(v, default=0):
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


def _phase(task):
    p = str((task or {}).get("phase") or "").upper()
    if p in ("PHASE_TYPE_COMPLETE", "COMPLETE", "DONE"):
        return "done"
    if "ERROR" in p or "FAIL" in p:
        return "fail"
    return "running"


def _pct(task):
    try:
        v = float(str((task or {}).get("progress") if (task or {}).get("progress") is not None else 0).rstrip("%"))
    except Exception:
        v = 0.0
    return int(max(0.0, min(100.0, v)))


def _speed(task):
    t = task or {}
    params = t.get("params") if isinstance(t.get("params"), dict) else {}
    for src in (t, params):
        for key in ("speed", "speed_bps", "download_speed", "speedup_speed"):
            v = src.get(key)
            if v in (None, ""):
                continue
            try:
                n = int(float(v))
            except Exception:
                continue
            if n > 0:
                return n
    return 0


def _safe_cancel(cancel):
    try:
        return bool(cancel and cancel())
    except Exception:
        return False


# ── spool 文件识别与清理 ──────────────────────────────────────────────────
def _is_sidecar(name):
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
            dirs[:] = [d for d in dirs if d not in _IGNORE_DIRS and not d.startswith(".")]
            for fn in fns:
                if _is_sidecar(fn):
                    continue
                out.append(os.path.join(root, fn))
    except Exception:
        pass
    return sorted(set(out))


def _task_real_path(spool, task):
    """把任务 params.real_path（/downloads/... 或 /var/apps/xunlei/shares/downloads/...）映射到宿主机 spool 路径。"""
    try:
        rp = str(((task or {}).get("params") or {}).get("real_path") or "").replace("\\", "/").strip()
    except Exception:
        rp = ""
    rest = ""
    for prefix in _REAL_PATH_PREFIXES:
        if rp.startswith(prefix):
            rest = rp[len(prefix):].lstrip("/")
            break
    if not rest:
        return ""
    p = os.path.join(spool, *[x for x in rest.split("/") if x])
    if not qbt_local._inside(spool, p):
        return ""
    return p


def _files_under(path):
    out = []
    if not path:
        return out
    try:
        if os.path.isfile(path):
            return [] if _is_sidecar(os.path.basename(path)) else [path]
        if os.path.isdir(path):
            for root, dirs, fns in os.walk(path):
                dirs[:] = [d for d in dirs if d not in _IGNORE_DIRS and not d.startswith(".")]
                for fn in fns:
                    if not _is_sidecar(fn):
                        out.append(os.path.join(root, fn))
    except Exception:
        pass
    return sorted(set(out))


def _files_since(spool, before, since, name_hint=""):
    cur = _all_files(spool)
    out = [p for p in cur if p not in before]
    if not out:
        for p in cur:
            try:
                if os.stat(p).st_mtime >= since - 2:
                    out.append(p)
            except Exception:
                pass
    if not out and name_hint:
        p = os.path.join(spool, str(name_hint))
        if os.path.exists(p):
            out.append(p)
    return sorted(set(out))


def _task_files(spool, task, before, since, name_hint=""):
    """优先按任务 real_path 精确定位文件；缺失时退回提交前后快照差。"""
    p = _task_real_path(spool, task)
    out = _files_under(p) if p else []
    if out:
        return out
    return _files_since(spool, before, since, name_hint)


def _cleanup_path(spool, path):
    """删除本任务在 spool 内的文件/目录，并向上清理空目录；绝不越出 spool。"""
    if not path or not qbt_local._inside(spool, path):
        return 0
    try:
        if os.path.realpath(path) == os.path.realpath(spool):
            return 0
    except OSError:
        return 0
    n = 0
    try:
        if os.path.isdir(path):
            shutil.rmtree(path, ignore_errors=True)
            n = 1
        elif os.path.isfile(path):
            os.remove(path)
            n = 1
        d = os.path.dirname(path)
        root = os.path.realpath(spool)
        while d and qbt_local._inside(spool, d) and os.path.realpath(d) != root:
            try:
                if os.listdir(d):
                    break
                os.rmdir(d)
                d = os.path.dirname(d)
            except OSError:
                break
    except Exception as e:
        log.warn("xunlei_local.cleanup", e, str(path))
    return n


def _stopped(jid, detail, tid, spool, task):
    d = dict(detail or {})
    d.update({"phase": "xunlei_stopped"})
    if tid:
        d["task_id"] = str(tid)
    if tid:
        delete_task(tid)
    p = _task_real_path(spool, task or {}) if task else ""
    if p:
        _cleanup_path(spool, p)
    _update(jid, "stopped", "已停止", d)
    return {"ok": False, "stopped": True, "msg": "已停止", "detail": d}


# ── 任务入口 ──────────────────────────────────────────────────────────────
def run_job(job_id, url, name, category, plan=None, name_map=None, pack=False, cancel=None):
    """迅雷兜底下载并移入转移目录的后台任务入口。

    返回 {ok, mode, msg/error, target, files, labels, failed, detail}；任务终态同时写入
    job 行（done / fail / stopped）。cancel 为可调用对象，返回 True 表示用户已取消。
    """
    jid = int(job_id)
    plan = dict(plan or {})
    name_map = list(name_map or [])
    pack = bool(pack)
    spool = _spool()
    tr_root = str(config.g("QBT_LOCAL_TRANSFER_DIR", "") or "").strip()
    detail = {"phase": "xunlei_local", "url": url, "name": name, "category": category,
              "pack": pack, "name_map_n": len(name_map), "spool": spool, "started": time.time()}
    _update(jid, "running", "NAS 迅雷任务开始", detail)

    if not _dir_writable(spool):
        return _fail(jid, detail, "迅雷下载目录不可用：%s（请检查 XUNLEI_LOCAL_SPOOL）" % spool,
                     "xunlei_preflight", infra=True)
    if not _dir_writable(tr_root):
        return _fail(jid, detail, "转移目录不可用：%s（请检查 QBT_LOCAL_TRANSFER_DIR）" % tr_root,
                     "xunlei_preflight", infra=True)

    # 串行执行（可被取消打断），避免两个兜底任务在共享 spool 里互相串文件。
    got_lock = False
    while not got_lock:
        if _safe_cancel(cancel):
            return _stopped(jid, detail, None, spool, None)
        got_lock = _RUN_LOCK.acquire(timeout=1.0)

    try:
        before = set(_all_files(spool))
        t_submit = time.time()
        try:
            resp = add_url_task(url, name)
        except Exception as e:
            return _fail(jid, detail, "无法连接 NAS 迅雷（%s）：%s" % (_base(), e),
                         "xunlei_unreachable", infra=True)
        err = _submit_error(resp)
        if err:
            if _is_quota_msg(err):
                msg = ("NAS 迅雷今日免费下载任务额度已用完：%s；"
                       "可在手机迅雷 App「远程设备」手动添加该磁力，或开通会员" % err)
                return _fail(jid, detail, msg, "xunlei_quota", infra=False, quota=True)
            return _fail(jid, detail, "NAS 迅雷拒绝添加任务：%s" % err, "xunlei_add", infra=False)
        task = resp.get("task") if isinstance(resp, dict) else None
        tid = str((task or {}).get("id") or "")
        if not tid:
            return _fail(jid, detail, "NAS 迅雷未返回任务 id：%s" % str(resp)[:200],
                         "xunlei_add", infra=False)
        detail.update({"phase": "xunlei_added", "task_id": tid})
        try:
            db.set_job_remote(jid, remote_id="xunlei:" + tid)
        except Exception as e:
            log.warn("xunlei_local.remote_id", e, "job=%s" % jid)
        _update(jid, "running", "已提交到 NAS 迅雷，等待下载", detail)

        poll = max(1, _num("XUNLEI_LOCAL_POLL", 3))
        timeout = _num("XUNLEI_LOCAL_TIMEOUT", 21600)
        stall = _num("XUNLEI_LOCAL_STALL", 1800)
        meta_timeout = _num("XUNLEI_LOCAL_META_TIMEOUT", 300)
        t_added = time.time()
        last_pct = None
        last_change = t_added
        last_task = task if isinstance(task, dict) else {}
        while True:
            if _safe_cancel(cancel):
                return _stopped(jid, detail, tid, spool, last_task)
            try:
                t = task_progress(tid)
            except Exception as e:
                return _fail(jid, detail, "查询 NAS 迅雷任务失败：%s" % e,
                             "xunlei_unreachable", infra=True, extra={"task_id": tid})
            now = time.time()
            if isinstance(t, dict):
                last_task = t
            st = _phase(t or {})
            if st == "done":
                break
            if st == "fail":
                msg = str((t or {}).get("message") or "迅雷下载失败")
                delete_task(tid)
                _cleanup_path(spool, _task_real_path(spool, t or {}))
                return _fail(jid, detail, "NAS 迅雷下载失败：%s" % msg, "xunlei_error",
                             dead=True, extra={"task_id": tid})
            pct = _pct(t or {})
            speed = _speed(t or {})
            size = _to_int((t or {}).get("file_size") or 0)
            downloaded = int(size * pct / 100.0) if size > 0 else 0
            if pct != last_pct or speed > 0:
                last_pct = pct
                last_change = now
            if now - t_added >= timeout:
                delete_task(tid)
                _cleanup_path(spool, _task_real_path(spool, t or {}))
                return _fail(jid, detail, "NAS 迅雷下载超时（XUNLEI_LOCAL_TIMEOUT=%d 秒）" % timeout,
                             "xunlei_timeout", extra={"task_id": tid})
            if pct <= 0 and speed <= 0 and meta_timeout and now - t_added >= meta_timeout:
                delete_task(tid)
                _cleanup_path(spool, _task_real_path(spool, t or {}))
                return _fail(jid, detail,
                             "NAS 迅雷未在 %d 秒内开始下载（磁力可能已失效）" % meta_timeout,
                             "xunlei_meta_timeout", dead=True, extra={"task_id": tid})
            if pct > 0 and stall and now - last_change >= stall:
                delete_task(tid)
                _cleanup_path(spool, _task_real_path(spool, t or {}))
                return _fail(jid, detail,
                             "NAS 迅雷下载停滞（超过 XUNLEI_LOCAL_STALL=%d 秒无进度）" % stall,
                             "xunlei_stall", dead=True, extra={"task_id": tid})
            detail.update({"phase": "xunlei_download", "progress": pct, "downloaded": downloaded,
                           "size": size, "speed_bps": speed})
            _update(jid, "running", "NAS 迅雷下载中 %d%%（%s / %s，%s/s）" % (
                pct, qbt_local._fmt_bytes(downloaded), qbt_local._fmt_bytes(size),
                qbt_local._fmt_bytes(speed)), detail)
            time.sleep(poll)

        # 下载完成：定位本任务文件（real_path 精确目录优先，快照差兜底）。
        final_task = last_task
        files = _task_files(spool, final_task, before, t_submit, name)
        if not files:
            for _ in range(5):
                time.sleep(1)
                files = _task_files(spool, final_task, before, t_submit, name)
                if files:
                    break
        if not files:
            delete_task(tid)
            _cleanup_path(spool, _task_real_path(spool, final_task))
            return _fail(jid, detail, "NAS 迅雷任务完成但未在 spool 找到文件：%s" % spool,
                         "xunlei_no_files", extra={"task_id": tid})

        files_meta = []
        for p in files:
            try:
                if not os.path.isfile(p):
                    continue
                rel = os.path.relpath(p, spool).replace(os.sep, "/")
                files_meta.append({"name": rel, "size": os.path.getsize(p), "progress": 1})
            except OSError:
                continue
        if not files_meta:
            delete_task(tid)
            _cleanup_path(spool, _task_real_path(spool, final_task))
            return _fail(jid, detail, "NAS 迅雷下载完成但未找到可移动文件：%s" % spool,
                         "xunlei_no_files", extra={"task_id": tid})

        dest_dir = qbt_local._dest_dir(tr_root, category, plan)
        if not qbt_local._inside(tr_root, dest_dir):
            return _fail(jid, detail, "转移目录不可用：%s（请检查 QBT_LOCAL_TRANSFER_DIR）" % tr_root,
                         "xunlei_preflight", infra=True)
        try:
            items, failed = qbt_local._plan_moves(files_meta, spool, dest_dir, plan, name_map, pack)
        except qbt_local._QbtError as e:
            delete_task(tid)
            _cleanup_path(spool, _task_real_path(spool, final_task))
            return _fail(jid, detail, str(e), "xunlei_content_mismatch", extra={"task_id": tid})
        if not items:
            msg = "种子内未找到 name_map 指定的文件：%s" % "、".join(
                str(x.get("src") or "") for x in failed)
            delete_task(tid)
            _cleanup_path(spool, _task_real_path(spool, final_task))
            return _fail(jid, detail, msg, "xunlei_content_mismatch",
                         extra={"task_id": tid, "failed": failed})

        moved, labels = [], []
        try:
            os.makedirs(dest_dir, exist_ok=True)
        except OSError as e:
            return _fail(jid, detail, "移动到转移目录失败：%s" % e, "xunlei_move_failed", infra=True)
        for rel, src, dst_name, label in items:
            dest = os.path.join(dest_dir, dst_name)
            try:
                parent = os.path.dirname(dest)
                if parent:
                    os.makedirs(parent, exist_ok=True)
                res = qbt_local._move_file(src, dest)
            except Exception as e:
                # 移动失败：保留源文件与迅雷任务，绝不删除已下载内容。
                return _fail(jid, detail, "移动到转移目录失败：%s" % e, "xunlei_move_failed",
                             infra=True, extra={"files": moved, "transfer_path": tr_root})
            moved.append({"src": rel, "dest": res.get("dest") or dest, "how": res.get("how")})
            if label:
                labels.append(label)

        # 收尾：删除迅雷任务并清理 spool 残留（real_path 精确目录优先；否则清理本任务新文件）。
        task_deleted = delete_task(tid)
        tp = _task_real_path(spool, final_task)
        if tp:
            _cleanup_path(spool, tp)
        else:
            for p in files:
                try:
                    if os.path.isfile(p) and qbt_local._inside(spool, p):
                        os.remove(p)
                except OSError:
                    pass

        target = moved[0]["dest"] if (not pack and len(moved) == 1) else dest_dir
        msg = "已移入转移目录，等待 CD2 上传 123"
        if failed:
            msg += "（部分文件未找到：%s）" % "、".join(str(x.get("src") or "") for x in failed)
        d = dict(detail, phase="xunlei_done", transfer_path=tr_root, target=target, files=moved,
                 labels=labels, failed=failed, task_deleted=task_deleted)
        _update(jid, "done", msg, d)
        return {"ok": True, "mode": "xunlei_local", "msg": msg, "target": target, "files": moved,
                "labels": labels, "failed": failed, "detail": d}
    finally:
        if got_lock:
            try:
                _RUN_LOCK.release()
            except Exception:
                pass
