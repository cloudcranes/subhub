"""人工复核 API（P2-4）：待复核列表 + 处置。

名称变更不再只写台账：先对 123 实体文件改名，成功后才写回台账并解除复核，
避免「台账已改、文件名照旧」的假闭环。改名失败时保持复核开启，可重试。
"""

from core import db, log
from integrations import cd2, pan123


def _opt_int(v):
    if v in (None, ""):
        return None
    try:
        return int(v)
    except Exception:
        return None


def _rename_item(item, new_name):
    """按 file_id 优先、cd2_path 兜底改名。返回 (ok, via, error)。"""
    if not new_name or new_name == str(item.get("name") or ""):
        return True, "", ""
    err = ""
    fid = str(item.get("file_id") or "").strip()
    if fid:
        try:
            if pan123.rename(fid, new_name):
                return True, "pan123", ""
            err = "123 原生改名返回失败"
        except Exception as e:
            err = str(e)
    path = str(item.get("cd2_path") or "").strip()
    if path:
        try:
            r = cd2.rename_file(path, new_name)
            if isinstance(r, dict) and r.get("success"):
                return True, "cd2", ""
            err = str((r or {}).get("error") or (r or {}).get("errmsg") or "CD2 改名返回失败")
        except Exception as e:
            err = str(e)
    return False, "", err or "缺少 file_id / cd2_path，无法改名"


def _trigger_strm(item, new_name):
    """改名后 best-effort 触发 strm；失败不影响改名结果。"""
    path = str(item.get("cd2_path") or "").strip()
    if not path:
        return "skipped"
    try:
        from api import cloud as cloud_api
        return cloud_api._trigger_strm_best_effort(path, new_name) or "skipped"
    except Exception as e:
        log.err("review.strm", e, path)
        return "failed"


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
        new_name = str(body.get("name") or "").strip()
        if any(ch in new_name for ch in ("/", "\\", "\x00")):
            h._json(400, {"ok": False, "error": "name 不能包含路径分隔符"})
            return True
        season_arg = _opt_int(body.get("season"))
        episode_arg = _opt_int(body.get("episode"))
        renamed, via, strm_state = False, "", "skipped"
        item = db.get_review_item(jid)
        if item and new_name and new_name != item.get("name"):
            ok, via, err = _rename_item(item, new_name)
            if not ok:
                h._json(409, {"ok": False, "job_id": jid, "code": "rename_failed",
                              "error": "123 改名失败：%s；复核保持开启，可重试" % err})
                return True
            renamed = True
            strm_state = _trigger_strm(item, new_name)
        res = db.resolve_review(
            jid,
            season=season_arg,
            episode=episode_arg,
            name=body.get("name"),
            path=body.get("path"),
        )
        if res is None:
            h._json(404, {"ok": False, "error": "job not found", "job_id": jid})
            return True
        if res.get("ok") is False:
            # 修正无处落盘（无关联台账行）：复核保持开启，返回 409 让前端提示重试
            res.update({"renamed": renamed, "via": via, "strm": strm_state})
            h._json(409, res)
            return True
        res.update({"renamed": renamed, "via": via, "strm": strm_state})
        h._json(200, res)
        try:
            if item:
                from services import episode_learning
                episode_learning.observe_review(
                    item, new_season=season_arg, new_episode=episode_arg,
                    new_name=new_name, source="review")
        except Exception as e:
            log.err("review.learn", e, "job=%s" % jid)
        return True

    return False
