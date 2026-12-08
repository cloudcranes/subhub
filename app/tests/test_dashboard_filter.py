"""Phase2 F2-1：dashboard 口径统一（过滤 reap_apply）回归测试。

覆盖点：
  - _stats() 的 jobs_total/job_running/job_done/job_fail 等不计入 kind=='reap_apply'；
  - handle() /api/dashboard 的 overview.recent_jobs 过滤 reap_apply 后取 8 条。
用 monkeypatch 替换 core.db 的读取函数，避免触真实库。
"""
import api.dashboard as dash


class _FakeH:
    def __init__(self):
        self.code = None
        self.payload = None

    def _json(self, code, obj):
        self.code = code
        self.payload = obj


def _jobs():
    return [
        {"id": 1, "kind": "pan_run", "status": "running", "ts": "2026-01-01 10:00:00", "detail": None},
        {"id": 2, "kind": "reap_apply", "status": "done", "ts": "2026-01-01 10:01:00", "detail": None},
        {"id": 3, "kind": "pan_transfer", "status": "done", "ts": "2026-01-01 10:02:00", "detail": None},
        {"id": 4, "kind": "reap_apply", "status": "fail", "ts": "2026-01-01 10:03:00", "detail": None},
    ]


def test_stats_excludes_reap_apply(monkeypatch):
    monkeypatch.setattr(dash.db, "list_pan_subs", lambda: [])
    monkeypatch.setattr(dash.db, "list_jobs", lambda n=200: _jobs())
    st = dash._stats()
    assert st["jobs_total"] == 2          # 4 条中剔除 2 条 reap_apply
    assert st["job_running"] == 1
    assert st["job_done"] == 1
    assert st["job_fail"] == 0


def test_dashboard_recent_jobs_excludes_reap_apply(monkeypatch):
    monkeypatch.setattr(dash.db, "list_pan_subs", lambda: [])
    monkeypatch.setattr(dash.db, "list_jobs", lambda n=60: _jobs())
    h = _FakeH()
    ok = dash.handle(h, "/api/dashboard", "GET", {}, {})
    assert ok is True
    rj = h.payload["overview"]["recent_jobs"]
    assert len(rj) == 2
    assert all(j["kind"] != "reap_apply" for j in rj)
