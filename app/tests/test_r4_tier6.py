# -*- coding: utf-8 -*-
"""R4 第六梯队（剩余 P1）回归测试。

覆盖 audit-20261213：
- R4-C-04 downloader 收尾把已取消任务复活成 done（done 写入未限定 status）。
- R4-C-07 超时后孤儿线程仍存活但已超 2×上限，_ORPHAN 被按时间强制清除 → 同订阅双跑。
- R4-C-09 停止请求落在收尾窗口被 clear_cancel 静默吞掉（无返回值、无日志）。
- R4-C-11 status="skipped"/"cancelled" 不在状态机映射与终态集合内。
- R4-F P1-12 PAN_TRANSFER_SOURCES 默认值两处口径相反（下载侧默认放开已废弃的 xunlei）。
"""
import os
import sys
import threading
import time

import pytest

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)


# ── R4-C-11：状态机补齐 skipped / cancelled ───────────────────────────────
def test_status_machine_maps_cancelled_and_skipped():
    from core import db
    assert db._STAGE_BY_STATUS["skipped"] == "skipped"
    assert db._STAGE_BY_STATUS["cancelled"] == "skipped"
    assert "skipped" in db._TERMINAL_STATUSES
    assert "cancelled" in db._TERMINAL_STATUSES
    assert "skipped" in db._TERMINAL_STAGES


def test_set_job_stage_refuses_to_revive_skipped_job(fresh_db):
    from core import db
    jid = db.add_job("magnet", "某剧", "skipped", "已取消")
    db.set_job_stage(jid, "organizing")       # 迟到 worker 想把它拉回中间态
    row = db.get_job(jid)
    assert row["status"] == "skipped"
    assert row["stage"] == "skipped"


def test_update_job_cancelled_maps_stage_to_skipped(fresh_db):
    from core import db
    jid = db.add_job("magnet", "某剧", "running", "下载中")
    db.update_job(jid, "cancelled", "用户取消")
    row = db.get_job(jid)
    assert row["status"] == "cancelled"
    assert row["stage"] == "skipped"


# ── R4-C-04：done 写入限定 downloading ───────────────────────────────────
def test_downloader_has_conditional_done_write():
    src = open(os.path.join(APP_DIR, "services", "downloader.py"), encoding="utf-8").read()
    assert "def _set_if_downloading" in src
    assert "WHERE id=? AND status='downloading'" in src
    assert "_set_if_downloading(tid, status=\"done\"" in src
    assert "downloader.done_skipped" in src


def test_set_if_downloading_only_updates_downloading_rows(fresh_db):
    from services import downloader as dl
    from core import db
    with db.connx() as c:
        c.execute("INSERT INTO download_task(created,updated,file_name,status,run_owner) "
                  "VALUES(?,?,?,?,?)", (db.now(), db.now(), "a.mkv", "downloading", "o1"))
        c.execute("INSERT INTO download_task(created,updated,file_name,status,run_owner) "
                  "VALUES(?,?,?,?,?)", (db.now(), db.now(), "b.mkv", "cancelled", "o1"))
    with db.connx() as c:
        ids = [r["id"] for r in c.execute("SELECT id FROM download_task ORDER BY id").fetchall()]
    dl_id, cancelled_id = ids[0], ids[1]
    assert dl._set_if_downloading(dl_id, status="done", msg="完成") == 1
    # 已取消的任务：done 写入必须 0 行（不复活）
    assert dl._set_if_downloading(cancelled_id, status="done", msg="完成") == 0
    with db.connx() as c:
        rows = {r["id"]: r["status"] for r in c.execute("SELECT id,status FROM download_task").fetchall()}
    assert rows[dl_id] == "done"
    assert rows[cancelled_id] == "cancelled"


# ── R4-C-07：孤儿线程存活时不再按时间强制清标记 ──────────────────────────
class _FakeThread(object):
    def __init__(self, alive):
        self._alive = alive

    def is_alive(self):
        return self._alive


def _run_pan_with_orphan(monkeypatch, alive, age_seconds):
    from services import transfer as tf
    sid = 987654
    lk = threading.Lock()
    monkeypatch.setattr(tf.db, "get_pan_sub", lambda s: {"id": s, "name": "测试剧", "season": 0})
    monkeypatch.setattr(tf, "_sub_lock", lambda k: lk)
    monkeypatch.setattr(tf, "run_max_seconds", lambda: 60)
    monkeypatch.setattr(tf, "_episodes", None, raising=False)
    monkeypatch.setattr(tf, "_cooldown_left", lambda s: 0)
    captured = {}
    monkeypatch.setattr(tf, "_fail_prebuilt_job",
                        lambda job_id, msg: captured.update({"job_id": job_id, "msg": msg}))
    with tf._ORPHAN_LOCK:
        tf._ORPHAN[sid] = time.time() - age_seconds
        tf._ORPHAN_THREAD[sid] = _FakeThread(alive)
        tf._LEASE_KEEP[sid] = True
    try:
        ok = tf._run_pan(sid, apply=False, job_id=7)
    finally:
        with tf._ORPHAN_LOCK:
            tf._ORPHAN.pop(sid, None)
            tf._ORPHAN_THREAD.pop(sid, None)
            tf._LEASE_KEEP.pop(sid, None)
    return ok, captured


def test_orphan_alive_blocks_new_run(monkeypatch):
    """线程仍存活 + 已超 2×上限：必须让出本次运行，且不清 _ORPHAN（防双跑）。"""
    from services import transfer as tf
    ok, captured = _run_pan_with_orphan(monkeypatch, alive=True, age_seconds=99999)
    assert ok is False
    assert captured.get("job_id") == 7
    assert "孤儿线程仍在执行" in captured.get("msg", "")
    # 标记在调用期间不能被清掉：直接复查源码语义（调用结束已由 fixture 清理）
    src = open(os.path.join(APP_DIR, "services", "transfer.py"), encoding="utf-8").read()
    assert "(_oth is None and _expired)" in src
    assert "transfer.orphan_alive" in src
    assert tf is not None


def test_orphan_source_does_not_force_clear_alive_thread():
    src = open(os.path.join(APP_DIR, "services", "transfer.py"), encoding="utf-8").read()
    assert "if _dead or (_oth is None and _expired):" in src
    assert "elif _expired:" in src
    assert "_orphan_alive = True" in src


# ── R4-C-09：clear_cancel 返回是否丢弃了停止请求 ─────────────────────────
def test_clear_cancel_reports_pending_request():
    from services import transfer as tf
    sid = 4242
    tf.request_cancel(sid)
    assert tf.clear_cancel(sid) is True     # 取消位被置位 → 收尾丢弃了它
    assert tf.clear_cancel(sid) is False    # 再次清理：没有待处理请求


def test_clear_cancel_job_reports_pending_request():
    from services import transfer as tf
    jid = 5150
    tf.request_cancel_job(jid)
    assert tf.clear_cancel_job(jid) is True
    assert tf.clear_cancel_job(jid) is False


def test_clear_cancel_logs_when_swallowing():
    src = open(os.path.join(APP_DIR, "services", "transfer.py"), encoding="utf-8").read()
    assert "transfer.cancel_late" in src
    assert "收尾时丢弃了一个未处理的停止请求" in src
    # 收尾方必须留痕（notif），不能只留日志
    assert "停止请求到达时任务已在收尾" in src
    assert "停止请求到达时转存已在收尾" in src


# ── R4-F P1-12：下载侧白名单默认口径对齐 ────────────────────────────────
def test_download_source_default_excludes_xunlei(monkeypatch):
    from api import downloads as dl
    from core import config
    monkeypatch.setitem(config.ENV, "PAN_TRANSFER_SOURCES", "")
    monkeypatch.delenv("PAN_TRANSFER_SOURCES", raising=False)
    assert dl._download_source_allowed("123") is True
    assert dl._download_source_allowed("xunlei") is False


def test_download_source_respects_explicit_whitelist(monkeypatch):
    from api import downloads as dl
    from core import config
    monkeypatch.setitem(config.ENV, "PAN_TRANSFER_SOURCES", "123,xunlei")
    assert dl._download_source_allowed("xunlei") is True
    monkeypatch.setitem(config.ENV, "PAN_TRANSFER_SOURCES", "quark")
    assert dl._download_source_allowed("123") is False
    assert dl._download_source_allowed("quark") is True


def test_download_source_matches_transfer_side_default(monkeypatch):
    """两侧默认必须一致：.env 缺该键时，转存侧与下载侧都只放行 123。"""
    from api import downloads as dl
    from core import config
    from services import transfer as tf
    monkeypatch.setitem(config.ENV, "PAN_TRANSFER_SOURCES", "")
    monkeypatch.delenv("PAN_TRANSFER_SOURCES", raising=False)
    assert tf._transfer_sources() == ["123"]
    assert dl._download_source_allowed("xunlei") is False
