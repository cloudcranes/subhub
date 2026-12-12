"""任务页 P1：筛选/计数只覆盖前 50 条 → 筛选下推服务端 + 全表计数。

覆盖：
  - db.list_jobs：status 支持逗号列表 / 序列，review=1 只取待复核
  - /api/tasks：status 分组下推、review 下推、counts 为全表计数（不受筛选影响）
  - counts 不可用时接口仍返回 200（前端回退本地汇总）
"""
import pytest


class _H:
    def __init__(self):
        self.code = None
        self.obj = None

    def _json(self, code, obj):
        self.code = code
        self.obj = obj


def _seed(db):
    """60 条 done + 3 条 fail/error/timeout/interrupted + 1 条待复核（done）。"""
    ids = {}
    for i in range(60):
        db.add_job("pan_run", "t", "done", "ok%d" % i)
    for st in ("fail", "error", "timeout", "interrupted"):
        ids[st] = db.add_job("pan_run", "t", st, "bad-" + st)
    rid = db.add_job("pan_run", "t", "done", "need-review")
    db.flag_review(rid)
    return ids


def test_list_jobs_status_list_and_review(fresh_db):
    db = fresh_db
    _seed(db)
    # 单值仍按等值过滤（向后兼容）
    assert {j["status"] for j in db.list_jobs(limit=50, status="fail")} == {"fail"}
    # 逗号列表 → IN
    rows = db.list_jobs(limit=50, status="fail,error,timeout,interrupted")
    assert {j["status"] for j in rows} == {"fail", "error", "timeout", "interrupted"}
    # 序列入参等价
    rows2 = db.list_jobs(limit=50, status=["fail", "error", "timeout", "interrupted"])
    assert [r["id"] for r in rows2] == [r["id"] for r in rows]
    # 空串 / 全空白 → 不过滤
    assert len(db.list_jobs(limit=500, status="")) == 65
    assert len(db.list_jobs(limit=500, status=" , ")) == 65
    # review=1 只取待复核
    rv = db.list_jobs(limit=50, review=1)
    assert len(rv) == 1 and int(rv[0]["review"]) == 1


def test_tasks_api_status_group_pushdown_and_counts(fresh_db):
    from api import tasks as tasksapi
    db = fresh_db
    _seed(db)
    h = _H()
    tasksapi.handle(h, "/api/tasks", "GET",
                    {"status": ["fail,error,timeout,interrupted"], "limit": ["50"]}, {})
    assert h.code == 200
    # 失败任务在最近 50 条之外（id 比 60 条 done 旧），下推后仍能全部取到
    assert len(h.obj["jobs"]) == 4
    assert {j["status"] for j in h.obj["jobs"]} == {"fail", "error", "timeout", "interrupted"}
    # summary 仍与筛选条件一致（A-22 既有语义）
    assert h.obj["summary"]["total"] == 4
    # counts 是全表计数，不受 status 筛选影响
    c = h.obj["counts"]
    assert c["by_status"]["done"] == 61
    assert c["by_status"]["fail"] == 1 and c["by_status"]["interrupted"] == 1
    assert c["total"] == 65 and c["review"] == 1


def test_tasks_api_review_filter_and_counts(fresh_db):
    from api import tasks as tasksapi
    db = fresh_db
    _seed(db)
    h = _H()
    tasksapi.handle(h, "/api/tasks", "GET", {"review": ["1"], "limit": ["50"]}, {})
    assert h.code == 200
    assert len(h.obj["jobs"]) == 1 and int(h.obj["jobs"][0]["review"]) == 1
    assert h.obj["summary"]["total"] == 1
    assert h.obj["counts"]["total"] == 65 and h.obj["counts"]["review"] == 1
    # 不传筛选时 counts 与 summary.total 一致
    h2 = _H()
    tasksapi.handle(h2, "/api/tasks", "GET", {"limit": ["50"]}, {})
    assert h2.obj["counts"]["total"] == h2.obj["summary"]["total"] == 65


def test_tasks_api_counts_failure_is_non_fatal(fresh_db, monkeypatch):
    from api import tasks as tasksapi
    db = fresh_db
    _seed(db)

    def _boom():
        raise RuntimeError("db down")

    monkeypatch.setattr(db, "review_count", _boom)
    h = _H()
    tasksapi.handle(h, "/api/tasks", "GET", {"limit": ["50"]}, {})
    assert h.code == 200
    assert h.obj["counts"] is None
    assert len(h.obj["jobs"]) == 50


def test_tasks_api_summary_opt_out(fresh_db, monkeypatch):
    """P2-23：summary=0 跳过全表分页聚合（前端只用 counts），jobs / counts 不受影响。"""
    from api import tasks as tasksapi
    db = fresh_db
    _seed(db)

    def _boom(*a, **k):
        raise AssertionError("summary=0 不应再扫全表")

    monkeypatch.setattr(tasksapi, "_collect_jobs", _boom)
    h = _H()
    tasksapi.handle(h, "/api/tasks", "GET", {"limit": ["50"], "summary": ["0"]}, {})
    assert h.code == 200
    assert h.obj["summary"] is None
    assert len(h.obj["jobs"]) == 50
    assert h.obj["counts"]["total"] == 65
    # 不传该参数时行为不变（仍给 summary）
    monkeypatch.undo()
    h2 = _H()
    tasksapi.handle(h2, "/api/tasks", "GET", {"limit": ["50"]}, {})
    assert h2.obj["summary"]["total"] == 65
