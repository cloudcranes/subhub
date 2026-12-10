"""P2-10 批量预演后台任务化：POST 建 job → 轮询 status → done；取消；未知 job 404；job 有界。"""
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
    return [{"id": 1000 + i, "name": "订阅%d" % i, "keyword": "k", "category": "日番",
             "quality": "1080p", "media_type": "tv", "season": 1, "tmdb_id": 0,
             "enabled": 1, "archived": 0} for i in range(n)]


def _fast_plan(sub, apply=False, blocking=True):
    """极快假返回，避免真实聚合/网络。"""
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
                      {"job": [job]}, {}) is True
    return h


def _wait_done(env, job, timeout=8.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        h = _status(env, job)
        assert h.code == 200
        if h.obj.get("status") in ("done", "cancelled", "error"):
            return h.obj
        time.sleep(0.02)
    raise AssertionError("job did not finish in time: %r" % (job,))


def test_post_returns_job_running(env):
    h = _H()
    assert env.handle(h, "/api/pan/subscriptions/batch/plan", "POST", {},
                      {"ids": [1000, 1001]}) is True
    assert h.code == 200
    assert h.obj["ok"] is True
    assert h.obj["job"] and isinstance(h.obj["job"], str)
    assert h.obj["total"] == 2
    assert h.obj["status"] == "running"
    assert "results" not in h.obj  # 默认后台化，不直接返回 results
    _wait_done(env, h.obj["job"])  # 收尾


def test_post_no_subs_returns_empty(env, monkeypatch):
    monkeypatch.setattr(env.db, "list_pan_subs", lambda *a, **k: [])
    h = _H()
    assert env.handle(h, "/api/pan/subscriptions/batch/plan", "POST", {}, {}) is True
    assert h.code == 200 and h.obj["ok"] is True
    assert h.obj["job"] == "" and h.obj["total"] == 0 and h.obj["results"] == []


def test_poll_until_done(env):
    h = _H()
    assert env.handle(h, "/api/pan/subscriptions/batch/plan", "POST", {},
                      {"ids": [1000, 1001, 1002]}) is True
    job, total = h.obj["job"], h.obj["total"]
    obj = _wait_done(env, job)
    assert obj["status"] == "done"
    assert obj["done"] == total and obj["pending"] == 0
    assert len(obj["results"]) == total
    for it in obj["results"]:
        assert it["state"] == "done"
        for k in ("id", "name", "ok", "msg", "missing_count", "no_reuse", "no_episode"):
            assert k in it
        assert it["ok"] is True


def test_unknown_job_404(env):
    h = _status(env, "no-such-job")
    assert h.code == 404
    assert h.obj["ok"] is False
    assert h.obj["error"] == "job not found"


def test_cancel(env, monkeypatch):
    from services import transfer

    def _slow_plan(sub, apply=False, blocking=True):
        time.sleep(0.3)
        return {"ok": True, "missing_count": 0, "no_reuse": False,
                "no_episode": False, "msg": "slow"}

    monkeypatch.setattr(transfer, "_plan", _slow_plan)
    h = _H()
    assert env.handle(h, "/api/pan/subscriptions/batch/plan", "POST", {},
                      {"ids": [1000, 1001, 1002]}) is True
    job = h.obj["job"]
    owner = h.obj.get("owner") or ""
    hc = _H()
    assert env.handle(hc, "/api/pan/subscriptions/batch/plan/cancel", "POST", {},
                      {"job": job, "owner": owner}) is True
    assert hc.code == 200 and hc.obj["ok"] is True
    obj = _wait_done(env, job)
    # 允许 cancelled（及时取消）或 done（太快已跑完）
    assert obj["status"] in ("cancelled", "done")
    if obj["status"] == "cancelled":
        assert any(it["state"] == "cancelled" for it in obj["results"])


def test_cancel_unknown_404(env):
    h = _H()
    assert env.handle(h, "/api/pan/subscriptions/batch/plan/cancel", "POST", {},
                      {"job": "no-such-job"}) is True
    assert h.code == 404 and h.obj["ok"] is False


def test_jobs_bounded(env):
    for _i in range(40):
        h = _H()
        assert env.handle(h, "/api/pan/subscriptions/batch/plan", "POST", {},
                          {"ids": [1000]}) is True
    time.sleep(0.3)
    assert len(env._BATCH_JOBS) <= 32
