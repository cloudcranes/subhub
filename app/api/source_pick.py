"""片源智能优选 API：查看渠道健康、失败候选与偏好设置。"""
from services import source_pick


def _h_get(h, path, method, q, body):
    h._json(200, dict(ok=True, **source_pick.public_state()))
    return True


def _h_settings(h, path, method, q, body):
    body = body if isinstance(body, dict) else {}
    patch = {}
    for k in ("prefer_codec", "prefer_hdr", "prefer_cnsub", "prefer_bluray",
              "prefer_atmos", "min_seeders", "fail_cooldown_hours", "skip_failed"):
        if k in body:
            patch[k] = body.get(k)
    settings, err = source_pick.save_settings(patch)
    if err:
        h._json(400, {"ok": False, "error": err})
        return True
    h._json(200, {"ok": True, "settings": settings,
                  "summary": source_pick.summary()})
    return True


def _h_reset(h, path, method, q, body):
    body = body if isinstance(body, dict) else {}
    if str(body.get("confirm") or "").strip().lower() not in ("1", "true", "yes", "on"):
        h._json(400, {"ok": False, "error": "清空片源健康记录需要 confirm=true"})
        return True
    summary = source_pick.reset_health()
    h._json(200, {"ok": True, "summary": summary})
    return True


_ROUTES = [
    ("GET", "/api/source_pick", _h_get),
    ("POST", "/api/source_pick/settings", _h_settings),
    ("POST", "/api/source_pick/reset", _h_reset),
]


def handle(h, path, method, q, body):
    for methods, matcher, fn in _ROUTES:
        if method != methods:
            continue
        if path == matcher:
            return fn(h, path, method, q, body)
    return False
