"""v2.23.1 P2 数据/接口层修复回归：A-19b / A-20 / A-21 / A-22 / A-23 / A-24。

覆盖 review code-review2 中的六项：
  A-19b  batch/plan 显式空 ids 不应退化为"全部"
  A-20   通知分页深页/游标 + unread 按 kind
  A-21   detail 非阻塞（computing/缓存）+ workers 可配
  A-22   /api/tasks status 下推 SQL + summary 同过滤条件
  A-23   since 文本比较 / 索引迁移 / connx SAVEPOINT 抛错后 depth 恢复
  A-24   quota 惰性信号量 + refresh() 且保留 RUN_SLOTS 兼容
"""
import time
import concurrent.futures

import pytest


class _H:
    def __init__(self):
        self.code = None
        self.obj = None

    def _json(self, code, obj):
        self.code = code
        self.obj = obj


# ───────────────────────────── A-24 quota ─────────────────────────────
def test_a24_quota_lazy_and_refresh(monkeypatch):
    from core import quota
    monkeypatch.setenv("RUN_GLOBAL_LIMIT", "2")
    n = quota.refresh()
    s = quota.get_run_slots()
    assert n == 2 and int(s._value) == 2
    # 兼容属性仍指向同一（当前）信号量
    assert quota.RUN_SLOTS is s
    assert quota.get_run_slots() is quota.get_run_slots()
    # acquire/release 仍可用
    assert quota.acquire(timeout=0) is True
    quota.release()
    monkeypatch.setenv("RUN_GLOBAL_LIMIT", "4")
    assert quota.refresh() == 4
    assert int(quota.get_run_slots()._value) == 4
    # 复原，避免影响其他用例
    monkeypatch.setenv("RUN_GLOBAL_LIMIT", "5")
    quota.refresh()


# ───────────────────────────── A-19b batch plan ─────────────────────────────
def _mk_sub(subsapi, name):
    h = _H()
    subsapi.handle(h, "/api/pan/subscriptions", "POST", {},
                   {"name": name, "keyword": name, "category": "日番"})
    assert h.code == 200 and h.obj.get("id")
    return int(h.obj["id"])


def test_a19b_batch_plan_empty_ids_returns_zero(fresh_db):
    from api import subs as subsapi
    _mk_sub(subsapi, "B1")
    _mk_sub(subsapi, "B2")
    h = _H()
    subsapi.handle(h, "/api/pan/subscriptions/batch/plan", "POST", {}, {"ids": []})
    assert h.code == 200
    assert h.obj["total"] == 0
    assert h.obj["job"] == ""
    assert h.obj["results"] == []


# ───────────────────────────── A-20 notifications ─────────────────────────────
def _bulk_notifs(db, n, kind, read=0):
    with db.connx() as c:
        for i in range(n):
            c.execute("INSERT INTO notif(ts,level,text,kind,target,read) VALUES(?,?,?,?,?,?)",
                      (db.now(), "info", "%s-%d" % (kind, i), kind, "", read))


def test_a20_notifications_deep_offset_not_empty(fresh_db):
    from api import subs as subsapi
    db = fresh_db
    _bulk_notifs(db, 620, "X")
    h = _H()
    subsapi.handle(h, "/api/notifications", "GET",
                   {"limit": ["100"], "offset": ["600"], "kind": ["X"]}, {})
    assert h.code == 200
    assert len(h.obj["items"]) == 20          # 旧实现此处会返回 0（从 0 取 500 后切片）
    assert h.obj["count"] == 20
    assert all(it["kind"] == "X" for it in h.obj["items"])


def test_a20_notifications_cursor_no_overlap(fresh_db):
    from api import subs as subsapi
    db = fresh_db
    _bulk_notifs(db, 620, "X")
    h1 = _H()
    subsapi.handle(h1, "/api/notifications", "GET",
                   {"limit": ["100"], "kind": ["X"]}, {})
    p1 = h1.obj["items"]
    assert len(p1) == 100
    last = p1[-1]
    h2 = _H()
    subsapi.handle(h2, "/api/notifications", "GET",
                   {"limit": ["100"], "kind": ["X"],
                    "before_ts": [last["ts"]], "before_id": [str(last["id"])]}, {})
    p2 = h2.obj["items"]
    assert len(p2) == 100
    ids1 = {it["id"] for it in p1}
    ids2 = {it["id"] for it in p2}
    assert ids1.isdisjoint(ids2)


def test_a20_notifications_unread_by_kind(fresh_db):
    from api import subs as subsapi
    db = fresh_db
    for i in range(3):
        db.add_notif("info", "a%d" % i, kind="A")
    for i in range(2):
        db.add_notif("info", "b%d" % i, kind="B")
    db.add_notif("info", "a-read", kind="A")   # 记一条已读
    with db.connx() as c:
        c.execute("UPDATE notif SET read=1 WHERE text='a-read'")
    h = _H()
    subsapi.handle(h, "/api/notifications", "GET", {"kind": ["A"]}, {})
    assert h.obj["unread"] == 3                # 仅 A 类未读（旧实现按全表返回 5）
    h2 = _H()
    subsapi.handle(h2, "/api/notifications", "GET", {}, {})
    assert h2.obj["unread"] == 5               # A(3)+B(2)


# ───────────────────────────── A-21 detail 非阻塞 ─────────────────────────────
def test_a21_detail_pending_returns_computing_without_block(fresh_db, monkeypatch):
    from api import subs as subsapi
    sid = _mk_sub(subsapi, "D1")
    subsapi._DETAIL_LAST.clear()
    pend = concurrent.futures.Future()          # 永不完成
    monkeypatch.setattr(subsapi, "_detail_future", lambda s, sub: pend)
    h = _H()
    t0 = time.time()
    subsapi.handle(h, "/api/pan/subscriptions/%d/detail" % sid, "GET", {}, {})
    dt = time.time() - t0
    assert h.code == 200
    assert h.obj["computing"] is True
    assert dt < 2.0                             # 旧实现 fut.result(timeout=6.0) 会阻塞约 6s


def test_a21_detail_done_returns_completion(fresh_db, monkeypatch):
    from api import subs as subsapi
    sid = _mk_sub(subsapi, "D2")
    subsapi._DETAIL_LAST.clear()
    done = concurrent.futures.Future()
    done.set_result({"completion": {"x": 1}})
    monkeypatch.setattr(subsapi, "_detail_future", lambda s, sub: done)
    h = _H()
    subsapi.handle(h, "/api/pan/subscriptions/%d/detail" % sid, "GET", {}, {})
    assert h.code == 200
    assert h.obj["computing"] is False
    assert h.obj["completion"] == {"x": 1}


# ───────────────────────────── A-22 tasks status/summary ─────────────────────────────
def test_a22_tasks_status_pushdown_and_summary(fresh_db):
    from api import tasks as tasksapi
    db = fresh_db
    for i in range(5):
        db.add_job("pan_run", "t", "done", "ok%d" % i)
    for i in range(3):
        db.add_job("pan_run", "t", "fail", "bad%d" % i)
    h = _H()
    tasksapi.handle(h, "/api/tasks", "GET", {"status": ["fail"], "limit": ["10"]}, {})
    assert h.code == 200
    assert len(h.obj["jobs"]) == 3
    assert all(j["status"] == "fail" for j in h.obj["jobs"])
    # summary 必须与过滤条件一致（旧实现基于未过滤的整页 → total=8）
    assert h.obj["summary"]["total"] == 3
    assert h.obj["summary"]["fail"] == 3
    # 不传 status 时返回全部 8
    h2 = _H()
    tasksapi.handle(h2, "/api/tasks", "GET", {"limit": ["50"]}, {})
    assert h2.obj["summary"]["total"] == 8


# ───────────────────────────── A-23 db ─────────────────────────────
def test_a23_since_text_compare_excludes_old(fresh_db):
    db = fresh_db
    db.add_job("pan_run", "t", "done", "new-one")
    with db.connx() as c:
        c.execute("INSERT INTO job(ts,kind,target,status,message) VALUES(?,?,?,?,?)",
                  ("2000-01-01 00:00:00", "pan_run", "t", "done", "old-one"))
    rows = db.list_jobs(since=time.time() - 120)
    msgs = {r["message"] for r in rows}
    assert "new-one" in msgs       # 近期任务应包含
    assert "old-one" not in msgs   # 旧实现数值比较失效会把 2000 年也带进来


def test_a23_indexes_created(fresh_db):
    db = fresh_db
    with db.connx() as c:
        names = {r[0] for r in c.execute(
            "SELECT name FROM sqlite_master WHERE type='index'")}
    for n in ("idx_job_sid", "idx_job_status", "idx_job_kind",
              "idx_notif_ts", "idx_dt_status"):
        assert n in names, "缺少索引 %s" % n


def test_a23_connx_savepoint_error_restores_depth(fresh_db):
    db = fresh_db
    db._TLS.depth = 0
    orig = db._tls_conn()

    class _Wrap:
        def __init__(self, c):
            self._c = c

        def execute(self, sql, *a, **k):
            if str(sql).strip().upper().startswith("SAVEPOINT"):
                raise RuntimeError("savepoint boom")
            return self._c.execute(sql, *a, **k)

        def __getattr__(self, n):
            return getattr(self._c, n)

    db._TLS.c = _Wrap(orig)
    try:
        with db.connx():
            assert db._TLS.depth == 1
            with pytest.raises(RuntimeError):
                with db.connx():        # 进入时 SAVEPOINT 即抛错
                    pass
            # 旧实现 depth 会泄漏成 2；修复后应恢复到 1
            assert db._TLS.depth == 1
        assert db._TLS.depth == 0
    finally:
        db._TLS.c = orig
        db._TLS.depth = 0
