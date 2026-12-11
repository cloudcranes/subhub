"""task-40：下载/转存并发与 STRM 完整性修复的回归测试。

覆盖 A-03（分片续传元数据校验）、A-04（下载任务 DB CAS 抢占 / 启动只回收孤儿）、
A-05（超时后租约由孤儿线程退出时释放）、A-08（complete 与 strm_ok 分离、缺 strm 补触发）、
A-09（cleanup 仅中断归属进程已死的 running job）、A-13（转存 ok 按 strm_failed/coverage 计算）。
"""
import os
import time

import pytest

from core import db
from services import downloader as dl
from services import transfer as T


# ─────────────────────────── A-03 ───────────────────────────
def test_a03_resume_no_meta_wipes_parts(tmp_path):
    path = str(tmp_path / "f.bin")
    parts = [path + ".part"]
    ranges = [(0, 99)]           # conn=1, cap=100
    with open(parts[0], "wb") as f:
        f.write(b"x" * 50)       # 残留 50 字节，但无 sidecar 元数据
    done, meta = dl._dl_resume_plan(path, parts, ranges, 100, 1, "http://u")
    assert done == [0]           # 无可信元数据 → 拒绝复用，整片清理
    assert not os.path.exists(parts[0])
    assert os.path.exists(meta)  # 已写入本次元数据


def test_a03_resume_valid_meta_reuses(tmp_path):
    path = str(tmp_path / "f.bin")
    parts = [path + ".part"]
    ranges = [(0, 99)]
    dl._dl_resume_plan(path, parts, ranges, 100, 1, "http://u")  # 生成元数据
    with open(parts[0], "wb") as f:
        f.write(b"x" * 50)
    done, _ = dl._dl_resume_plan(path, parts, ranges, 100, 1, "http://u")
    assert done == [50]          # 元数据一致且未超 Range 容量 → 复用


def test_a03_resume_url_change_wipes(tmp_path):
    path = str(tmp_path / "f.bin")
    parts = [path + ".part"]
    ranges = [(0, 99)]
    dl._dl_resume_plan(path, parts, ranges, 100, 1, "http://u")
    with open(parts[0], "wb") as f:
        f.write(b"x" * 50)
    done, _ = dl._dl_resume_plan(path, parts, ranges, 100, 1, "http://CHANGED")
    assert done == [0]           # 直链变了 → 旧分片不可信，重下
    assert not os.path.exists(parts[0])


def test_a03_resume_part_over_capacity_wipes(tmp_path):
    path = str(tmp_path / "f.bin")
    parts = [path + ".part0", path + ".part1"]
    ranges = [(0, 49), (50, 99)]  # conn=2, 每片 cap=50
    dl._dl_resume_plan(path, parts, ranges, 100, 2, "http://u")
    with open(parts[0], "wb") as f:
        f.write(b"x" * 60)       # 超过该片 Range 容量 → 串片/损坏
    done, _ = dl._dl_resume_plan(path, parts, ranges, 100, 2, "http://u")
    assert done == [0, 0]
    assert not os.path.exists(parts[0])


# ─────────────────────────── A-04 ───────────────────────────
def _mk_dl(share_id="s", status="queued", run_owner=None):
    c = db.conn()
    try:
        cur = c.execute(
            "INSERT INTO download_task(created,updated,source,share_id,stoken,fid,file_name,size,status,run_owner) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (db.now(), db.now(), "quark", share_id, "", "", "f.mkv", 0, status, run_owner))
        c.commit()
        return cur.lastrowid
    finally:
        c.close()


def test_a04_claim_cas_single_winner(fresh_db):
    tid = _mk_dl()
    assert dl._claim_dl(tid) is True          # 第一个抢占成功
    assert dl._claim_dl(tid) is False         # 已非 queued → 其它进程放弃
    row = dl._one(tid)
    assert row["status"] == "downloading"
    assert row["run_owner"]                  # 写入了 owner


def test_a04_start_only_requeues_orphans(fresh_db, monkeypatch):
    alive = db.current_owner()
    t_alive = _mk_dl(share_id="a", status="downloading", run_owner=alive)
    t_dead = _mk_dl(share_id="d", status="downloading", run_owner="pid:99999999:0")
    monkeypatch.setattr(dl, "_loop", lambda: None)
    monkeypatch.setattr(dl, "sweep_probe_folders", lambda: None)
    monkeypatch.setattr(dl, "_STARTED", False)
    dl.start()
    assert dl._one(t_alive)["status"] == "downloading"   # 存活进程的下载不被踢
    assert dl._one(t_dead)["status"] == "queued"         # 死进程的孤儿回收


# ─────────────────────────── A-05 ───────────────────────────
def test_a05_timeout_lease_released_by_orphan(fresh_db, monkeypatch):
    sid = db.add_pan_sub("剧X", "kw", "tv")
    sub = db.get_pan_sub(sid)
    assert sub is not None

    def slow_transfer(_sub, _apply):
        time.sleep(3.0)
        return {"ok": True, "moved": [], "moved_count": 0}

    monkeypatch.setattr(T, "run_max_seconds", lambda: 0.15)
    monkeypatch.setattr(T, "_transfer", slow_transfer)
    monkeypatch.setattr(T.notify, "send", lambda *a, **k: None)

    ret = T._run_pan(sid, True)
    assert ret is True                       # 超时分支仍报告"已获得执行权并处理"
    # 超时后主线程不应释放租约：孤儿线程仍在跑，租约应仍存在。
    # 用轮询消除跨连接 WAL 可见性抖动（写入在 claim/超时线程的连接里，读连接可能
    # 短暂读到旧快照）。孤儿 slow_transfer 睡 3.0s，窗口给到 2.0s 足以覆盖 WAL 可见延迟，
    # 又远小于孤儿退出时间，避免"可见前租约已被孤儿释放"的假阴性。
    def _rstarted():
        r = db.conn().execute(
            "SELECT run_started_at FROM pan_sub WHERE id=?", (sid,)).fetchone()
        return r["run_started_at"] if r else None
    _t0 = time.time()
    _seen = None
    while time.time() - _t0 < 2.0:           # 孤儿 slow_transfer 睡 3.0s，此窗口内租约应仍存在
        _seen = _rstarted()
        if _seen is not None:
            break
        time.sleep(0.01)
    assert _seen is not None
    # 等孤儿线程真正退出 → 由它释放租约（轮询窗口，消除负载下调度抖动）
    _dl = time.time() + 8.0
    row2 = db.conn().execute(
        "SELECT run_started_at FROM pan_sub WHERE id=?", (sid,)).fetchone()
    while time.time() < _dl:
        row2 = db.conn().execute(
            "SELECT run_started_at FROM pan_sub WHERE id=?", (sid,)).fetchone()
        if row2["run_started_at"] is None:
            break
        time.sleep(0.02)
    assert row2["run_started_at"] is None


# ─────────────────────────── A-08 ───────────────────────────
def _completion(**kw):
    base = {"complete": True, "missing": 0, "existing": 12, "expected": 12, "strm_ok": True}
    base.update(kw)
    return {"completion": base}


def test_a08_complete_but_strm_missing_backfills(monkeypatch):
    monkeypatch.setattr(T._substat, "describe", lambda sub: _completion(strm_ok=False))
    called = {}
    monkeypatch.setattr(T._strm, "trigger_and_wait",
                        lambda cat, name, timeout=45: (called.update(cat=cat, name=name) or {"ok": True, "delta": 12}))
    r = T._apply_best({"name": "剧X", "category": "tv"})
    assert r["ok"] is True and r.get("strm_backfilled") is True
    assert r["via"] == "strm_backfill"
    assert called == {"cat": "tv", "name": "剧X"}


def test_a08_complete_and_strm_ok_skips(monkeypatch):
    monkeypatch.setattr(T._substat, "describe", lambda sub: _completion(strm_ok=True))
    r = T._apply_best({"name": "剧X", "category": "tv"})
    assert r["ok"] is True and r.get("up_to_date") is True and r["via"] == "skip"


def test_a08_strm_backfill_failed_reports_not_ok(monkeypatch):
    monkeypatch.setattr(T._substat, "describe", lambda sub: _completion(strm_ok=False))
    monkeypatch.setattr(T._strm, "trigger_and_wait",
                        lambda cat, name, timeout=45: {"ok": False, "error": "no growth"})
    r = T._apply_best({"name": "剧X", "category": "tv"})
    assert r["ok"] is False and r.get("strm_missing") is True
    assert r["strm_failed"] == ["no growth"]


# ─────────────────────────── A-09 ───────────────────────────
def test_a09_cleanup_only_interrupts_dead_owner_jobs(fresh_db):
    sid_alive = db.add_pan_sub("alive", "k1", "tv")
    sid_dead = db.add_pan_sub("dead", "k2", "tv")
    owner_alive = db.current_owner()
    db.claim_pan_sub_run(sid_alive, owner_alive, 7200)      # 存活租约
    with db._lock, db.connx() as c:
        c.execute("UPDATE pan_sub SET run_started_at=?, run_owner=? WHERE id=?",
                  (time.time(), "pid:99999999:0", sid_dead))  # 死进程租约
    j_alive = db.add_job("pan_run", "alive", "running", "x", sid=sid_alive)
    j_dead = db.add_job("pan_run", "dead", "running", "x", sid=sid_dead)
    # R3-P0-4：死租约的任务需显式标为「上次进程遗留」（ts 早于本进程启动），否则会被视为本进程 job 保留
    with db._lock, db.connx() as c:
        c.execute("UPDATE job SET ts=? WHERE id=?", ("2000-01-01 00:00:00", int(j_dead)))
    db.cleanup_orphan_runs()
    assert db.get_job(j_alive)["status"] == "running"        # 存活进程的任务不误杀
    assert db.get_job(j_dead)["status"] == "interrupted"     # 死进程遗留任务中断


# ─────────────────────────── A-13 ───────────────────────────
def test_a13_copy_result_ok_false_on_strm_fail():
    r = T._copy_result(["01.mp4"], [], "/t", ["ERR"], "迅雷源复制")
    assert r["ok"] is False and r["strm_failed"] == ["ERR"]
    r2 = T._copy_result(["01.mp4"], [], "/t", [], "迅雷源复制")
    assert r2["ok"] is True
