# -*- coding: utf-8 -*-
"""VPS qBittorrent 磁力下载链路单测。"""
import json

import pytest

from services import qbt_vps


def _no_job(*a, **k):
    return None


def _qbt_cfg(monkeypatch):
    """R2：外连凭据默认已置空（安全默认），需要走 qbt 链路的用例显式给出配置。"""
    from core import config
    monkeypatch.setitem(config.ENV, "QBT_VPS_SSH_HOST", "1.2.3.4")
    monkeypatch.setitem(config.ENV, "QBT_VPS_SSH_USER", "root")
    monkeypatch.setitem(config.ENV, "QBT_VPS_SSH_KEY", "/k/id_rsa")


def test_disabled_returns_fallback(monkeypatch):
    monkeypatch.setattr(qbt_vps, "enabled", lambda: False)
    monkeypatch.setattr(qbt_vps, "_fail",
                        lambda jid, msg, detail=None, fallback=True: {
                            "ok": False, "error": msg, "fallback": fallback})
    r = qbt_vps.run_job(1, "magnet:?xt=urn:btih:a", "a", "电影")
    assert r["ok"] is False and r.get("fallback") is True


def test_dry_run_short_circuits(monkeypatch):
    monkeypatch.setattr(qbt_vps, "_run_worker",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("dry_run 不应连 VPS")))
    r = qbt_vps.run_job(2, "magnet:?xt=urn:btih:b", "b", "电影", dry_run=True)
    assert r["ok"] is True and r["dry_run"] is True


def test_ssh_args_include_key_and_port(monkeypatch):
    monkeypatch.setattr(qbt_vps, "_g", lambda k, d="": {
        "QBT_VPS_SSH_HOST": "1.2.3.4", "QBT_VPS_SSH_PORT": "10022",
        "QBT_VPS_SSH_USER": "root", "QBT_VPS_SSH_KEY": "/k/id_rsa"}.get(k, d))
    a = qbt_vps._ssh_args()
    assert a[0] == "ssh"
    assert "-p" in a and "10022" in a
    assert "-i" in a and "/k/id_rsa" in a
    assert a[-1] == "root@1.2.3.4"
    # D3-P2：默认 accept-new（首次自动记录），不再无条件 StrictHostKeyChecking=no + /dev/null
    assert "StrictHostKeyChecking=accept-new" in a
    assert "UserKnownHostsFile=/dev/null" not in a


def test_ssh_args_strict_mode(monkeypatch):
    monkeypatch.setattr(qbt_vps, "_g", lambda k, d="": {
        "QBT_VPS_SSH_HOST": "1.2.3.4", "QBT_VPS_SSH_PORT": "10022",
        "QBT_VPS_SSH_USER": "root", "QBT_VPS_SSH_KEY": "/k/id_rsa",
        "QBT_VPS_SSH_STRICT": "1"}.get(k, d))
    a = qbt_vps._ssh_args()
    assert "StrictHostKeyChecking=yes" in a


def test_worker_cmd_quotes_and_passes_options(monkeypatch):
    # A-08：qbt 密码不进本地进程 argv；命令经 stdin 脚本送入，密码经环境变量承接。
    monkeypatch.setattr(qbt_vps, "_ssh_args", lambda: ["ssh", "root@h"])
    monkeypatch.setattr(qbt_vps, "_g", lambda k, d="": {
        "QBT_VPS_WORKER": "/opt/qbt/qbt_job.py",
        "QBT_VPS_QBT_URL": "http://127.0.0.1:8091",
        "QBT_VPS_QBT_USER": "admin",
        "QBT_VPS_QBT_PASS": "p@ss w0rd",
        "QBT_VPS_TIMEOUT": "600", "QBT_VPS_STALL": "120", "QBT_VPS_POLL": "5"}.get(k, d))
    script = qbt_vps._worker_remote_script(7, "magnet:?xt=urn:btih:x&dn=A B", "名称",
                                           "EMBY/_subhub_qbt/7")
    # 密码以环境变量形式承接，引用方式出现，绝不作为明文参数值暴露在 argv
    assert "export QBT_VPS_QBT_PASS=" in script
    assert '"$QBT_VPS_QBT_PASS"' in script
    assert "qbt_job.py" in script
    assert "--job-id 7" in script
    assert "--staging EMBY/_subhub_qbt/7" in script
    assert "--timeout 600" in script and "--stall 120" in script
    assert "magnet:?xt=urn:btih:x&dn=A B" in script


def test_progress_message_formats_phases():
    dl = qbt_vps._progress_message({"phase": "download", "percent": 42,
                                    "downloaded": 1048576, "size": 2097152,
                                    "speed_bps": 1048576})
    assert "42" in dl and "1.0MB" in dl
    up = qbt_vps._progress_message({"phase": "upload", "file": "a.mp4",
                                    "uploaded": 1024, "total": 2048, "rate": "10MiB/s"})
    assert "a.mp4" in up and "10MiB/s" in up
    assert "提交" in qbt_vps._progress_message({"phase": "submit"})


def test_move_staging_single_dir_moves_folder(monkeypatch):
    calls = {}
    monkeypatch.setattr(qbt_vps.categories, "CATEGORIES", ["电影"])
    monkeypatch.setattr(qbt_vps.categories, "rel", lambda c: "电影/华语电影")
    def _efp(pid, path):
        calls["path"] = path
        return 999
    monkeypatch.setattr(qbt_vps.pan123, "ensure_folder_path", _efp)
    monkeypatch.setattr(qbt_vps.pan123, "_list_dir",
                        lambda fid: [{"FileId": 11, "Type": 1, "FileName": "Show (2025)"}])
    def _mv(ids, parent):
        calls["move"] = (ids, parent)
        return True
    monkeypatch.setattr(qbt_vps.pan123, "move_files", _mv)
    name = qbt_vps._move_staging(123, "电影", "ignored")
    assert calls["path"] == "EMBY/电影/华语电影"
    assert calls["move"] == ([11], 999)
    assert name == "Show (2025)"


def test_move_staging_multi_files_creates_folder(monkeypatch):
    calls = {}
    monkeypatch.setattr(qbt_vps.categories, "CATEGORIES", ["电影"])
    monkeypatch.setattr(qbt_vps.categories, "rel", lambda c: "电影")
    monkeypatch.setattr(qbt_vps.pan123, "ensure_folder_path", lambda pid, path: 900)
    def _ef(parent, nm):
        calls["folder"] = (parent, nm)
        return 901
    monkeypatch.setattr(qbt_vps.pan123, "ensure_folder", _ef)
    monkeypatch.setattr(qbt_vps.pan123, "_list_dir", lambda fid: [
        {"FileId": 21, "Type": 0, "FileName": "a.mp4"},
        {"FileId": 22, "Type": 0, "FileName": "b.mp4"}])
    def _mv2(ids, parent):
        calls["move"] = (ids, parent)
        return True
    monkeypatch.setattr(qbt_vps.pan123, "move_files", _mv2)
    name = qbt_vps._move_staging(123, "电影", "My Show")
    assert calls["folder"] == (900, "My Show")
    assert calls["move"] == ([21, 22], 901)
    assert name == "My Show"


def test_move_staging_rejects_unknown_category(monkeypatch):
    monkeypatch.setattr(qbt_vps.categories, "CATEGORIES", ["电影"])
    with pytest.raises(RuntimeError):
        qbt_vps._move_staging(1, "不存在的分类", "x")


def test_run_worker_parses_progress_and_result(monkeypatch):
    _qbt_cfg(monkeypatch)
    lines = [
        "PROGRESS " + json.dumps({"phase": "download", "percent": 10}),
        "some log line",
        "RESULT " + json.dumps({"ok": True, "staging_id": 55, "files": [{"name": "a.mp4"}]}),
    ]

    class _P:
        def __init__(self, *a, **k):
            self.stdout = iter(lines)
            self.returncode = 0

        def wait(self, timeout=None):
            return 0

        def terminate(self):
            pass

        def kill(self):
            pass

    monkeypatch.setattr(qbt_vps.subprocess, "Popen", lambda *a, **k: _P())
    monkeypatch.setattr(qbt_vps, "_update", lambda *a, **k: None)
    res, stopped = qbt_vps._run_worker(1, "magnet:?x", "n", "EMBY/_s/1")
    assert stopped is False
    assert res["ok"] is True and res["staging_id"] == 55
    assert "some log line" in res["detail"]["tail"]


def test_run_worker_missing_result_is_failure(monkeypatch):
    _qbt_cfg(monkeypatch)
    class _P:
        def __init__(self, *a, **k):
            self.stdout = iter(["boom"])
            self.returncode = 3

        def wait(self, timeout=None):
            return 3

        def terminate(self):
            pass

        def kill(self):
            pass

    monkeypatch.setattr(qbt_vps.subprocess, "Popen", lambda *a, **k: _P())
    monkeypatch.setattr(qbt_vps, "_update", lambda *a, **k: None)
    res, stopped = qbt_vps._run_worker(1, "magnet:?x", "n", "EMBY/_s/1")
    assert res["ok"] is False and "未返回结果" in res["error"]


def test_run_job_full_success(monkeypatch):
    _qbt_cfg(monkeypatch)
    monkeypatch.setattr(qbt_vps, "enabled", lambda: True)
    monkeypatch.setattr(qbt_vps, "_update", _no_job)
    monkeypatch.setattr(qbt_vps, "_run_worker", lambda *a, **k: (
        {"ok": True, "staging_id": 77, "files": [{"name": "Movie.mkv"}]}, False))
    monkeypatch.setattr(qbt_vps, "_move_staging", lambda sid, cat, nm: "Movie")
    monkeypatch.setattr(qbt_vps.normalize, "reorganize_show",
                        lambda cat, nm, recorder=None: {"ok": True})
    monkeypatch.setattr(qbt_vps.strm, "trigger_and_wait",
                        lambda cat, nm, timeout=60: {"ok": True})
    trashed = {}
    monkeypatch.setattr(qbt_vps.pan123, "trash_item", lambda it: trashed.setdefault("id", it["FileId"]))
    r = qbt_vps.run_job(5, "magnet:?xt=urn:btih:z", "Movie", "电影")
    assert r["ok"] is True
    assert r["target"].endswith("/Movie")
    assert trashed["id"] == 77


def test_run_job_normalize_failure_reports_stage(monkeypatch):
    _qbt_cfg(monkeypatch)
    monkeypatch.setattr(qbt_vps, "enabled", lambda: True)
    monkeypatch.setattr(qbt_vps, "_update", _no_job)
    monkeypatch.setattr(qbt_vps, "_run_worker", lambda *a, **k: (
        {"ok": True, "staging_id": 78, "files": []}, False))
    monkeypatch.setattr(qbt_vps, "_move_staging", lambda sid, cat, nm: "Movie")
    monkeypatch.setattr(qbt_vps.normalize, "reorganize_show", lambda cat, nm, recorder=None: {"ok": False})
    monkeypatch.setattr(qbt_vps.strm, "trigger_and_wait", lambda cat, nm, timeout=60: {"ok": True})
    monkeypatch.setattr(qbt_vps.pan123, "trash_item", lambda it: None)
    r = qbt_vps.run_job(6, "magnet:?xt=urn:btih:z", "Movie", "电影")
    assert r["ok"] is False and r["stage"] == "normalize"


def test_run_job_worker_failure_sets_fallback(monkeypatch):
    _qbt_cfg(monkeypatch)
    monkeypatch.setattr(qbt_vps, "enabled", lambda: True)
    monkeypatch.setattr(qbt_vps, "_update", _no_job)
    monkeypatch.setattr(qbt_vps, "_fail",
                        lambda jid, msg, detail=None, fallback=True: {
                            "ok": False, "error": msg, "fallback": fallback})
    monkeypatch.setattr(qbt_vps, "_run_worker", lambda *a, **k: (
        {"ok": False, "error": "无种子"}, False))
    r = qbt_vps.run_job(7, "magnet:?xt=urn:btih:z", "x", "电影")
    assert r["ok"] is False and r["fallback"] is True and "无种子" in r["error"]


def test_run_job_stopped_when_cancelled(monkeypatch):
    _qbt_cfg(monkeypatch)
    monkeypatch.setattr(qbt_vps, "enabled", lambda: True)
    monkeypatch.setattr(qbt_vps, "_update", _no_job)
    monkeypatch.setattr(qbt_vps, "_run_worker", lambda *a, **k: (
        {"ok": False, "stopped": True}, True))
    r = qbt_vps.run_job(8, "magnet:?xt=urn:btih:z", "x", "电影")
    assert r["ok"] is False and r["stopped"] is True


def test_fmt_scales_units():
    assert qbt_vps._fmt(512) == "512B"
    assert qbt_vps._fmt(2048) == "2.0KB"
    assert qbt_vps._fmt(1048576) == "1.0MB"
    assert qbt_vps._fmt("bad") == "0"


def test_safe_name_strips_path_chars():
    assert qbt_vps._safe_name('a/b\\c:d*e?f"g<h>i|j') == "a_b_c_d_e_f_g_h_i_j"
    assert qbt_vps._safe_name("  ") == "qbt_download"
