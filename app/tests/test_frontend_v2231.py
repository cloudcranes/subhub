"""task-49 / v2.23.1 Phase 3 前端运行态 单测与静态断言。

覆盖：
- D-15 api/runtime._counts 聚合 pan progress 与 job 计数，stopping 口径统一
- 前端静态断言（D-16 关键代码存在；手动磁力入口已移除）
"""
import os

from api import runtime

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_STATIC = os.path.join(_ROOT, "static", "js")


def _read(rel):
    with open(os.path.join(_STATIC, rel), encoding="utf-8") as f:
        return f.read()


# ---------------- D-15 runtime 计数 ----------------
def test_runtime_counts_aggregate_progress(monkeypatch):
    """running 取 job 计数与 pan 真实运行数的较大值（旧迅雷活动聚合已删除）。"""
    monkeypatch.setattr(runtime.db, "job_status_counts",
                        lambda: {"running": 0, "queued": 2, "stopping": 0, "done": 5})
    monkeypatch.setattr(runtime.transfer, "get_progress",
                        lambda: {7: {"running": True}, 8: {"running": False}})
    monkeypatch.setattr(runtime.db, "list_pan_subs",
                        lambda: [{"id": 7, "name": "测试订阅", "last_status": "stopping"}])
    c = runtime._counts()
    # job running 0，但 pan 进度显示 1 条在跑 → 取较大值 1
    assert c["running"] == 1
    assert c["queued"] == 2
    # pan_sub.stopping 1 + job.stopping 0
    assert c["stopping"] == 1


def test_runtime_counts_keeps_job_running_no_regression(monkeypatch):
    """与既有 test_runtime 场景一致：job running=2 不应被 progress=1 下修。"""
    monkeypatch.setattr(runtime.db, "job_status_counts",
                        lambda: {"running": 2, "queued": 1, "stopping": 0, "done": 5})
    monkeypatch.setattr(runtime.transfer, "get_progress",
                        lambda: {7: {"running": True}, 8: {"running": False}})
    monkeypatch.setattr(runtime.db, "list_jobs", lambda *a, **k: [])
    monkeypatch.setattr(runtime.db, "list_pan_subs",
                        lambda: [{"id": 7, "name": "测试订阅", "enabled": 1}])
    c = runtime._counts()
    assert c == {"running": 2, "queued": 1, "stopping": 0}


def test_runtime_snapshot_has_jobs_sig(monkeypatch):
    monkeypatch.setattr(runtime.db, "job_status_counts",
                        lambda: {"running": 0, "queued": 0, "stopping": 0})
    monkeypatch.setattr(runtime.transfer, "get_progress", lambda: {})
    monkeypatch.setattr(runtime.db, "list_pan_subs", lambda: [])
    monkeypatch.setattr(runtime.db, "list_jobs",
                        lambda *a, **k: [{"id": 1, "status": "done", "stage": "done", "message": "ok"}])
    snap = runtime.snapshot()
    assert snap["ok"] is True
    assert "jobs_sig" in snap and snap["jobs_sig"].startswith("1:done")


# ---------------- 前端静态断言 ----------------
def test_frontend_markers():
    tasks = _read("pages/tasks.js")
    assert "jobs_sig" in tasks                       # D-16
    assert "按 target" in tasks or "j.target" in tasks
    assert "jobMagnetRetry" not in tasks             # 手动磁力入口已移除
    assert "/api/xunlei/magnet" not in tasks

    search = _read("pages/search.js")
    assert "MAGNET_SRC" not in search
    assert "openMagnetDownload" not in search
    assert "/api/magnet/search" not in search

    boot = _read("boot.js")
    assert "停止中 " in boot                          # D-15 pill 明细


def test_jobs_sig_same_length_message_differs(monkeypatch):
    """D-16：同长度但内容不同的 message，jobs_sig 必须不同。"""
    row = [{"id": 1, "status": "running", "stage": "move", "message": "aaaa"}]
    monkeypatch.setattr(runtime.db, "list_jobs", lambda *a, **k: list(row))
    sig1 = runtime._jobs_sig()
    row[0]["message"] = "bbbb"  # 同长度，不同内容
    sig2 = runtime._jobs_sig()
    assert sig1 != sig2
    # 内容一致时签名稳定
    assert runtime._jobs_sig() == sig2


def test_stopping_count_dedupes_by_sid(monkeypatch):
    """同一任务的 pan_sub 停止与 pan_run job 停止应只计 1 次。"""
    monkeypatch.setattr(runtime.db, "list_pan_subs",
                        lambda: [{"id": 7, "last_status": "stopping"}])

    def _fake_jobs(*a, **k):
        if k.get("status") == "stopping":
            return [{"id": 100, "sid": 7, "status": "stopping"}]
        return []

    monkeypatch.setattr(runtime.db, "list_jobs", _fake_jobs)
    assert runtime._stopping_count() == 1


def test_stopping_count_distinct_tasks(monkeypatch):
    monkeypatch.setattr(runtime.db, "list_pan_subs",
                        lambda: [{"id": 7, "last_status": "stopping"}])

    def _fake_jobs(*a, **k):
        if k.get("status") == "stopping":
            return [{"id": 100, "sid": 7, "status": "stopping"},   # 与 sid7 同任务
                    {"id": 101, "sid": 9, "status": "stopping"},   # 另一订阅
                    {"id": 102, "sid": 0, "status": "stopping"}]   # pan_transfer 无 sid
        return []

    monkeypatch.setattr(runtime.db, "list_jobs", _fake_jobs)
    assert runtime._stopping_count() == 3
