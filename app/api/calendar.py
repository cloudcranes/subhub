"""追更日历 API：读取日历报告、触发后台重算与保存开播调度设置。"""
from core import db
from services import release_calendar


def _h_get(h, path, method, q, body):
    rep = release_calendar.load_report()
    if rep:
        rep = release_calendar.report_view(rep)
    st = release_calendar.get_settings()
    running, jid = release_calendar.refresh_running()
    h._json(200, {
        "ok": True,
        "settings": st,
        "report": rep or None,
        "movie_overrides": release_calendar.get_movie_overrides(),
        "running": bool(running),
        "job": int(jid or 0) if running else 0,
    })
    return True


def _h_refresh(h, path, method, q, body):
    jid = release_calendar.start_refresh_job(source="manual")
    # 刚触发即返回 running=True（即使后台瞬间完成），前端会轮询一次并拿到最新报告。
    h._json(200, {"ok": True, "running": True, "job": int(jid or 0)})
    return True


def _h_settings(h, path, method, q, body):
    st, err = release_calendar.save_settings(body or {})
    if err:
        h._json(400, {"ok": False, "error": err})
        return True
    h._json(200, {"ok": True, "settings": st})
    return True


def _h_movie_override(h, path, method, q, body):
    body = body or {}
    try:
        sid = int(body.get("sid") or 0)
    except Exception:
        sid = 0
    if sid <= 0:
        h._json(400, {"ok": False, "error": "订阅 ID 无效"})
        return True
    try:
        sub = db.get_pan_sub(sid)
    except Exception:
        sub = None
    if not sub:
        h._json(404, {"ok": False, "error": "订阅不存在"})
        return True
    if str(sub.get("media_type") or "tv").strip().lower() != "movie":
        h._json(400, {"ok": False, "error": "仅电影订阅支持上映日期覆盖"})
        return True
    d, err = release_calendar.set_movie_override(sid, body.get("date"))
    if err:
        code = 500 if "写入" in err else 400
        h._json(code, {"ok": False, "error": err})
        return True
    h._json(200, {"ok": True, "sid": sid, "date": d})
    return True


_ROUTES = [
    ("GET", "/api/calendar", _h_get),
    ("POST", "/api/calendar/refresh", _h_refresh),
    ("POST", "/api/calendar/settings", _h_settings),
    ("POST", "/api/calendar/movie_override", _h_movie_override),
]


def handle(h, path, method, q, body):
    for methods, matcher, fn in _ROUTES:
        if method not in (methods if isinstance(methods, tuple) else (methods,)):
            continue
        if path == matcher:
            return fn(h, path, method, q, body)
    return False
