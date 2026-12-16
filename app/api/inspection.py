"""智能巡检与报告 API：读取巡检报告、触发后台巡检与保存巡检设置。"""
from services import inspection


def _h_get(h, path, method, q, body):
    rep = inspection.load_report()
    st = inspection.get_settings()
    running, jid = inspection.run_running()
    h._json(200, {
        "ok": True,
        "settings": st,
        "report": rep or None,
        "running": bool(running),
        "job": int(jid or 0) if running else 0,
    })
    return True


def _h_run(h, path, method, q, body):
    jid = inspection.start_run_job(source="manual")
    # 刚触发即返回 running=True（即使后台瞬间完成），前端会轮询一次并拿到最新报告。
    h._json(200, {"ok": True, "running": True, "job": int(jid or 0)})
    return True


def _h_settings(h, path, method, q, body):
    st, err = inspection.save_settings(body or {})
    if err:
        h._json(400, {"ok": False, "error": err})
        return True
    h._json(200, {"ok": True, "settings": st})
    return True


_ROUTES = [
    ("GET", "/api/inspection", _h_get),
    ("POST", "/api/inspection/run", _h_run),
    ("POST", "/api/inspection/settings", _h_settings),
]


def handle(h, path, method, q, body):
    for methods, matcher, fn in _ROUTES:
        if method not in (methods if isinstance(methods, tuple) else (methods,)):
            continue
        if path == matcher:
            return fn(h, path, method, q, body)
    return False
