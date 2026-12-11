"""task-33：P1/P2 运行与任务可靠性修复的回归测试。

覆盖：
  M-07 跨层活跃集统一（scheduler / api.subs 共用 transfer._ACTIVE_SIDS）+ 执行权返回
  M-08 reap apply/trash 异步后台 job（进度/结果/失败）
  M-09 按 job_id 精确取消 pan_transfer + 全局停止兼容
  M-10 /api/jobs、/api/tasks 分页过滤；db.list_jobs 过滤/分页；db.get_job 精确查询
"""

import time

import pytest


class _H:
    def __init__(self):
        self.code = None
        self.obj = None

    def _json(self, code, obj):
        self.code = code
        self.obj = obj


def _wait(pred, timeout=4.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if pred():
            return True
        time.sleep(0.02)
    return pred()


@pytest.fixture()
def clean_active():
    from services import transfer
    with transfer._ACTIVE_SIDS_LK:
        transfer._ACTIVE_SIDS.clear()
    yield
    with transfer._ACTIVE_SIDS_LK:
        transfer._ACTIVE_SIDS.clear()


# ───────────────────────── M-07：跨层活跃集统一 ─────────────────────────
def test_active_set_shared_between_layers(clean_active):
    from services import transfer
    from api import subs
    assert subs._ACTIVE_PAN is transfer._ACTIVE_SIDS
    assert subs._ACTIVE_LK is transfer._ACTIVE_SIDS_LK
    s = 987654
    assert subs._claim_active(s) is True
    assert transfer.is_active(s) is True
    # 调度层再判重 → 失败（跨层互斥）
    assert transfer.claim_active(s) is False
    subs._untrack_pending(s)
    assert transfer.is_active(s) is False


def test_scheduler_submit_rejects_when_active(clean_active, monkeypatch):
    from services import scheduler, transfer
    s = 987655
    assert transfer.claim_active(s) is True
    called = []
    monkeypatch.setattr(transfer, "_run_pan", lambda *a, **k: called.append(1) or {"ok": True})
    try:
        assert scheduler._submit(s) is False
        assert called == []
    finally:
        transfer.release_active(s)


def test_scheduler_submit_runs_when_free(clean_active, monkeypatch):
    from services import scheduler, transfer
    s = 987656
    called = []
    monkeypatch.setattr(transfer, "_run_pan", lambda sid, apply, job_id=None: called.append(int(sid)) or {"ok": True})
    assert scheduler._submit(s) is True
    assert _wait(lambda: called == [s], timeout=3.0)
    # 执行完活跃位应被释放
    assert _wait(lambda: transfer.is_active(s) is False, timeout=3.0)


def test_batch_run_marks_fail_when_not_granted(fresh_db, clean_active, monkeypatch):
    from api import subs as subsapi
    db = fresh_db
    s1 = db.add_pan_sub("剧A", "kwA", "电视剧")
    db.update_pan_sub(s1, enabled=1)
    # _run_pan 返回 False（未获得执行权）→ 预建 job 行应回写 fail，不停在 queued
    monkeypatch.setattr(subsapi.transfer, "_run_pan", lambda sid, apply, job_id=None: False)
    h = _H()
    subsapi.handle(h, "/api/pan/subscriptions/batch/run", "POST", {}, {"ids": [s1], "apply": False})
    assert h.code == 200 and h.obj.get("ok") is True
    assert _wait(lambda: any(j.get("status") == "fail" for j in db.list_jobs(50)), timeout=3.0)


def test_batch_run_done_and_error_paths(fresh_db, clean_active, monkeypatch):
    from api import subs as subsapi
    db = fresh_db
    s1 = db.add_pan_sub("剧B", "kwB", "电视剧")
    s2 = db.add_pan_sub("剧C", "kwC", "电视剧")
    db.update_pan_sub(s1, enabled=1)
    db.update_pan_sub(s2, enabled=1)

    def _fake(sid, apply, job_id=None):
        if int(sid) == int(s1):
            if job_id:
                db.update_job(job_id, "done", "ok")
            return True
        raise RuntimeError("boom")

    monkeypatch.setattr(subsapi.transfer, "_run_pan", _fake)
    h = _H()
    subsapi.handle(h, "/api/pan/subscriptions/batch/run", "POST", {}, {"ids": [s1, s2], "apply": False})
    assert h.code == 200
    assert _wait(lambda: any(j.get("status") == "done" for j in db.list_jobs(50)), timeout=3.0)
    assert _wait(lambda: any(j.get("status") == "fail" and "运行异常" in (j.get("message") or "")
                             for j in db.list_jobs(50)), timeout=3.0)


# ───────────────────────── M-08：reap 异步后台 job ─────────────────────────
def test_reap_apply_async_success(fresh_db, monkeypatch):
    from api import reap as reapapi
    db = fresh_db
    monkeypatch.setattr(reapapi, "_run_migrate", lambda argv, timeout=None: {"ok": True, "out": "cleaned 3 files"})
    h = _H()
    reapapi.handle(h, "/api/reap/apply", "POST", {}, {"confirm": True})
    assert h.code == 200
    assert h.obj.get("ok") is True and h.obj.get("async") is True
    jid = int(h.obj["job"])
    assert _wait(lambda: (db.get_job(jid) or {}).get("status") == "done", timeout=3.0)
    assert "cleaned 3 files" in ((db.get_job(jid) or {}).get("message") or "")


def test_reap_apply_async_failure_notifies(fresh_db, monkeypatch):
    from api import reap as reapapi
    db = fresh_db
    monkeypatch.setattr(reapapi, "_run_migrate", lambda argv, timeout=None: {"ok": False, "error": "disk locked"})
    h = _H()
    reapapi.handle(h, "/api/reap/apply", "POST", {}, {"confirm": True})
    jid = int(h.obj["job"])
    assert _wait(lambda: (db.get_job(jid) or {}).get("status") == "fail", timeout=3.0)
    notifs = db.list_notifs(limit=20)
    assert any((n.get("kind") == "reap_apply") for n in notifs)


def test_reap_trash_async(fresh_db, monkeypatch):
    from api import reap as reapapi
    db = fresh_db
    monkeypatch.setattr(reapapi, "_run_migrate", lambda argv, timeout=None: {"ok": True, "out": "purged"})
    h = _H()
    reapapi.handle(h, "/api/reap/trash", "POST", {}, {"confirm": True})
    jid = int(h.obj["job"])
    assert _wait(lambda: (db.get_job(jid) or {}).get("status") == "done", timeout=3.0)
    assert (db.get_job(jid) or {}).get("kind") == "reap_purge"


# ───────────────────────── M-09：按 job_id 精确取消 ─────────────────────────
def test_transfer_stop_by_id(fresh_db, monkeypatch):
    from api import subs as subsapi
    db = fresh_db
    j1 = db.add_job("pan_transfer", "n1", "running", "running")
    j2 = db.add_job("pan_transfer", "n2", "running", "running")
    canceled = []
    monkeypatch.setattr(subsapi.transfer, "request_cancel_job", lambda jid: canceled.append(int(jid)))
    h = _H()
    subsapi.handle(h, "/api/pan/transfer/stop", "POST", {}, {"id": int(j1)})
    assert h.code == 200 and h.obj.get("scope") == "single"
    assert h.obj.get("stopped") == [int(j1)]
    assert canceled == [int(j1)]


def test_transfer_stop_global_without_id(fresh_db, monkeypatch):
    from api import subs as subsapi
    db = fresh_db
    j1 = db.add_job("pan_transfer", "n1", "running", "running")
    canceled = []
    monkeypatch.setattr(subsapi.transfer, "request_cancel_job", lambda jid: canceled.append(int(jid)))
    h = _H()
    subsapi.handle(h, "/api/pan/transfer/stop", "POST", {}, {})
    assert h.code == 200 and h.obj.get("scope") == "all"
    assert int(j1) in h.obj.get("stopped")


def test_transfer_cancel_requires_id(fresh_db):
    from api import subs as subsapi
    h = _H()
    subsapi.handle(h, "/api/pan/transfer/cancel", "POST", {}, {})
    assert h.code == 400 and h.obj.get("ok") is False


def test_transfer_cancel_by_id(fresh_db, monkeypatch):
    from api import subs as subsapi
    db = fresh_db
    j1 = db.add_job("pan_transfer", "n1", "running", "running")
    monkeypatch.setattr(subsapi.transfer, "request_cancel_job", lambda jid: None)
    h = _H()
    subsapi.handle(h, "/api/pan/transfer/cancel", "POST", {}, {"id": int(j1)})
    assert h.code == 200 and h.obj.get("stopped") == [int(j1)]


def test_transfer_stop_accepts_job_id_field(fresh_db, monkeypatch):
    # 前端 static/js/pages/search.js:207 stopTransferJob 发送 {"job_id": N}，
    # 后端须兼容 job_id（并保留 id），命中精确取消 scope=single，不得落到全局停止。
    from api import subs as subsapi
    db = fresh_db
    j1 = db.add_job("pan_transfer", "n1", "running", "running")
    j2 = db.add_job("pan_transfer", "n2", "running", "running")
    canceled = []
    monkeypatch.setattr(subsapi.transfer, "request_cancel_job", lambda jid: canceled.append(int(jid)))
    h = _H()
    subsapi.handle(h, "/api/pan/transfer/stop", "POST", {}, {"job_id": int(j1)})
    assert h.code == 200 and h.obj.get("scope") == "single"
    assert h.obj.get("stopped") == [int(j1)]
    assert canceled == [int(j1)]
    # 第二条不应被误触全局停止
    assert int(j2) not in h.obj.get("stopped")


# ───────────────────────── M-10：分页 + 过滤 + get_job ─────────────────────────
def test_db_list_jobs_filters_and_pagination(fresh_db):
    db = fresh_db
    a = db.add_job("pan_run", "a", "done", "a")
    b = db.add_job("pan_run", "b", "running", "b")
    c = db.add_job("sched", "c", "fail", "c")
    rows = db.list_jobs(limit=2)
    assert len(rows) == 2
    assert rows[0]["id"] == c  # 倒序
    only_run = db.list_jobs(kind="pan_run")
    assert {r["id"] for r in only_run} == {a, b}
    only_running = db.list_jobs(status="running")
    assert [r["id"] for r in only_running] == [b]
    before = db.list_jobs(before_id=c)
    assert {r["id"] for r in before} == {a, b}
    assert db.list_jobs(limit=10**6)  # 上限不报错
    assert db.get_job(b)["id"] == b
    assert db.get_job(999999) is None


def test_tasks_jobs_pagination_and_get(fresh_db):
    from api import tasks as tasksapi
    db = fresh_db
    a = db.add_job("pan_run", "a", "done", "a")
    b = db.add_job("pan_run", "b", "running", "b")
    h = _H()
    tasksapi.handle(h, "/api/jobs", "GET", {"limit": ["1"]}, None)
    assert h.code == 200 and isinstance(h.obj, list) and len(h.obj) == 1
    h2 = _H()
    tasksapi.handle(h2, "/api/jobs/%d" % b, "GET", {}, None)
    assert h2.code == 200 and h2.obj.get("ok") is True and h2.obj.get("id") == b
    h3 = _H()
    tasksapi.handle(h3, "/api/jobs/999999", "GET", {}, None)
    assert h3.code == 404 and h3.obj.get("ok") is False
    h4 = _H()
    tasksapi.handle(h4, "/api/tasks", "GET", {"limit": ["10"]}, None)
    assert h4.code == 200 and "jobs" in h4.obj and "summary" in h4.obj
    assert h4.obj["summary"]["total"] >= 2
