"""人工复核 API（P2-4）：待复核列表 + 处置（写回台账并解除复核标记）。"""

from core import db


def _opt_int(v):
    if v in (None, ""):
        return None
    try:
        return int(v)
    except Exception:
        return None


def handle(h, path, method, q, body):
    if path == "/api/review/list" and method == "GET":
        try:
            limit = max(1, min(500, int((q.get("limit") or ["100"])[0] or 100)))
        except Exception:
            limit = 100
        items = db.list_review_items(limit)
        h._json(200, {"ok": True, "items": items, "count": len(items)})
        return True

    if path == "/api/review/resolve" and method == "POST":
        body = body or {}
        try:
            jid = int(body.get("job_id") or body.get("id") or 0)
        except Exception:
            jid = 0
        if not jid:
            h._json(400, {"ok": False, "error": "job_id 必填"})
            return True
        res = db.resolve_review(
            jid,
            season=_opt_int(body.get("season")),
            episode=_opt_int(body.get("episode")),
            name=body.get("name"),
            path=body.get("path"),
        )
        if res is None:
            h._json(404, {"ok": False, "error": "job not found", "job_id": jid})
            return True
        if res.get("ok") is False:
            # 修正无处落盘（无关联台账行）：复核保持开启，返回 409 让前端提示重试
            h._json(409, res)
            return True
        h._json(200, res)
        return True

    return False
