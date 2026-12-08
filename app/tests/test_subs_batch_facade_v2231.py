"""task-63（v2.24.1 A-32 Phase B）subs 批量预演层 facade 拆分回归测试。

保证：9 个函数已迁到 api.subs_batch，但 api.subs 仍是唯一状态持有者；
测试对 subs.* 的 monkeypatch（db.list_pan_subs / _batch_plan_summary / _cf_wait /
_BATCH_JOBS / _bp_load / _bp_save）必须继续生效。
"""
import pytest

from core import config


class _H:
    def __init__(self):
        self.code = None
        self.obj = None

    def _json(self, code, obj):
        self.code = code
        self.obj = obj


_NAMES = ("_batch_plan_summary", "_bp_detail", "_bp_load", "_bp_save", "_bp_cleanup",
          "_batch_plan_worker", "_h_batch_plan", "_h_batch_plan_status",
          "_h_batch_plan_cancel")


def test_names_are_same_objects_and_state_stays_in_facade():
    from api import subs, subs_batch
    for n in _NAMES:
        assert getattr(subs, n) is getattr(subs_batch, n), n
    # 可变/可 patch 状态不得复制到新模块
    for n in ("_BATCH_JOBS", "_BATCH_LK", "_BATCH_JOB_KIND", "_BATCH_TTL",
              "_BPLAN_POOL", "_SYNC_PLAN_POOL", "_cf_wait", "_cf_as_completed", "db"):
        assert not hasattr(subs_batch, n), "subs_batch 不应有独立 %s" % n


def test_sync_branch_uses_patched_summary_and_wait(monkeypatch):
    from api import subs
    captured = {}

    class _F:
        def __init__(self, x):
            self.x = x

        def result(self):
            return {"id": self.x["id"], "name": self.x["name"], "ok": True,
                    "msg": "SENTINEL"}

    def _fake_wait(futs, timeout=None):
        captured["timeout"] = timeout
        return set(futs), []

    monkeypatch.setattr(subs, "_cf_wait", _fake_wait)
    monkeypatch.setattr(subs, "_batch_plan_summary", lambda x: {"id": x["id"], "ok": True,
                                                                "msg": "PATCHED"})
    monkeypatch.setattr(subs.db, "list_pan_subs",
                        lambda: [{"id": 7, "name": "剧A"}, {"id": 8, "name": "剧B"}])
    monkeypatch.setitem(config.ENV, "SUBHUB_BATCH_PLAN_WAIT", "9")
    h = _H()
    assert subs._h_batch_plan(h, "/api/pan/subscriptions/batch/plan", "POST", {},
                              {"sync": True}, None) is True
    assert captured["timeout"] == pytest.approx(9.0)
    assert h.code == 200
    assert [x["id"] for x in h.obj["results"]] == [7, 8]
    # 走的是 facade 版 _batch_plan_summary（哨兵生效）
    assert all(x["msg"] == "PATCHED" for x in h.obj["results"])


def test_handler_reads_patched_db_list(monkeypatch):
    from api import subs
    monkeypatch.setattr(subs.db, "list_pan_subs", lambda: [])
    h = _H()
    assert subs._h_batch_plan(h, "/x", "POST", {}, {}, None) is True
    assert h.code == 200 and h.obj["total"] == 0 and h.obj["job"] == ""


def test_async_branch_writes_patched_batch_jobs(monkeypatch):
    from api import subs
    fake_jobs = {}
    monkeypatch.setattr(subs, "_BATCH_JOBS", fake_jobs)
    monkeypatch.setattr(subs, "_bp_cleanup", lambda ts: None)
    monkeypatch.setattr(subs.db, "list_pan_subs", lambda: [{"id": 1, "name": "a"}])
    monkeypatch.setattr(subs.db, "add_job", lambda *a, **k: 42)
    monkeypatch.setattr(subs, "_batch_plan_worker", lambda jid: None)
    h = _H()
    assert subs._h_batch_plan(h, "/x", "POST", {}, {}, None) is True
    assert h.code == 200 and h.obj["job"] == "42"
    assert "42" in fake_jobs  # 写入的是 facade 的 _BATCH_JOBS


def test_worker_uses_patched_bp_load_and_save(monkeypatch):
    from api import subs
    saved = {}
    job = {"id": 5, "job": "5", "ts": 0, "total": 0, "order": [], "results": {},
           "status": "running", "cancel": False, "error": "", "subs": {}}

    monkeypatch.setattr(subs, "_bp_load", lambda jid: dict(job, results={}))
    monkeypatch.setattr(subs, "_bp_save",
                        lambda j, status=None, message=None: saved.update(
                            {"status": status, "message": message}))
    subs._batch_plan_worker(5)
    assert saved.get("status") == "done"
    assert "完成（0 项）" in (saved.get("message") or "")
