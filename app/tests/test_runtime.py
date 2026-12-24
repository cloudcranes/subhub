"""Phase B：运行态中枢 /api/runtime 快照形状回归测试。

不触真实库/真实进度：用 monkeypatch 替换 core.db 与 services.transfer 的读取函数，
直接调用 api.runtime.handle 校验 JSON 形状与 counts/running/progress 语义。
"""
import api.runtime as rt


class _FakeH:
    def __init__(self):
        self.code = None
        self.payload = None

    def _json(self, code, obj):
        self.code = code
        self.payload = obj


def test_runtime_snapshot_shape(monkeypatch):
    monkeypatch.setattr(rt.db, "list_pan_subs", lambda: [{"id": 7, "name": "测试订阅", "enabled": 1}])
    monkeypatch.setattr(rt.db, "job_status_counts",
                        lambda: {"running": 2, "queued": 1, "stopping": 0, "done": 5})
    monkeypatch.setattr(rt.transfer, "get_progress", lambda sid=None: {
        7: {"running": True, "phase": "move", "moved": 3, "total": 10, "missing": 0, "msg": "转存中", "ts": 1},
        8: {"running": False, "phase": "done", "moved": 5, "total": 5, "msg": "完成", "ts": 2},
    })
    h = _FakeH()
    ok = rt.handle(h, "/api/runtime", "GET", {}, {})
    assert ok is True
    assert h.code == 200
    p = h.payload
    assert p["ok"] is True
    assert isinstance(p["ts"], int)
    assert p["counts"] == {"running": 2, "queued": 1, "stopping": 0}
    assert isinstance(p["running"], list) and len(p["running"]) == 1
    r0 = p["running"][0]
    assert r0["sid"] == 7 and r0["name"] == "测试订阅"
    assert r0["phase"] == "move" and r0["moved"] == 3 and r0["total"] == 10 and r0["msg"] == "转存中"
    assert p["progress"]["7"]["running"] is True and p["progress"]["7"]["moved"] == 3
    assert p["progress"]["8"]["running"] is False


def test_runtime_ignores_other_routes():
    h = _FakeH()
    assert rt.handle(h, "/api/runtime", "POST", {}, {}) is False
    assert rt.handle(h, "/api/metrics", "GET", {}, {}) is False
    assert h.code is None


def test_health_ok_when_db_readable(monkeypatch):
    class _C:
        def execute(self, sql):
            class _R:
                def fetchone(self_inner):
                    return (1,)
            return _R()
    monkeypatch.setattr(rt.db, "conn", lambda: _C())
    h = _FakeH()
    ok = rt.handle(h, "/api/health", "GET", {}, {})
    assert ok is True
    assert h.code == 200
    assert h.payload["ok"] is True and h.payload["db"] == "ok"
    assert isinstance(h.payload["uptime"], int)


def test_health_503_when_db_unreadable(monkeypatch):
    def _boom():
        raise RuntimeError("database is locked")
    # health 现走 db.connx()（复用线程本地连接）；先清 TLS 缓存让 connx 重建连接从而命中 mock 的 conn。
    monkeypatch.setattr(rt.db, "_TLS", type("T", (), {"c": None, "fid": None, "depth": 0})())
    monkeypatch.setattr(rt.db, "conn", _boom)
    h = _FakeH()
    ok = rt.handle(h, "/api/health", "GET", {}, {})
    assert ok is True
    assert h.code == 503
    assert h.payload["ok"] is False and h.payload["db"] == "error"


def test_health_ignores_other_methods():
    h = _FakeH()
    assert rt.handle(h, "/api/health", "POST", {}, {}) is False
    assert h.code is None


# ---------------- 轮询减负：DB 派生部分短 TTL 缓存 + 轻量查询 ----------------
def test_db_parts_cached_shares_query_within_ttl(monkeypatch):
    """1s TTL 内复用同一次 DB 计算；过期后重算。"""
    monkeypatch.setattr(rt, "_DB_PARTS_CACHE", {"ts": 0.0, "parts": None})
    calls = {"n": 0}

    def _fake_parts():
        calls["n"] += 1
        return {"names": {}, "job_counts": {}, "stopping": 0, "jobs_sig": str(calls["n"])}

    monkeypatch.setattr(rt, "_db_parts", _fake_parts)
    monkeypatch.setattr(rt.time, "time", lambda: 100.0)
    p1 = rt._db_parts_cached(now=100.0)
    p2 = rt._db_parts_cached(now=100.5)
    assert p1 is p2 and calls["n"] == 1
    p3 = rt._db_parts_cached(now=101.5)
    assert calls["n"] == 2 and p3["jobs_sig"] == "2"


def test_db_parts_cached_single_flight_concurrent(monkeypatch):
    """并发请求持锁计算一次，其余等待者复用同一结果。"""
    import threading
    import time as _time

    monkeypatch.setattr(rt, "_DB_PARTS_CACHE", {"ts": 0.0, "parts": None})
    calls = {"n": 0}
    lk = threading.Lock()

    def _slow_parts():
        with lk:
            calls["n"] += 1
        _time.sleep(0.1)
        return {"names": {}, "job_counts": {}, "stopping": 0, "jobs_sig": "x"}

    monkeypatch.setattr(rt, "_db_parts", _slow_parts)
    out = []
    ths = [threading.Thread(target=lambda: out.append(rt._db_parts_cached()))
           for _ in range(8)]
    for t in ths:
        t.start()
    for t in ths:
        t.join()
    assert len(out) == 8 and calls["n"] == 1


def test_db_parts_queries_are_light_and_shared(monkeypatch):
    """订阅表只查一次；job 查询全部走 light=True（不取 detail）。"""
    seen = {"subs": 0, "jobs": []}

    def _subs():
        seen["subs"] += 1
        return [{"id": 1, "name": "A", "last_status": "stopping"}]

    def _jobs(*a, **k):
        seen["jobs"].append(k)
        return [{"id": 9, "sid": 1, "status": "stopping", "stage": "", "message": "m"}]

    monkeypatch.setattr(rt.db, "list_pan_subs", _subs)
    monkeypatch.setattr(rt.db, "list_jobs", _jobs)
    monkeypatch.setattr(rt.db, "job_status_counts",
                        lambda: {"running": 0, "queued": 0, "stopping": 1})
    parts = rt._db_parts()
    assert seen["subs"] == 1
    assert seen["jobs"] and all(j.get("light") is True for j in seen["jobs"])
    assert parts["stopping"] == 1 and parts["names"] == {1: "A"}


def test_snapshot_merges_cached_parts_with_live_progress(monkeypatch):
    """DB 部分可来自缓存，progress 每次实时读取。"""
    monkeypatch.setattr(rt.transfer, "get_progress", lambda: {
        7: {"running": True, "phase": "move", "moved": 1, "total": 2},
    })
    parts = {"names": {7: "剧"}, "job_counts": {"running": 0, "queued": 1},
             "stopping": 0, "jobs_sig": "sig"}
    snap = rt.snapshot(parts)
    assert snap["jobs_sig"] == "sig"
    assert snap["counts"] == {"running": 1, "queued": 1, "stopping": 0}
    assert snap["running"][0]["name"] == "剧"
    assert snap["progress"]["7"]["moved"] == 1

