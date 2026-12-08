"""v2.23.1 Phase7 运行链路缺口修复（D-04/05/06/09/13/22/23）单测。"""
import types

import pytest

from core import db
from services import qbt_vps, cd2_offline, magnet_download, xunlei_local, strm
import api.xunlei as xunlei_api


# ---------------- D-04 停止语义 ----------------
def test_launch_writes_stopped_status(fresh_db, monkeypatch):
    class _SyncPool:
        def submit(self, fn):
            fn()
    monkeypatch.setattr(xunlei_api, "_pool", lambda: _SyncPool())
    jid, reused = xunlei_api._launch("xunlei_local", "t", None,
                                     lambda j, ev: {"ok": False, "stopped": True, "msg": "已停止"})
    assert reused is False
    row = db.get_job(jid)
    assert row["status"] == "stopped"


def test_launch_fail_stays_fail(fresh_db, monkeypatch):
    class _SyncPool:
        def submit(self, fn):
            fn()
    monkeypatch.setattr(xunlei_api, "_pool", lambda: _SyncPool())
    jid, _ = xunlei_api._launch("xunlei_local", "t", None,
                                lambda j, ev: {"ok": False, "error": "boom"})
    assert db.get_job(jid)["status"] == "fail"


def test_xunlei_local_cancel_returns_stopped(monkeypatch, tmp_path):
    monkeypatch.setattr(xunlei_local, "_spool", lambda: str(tmp_path))
    monkeypatch.setattr(xunlei_local, "ensure_spool", lambda: None)
    monkeypatch.setattr(xunlei_local, "_all_files", lambda sp: [])
    monkeypatch.setattr(xunlei_local, "cleanup_spool_ttl", lambda *a, **k: 0)
    monkeypatch.setattr(xunlei_local, "_release_claims", lambda jid: None)
    monkeypatch.setattr(db, "update_job", lambda *a, **k: None)
    r = xunlei_local.run_job(1, "http://x", "n", "电影", cancel=lambda: True)
    assert r.get("stopped") is True and r.get("ok") is False


# ---------------- D-05 移动失败不重下 ----------------
def test_qbt_move_fail_no_fallback(monkeypatch, fresh_db):
    monkeypatch.setattr(qbt_vps, "enabled", lambda: True)
    # R2：SSH 凭据默认已置空，这里显式给出配置（否则会在配置阶段就失败）。
    monkeypatch.setattr(qbt_vps, "_g", lambda k, d="": {
        "QBT_VPS_SSH_HOST": "host", "QBT_VPS_SSH_USER": "root",
        "QBT_VPS_SSH_KEY": "/k/id_rsa"}.get(k, d))
    monkeypatch.setattr(qbt_vps, "_run_worker",
                        lambda *a, **k: ({"ok": True, "staging_id": 9,
                                          "files": [{"name": "a.mkv"}]}, False))
    def _boom(*a, **k):
        raise RuntimeError("move failed")
    monkeypatch.setattr(qbt_vps, "_move_staging", _boom)
    monkeypatch.setattr(qbt_vps, "_update", lambda *a, **k: None)
    r = qbt_vps.run_job(1, "http://x", "n", "电影")
    assert r["ok"] is False and r.get("fallback") is False


def test_magnet_download_only_falls_back_on_download(monkeypatch, fresh_db):
    monkeypatch.setattr(magnet_download, "_on", lambda k, d="0": False)  # 关本机迅雷
    monkeypatch.setattr(magnet_download.qbt_vps, "enabled", lambda: True)
    monkeypatch.setattr(magnet_download.qbt_vps, "run_job",
                        lambda *a, **k: {"ok": False, "fallback": False, "error": "move"})
    called = {"cd2": 0}
    monkeypatch.setattr(magnet_download.cd2_offline, "run_job",
                        lambda *a, **k: called.__setitem__("cd2", called["cd2"] + 1) or {"ok": True})
    monkeypatch.setattr(db, "update_job", lambda *a, **k: None)
    monkeypatch.setattr(db, "set_job_remote", lambda *a, **k: None)
    r = magnet_download.run_job(1, "http://x", "n", "电影")
    assert called["cd2"] == 0 and r.get("fallback") is False


# ---------------- D-06 staging 清理 ----------------
def test_cleanup_staging_ttl_keeps_active(monkeypatch):
    monkeypatch.setattr(qbt_vps, "pan123", types.SimpleNamespace(
        ensure_folder_path=lambda *a, **k: 1,
        _list_dir=lambda fid: [
            {"Type": 1, "FileName": "5", "FileId": 50},   # active running -> keep
            {"Type": 1, "FileName": "9", "FileId": 90},   # orphan -> trash
            {"Type": 0, "FileName": "f.mkv", "FileId": 1},  # file -> ignore
        ]))
    monkeypatch.setattr(qbt_vps.db, "list_jobs",
                        lambda *a, **k: [{"id": 5, "status": "running", "ts": 0}])
    trashed = []
    monkeypatch.setattr(qbt_vps, "_trash_staging", lambda fid: trashed.append(fid) or True)
    n = qbt_vps.cleanup_staging_ttl()
    assert n == 1 and trashed == [90]


# ---------------- D-09 strm 可配置超时 / partial ----------------
def test_strm_timeout_configurable_and_partial(monkeypatch):
    seen = {}

    def _g(k, d=""):
        seen[k] = d
        return "300" if k == "STRM_WAIT_TIMEOUT" else d
    monkeypatch.setattr(strm.config, "g", _g)
    monkeypatch.setattr(strm, "_strm_count_for", lambda c, n: 0)
    monkeypatch.setattr(strm, "trigger", lambda c, n: {"ok": 1})
    # 假时间：每次 time() 前进 400s，秒过 deadline，避免真实等待
    clock = {"t": 0.0}

    def _time():
        clock["t"] += 400
        return clock["t"]
    monkeypatch.setattr(strm, "time", types.SimpleNamespace(time=_time, sleep=lambda s: None))
    r = strm.trigger_and_wait("电影", "x")
    assert "STRM_WAIT_TIMEOUT" in seen
    assert r["ok"] is False and r.get("partial") is True and r.get("retry") == "strm"


# ---------------- D-13 配置异常兜底 ----------------
def test_run_worker_script_error_fallback(monkeypatch):
    def _boom(*a, **k):
        raise RuntimeError("bad cfg")
    monkeypatch.setattr(qbt_vps, "_worker_remote_script", _boom)
    res, stopped = qbt_vps._run_worker(1, "u", "n", "st")
    assert res["ok"] is False and res.get("fallback") is True and stopped is False


def test_qbt_missing_ssh_host_readable(monkeypatch, fresh_db):
    monkeypatch.setattr(qbt_vps, "enabled", lambda: True)
    monkeypatch.setattr(qbt_vps, "_g", lambda k, d="": "" if k == "QBT_VPS_SSH_HOST" else d)
    r = qbt_vps.run_job(1, "http://x", "n", "电影")
    assert r["ok"] is False and r.get("fallback") is True and "QBT_VPS_SSH_HOST" in r["error"]


# ---------------- D-22 CD2 slot 保留 ----------------
def test_cd2_offline_fail_keeps_slot(monkeypatch, fresh_db):
    monkeypatch.setattr(cd2_offline.cd2x, "new_slot", lambda: "/slot/job_1")
    monkeypatch.setattr(cd2_offline.cd2, "add_offline", lambda url, slot: {"success": False, "error": "boom"})
    cleaned = []
    monkeypatch.setattr(cd2_offline.cd2x, "cleanup", lambda slot: cleaned.append(slot))
    monkeypatch.setattr(db, "update_job", lambda *a, **k: None)
    r = cd2_offline.run_job(1, "magnet:x", "n", "电影")
    assert r["ok"] is False
    assert cleaned == []  # 失败保留 slot，不清理


# ---------------- D-23 spool 清理 ----------------
def test_cleanup_spool_ttl_always_callable(monkeypatch, tmp_path):
    monkeypatch.setattr(xunlei_local, "_spool", lambda: str(tmp_path))
    monkeypatch.setattr(xunlei_local, "_all_files", lambda sp: [])
    assert xunlei_local.cleanup_spool_ttl() == 0


def test_status_exposes_spool_cleanable(monkeypatch, tmp_path):
    monkeypatch.setattr(xunlei_local, "info", lambda: {"user": {}, "target": "", "task_daily_limit": {}})
    monkeypatch.setattr(xunlei_local, "device_config", lambda: {})
    monkeypatch.setattr(xunlei_local, "list_tasks", lambda n: [])
    monkeypatch.setattr(xunlei_local, "_spool", lambda: str(tmp_path))
    monkeypatch.setattr(xunlei_local, "_all_files", lambda sp: [])
    monkeypatch.setattr(xunlei_local, "_spool_cleanable_count", lambda *a, **k: 7)
    st = xunlei_local.status()
    assert st.get("spool_cleanable") == 7 and "spool_ttl_hours" in st
