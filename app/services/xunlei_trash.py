"""迅雷云盘回收站：状态统计、官方 API 清洗与按阈值自动清洗。

本机迅雷 NAS（xunlei-pan-cli）只暴露 `drive/v1/files` 列表，删除/清空接口返回
`no imple`/`space error`，因此真正清空回收站必须调用官方迅雷云盘 API：
`PATCH https://api-pan.xunlei.com/drive/v1/files/trash:empty`
（`Authorization: Bearer <XUNLEI_CLOUD_TOKEN>` + `X-Device-Id`）。

统计优先使用本机 API（无需 token）；清空必须配置 token，未配置时只展示不可用，
不会伪造成功。
"""
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request

from core import config, log
from core.state import HERE


def _read_app_version():
    """A-28：从 fpk/manifest 或 static/index.html 读取应用版本，避免 UA 硬编码。

    HERE 为 app 目录，其父目录为 fpk；manifest 内形如 `version = 2.23.1`，
    index.html 内形如 `var V='2.23.1'`。两处都取不到时回退 "0.0.0"。

    R4-D P2-14：优先取 `core.version.VERSION`（唯一事实源，部署后一定存在）；
    manifest 在部署目录里不存在、index.html 只是静态副本，保留作兜底。
    """
    try:
        from core.version import VERSION as _v
        if _v:
            return str(_v)
    except Exception:
        pass
    try:
        man = os.path.join(os.path.dirname(HERE), "manifest")
        with open(man, "r", encoding="utf-8") as f:
            for line in f:
                s = line.strip()
                if s.startswith("version") and "=" in s:
                    v = s.split("=", 1)[1].strip().strip('"').strip("'")
                    if v:
                        return v
    except Exception:
        pass
    try:
        idx = os.path.join(HERE, "static", "index.html")
        with open(idx, "r", encoding="utf-8") as f:
            txt = f.read()
        m = re.search(r"var\s+V\s*=\s*['\"]([^'\"]+)['\"]", txt)
        if m:
            return m.group(1)
    except Exception:
        pass
    return "0.0.0"


_APP_VERSION = _read_app_version()
_UA = "SubHub/" + _APP_VERSION


_STATE_PATH = os.path.join(HERE, ".xunlei_trash_state.json")
_STATE_LOCK = threading.Lock()
_STARTED = False
_BASE = "https://api-pan.xunlei.com"

_DEFAULTS = {
    "XUNLEI_CLOUD_TOKEN": "",
    "XUNLEI_TRASH_AUTO": "0",
    "XUNLEI_TRASH_THRESHOLD_GB": "200",
    "XUNLEI_TRASH_INTERVAL_H": "24",
}


def _cfg(key, default=""):
    try:
        return str(config.g(key, _DEFAULTS.get(key, default)) or _DEFAULTS.get(key, default)).strip()
    except Exception:
        return str(_DEFAULTS.get(key, default))


def _cfg_int(key, default, lo, hi):
    try:
        v = int(float(_cfg(key, default) or default))
    except Exception:
        v = int(default)
    return max(lo, min(hi, v))


def _token():
    return _cfg("XUNLEI_CLOUD_TOKEN", "")


def _device_id():
    """官方 API 的 X-Device-Id 是裸 device id，不带 `device_id#` 前缀。"""
    try:
        from services import xunlei_local
        raw = str((xunlei_local.info() or {}).get("target") or "").strip()
    except Exception:
        raw = ""
    if raw.startswith("device_id#"):
        raw = raw[len("device_id#"):]
    return raw


def _load_state():
    try:
        with open(_STATE_PATH, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save_state(d):
    try:
        with _STATE_LOCK:
            tmp = _STATE_PATH + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(d, f, ensure_ascii=False)
            os.replace(tmp, _STATE_PATH)
            try:
                os.chmod(_STATE_PATH, 0o600)
            except Exception:
                pass
    except Exception as e:
        log.err("xunlei_trash.state", e)


def _local_about():
    from services import xunlei_local
    r = xunlei_local._call("drive/v1/about")
    q = (r or {}).get("quota") or {}
    return {
        "limit": int(q.get("limit") or 0),
        "usage": int(q.get("usage") or 0),
        "usage_in_trash": int(q.get("usage_in_trash") or 0),
    }


def _local_trash_count():
    """本机 NAS 列表只用于展示；分页到 5 页/500 条，避免异常大列表拖慢设置页。"""
    from services import xunlei_local
    count = 0
    page_token = ""
    for _ in range(5):
        q = "drive/v1/files?limit=100&filters=" + urllib.request.quote(
            json.dumps({"trashed": {"eq": True}}, separators=(",", ":")))
        if page_token:
            q += "&page_token=" + urllib.request.quote(page_token)
        r = xunlei_local._call(q)
        if not isinstance(r, dict):
            break
        files = r.get("files") or []
        count += len(files)
        page_token = str(r.get("next_page_token") or "")
        if not page_token:
            break
    return count


def stats():
    """返回回收站状态；本机不可用时仍返回 ok=True 的降级视图。"""
    token = _token()
    quota = {"limit": 0, "usage": 0, "usage_in_trash": 0}
    count = 0
    local_ok = True
    try:
        quota = _local_about()
        count = _local_trash_count()
    except Exception as e:
        local_ok = False
        log.err("xunlei_trash.stats", e)
    state = _load_state()
    return {
        "ok": True,
        "configured": bool(token),
        "local_ok": local_ok,
        "device_id": _device_id(),
        "quota": quota,
        "trash_bytes": int(quota.get("usage_in_trash") or 0),
        "trash_gb": round(int(quota.get("usage_in_trash") or 0) / (1024 ** 3), 2),
        "trash_count": count,
        "auto": _cfg("XUNLEI_TRASH_AUTO", "0") not in ("0", "false", "no", "off", ""),
        "threshold_gb": _cfg_int("XUNLEI_TRASH_THRESHOLD_GB", 200, 1, 100000),
        "interval_h": _cfg_int("XUNLEI_TRASH_INTERVAL_H", 24, 1, 168),
        "last_clear_at": state.get("last_clear_at", 0),
        "last_attempt_at": state.get("last_attempt_at", 0),
        "last_error": state.get("last_error", ""),
    }


def _official_request(method, path, payload=None, timeout=30):
    token = _token()
    if not token:
        raise RuntimeError("未配置迅雷云盘 Token（XUNLEI_CLOUD_TOKEN）")
    device = _device_id()
    headers = {
        "Authorization": "Bearer " + token,
        "Accept": "application/json",
        "User-Agent": _UA,
    }
    if device:
        headers["X-Device-Id"] = device
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(_BASE.rstrip("/") + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            return r.status, (json.loads(raw.decode("utf-8", "replace")) if raw else {})
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        try:
            obj = json.loads(body) if body else {}
        except Exception:
            obj = {"_raw": body[:1000]}
        return e.code, obj
    except Exception as e:
        raise RuntimeError("请求迅雷云盘失败：%s" % e)


def clear(dry_run=False):
    """调用官方 API 清空回收站。dry_run 只返回当前统计，不发送删除请求。"""
    before = stats()
    if dry_run:
        return {"ok": True, "dry_run": True, "before": before,
                "message": "预演：将清空迅雷云盘回收站，共 %.2f GB / %d 项" % (
                    before.get("trash_gb", 0), before.get("trash_count", 0))}
    if not _token():
        return {"ok": False, "error": "未配置迅雷云盘 Token（XUNLEI_CLOUD_TOKEN），无法清空回收站"}
    state = _load_state()
    state["last_attempt_at"] = int(time.time())
    _save_state(state)
    try:
        code, obj = _official_request("PATCH", "/drive/v1/files/trash:empty")
        # D3-P2：迅雷云盘官方接口可能以 HTTP 200 + 业务错误码返回失败（error/error_code 非空），
        # 旧实现只看 HTTP 状态码，会把「明确拒绝」记成「已提交清空」，之后状态页长期显示成功。
        _biz_err = ""
        if isinstance(obj, dict):
            _biz_err = str(obj.get("error_description") or obj.get("error")
                           or obj.get("error_code") or "")
            if _biz_err in ("", "0", "None"):
                _biz_err = ""
        if code not in (200, 201, 202) or _biz_err:
            msg = _biz_err or str((obj or {}).get("message") or ("HTTP %s" % code))
            state["last_error"] = msg[:500]
            _save_state(state)
            return {"ok": False, "error": "迅雷云盘拒绝清空回收站：" + msg, "http_status": code}
        after = stats()
        state["last_clear_at"] = int(time.time())
        state["last_error"] = ""
        _save_state(state)
        return {"ok": True, "message": "已提交清空迅雷云盘回收站",
                "task_id": str((obj or {}).get("task_id") or ""),
                "before": before, "after": after}
    except Exception as e:
        log.err("xunlei_trash.clear", e)
        state["last_error"] = str(e)[:500]
        _save_state(state)
        return {"ok": False, "error": str(e)}


def _auto_tick():
    # A-28：先读开关与 token，关闭/未配置时直接返回，避免每 60s 无谓执行 stats()
    # （stats 会做 about 查询与最多 5 页翻页，开销不小）。
    if _cfg("XUNLEI_TRASH_AUTO", "0") in ("0", "false", "no", "off", ""):
        return
    if not _token():
        return
    st = stats()
    if not st.get("auto") or not st.get("configured"):
        return
    interval = int(st.get("interval_h") or 24) * 3600
    last = int((_load_state().get("last_attempt_at") or 0))
    if last and time.time() - last < interval:
        return
    if int(st.get("trash_bytes") or 0) < int(st.get("threshold_gb") or 0) * (1024 ** 3):
        return
    r = clear(False)
    try:
        from core import db
        db.add_job("xunlei_trash_clean", "xunlei",
                   "done" if r.get("ok") else "fail",
                   str(r.get("message") or r.get("error") or "")[:480])
    except Exception:
        pass


def _loop():
    # 启动后先等 90 秒，避开应用启动时的配置/网络初始化。
    time.sleep(90)
    _spool_tick = 0
    while True:
        try:
            _auto_tick()
        except Exception as e:
            log.err("xunlei_trash.auto", e)
        # D-23：无论本机迅雷下载开关是否启用，都周期性清理 spool 陈旧文件
        # （历史 spool 占用磁盘；每 60 次 tick≈1 小时执行一次）。
        _spool_tick += 1
        if _spool_tick >= 60:
            _spool_tick = 0
            try:
                from services import xunlei_local as _xl
                _xl.cleanup_spool_ttl()
            except Exception as e:
                log.err("xunlei_trash.spool", e)
        time.sleep(60)


def start():
    global _STARTED
    with _STATE_LOCK:
        if _STARTED:
            return
        _STARTED = True
    threading.Thread(target=_loop, daemon=True, name="xunlei-trash-auto").start()
