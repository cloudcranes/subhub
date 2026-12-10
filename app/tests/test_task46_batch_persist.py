"""task-46 B-P2-25：批量预演任务持久化（DB job 为权威，关闭抽屉/内存丢失后可恢复）。"""
import json
import time

import pytest


class _H:
    def __init__(self):
        self.code = None
        self.obj = None

    def _json(self, code, obj):
        self.code = code
        self.obj = obj


def _fake_subs(n=3):
    return [{"id": 2000 + i, "name": "订阅%d" % i, "keyword": "k", "category": "日番",
             "quality": "1080p", "media_type": "tv", "season": 1, "tmdb_id": 0,
             "enabled": 1, "archived": 0} for i in range(n)]


def _fast_plan(sub, apply=False, blocking=True):
    return {"ok": True, "missing_count": 2, "no_reuse": False,
            "no_episode": False, "msg": "fake"}


@pytest.fixture()
def env(fresh_db, monkeypatch):
    from api import subs as subsapi
    from services import transfer
    monkeypatch.setattr(transfer, "_plan", _fast_plan)
    monkeypatch.setattr(subsapi.db, "list_pan_subs", lambda *a, **k: _fake_subs(3))
    return subsapi


def _status(env, job):
    h = _H()
    assert env.handle(h, "/api/pan/subscriptions/batch/plan/status", "GET",
                      {"job": [str(job)]}, {}) is True
    return h


def _wait_done(env, job, timeout=8.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        h = _status(env, job)
        assert h.code == 200
        if h.obj.get("status") in ("done", "cancelled", "error"):
            return h.obj
        time.sleep(0.02)
    raise AssertionError("job did not finish: %r" % (job,))


def test_persist_across_memory_loss(env):
    h = _H()
    assert env.handle(h, "/api/pan/subscriptions/batch/plan", "POST", {},
                      {"ids": [2000, 2001]}) is True
    job = h.obj["job"]
    obj = _wait_done(env, job)
    assert obj["status"] == "done" and obj["done"] == 2
    ids_before = sorted(x["id"] for x in obj["results"])
    # 模拟关闭抽屉 / 进程重启：清空进程内缓存
    env._BATCH_JOBS.clear()
    obj2 = _status(env, job).obj
    assert obj2["status"] == "done"
    assert obj2["done"] == 2 and len(obj2["results"]) == 2
    assert sorted(x["id"] for x in obj2["results"]) == ids_before
    assert all(x["state"] == "done" for x in obj2["results"])


def test_result_recoverable_from_db_directly(env, fresh_db):
    h = _H()
    assert env.handle(h, "/api/pan/subscriptions/batch/plan", "POST", {},
                      {"ids": [2000, 2001, 2002]}) is True
    job = h.obj["job"]
    _wait_done(env, job)
    row = fresh_db.get_job(int(job))
    assert row and row["kind"] == "subs_batch_plan"
    d = json.loads(row["detail"])
    assert int(d["total"]) == 3
    assert len(d["results"]) == 3          # 结果已落盘 detail
    assert row["status"] == "done"


def test_cancel_persisted_across_memory_loss(env, monkeypatch):
    from services import transfer

    def _slow(sub, apply=False, blocking=True):
        time.sleep(0.3)
        return {"ok": True, "missing_count": 0, "no_reuse": False,
                "no_episode": False, "msg": "slow"}

    monkeypatch.setattr(transfer, "_plan", _slow)
    h = _H()
    assert env.handle(h, "/api/pan/subscriptions/batch/plan", "POST", {},
                      {"ids": [2000, 2001, 2002]}) is True
    job = h.obj["job"]
    owner = h.obj.get("owner") or ""
    hc = _H()
    assert env.handle(hc, "/api/pan/subscriptions/batch/plan/cancel", "POST", {},
                      {"job": job, "owner": owner}) is True
    assert hc.obj["ok"] is True
    env._BATCH_JOBS.clear()  # 内存丢失后仍应从 DB 读到取消态
    obj = _wait_done(env, job)
    assert obj["status"] in ("cancelled", "done")
    if obj["status"] == "cancelled":
        assert any(x["state"] == "cancelled" for x in obj["results"])


def test_stale_running_marked_error_on_new_submit(env, fresh_db):
    db = fresh_db
    # 造一个陈旧的 running（模拟上次进程中途退出、线程丢失）
    old = db.add_job("subs_batch_plan", "stale", "running", "开始", detail={
        "ts": time.time() - 7200, "total": 1, "order": [2000], "results": {},
        "cancel": False, "error": "", "subs": {}})
    h = _H()
    assert env.handle(h, "/api/pan/subscriptions/batch/plan", "POST", {},
                      {"ids": [2000]}) is True
    # 新提交触发安全清理：陈旧 running 被标记为 error
    assert db.get_job(old)["status"] == "error"
