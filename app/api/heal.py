"""订阅自愈 API：只读检查报告、定期检查设置、确认执行修复计划。"""
from services import sub_heal

_ALLOWED = {"rename", "dedup", "supplement", "season_map"}


def _int(v, default=0):
    try:
        return int(v)
    except Exception:
        return default


def _flag(v):
    if isinstance(v, bool):
        return v
    return str(v or "").strip().lower() in ("1", "true", "yes", "on")


def _h_get(h, path, method, q, body):
    rep = sub_heal.load_report()
    st = sub_heal.load_state()
    running, jid = sub_heal.scan_running()
    h._json(200, {
        "ok": True,
        "report": rep or None,
        "state": st,
        "running": bool(running),
        "job": int(jid or 0) if running else 0,
    })
    return True


def _h_run(h, path, method, q, body):
    body = body or {}
    sids = body.get("sids") or body.get("subscription_ids")
    if sids is not None:
        if not isinstance(sids, list):
            h._json(400, {"ok": False, "error": "sids 必须是数组"})
            return True
        try:
            sids = [int(x) for x in sids]
        except Exception:
            h._json(400, {"ok": False, "error": "sids 含非法订阅 id"})
            return True
        if len(sids) > 200:
            h._json(400, {"ok": False, "error": "sids 过多"})
            return True
    jid = sub_heal.start_scan_job(sids=sids, source="manual")
    h._json(200, {"ok": True, "running": True, "job": int(jid or 0)})
    return True


def _h_settings(h, path, method, q, body):
    body = body or {}
    patch = {}
    if "enabled" in body:
        patch["enabled"] = _flag(body.get("enabled"))
    if "interval_hours" in body:
        iv = _int(body.get("interval_hours"), 0)
        if iv < 1 or iv > 720:
            h._json(400, {"ok": False, "error": "interval_hours 需在 1-720 之间"})
            return True
        patch["interval_hours"] = iv
    st = sub_heal.save_state(patch)
    h._json(200, {"ok": True, "state": st})
    return True


def _normalize_items(body):
    items = body.get("items")
    if items is None:
        sids = body.get("subscription_ids") or body.get("sids")
        acts = body.get("actions")
        if not isinstance(sids, list) or not isinstance(acts, list):
            raise ValueError("需要 items 或 subscription_ids + actions")
        items = [{"subscription_id": sid, "actions": list(acts)} for sid in sids]
    if not isinstance(items, list) or not items:
        raise ValueError("items 不能为空")
    if len(items) > sub_heal._MAX_BATCH:
        raise ValueError("单批最多 %d 个订阅" % sub_heal._MAX_BATCH)
    out = []
    for it in items:
        if not isinstance(it, dict):
            raise ValueError("items 元素必须是对象")
        sid = _int(it.get("subscription_id") or it.get("sid"), 0)
        if sid <= 0:
            raise ValueError("缺少 subscription_id")
        acts = it.get("actions")
        if isinstance(acts, str):
            acts = [x.strip() for x in acts.split(",") if x.strip()]
        if not isinstance(acts, list) or not acts:
            raise ValueError("actions 不能为空")
        clean = []
        for a in acts:
            a = str(a or "").strip()
            if a not in _ALLOWED:
                raise ValueError("不支持的修复动作：%s" % a)
            if a not in clean:
                clean.append(a)
        out.append({"subscription_id": sid, "actions": clean})
    return out


def _h_apply(h, path, method, q, body):
    body = body or {}
    if not _flag(body.get("confirm")):
        h._json(400, {"ok": False, "error": "执行写操作必须 confirm=true"})
        return True
    try:
        items = _normalize_items(body)
    except ValueError as e:
        h._json(400, {"ok": False, "error": str(e)})
        return True
    r = sub_heal.apply_batch(items, confirm=True)
    h._json(200 if not r.get("error") else 400, r)
    return True


_ROUTES = [
    ("GET", "/api/selfheal", _h_get),
    ("POST", "/api/selfheal/run", _h_run),
    ("POST", "/api/selfheal/settings", _h_settings),
    ("POST", "/api/selfheal/apply", _h_apply),
]


def handle(h, path, method, q, body):
    for methods, matcher, fn in _ROUTES:
        if method not in (methods if isinstance(methods, tuple) else (methods,)):
            continue
        if path == matcher:
            return fn(h, path, method, q, body)
    return False
