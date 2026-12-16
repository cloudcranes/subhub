"""上下季自动续订 API：读取与保存续订设置。"""
from services import season_renew


def _h_get(h, path, method, q, body):
    h._json(200, {"ok": True, "settings": season_renew.get_settings()})
    return True


def _h_settings(h, path, method, q, body):
    st, err = season_renew.save_settings(body or {})
    if err:
        h._json(400, {"ok": False, "error": err})
        return True
    h._json(200, {"ok": True, "settings": st})
    return True


_ROUTES = [
    ("GET", "/api/season_renew/settings", _h_get),
    ("POST", "/api/season_renew/settings", _h_settings),
]


def handle(h, path, method, q, body):
    for methods, matcher, fn in _ROUTES:
        if method not in (methods if isinstance(methods, tuple) else (methods,)):
            continue
        if path == matcher:
            return fn(h, path, method, q, body)
    return False
