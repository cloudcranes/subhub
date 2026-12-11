"""R3 第二梯队 C-1/C-2 回归：

C-1：整包/选择性转存墙钟超时后，目标 _dir_lock 不得在主线程返回时提前释放——必须由
     fn 实际结束后（on_finish）释放，否则后台仍在写目标目录的 daemon 线程失去并发保护。
C-2：超时后仍在后台收尾的 daemon 线程，不得把 job 终态从 timeout/stopped 覆盖回 done/fail。
"""
import threading
import time

from core import db
import services.transfer as T


def test_run_with_timeout_on_finish_called_after_subthread_finishes(fresh_db):
    """on_finish 在 fn 真正结束后回调（即便主线程已超时返回）。"""
    fin = threading.Event()
    released = {"v": False}

    def _slow():
        time.sleep(1.5)
        fin.set()
        return {"ok": True}

    def _on_finish():
        released["v"] = True

    r = T._run_with_timeout(_slow, (), 1, "超时%s", on_finish=_on_finish)
    # 主线程已超时返回
    assert r.get("timeout") is True
    # 此刻子线程可能还没结束 → on_finish 尚未调用
    # 等子线程真正结束
    assert fin.wait(2.0)
    time.sleep(0.1)
    assert released["v"] is True, "on_finish 应在子线程结束后回调"


def test_run_with_timeout_on_finish_called_on_sync_path(fresh_db):
    """limit<=0 同步分支也必须回调 on_finish（避免锁泄漏）。"""
    hit = {"v": False}
    r = T._run_with_timeout(lambda: {"ok": 1}, (), 0, "x%s",
                            on_finish=lambda: hit.__setitem__("v", True))
    assert r == {"ok": 1}
    assert hit["v"] is True


def test_dir_lock_not_released_while_subthread_running(fresh_db, monkeypatch):
    """C-1 核心：超时后锁仍被持有，直到后台 impl 结束才释放。"""
    import services.transfer as _T

    # 用真实 _dir_lock，但让 impl 慢执行
    acquired_second = {"v": None}

    def _slow_impl(*a, **k):
        time.sleep(1.5)
        return {"ok": True, "msg": "done"}

    monkeypatch.setattr(_T, "_run_share_transfer_impl", _slow_impl)
    monkeypatch.setattr(_T, "run_max_seconds", lambda: 1)

    r = _T._run_share_transfer("sc1", "", "国漫", "慢剧", True, job_id=None)
    assert r.get("timeout") is True

    # 超时刚返回，子线程还在跑 → 同一目标的 _dir_lock 应仍被占用，无法再 acquire
    lk = _T._dir_lock("国漫", "慢剧", "sc1")
    got = lk.acquire(blocking=False)
    acquired_second["v"] = got
    if got:
        lk.release()
    assert acquired_second["v"] is False, "超时返回后锁仍应被子线程持有，不应提前释放"

    # 等子线程结束，锁应被 on_finish 释放
    time.sleep(2.0)
    lk2 = _T._dir_lock("国漫", "慢剧", "sc1")
    got2 = lk2.acquire(blocking=False)
    if got2:
        lk2.release()
    assert got2 is True, "子线程结束后锁应已释放"


def test_final_job_status_does_not_override_timeout(fresh_db):
    """C-2：job 已是 timeout 时，后台收尾的 done 不得覆盖。"""
    jid = db.add_job("pan_transfer", "x", "running", "开始")
    db.update_job(int(jid), "timeout", "整包转存超时（60s）", {"ok": False, "timeout": True})
    # 后台线程收尾尝试写 done
    T._final_job_status(int(jid), "done", "完成", {"ok": True})
    cur = db.get_job(int(jid))
    assert cur["status"] == "timeout", "后台 done 不得覆盖 timeout"


def test_final_job_status_does_not_override_stopped(fresh_db):
    """C-2：job 已是 stopped 时，后台收尾的 fail 不得覆盖。"""
    jid = db.add_job("pan_transfer", "y", "running", "开始")
    db.update_job(int(jid), "stopped", "已按请求停止")
    T._final_job_status(int(jid), "fail", "失败")
    cur = db.get_job(int(jid))
    assert cur["status"] == "stopped"


def test_final_job_status_normal_update(fresh_db):
    """非 timeout/stopped 终态时正常写入。"""
    jid = db.add_job("pan_transfer", "z", "running", "开始")
    T._final_job_status(int(jid), "done", "完成", {"ok": True})
    cur = db.get_job(int(jid))
    assert cur["status"] == "done"
