"""task-15：batch/run 批量提交事务化。

覆盖：
1. DB 异常注入 → ok:false、_run_pan 未被调用、无残留 pan_run job、随后可正常再提交；
2. 正常 3 个 enabled → 恰好 3 条 queued job、started==3、_run_pan 被以正确 job_id 调用；
3. 重复（已 _claim_active 的 sid）→ skipped_dup 且无对应 job 行；
4. 容量不足 → 超出部分 skipped_full、无多余 job 行、无线程；
5. 单订阅 run 路由行为不变（仍由 worker 自建 job，job_id=None）；
6. 响应 total 恒等 started+skipped_full+skipped_dup（含 disabled 不计入）。
"""
import threading
import time

import pytest


class _H:
    def __init__(self):
        self.code = None
        self.obj = None

    def _json(self, code, obj):
        self.code = code
        self.obj = obj


def _fake_subs(n=3, enabled=True):
    return [{"id": 1000 + i, "name": "订阅%d" % i, "keyword": "k", "category": "日番",
             "quality": "1080p", "media_type": "tv", "season": 1, "tmdb_id": 0,
             "enabled": 1 if enabled else 0, "archived": 0} for i in range(n)]


def _job_rows(db):
    with db.connx() as c:
        return [dict(r) for r in c.execute(
            "SELECT id,status,stage,kind,target,sid FROM job WHERE kind='pan_run' ORDER BY id")]


def _wait(cond, timeout=5.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if cond():
            return True
        time.sleep(0.01)
    return cond()


@pytest.fixture()
def env(fresh_db, monkeypatch):
    from api import subs as subsapi
    from services import transfer
    # 清空跨用例的活跃集，避免残留干扰
    with subsapi._ACTIVE_LK:
        subsapi._ACTIVE_PAN.clear()
    calls = []

    def _fake_run_pan(sid, apply, job_id=None):
        calls.append((int(sid), job_id))
        return {"ok": True}

    monkeypatch.setattr(transfer, "_run_pan", _fake_run_pan)
    return {"api": subsapi, "db": fresh_db, "calls": calls, "monkeypatch": monkeypatch}


def _batch(h_env, subs, ids=None, apply=False):
    api = h_env["api"]
    h_env["monkeypatch"].setattr(api.db, "list_pan_subs", lambda *a, **k: subs)
    h = _H()
    body = {"apply": apply}
    if ids is not None:
        body["ids"] = ids
    assert api.handle(h, "/api/pan/subscriptions/batch/run", "POST", {}, body) is True
    return h


def test_db_exception_zero_threads_zero_rows_then_retry(env):
    api, db = env["api"], env["db"]
    subs = _fake_subs(3)
    orig = db.add_pan_run_jobs
    flag = {"raise": True}

    def _boom(items):
        if flag["raise"]:
            raise RuntimeError("db boom")
        return orig(items)

    env["monkeypatch"].setattr(db, "add_pan_run_jobs", _boom)

    h = _batch(env, subs, ids=[1000, 1001, 1002])
    assert h.code == 200
    assert h.obj["ok"] is False and "db boom" in h.obj.get("error", "")
    assert h.obj["started"] == []
    # 零线程：_run_pan 一次都没被调用
    assert env["calls"] == []
    # 零残留 job 行
    assert _job_rows(db) == []
    # 随后可正常再提交（claim/slot 已释放）
    flag["raise"] = False
    h2 = _batch(env, subs, ids=[1000, 1001, 1002])
    assert h2.obj["ok"] is True and len(h2.obj["started"]) == 3
    assert _wait(lambda: len([r for r in _job_rows(db)]) == 3)


def test_normal_three_queued_jobs_and_job_id(env):
    api, db = env["api"], env["db"]
    subs = _fake_subs(3)
    h = _batch(env, subs, ids=[1000, 1001, 1002])
    assert h.obj["ok"] is True
    assert sorted(h.obj["started"]) == [1000, 1001, 1002]
    assert h.obj["skipped_full"] == [] and h.obj["skipped_dup"] == []
    assert h.obj["total"] == 3
    rows = _job_rows(db)
    assert len(rows) == 3
    for r in rows:
        assert r["status"] == "queued" and r["stage"] == "queued"
    assert sorted(r["sid"] for r in rows) == [1000, 1001, 1002]
    # _run_pan 被以正确 job_id 调用（job_id 非空且对应本 sid 的 job 行）
    jid_by_sid = {r["sid"]: r["id"] for r in rows}
    assert _wait(lambda: len(env["calls"]) == 3)
    for sid, jid in env["calls"]:
        assert jid == jid_by_sid[sid]


def test_duplicate_skipped(env):
    api, db = env["api"], env["db"]
    subs = _fake_subs(3)
    # 预先把 1001 标为活跃 → 判重
    assert api._claim_active(1001) is True
    h = _batch(env, subs, ids=[1000, 1001, 1002])
    assert h.obj["ok"] is True
    assert h.obj["skipped_dup"] == [1001]
    assert sorted(h.obj["started"]) == [1000, 1002]
    assert h.obj["total"] == 3
    rows = _job_rows(db)
    # 1001 无 job 行
    assert 1001 not in [r["sid"] for r in rows]
    assert sorted(r["sid"] for r in rows) == [1000, 1002]
    api._untrack_pending(1001)


def test_capacity_shortage(env):
    api, db = env["api"], env["db"]
    subs = _fake_subs(3)
    # 把运行槽缩到 1，模拟容量不足
    env["monkeypatch"].setattr(api, "_RUN_SLOTS", threading.BoundedSemaphore(1))
    h = _batch(env, subs, ids=[1000, 1001, 1002])
    assert h.obj["ok"] is True
    assert len(h.obj["started"]) == 1
    assert len(h.obj["skipped_full"]) == 2
    assert h.obj["skipped_dup"] == []
    assert h.obj["total"] == 3
    # 只有拿到槽的那一个产生了 job 行，超出部分无 job 行
    rows = _job_rows(db)
    assert len(rows) == 1
    assert rows[0]["sid"] == h.obj["started"][0]
    # 无线程：_run_pan 只被调用 1 次
    assert _wait(lambda: len(env["calls"]) == 1)
    assert len(env["calls"]) == 1


def test_single_run_route_prebuilds_job(env):
    # A-07/D-02：单订阅 run 改为预建 queued job 并返回 job_id，_run_pan 以该 job_id 调用
    # （不再由 worker 自建 job / job_id=None）。
    api, db = env["api"], env["db"]
    sid = db.add_pan_sub("单跑订阅", "kw", category="日番", quality="1080p")
    h = _H()
    assert api.handle(h, "/api/pan/subscriptions/%d/run" % sid, "POST",
                      {"apply": ["0"]}, {"apply": False}) is True
    assert h.code == 200
    assert h.obj["ok"] is True and h.obj["started"] is True
    assert h.obj["job"] and h.obj["job"] == h.obj["job_id"]
    assert _wait(lambda: len(env["calls"]) == 1)
    assert env["calls"][0][0] == sid
    assert env["calls"][0][1] == h.obj["job"]   # job_id 非空


def test_total_identity_with_disabled_and_dup(env):
    api = env["api"]
    subs = _fake_subs(2) + [{"id": 1005, "name": "禁用", "keyword": "k", "category": "日番",
                             "quality": "1080p", "media_type": "tv", "season": 1, "tmdb_id": 0,
                             "enabled": 0, "archived": 0}]
    # 1000 预置为活跃（dup）
    assert api._claim_active(1000) is True
    h = _batch(env, subs, ids=[1000, 1001, 1005])
    assert h.obj["ok"] is True
    assert h.obj["skipped_dup"] == [1000]
    assert h.obj["started"] == [1001]      # 1005 disabled 不计入
    assert h.obj["skipped_full"] == []
    assert h.obj["total"] == len(h.obj["started"]) + len(h.obj["skipped_full"]) + len(h.obj["skipped_dup"])
    assert h.obj["total"] == 2  # dup1 + started1（disabled 不计）
    api._untrack_pending(1000)
