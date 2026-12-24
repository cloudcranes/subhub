"""上下季自动续订 API：读取与保存续订设置。"""
from services import season_renew


def _h_get(h, path, method, q, body):
    h._json(200, {"ok": True, "settings": season_renew.get_settings()})
    return True


def _h_settings(h, path, method, q, body):
    # v2.57.0：上下季自动续订已停用，订阅生成统一归 MoviePilot。
    h._json(403, {"ok": False,
                  "error": "订阅统一由 MoviePilot 管理，SubHub 已停用上下季自动续订",
                  "settings": season_renew.get_settings()})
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
