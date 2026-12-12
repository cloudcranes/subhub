"""任务日志聚合 API（SubHub 任务，不再依赖 CD2 任务统计）。"""

import json
import re

from core import db, log


def _summary(jobs):
    by_kind, partial, moved = {}, 0, 0
    for j in jobs:
        k = str(j.get("kind") or "unknown")
        by_kind[k] = by_kind.get(k, 0) + 1
        try:
            d = json.loads(j.get("detail") or "{}") if isinstance(j.get("detail"), str) else (j.get("detail") or {})
        except Exception:
            # best-effort：detail 非法 JSON 仅影响统计，按空 dict 处理即可忽略。
            d = {}
        if d.get("still_missing") or d.get("coverage_missing") or d.get("strm_failed"):
            partial += 1
        try:
            moved += int(d.get("moved_count") or 0)
        except Exception:
            # best-effort：moved_count 非法仅跳过该条计数，不影响汇总结构。
            pass
    return {
        "total": len(jobs),
        "running": sum(1 for j in jobs if j.get("status") == "running"),
        "fail": sum(1 for j in jobs if j.get("status") in ("fail", "error", "timeout")),
        "done": sum(1 for j in jobs if j.get("status") in ("done", "ok")),
        "pending": sum(1 for j in jobs if j.get("status") in ("pending", "queued")),
        "skipped": sum(1 for j in jobs if j.get("status") in ("skip", "nosource")),
        "partial": partial,
        "moved": moved,
        "by_kind": by_kind,
    }


def _q1(q, key, default=None):
    try:
        return (q.get(key) or [default])[0]
    except Exception:
        # best-effort：查询参数缺失/类型异常时回落 default。
        return default


def _collect_jobs(since=None, kind=None, status=None, cap=20000, page=500, review=None):
    """A-22：按同一过滤条件分页累加，取全量行集用于 summary 统计（非仅当页）。"""
    rows, offset = [], 0
    while offset < cap:
        try:
            batch = db.list_jobs(limit=page, offset=offset, since=since, kind=kind, status=status,
                                 review=review)
        except Exception as e:
            # A-39：分页累加失败会导致 summary 统计不完整，记录后终止累加。
            log.err("tasks.collect_jobs", e, extra="offset=%s" % offset)
            break
        rows.extend(batch)
        if len(batch) < page:
            break
        offset += page
    return rows


# detail 里塞了大快照的 job 类型：批量预演会把参与订阅的完整行（线上约 500B/条）
# 存进 detail 以便进程重启后继续，单行可达上百 KB。列表接口没必要回传整份快照，
# 只保留进度字段，避免任务中心一次拉 100 行就产生数 MB 响应。
_HEAVY_DETAIL_KINDS = {"subs_batch_plan"}


def _slim_job(j):
    """列表视图瘦身：重 detail 只留进度摘要（单条查询仍返回完整 detail）。"""
    if not isinstance(j, dict) or str(j.get("kind") or "") not in _HEAVY_DETAIL_KINDS:
        return j
    d = j.get("detail")
    if isinstance(d, str):
        try:
            d = json.loads(d or "{}")
        except Exception:
            d = {}
    if not isinstance(d, dict):
        d = {}
    out = dict(j)
    out["detail"] = {"done": int(d.get("done") or len(d.get("results") or {})),
                     "total": int(d.get("total") or 0),
                     "status": str(d.get("status") or j.get("status") or ""),
                     "cancel": bool(d.get("cancel")),
                     "truncated": True}
    return out


def handle(h, path, method, q, body):
    if path == "/api/jobs" and method == "GET":
        # M-10：分页 + 过滤（limit 上限 500 / offset / before_id 游标 / since / kind / status）
        jobs = db.list_jobs(
            limit=_q1(q, "limit", 100),
            offset=_q1(q, "offset", 0),
            before_id=_q1(q, "before_id"),
            since=_q1(q, "since"),
            kind=_q1(q, "kind"),
            status=_q1(q, "status"),
        )
        h._json(200, [_slim_job(j) for j in jobs])
        return True

    # M-04/M-10：单个异步任务查询，供前端轮询；M-10 改为按 id 精确查询，不再扫 1000 行。
    m = re.match(r"^/api/jobs/(\d+)$", path)
    if m and method == "GET":
        jid = int(m.group(1))
        j = db.get_job(jid)
        if j:
            det = j.get("detail")
            try:
                det = json.loads(det) if isinstance(det, str) and det else (det if not isinstance(det, str) else None)
            except Exception:
                # best-effort：单任务 detail 解析失败返回 None，不影响 404/字段骨架。
                det = None
            h._json(200, {
                "ok": True,
                "id": jid,
                "kind": j.get("kind"),
                "status": j.get("status"),
                "message": j.get("message"),
                "target": j.get("target"),
                "ts": j.get("ts"),
                "result": det,
            })
            return True
        h._json(404, {"ok": False, "error": "job not found", "id": jid})
        return True
    if path == "/api/tasks" and method == "GET":
        # A-22：status 下推 SQL；分页取当页，summary 改用同一过滤条件对全量统计，
        # 避免 summary 混入"未按 status 过滤的整页"导致总数与筛选不符。
        # status 可为逗号分隔的多个状态（前端按筛选分组下推）；review=1 只取待复核。
        _since = _q1(q, "since")
        _kind = _q1(q, "kind")
        _status = _q1(q, "status", "") or None
        _review = _q1(q, "review", "") in ("1", "true", "yes")
        jobs = db.list_jobs(
            limit=_q1(q, "limit", 200),
            offset=_q1(q, "offset", 0),
            before_id=_q1(q, "before_id"),
            since=_since,
            kind=_kind,
            status=_status,
            review=_review,
        )
        # P2-23：summary 要分页扫全表（每批 500 行、含 detail），而前端只用 counts。
        # summary=0 时跳过这次全表聚合，响应里 summary 为 None；不传该参数时行为不变。
        _want_summary = _q1(q, "summary", "1") not in ("0", "false", "no")
        summary = _summary(_collect_jobs(_since, _kind, _status, review=_review)) if _want_summary else None
        # counts：全表按状态聚合 + 待复核数（不受 status/review 筛选影响），
        # 供任务页筛选 chip 显示真实总量，而不是已加载页的局部数字。
        try:
            _by = db.job_status_counts() or {}
            counts = {"by_status": _by, "total": int(sum(_by.values())),
                      "review": int(db.review_count() or 0)}
        except Exception as e:
            log.warn("tasks.counts", e)
            counts = None
        # R4-E P1-6：/api/jobs 已过 _slim_job，/api/tasks 漏了 —— subs_batch_plan 的 detail
        # 存了参与订阅的完整行（单行可达上百 KB），任务页一次拉 200 行会产生数 MB 响应。
        h._json(200, {"jobs": [_slim_job(j) for j in jobs], "summary": summary,
                      "counts": counts})
        return True
    return False
