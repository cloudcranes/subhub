"""task-10 ③-2：崩溃孤儿清理 cleanup_orphan_runs() 故障注入。

在临时库上构造四类行，验证清理语义：
- 无租约停在 running（run_started_at NULL）          → 复位为 interrupted
- 无租约停在 stopping（run_started_at NULL）        → 复位为空 ''
- 有租约且持有进程存活（run_owner=本进程）          → 保持不动
- 上次进程遗留的 running job                         → 置 interrupted
"""
import pytest


def _new_sub(db, name):
    return db.add_pan_sub(name, "kw_" + name, "日番", "tv", 12,
                          None, None, None, None, "2160p", 0, 0, 0, 0, "")


def _set(db, sid, last_status, run_started_at, run_owner):
    with db.connx() as c:
        c.execute("UPDATE pan_sub SET last_status=?, run_started_at=?, run_owner=? WHERE id=?",
                  (last_status, run_started_at, run_owner, int(sid)))


def _get(db, sid):
    with db.connx() as c:
        r = c.execute("SELECT last_status, run_started_at, run_owner FROM pan_sub WHERE id=?",
                      (int(sid),)).fetchone()
    return dict(r) if r else None


def test_orphan_cleanup(fresh_db):
    db = fresh_db
    a = _new_sub(db, "a")   # 无租约 running
    b = _new_sub(db, "b")   # 无租约 stopping
    c = _new_sub(db, "c")   # 有租约·持有者存活

    _set(db, a, "running", None, None)
    _set(db, b, "stopping", None, None)
    _set(db, c, "running", 1000.0, db.current_owner())  # 本进程存活

    jid = db.add_job("pan_run", "tg", "running", "遗留任务")
    # R3-P0-4：模拟「上次进程遗留」——把 ts 改到本进程启动之前（否则新逻辑会视为本进程 job 而保留）
    with db.connx() as conn:
        conn.execute("UPDATE job SET ts=? WHERE id=?", ("2000-01-01 00:00:00", int(jid)))

    db.cleanup_orphan_runs()

    ra = _get(db, a)
    rb = _get(db, b)
    rc = _get(db, c)
    assert ra["last_status"] == "interrupted", ra
    assert rb["last_status"] == "", rb
    # 存活租约不动
    assert rc["last_status"] == "running", rc
    assert rc["run_started_at"] is not None, rc
    assert rc["run_owner"] == db.current_owner()

    # job running → interrupted
    with db.connx() as conn:
        jr = conn.execute("SELECT status FROM job WHERE id=?", (int(jid),)).fetchone()
    assert jr["status"] == "interrupted", dict(jr)


def test_orphan_cleanup_dead_owner(fresh_db):
    """run_started_at 非空但 run_owner 指向已不存在的进程 → 释放租约并置 interrupted。"""
    db = fresh_db
    d = _new_sub(db, "d")
    _set(db, d, "running", 1000.0, "pid:999999:0")  # 不存在的 pid
    db.cleanup_orphan_runs()
    rd = _get(db, d)
    assert rd["run_started_at"] is None, rd
    assert rd["run_owner"] is None, rd
    assert rd["last_status"] == "interrupted", rd


def test_orphan_cleanup_spares_jobs_created_by_this_process(fresh_db):
    """R3-P0-4：本进程启动后创建的 running job（ts >= db._BOOT_TS）绝不能被周期清理误杀。

    模拟 D1-P2-6 周期化清理在任务运行期间触发：本进程 add_job(owner="") 的长任务应保持 running；
    而「上次进程遗留」（ts 早于 _BOOT_TS）的 running job 仍应被置 interrupted。
    """
    db = fresh_db
    # 本进程刚创建的长任务（默认 owner=""，与真实转存/库整理调用点一致）
    live_jid = db.add_job("pan_run", "tg", "running", "本进程正在跑")
    # 伪造一条「上次进程遗留」的 job：把 ts 改到 _BOOT_TS 之前
    old_jid = db.add_job("pan_run", "tg", "running", "上次进程遗留")
    with db.connx() as conn:
        conn.execute("UPDATE job SET ts=? WHERE id=?",
                     ("2000-01-01 00:00:00", int(old_jid)))

    db.cleanup_orphan_runs()

    with db.connx() as conn:
        live = conn.execute("SELECT status FROM job WHERE id=?", (int(live_jid),)).fetchone()
        old = conn.execute("SELECT status FROM job WHERE id=?", (int(old_jid),)).fetchone()
    assert live["status"] == "running", dict(live)      # 不被误杀
    assert old["status"] == "interrupted", dict(old)    # 遗留仍清理


def test_orphan_cleanup_fails_stale_queued_jobs(fresh_db):
    """R5C-06：上次进程遗留的 queued 行（ts 早于启动 60s）标失败，本进程刚建的行保留。"""
    db = fresh_db
    live_jid = db.add_job("pan_run", "tq", "queued", "本进程排队中")
    old_jid = db.add_job("pan_run", "tq", "queued", "上次进程排队中")
    with db.connx() as conn:
        conn.execute("UPDATE job SET ts=? WHERE id=?",
                     ("2000-01-01 00:00:00", int(old_jid)))
    db.cleanup_orphan_runs()
    with db.connx() as conn:
        live = conn.execute("SELECT status, stage FROM job WHERE id=?", (int(live_jid),)).fetchone()
        old = conn.execute("SELECT status, stage, message FROM job WHERE id=?", (int(old_jid),)).fetchone()
    assert live["status"] == "queued", dict(live)
    assert old["status"] == "fail" and old["stage"] == "failed", dict(old)
    assert "重启前排队未执行" in (old["message"] or "")


if __name__ == "__main__":
    # 直跑时显式使用临时库，避免绕过 conftest 写真实 subhub.db
    import os as _os
    import tempfile as _tf
    _d = _tf.mkdtemp(prefix="subhub-dirrun-")
    _os.environ.setdefault("SUBHUB_ENV", _os.path.join(_d, ".env"))
    _os.environ.setdefault("SUBHUB_DB", _os.path.join(_d, "subhub.db"))
    pytest.main([__file__, "-q"])
