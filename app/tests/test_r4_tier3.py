"""R4 第三梯队回归：终态守卫双向 / prune 保留待复核 / 备份不持进程锁 /
manifest 启动回收 / notify 失败留痕与脱敏 / reap 通道可观测性。

对应 audit-20261213 00-summary §6 第 9（可观测性半边）、10（notify）、11（终态守卫）、
12（db 裁剪与备份、library_apply 启动回收）。
"""
import json
import os
import threading

import pytest

from core import db
from services import library_apply, notify, transfer


def _mk_job(status="running"):
    return db.add_job("pan_run", "测试", status, "m")


# ---------------------------------------------------------------- 1. 终态守卫双向

@pytest.mark.parametrize("final", ["done", "fail", "error", "skip", "partial",
                                   "interrupted", "orphaned"])
def test_late_timeout_does_not_overwrite_final(fresh_db, final):
    """R4-C P1-11 反向：job 已落定终态时，迟到的 timeout 不得覆盖。"""
    jid = _mk_job(final)
    transfer._final_job_status(jid, "timeout", "超时", {"ok": False, "timeout": True})
    assert db.get_job(jid)["status"] == final


def test_late_stopped_does_not_overwrite_final(fresh_db):
    jid = _mk_job("done")
    transfer._final_job_status(jid, "stopped", "已停止")
    assert db.get_job(jid)["status"] == "done"


def test_timeout_still_wins_over_running(fresh_db):
    """running/queued 不是终态，timeout 必须能写进去。"""
    jid = _mk_job("running")
    transfer._final_job_status(jid, "timeout", "超时")
    assert db.get_job(jid)["status"] == "timeout"


def test_background_done_does_not_overwrite_timeout(fresh_db):
    """C-2 正向仍然成立：超时后 daemon 收尾的 done 不得改回。"""
    jid = _mk_job("timeout")
    transfer._final_job_status(jid, "done", "完成")
    assert db.get_job(jid)["status"] == "timeout"


def test_final_status_ignores_empty_jid(fresh_db):
    for bad in (0, None, "abc", ""):
        transfer._final_job_status(bad, "done", "x")  # 不抛错、不写库


def test_run_pan_and_on_timeout_route_through_guard():
    """_run_pan 的终态写与两个 on_timeout lambda 都不再裸调 db.update_job。"""
    path = os.path.join(os.path.dirname(transfer.__file__), "transfer.py")
    with open(path, encoding="utf-8") as f:
        src = f.read()
    for bad in ('db.update_job(jid, "timeout"', 'db.update_job(jid, "stopped"',
                'db.update_job(jid, _jst', 'db.update_job(jid, "error"',
                'lambda _msg: db.update_job(int(job_id), "timeout"'):
        assert bad not in src, "仍有裸写：%s" % bad
    assert src.count('_final_job_status(jid, "timeout"') == 1
    assert src.count('_final_job_status(int(job_id), "timeout"') == 2


# ---------------------------------------------------------------- 2. prune 保留待复核

def test_prune_history_keeps_review_jobs(fresh_db):
    """R4-C P1-12：review=1 的 job 不被裁剪（否则待复核条目失去归属）。"""
    ids = [db.add_job("pan_run", "j%d" % i, "done", "m") for i in range(130)]
    db.flag_review(ids[0], "待人工复核")
    res = db.prune_history(job_keep=100, notif_keep=100)
    assert db.get_job(ids[0]), "待复核 job 被裁剪"
    assert not db.get_job(ids[1]), "普通旧 job 应被裁剪"
    assert res["jobs"] >= 1


# ---------------------------------------------------------------- 3. 备份/检查不持进程锁

def test_backup_does_not_block_on_process_lock(fresh_db, tmp_path):
    """R4-C P1-12：主线程持 _lock 时，backup 仍能在其它线程完成（旧实现会死等）。"""
    dest = str(tmp_path / "bk.db")
    out = {}
    db._lock.acquire()
    try:
        t = threading.Thread(target=lambda: out.update(db.backup(dest)), daemon=True)
        t.start()
        t.join(10)
        assert not t.is_alive(), "db.backup 仍在等进程级 _lock"
    finally:
        db._lock.release()
    assert out.get("ok") is True


def test_integrity_check_does_not_block_on_process_lock(fresh_db):
    out = {}
    db._lock.acquire()
    try:
        t = threading.Thread(target=lambda: out.update(v=db.integrity_check()), daemon=True)
        t.start()
        t.join(10)
        assert not t.is_alive(), "db.integrity_check 仍在等进程级 _lock"
    finally:
        db._lock.release()
    assert out.get("v") == "ok"


# ---------------------------------------------------------------- 4. manifest 启动回收

def test_recover_stale_manifests_marks_running_interrupted(tmp_path, monkeypatch):
    """R4-C P1-12：启动期把仍 running 的 manifest 标 interrupted（否则 rollback 永久拒绝）。"""
    d = tmp_path / "manifests"
    d.mkdir()
    monkeypatch.setattr(library_apply, "MANIFEST_DIR", str(d))
    running = {"id": "20260101-000000-aaaaaaaa", "status": "running", "ops": []}
    done = {"id": "20260101-000001-bbbbbbbb", "status": "done", "ops": []}
    (d / (running["id"] + ".json")).write_text(json.dumps(running), encoding="utf-8")
    (d / (done["id"] + ".json")).write_text(json.dumps(done), encoding="utf-8")

    out = library_apply.recover_stale_manifests()
    assert out == [running["id"]]
    man = json.loads((d / (running["id"] + ".json")).read_text(encoding="utf-8"))
    assert man["status"] == "interrupted"
    assert man.get("recovered") == "startup"
    assert man.get("interrupted_at")
    assert json.loads((d / (done["id"] + ".json")).read_text(encoding="utf-8"))["status"] == "done"


def test_recover_stale_manifests_no_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(library_apply, "MANIFEST_DIR", str(tmp_path / "nope"))
    assert library_apply.recover_stale_manifests() == []


# ---------------------------------------------------------------- 5. notify

def test_redact_covers_feishu_webhook(monkeypatch):
    """R4-C P1-10：飞书 webhook 末段 token 也要脱敏。"""
    from core import config
    tok = "abcdef1234567890"
    hook = "https://open.feishu.cn/open-apis/bot/v2/hook/" + tok
    monkeypatch.setitem(config.ENV, "NOTIFY_FEISHU_WEBHOOK", hook)
    s = notify._redact("POST %s failed" % hook)
    assert tok not in s
    assert "***" in s


def test_enqueue_full_queue_reports_failure(monkeypatch):
    """R4-C P1-10：队列满 / worker 起不来时 send() 不得再谎报 ok。"""
    monkeypatch.setattr(notify, "_NOTIFY_Q", [lambda: None] * 500)
    monkeypatch.setattr(notify, "_ensure_worker", lambda: True)
    assert notify._enqueue(lambda: None) is False
    monkeypatch.setattr(notify, "configured", lambda: True)
    r = notify.send("hello")
    assert r["ok"] is False and r["queued"] is False


def test_ensure_worker_resets_flag_when_start_fails(monkeypatch):
    """R4-C P1-10：t.start() 抛错必须复位标志，否则队列永久停摆。"""
    monkeypatch.setattr(notify, "_NOTIFY_STARTED", [False])

    class _T:
        def __init__(self, *a, **k):
            pass

        def start(self):
            raise RuntimeError("can't start new thread")

    monkeypatch.setattr(notify.threading, "Thread", _T)
    assert notify._ensure_worker() is False
    assert notify._NOTIFY_STARTED[0] is False


def test_worker_logs_business_failure(monkeypatch):
    """R4-C P1-10：_send_sync 的业务失败（errors）必须留痕，不能被 worker 丢弃。"""
    rec = []

    class _L:
        def warn(self, tag, msg=None, *a, **k):
            rec.append((tag, str(msg)))

        def err(self, *a, **k):
            pass

    class _Stop(Exception):
        pass

    class _CV:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def wait(self, timeout=None):
            raise _Stop()

        def notify(self, *a, **k):
            pass

    monkeypatch.setattr(notify, "log", _L())
    monkeypatch.setattr(notify, "_NOTIFY_CV", _CV())
    monkeypatch.setattr(notify, "_NOTIFY_STARTED", [False])
    monkeypatch.setattr(notify, "_NOTIFY_Q",
                        [lambda: {"ok": False, "sent": 0,
                                  "errors": ["feishu:code=19024 关键词不匹配"]}])
    with pytest.raises(_Stop):
        notify._notify_worker()
    assert any(tag == "notify.failed" and "19024" in msg for tag, msg in rec)
    assert notify._NOTIFY_STARTED[0] is False


# ---------------------------------------------------------------- 6. reap 通道可观测性

def test_runtime_snapshot_exposes_reap_availability(fresh_db, monkeypatch):
    """R4-D P1-9 / §6-9：/api/runtime 暴露本地清理通道可用性。"""
    import api.runtime as rt
    from services import reap as sreap

    monkeypatch.setattr(rt.db, "list_pan_subs", lambda: [])
    monkeypatch.setattr(rt.db, "job_status_counts",
                        lambda: {"running": 0, "queued": 0, "stopping": 0, "done": 0})
    monkeypatch.setattr(rt.transfer, "get_progress", lambda sid=None: {})

    monkeypatch.setattr(sreap, "MIGRATE_PY", "")
    snap = rt.snapshot()
    assert snap["reap"]["available"] is False
    assert "MIGRATE_PY" in snap["reap"]["reason"]

    # R5-D-21：available() 还会检查 python3 是否在 PATH 中（Windows 开发机通常没有），
    # 这里打桩，保持断言只针对 MIGRATE_PY 状态。
    monkeypatch.setattr(sreap.shutil, "which", lambda name: "/usr/bin/python3")
    monkeypatch.setattr(sreap, "MIGRATE_PY", __file__)
    snap = rt.snapshot()
    assert snap["reap"]["available"] is True
    assert snap["reap"]["reason"] == ""


def test_reap_available_reports_missing_file(monkeypatch):
    from services import reap as sreap
    monkeypatch.setattr(sreap.shutil, "which", lambda name: "/usr/bin/python3")
    monkeypatch.setattr(sreap, "MIGRATE_PY", "/nonexistent/migrate.py")
    r = sreap.available()
    assert r["ok"] is False and "不存在" in r["reason"]
    assert "/nonexistent" not in json.dumps(r, ensure_ascii=False)  # 不回路径


def test_reap_available_reports_missing_python3(monkeypatch, tmp_path):
    """R5-D-21：migrate.py 在，但 PATH 中没有 python3 时不能报可用。"""
    from services import reap as sreap
    f = tmp_path / "migrate.py"
    f.write_text("print('x')\n", encoding="utf-8")
    monkeypatch.setattr(sreap, "MIGRATE_PY", str(f))
    monkeypatch.setattr(sreap.shutil, "which", lambda name: None)
    r = sreap.available()
    assert r["ok"] is False and "python3" in r["reason"]


def test_app_startup_selfcheck_present():
    app_py = os.path.join(os.path.dirname(os.path.dirname(library_apply.__file__)), "app.py")
    with open(app_py, encoding="utf-8") as f:
        src = f.read()
    assert "recover_stale_manifests()" in src
    assert "reap.unavailable" in src
