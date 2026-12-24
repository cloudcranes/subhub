"""MoviePilot 订阅同步 API（v2.57.0）。

- GET  /api/mp/status  同步状态（不泄漏令牌/凭据 URL）
- POST /api/mp/sync    立即从 MoviePilot 拉取并镜像订阅
"""
from services import mp_sync


def _h_status(h, path, method, q, body):
    h._json(200, {"ok": True, **mp_sync.get_status()})
    return True


def _h_sync(h, path, method, q, body):
    res = mp_sync.sync_now(trigger="manual", wait=60)
    if res.get("ok"):
        h._json(200, res)
    elif res.get("busy"):
        h._json(409, res)
    elif not mp_sync.configured():
        h._json(400, res)
    else:
        h._json(502, res)
    return True


_ROUTES = [
    ("GET", "/api/mp/status", _h_status),
    ("POST", "/api/mp/sync", _h_sync),
    ("POST", "/api/pan/subscriptions/sync", _h_sync),
]


def handle(h, path, method, q, body):
    for methods, matcher, fn in _ROUTES:
        if method not in (methods if isinstance(methods, tuple) else (methods,)):
            continue
        if path == matcher:
            return fn(h, path, method, q, body)
    return False
