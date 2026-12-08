"""task-49 / v2.23.1 Phase 3 前端运行态与磁力入口质量 单测与静态断言。

覆盖：
- D-15 api/runtime._counts 聚合 pan progress + xunlei 活动 job，stopping 口径统一
- D-19 services/magnet_search.classify_item 视频/非视频/过小 判定
- 前端静态断言（D-16/D-17/D-18 关键代码存在）
"""
import os

import pytest

from api import runtime
from services import magnet_search as ms

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_STATIC = os.path.join(_ROOT, "static", "js")


def _read(rel):
    with open(os.path.join(_STATIC, rel), encoding="utf-8") as f:
        return f.read()


# ---------------- D-15 runtime 计数 ----------------
def test_runtime_counts_aggregate_progress_and_xunlei(monkeypatch):
    monkeypatch.setattr(runtime.db, "job_status_counts",
                        lambda: {"running": 0, "queued": 2, "stopping": 0, "done": 5})
    monkeypatch.setattr(runtime.transfer, "get_progress",
                        lambda: {7: {"running": True}, 8: {"running": False}})

    def _fake_list_jobs(*a, **k):
        if k.get("status") == "running":
            return [{"id": 11, "sid": 0, "kind": "xunlei_dl", "status": "running"}]
        if k.get("status") == "stopping":
            return []
        return []

    monkeypatch.setattr(runtime.db, "list_jobs", _fake_list_jobs)
    monkeypatch.setattr(runtime.db, "list_pan_subs",
                        lambda: [{"id": 7, "name": "测试订阅", "last_status": "stopping"}])
    c = runtime._counts()
    # pan 运行 1 + xunlei 活动 1 = 2；job running 0 → 取较大值 2
    assert c["running"] == 2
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


# ---------------- D-19 磁力结果分类 ----------------
def test_classify_video_ok():
    it = ms.classify_item({"title": "流浪地球.2023.1080p.mkv", "size_bytes": 800 * 1024 * 1024},
                          min_bytes=50 * 1024 * 1024)
    assert it["video"] is True
    assert it["ext"] == ".mkv"
    assert it["suspicious"] is False


def test_classify_nonvideo_and_small():
    it = ms.classify_item({"title": "readme.txt", "size_bytes": 61}, min_bytes=50 * 1024 * 1024)
    assert it["video"] is False
    assert it["suspicious"] is True
    it2 = ms.classify_item({"title": "movie.mkv", "size_bytes": 10 * 1024 * 1024},
                           min_bytes=50 * 1024 * 1024)
    assert it2["too_small"] is True
    assert it2["suspicious"] is True


def test_classify_unknown_ext_not_flagged_as_nonvideo():
    it = ms.classify_item({"title": "some.release.group", "size_bytes": 700 * 1024 * 1024},
                          min_bytes=50 * 1024 * 1024)
    assert it["video"] is None
    assert it["suspicious"] is False


def test_magnet_exts_sets_present():
    assert ".mkv" in ms.VIDEO_EXTS and ".mp4" in ms.VIDEO_EXTS
    assert ".txt" in ms.NONVIDEO_EXTS and ".jpg" in ms.NONVIDEO_EXTS


# ---------------- 前端静态断言 ----------------
def test_frontend_markers():
    tasks = _read("pages/tasks.js")
    assert "jobs_sig" in tasks                       # D-16
    assert "/api/xunlei/import" in tasks             # D-17 导入重试
    assert "promptDialog" in tasks                   # D-17 缺分类提示
    assert "按 target" in tasks or "j.target" in tasks

    search = _read("pages/search.js")
    assert "MAGNET_SRC" in search                    # D-19 源健康
    assert "'magnet'" in search                      # D-18 磁力走 qB
    assert "仍要下载" in search                       # D-19 二次确认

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
