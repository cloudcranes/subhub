# -*- coding: utf-8 -*-
"""死磁力兜底：NAS 本机迅雷服务（xunlei_local）的 API 解析、额度识别与下载流转。"""
import json
import os

import pytest

from core import config, db
from services import qbt_local, xunlei_local

MAGNET = "magnet:?xt=urn:btih:" + "a" * 40 + "&dn=Show.S01E01.1080p.mkv"
PLAN = {"show": "Show", "year": "2025", "season": 1, "episode": 1,
        "quality": "1080p", "ext": "mkv", "target_name": "Show.S01E01.mkv"}


def _env(monkeypatch, tmp_path, **over):
    spool = tmp_path / "spool"
    tr = tmp_path / "transfer"
    spool.mkdir(exist_ok=True)
    tr.mkdir(exist_ok=True)
    vals = {
        "XUNLEI_LOCAL_ENABLED": "1",
        "XUNLEI_LOCAL_BASE": "http://127.0.0.1:2345/webman/3rdparty/pan-xunlei-com/index.cgi",
        "XUNLEI_LOCAL_SPOOL": str(spool),
        "QBT_LOCAL_TRANSFER_DIR": str(tr),
        "XUNLEI_LOCAL_POLL": "1",
        "XUNLEI_LOCAL_TIMEOUT": "600",
        "XUNLEI_LOCAL_STALL": "600",
        "XUNLEI_LOCAL_META_TIMEOUT": "60",
    }
    vals.update(over)
    for k, v in vals.items():
        monkeypatch.setitem(config.ENV, k, v)
    return spool, tr


def _row(jid):
    j = db.get_job(jid) or {}
    d = j.get("detail")
    if isinstance(d, str):
        try:
            d = json.loads(d or "{}")
        except Exception:
            d = {}
    return j, (d or {})


# ---------------------------------------------------------------- 配置/工具
def test_enabled_flag(monkeypatch):
    monkeypatch.setitem(config.ENV, "XUNLEI_LOCAL_ENABLED", "0")
    assert xunlei_local.enabled() is False
    monkeypatch.setitem(config.ENV, "XUNLEI_LOCAL_ENABLED", "1")
    assert xunlei_local.enabled() is True


def test_task_name_and_guess_name():
    assert xunlei_local._task_name("Show/S01E01:1080p", MAGNET) == "Show S01E01 1080p"
    assert xunlei_local._task_name("", MAGNET) == "Show.S01E01.1080p.mkv"
    assert xunlei_local._task_name("", "https://example.com/a/b.mkv") == "b.mkv"
    assert xunlei_local._task_name("", "magnet:?xt=urn:btih:abc") == "xunlei_download"


def test_submit_error_and_quota_detection():
    assert xunlei_local._submit_error({"HttpStatus": 0, "task": {"id": "t"}}) == ""
    e = xunlei_local._submit_error({"error": "denied", "error_description": "forbidden"})
    assert e == "forbidden"
    e2 = xunlei_local._submit_error({"HttpStatus": 500, "message": "boom"})
    assert e2 == "boom"
    assert xunlei_local._is_quota_msg("今日3个免费下载任务数已用完，开通会员不限次数") is True
    assert xunlei_local._is_quota_msg("quota exceeded") is True
    assert xunlei_local._is_quota_msg("磁力链接格式错误") is False


def test_task_real_path_and_files(tmp_path):
    spool = tmp_path / "spool"
    d = spool / "任务A"
    d.mkdir(parents=True)
    (d / "Show.S01E01.mkv").write_bytes(b"video")
    (d / "poster.jpg").write_bytes(b"img")
    (d / "x.xlinfo").write_bytes(b"sidecar")
    task = {"params": {"real_path": "/downloads/任务A"}}
    p = xunlei_local._task_real_path(str(spool), task)
    assert os.path.realpath(p) == os.path.realpath(str(d))
    files = xunlei_local._task_files(str(spool), task, set(), 0)
    names = sorted(os.path.basename(x) for x in files)
    assert names == ["Show.S01E01.mkv", "poster.jpg"]
    # 越界/非 /downloads 前缀一律拒绝；/downloads 根本身也拒绝（不能把整个 spool 当任务目录清掉）
    assert xunlei_local._task_real_path(str(spool), {"params": {"real_path": "/etc/passwd"}}) == ""
    assert xunlei_local._task_real_path(str(spool), {"params": {"real_path": "/downloads/../x"}}) == ""
    assert xunlei_local._task_real_path(str(spool), {"params": {"real_path": "/downloads/"}}) == ""
    assert xunlei_local._cleanup_path(str(spool), str(spool)) == 0
    assert spool.is_dir()


def test_task_real_path_supports_fnos_downloads_prefix(tmp_path):
    spool = tmp_path / "spool"
    d = spool / "Show.S01"
    d.mkdir(parents=True)
    (d / "Show.S01E01.mkv").write_bytes(b"video")
    task = {"params": {"real_path": "/var/apps/xunlei/shares/downloads/Show.S01"}}
    p = xunlei_local._task_real_path(str(spool), task)
    assert os.path.realpath(p) == os.path.realpath(str(d))
    files = xunlei_local._task_files(str(spool), task, set(), 0)
    assert [os.path.basename(x) for x in files] == ["Show.S01E01.mkv"]
    # 根路径本身/越界一律拒绝
    assert xunlei_local._task_real_path(str(spool), {"params": {"real_path": "/var/apps/xunlei/shares/downloads/"}}) == ""
    assert xunlei_local._task_real_path(str(spool), {"params": {"real_path": "/var/apps/xunlei/shares/downloads"}}) == ""
    assert xunlei_local._task_real_path(str(spool), {"params": {"real_path": "/var/apps/xunlei/shares/downloads/../x"}}) == ""
    # 前缀须整段匹配（/downloadsXYZ 不算 /downloads/）
    assert xunlei_local._task_real_path(str(spool), {"params": {"real_path": "/downloadsXYZ/a"}}) == ""


def test_phase_and_progress_parsing():
    assert xunlei_local._phase({"phase": "PHASE_TYPE_COMPLETE"}) == "done"
    assert xunlei_local._phase({"phase": "PHASE_TYPE_ERROR"}) == "fail"
    assert xunlei_local._phase({"phase": "PHASE_TYPE_RUNNING"}) == "running"
    assert xunlei_local._pct({"progress": "53%"}) == 53
    assert xunlei_local._pct({"progress": None}) == 0
    assert xunlei_local._speed({"params": {"speed": "153626"}}) == 153626
    assert xunlei_local._speed({}) == 0


# ---------------------------------------------------------------- run_job
def test_run_job_success_moves_to_transfer_and_cleans_spool(fresh_db, monkeypatch, tmp_path):
    spool, tr = _env(monkeypatch, tmp_path)
    task_dir = spool / "xunlei_task_1"
    deleted = []
    seen = {}

    def _add(url, name=""):
        seen["url"] = url
        seen["name"] = name
        task_dir.mkdir(parents=True, exist_ok=True)
        (task_dir / "Show.S01E01.1080p.mkv").write_bytes(b"video-bytes")
        (task_dir / "poster.jpg").write_bytes(b"img")
        return {"HttpStatus": 0, "task": {"id": "T1", "params": {"real_path": "/downloads/xunlei_task_1"}}}

    def _progress(tid):
        return {"id": tid, "phase": "PHASE_TYPE_COMPLETE", "progress": 100,
                "file_size": "11", "message": "完成",
                "params": {"real_path": "/downloads/xunlei_task_1"}}

    monkeypatch.setattr(xunlei_local, "add_url_task", _add)
    monkeypatch.setattr(xunlei_local, "task_progress", _progress)
    monkeypatch.setattr(xunlei_local, "delete_task", lambda tid: deleted.append(tid) or True)

    jid = fresh_db.add_job("magnet", "Show.S01E01.1080p.mkv", "queued", "任务已提交")
    r = xunlei_local.run_job(jid, MAGNET, "Show.S01E01.1080p.mkv", "欧美剧", plan=PLAN)
    assert r["ok"] is True and r["mode"] == "xunlei_local"
    assert r["labels"] == ["S01E01"]
    dest_dir = qbt_local._dest_dir(str(tr), "欧美剧", PLAN)
    dest = os.path.join(dest_dir, "Show.S01E01.mkv")
    assert os.path.isfile(dest) and open(dest, "rb").read() == b"video-bytes"
    assert r["target"] == dest
    assert deleted == ["T1"]
    assert not task_dir.exists()
    j, d = _row(jid)
    assert j.get("status") == "done"
    assert d.get("phase") == "xunlei_done"
    assert d.get("qbt_error") is None
    assert seen["url"] == MAGNET


def test_run_job_success_with_fnos_real_path(fresh_db, monkeypatch, tmp_path):
    spool, tr = _env(monkeypatch, tmp_path)
    task_dir = spool / "Show.S01.1080p"
    rp = "/var/apps/xunlei/shares/downloads/Show.S01.1080p"
    deleted = []

    def _add(url, name=""):
        task_dir.mkdir(parents=True, exist_ok=True)
        (task_dir / "Show.S01E01.1080p.mkv").write_bytes(b"video-bytes")
        return {"HttpStatus": 0, "task": {"id": "T3", "params": {"real_path": rp}}}

    def _progress(tid):
        return {"id": tid, "phase": "PHASE_TYPE_COMPLETE", "progress": 100,
                "file_size": "11", "message": "完成",
                "params": {"real_path": rp}}

    monkeypatch.setattr(xunlei_local, "add_url_task", _add)
    monkeypatch.setattr(xunlei_local, "task_progress", _progress)
    monkeypatch.setattr(xunlei_local, "delete_task", lambda tid: deleted.append(tid) or True)

    jid = fresh_db.add_job("magnet", "Show.S01E01.1080p.mkv", "queued", "任务已提交")
    r = xunlei_local.run_job(jid, MAGNET, "Show.S01E01.1080p.mkv", "欧美剧", plan=PLAN)
    assert r["ok"] is True and r["mode"] == "xunlei_local"
    assert r["labels"] == ["S01E01"]
    dest_dir = qbt_local._dest_dir(str(tr), "欧美剧", PLAN)
    dest = os.path.join(dest_dir, "Show.S01E01.mkv")
    assert os.path.isfile(dest) and open(dest, "rb").read() == b"video-bytes"
    assert deleted == ["T3"]
    assert not task_dir.exists()
    j, d = _row(jid)
    assert j.get("status") == "done" and d.get("phase") == "xunlei_done"


def test_run_job_quota_error_is_readable_and_not_infra(fresh_db, monkeypatch, tmp_path):
    _env(monkeypatch, tmp_path)
    monkeypatch.setattr(xunlei_local, "add_url_task", lambda *a, **k: {
        "error": "quota_exceeded",
        "error_description": "今日3个免费下载任务数已用完，开通会员不限次数"})
    jid = fresh_db.add_job("magnet", "x", "queued", "任务已提交")
    r = xunlei_local.run_job(jid, MAGNET, "x", "欧美剧", plan=PLAN)
    assert r["ok"] is False and r.get("quota") is True
    assert r.get("infra") is False
    assert r["detail"]["phase"] == "xunlei_quota"
    assert "额度" in r["error"] and "远程设备" in r["error"]
    j, _ = _row(jid)
    assert j.get("status") == "fail"


def test_run_job_unreachable_is_infra(fresh_db, monkeypatch, tmp_path):
    _env(monkeypatch, tmp_path)

    def _boom(*a, **k):
        raise OSError("Connection refused")

    monkeypatch.setattr(xunlei_local, "add_url_task", _boom)
    jid = fresh_db.add_job("magnet", "x", "queued", "任务已提交")
    r = xunlei_local.run_job(jid, MAGNET, "x", "欧美剧", plan=PLAN)
    assert r["ok"] is False and r.get("infra") is True
    assert r["detail"]["phase"] == "xunlei_unreachable"
    assert "无法连接 NAS 迅雷" in r["error"]


def test_run_job_cancel_before_submit(fresh_db, monkeypatch, tmp_path):
    _env(monkeypatch, tmp_path)

    def _boom(*a, **k):
        raise AssertionError("取消后不应提交任务")

    monkeypatch.setattr(xunlei_local, "add_url_task", _boom)
    jid = fresh_db.add_job("magnet", "x", "queued", "任务已提交")
    r = xunlei_local.run_job(jid, MAGNET, "x", "欧美剧", plan=PLAN, cancel=lambda: True)
    assert r["ok"] is False and r.get("stopped") is True
    j, d = _row(jid)
    assert j.get("status") == "stopped" and d.get("phase") == "xunlei_stopped"


def test_run_job_meta_timeout_marks_dead(fresh_db, monkeypatch, tmp_path):
    _env(monkeypatch, tmp_path, XUNLEI_LOCAL_META_TIMEOUT="5", XUNLEI_LOCAL_POLL="1")
    clock = [1000.0]
    monkeypatch.setattr(xunlei_local.time, "time", lambda: clock[0])

    def _sleep(s):
        clock[0] += max(1.0, float(s)) + 1.0

    monkeypatch.setattr(xunlei_local.time, "sleep", _sleep)
    deleted = []
    monkeypatch.setattr(xunlei_local, "add_url_task", lambda *a, **k: {
        "HttpStatus": 0, "task": {"id": "T2", "params": {}}})
    monkeypatch.setattr(xunlei_local, "task_progress", lambda tid: {
        "id": tid, "phase": "PHASE_TYPE_PENDING", "progress": 0,
        "message": "等待中", "params": {}})
    monkeypatch.setattr(xunlei_local, "delete_task", lambda tid: deleted.append(tid) or True)
    jid = fresh_db.add_job("magnet", "x", "queued", "任务已提交")
    r = xunlei_local.run_job(jid, MAGNET, "x", "欧美剧", plan=PLAN)
    assert r["ok"] is False and r.get("dead") is True
    assert r["detail"]["phase"] == "xunlei_meta_timeout"
    assert deleted == ["T2"]


def test_add_url_task_payload_matches_web_ui(monkeypatch):
    calls = {}

    def _call(path, method="GET", data=None, timeout=20, retry=True):
        calls.update({"path": path, "method": method, "data": data})
        return {"HttpStatus": 0, "task": {"id": "T1"}}

    monkeypatch.setattr(xunlei_local, "_call", _call)
    monkeypatch.setattr(xunlei_local, "_space", lambda: "device_id#abc")
    xunlei_local.add_url_task(MAGNET, "Show.S01E01")
    body = calls["data"]
    assert calls["path"] == "drive/v1/task" and calls["method"] == "POST"
    assert body["type"] == "user#download-url"
    assert body["space"] == "device_id#abc"
    assert body["params"]["target"] == "device_id#abc"
    assert body["params"]["url"] == MAGNET


def test_run_job_delete_task_uses_tasks_endpoint(monkeypatch):
    calls = {}

    def _call(path, method="GET", data=None, timeout=20, retry=True):
        calls.update({"path": path, "method": method, "data": data, "retry": retry})
        return {}

    monkeypatch.setattr(xunlei_local, "_call", _call)
    monkeypatch.setattr(xunlei_local, "_space", lambda: "device_id#abc")
    assert xunlei_local.delete_task("T9") is True
    assert calls["method"] == "DELETE"
    assert calls["path"].startswith("drive/v1/tasks?")
    assert "task_ids=T9" in calls["path"] and "space=device_id%23abc" in calls["path"]
