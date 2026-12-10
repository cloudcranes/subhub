"""阶段一后端核心修复的回归测试（M-02 排队取消 / M-03 运行超时看门狗）。

均为纯本地、无网络：monkeypatch 掉真正的 _transfer，只验证 _run_pan 的调度/取消/超时分支。
"""
import time

from core import metrics
from services import transfer


def test_m02_queued_cancel_does_not_transfer(fresh_db, monkeypatch):
    """排队期被取消：绝不执行 _transfer，写 stopped、释放锁与租约，并清掉取消位。"""
    db = fresh_db
    sid = int(db.add_pan_sub("排队剧", "排队剧", "tv"))

    # 模拟"排队等待 / 尚未真正开始"时用户点了停止
    assert transfer.request_cancel(sid) is True      # 首次新置
    assert transfer.request_cancel(sid) is False     # 重复点击不再新置
    assert transfer.is_cancelled(sid) is True

    called = {"n": 0}

    def _fake_transfer(sub, apply):
        called["n"] += 1
        return {"ok": True, "moved": ["S01E01"]}

    monkeypatch.setattr(transfer, "_transfer", _fake_transfer)

    transfer._run_pan(sid, True)

    assert called["n"] == 0, "排队期被取消时必须直接返回，绝不执行真正的转存"
    row = db.get_pan_sub(sid)
    assert row["last_status"] == "stopped"
    # 租约已释放
    assert row.get("run_started_at") in (None, "")
    assert row.get("run_owner") in (None, "")
    jobs = db.list_jobs_by_sid(sid)
    assert jobs and jobs[0]["status"] == "stopped"
    # 取消位已被清理，避免误伤下一轮调度
    assert transfer.is_cancelled(sid) is False


def test_m03_run_timeout_releases_lease_and_marks_timeout(fresh_db, monkeypatch):
    """超过 RUN_MAX_SECONDS 仍未返回：看门狗中止、标记 timeout、释放租约与并发槽。"""
    db = fresh_db
    sid = int(db.add_pan_sub("超时剧", "超时剧", "tv"))

    # 把墙钟上限压到 0.3 秒（D6-P2-11：缩短真实 sleep，加快测试但语义不变）
    monkeypatch.setattr(transfer, "run_max_seconds", lambda: 0.3)

    def _slow_transfer(sub, apply):
        time.sleep(0.8)                   # 明显超过 0.3s 上限
        return {"ok": True, "moved": ["S01E01"]}

    monkeypatch.setattr(transfer, "_transfer", _slow_transfer)

    base = metrics.get("run_timeouts")
    t0 = time.time()
    transfer._run_pan(sid, True)
    elapsed = time.time() - t0

    # 看门狗应在上限附近就返回，而不是等慢任务跑完（0.8s）
    assert elapsed < 0.7, "运行超时后应尽快返回并释放槽位，实际耗时 %.2fs" % elapsed
    row = db.get_pan_sub(sid)
    assert row["last_status"] == "timeout"
    assert int(row.get("fail_count") or 0) == 1
    assert row.get("next_retry")                       # 已排重试
    # A-05：超时后主线程不再立即释放租约——孤儿线程仍在收尾，租约由它在真正退出时释放，
    # 避免跨进程可双跑；此处租约应仍存在。
    assert row.get("run_started_at") not in (None, "")
    assert row.get("run_owner")
    jobs = db.list_jobs_by_sid(sid)
    assert jobs and jobs[0]["status"] == "timeout"
    assert metrics.get("run_timeouts") == base + 1
    # 等孤儿慢任务（sleep 0.8s）真正退出后，由孤儿线程释放租约（轮询代替固定长 sleep）
    _deadline = time.time() + 3.0
    while time.time() < _deadline:
        _r = db.get_pan_sub(sid)
        if _r.get("run_started_at") in (None, ""):
            break
        time.sleep(0.05)
    row2 = db.get_pan_sub(sid)
    assert row2.get("run_started_at") in (None, "")
    assert row2.get("run_owner") in (None, "")


def test_run_max_seconds_default_is_six_hours(monkeypatch):
    """大磁力整季包下载+上传可能超过 90 分钟，默认墙钟上限应为 6 小时。"""
    monkeypatch.setattr(transfer.config, "g", lambda key, default=None: None if key == "RUN_MAX_SECONDS" else default)
    assert transfer.run_max_seconds() == 21600
