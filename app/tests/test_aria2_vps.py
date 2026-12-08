# -*- coding: utf-8 -*-
"""v2.27.0：VPS aria2-pro 磁力链路单测（部署/payload/stage/成功/失败/超时/分派）。"""
import json
import os
import time

import pytest

from core import config
from services import aria2_vps, magnet_download

TOKEN = "tok-abc123"


def _cfg(monkeypatch, **kw):
    base = {"ARIA2_VPS_SSH_HOST": "1.2.3.4", "ARIA2_VPS_SSH_PORT": "10022",
            "ARIA2_VPS_SSH_USER": "root", "ARIA2_VPS_SSH_KEY": "/k/id_rsa",
            "ARIA2_VPS_WORKER": "/opt/aria2/aria2_job.py",
            "ARIA2_VPS_ENABLED": "1"}
    base.update(kw)
    for k, v in base.items():
        monkeypatch.setitem(config.ENV, k, v)


class _Stdin:
    def __init__(self):
        self.buf = []
        self.closed = False

    def write(self, s):
        self.buf.append(s)

    def flush(self):
        pass

    def close(self):
        self.closed = True

    def text(self):
        return "".join(self.buf)


class _Proc:
    def __init__(self, lines, rc=0):
        self.stdout = iter(list(lines))
        self.stdin = _Stdin()
        self.returncode = rc
        self.killed = False

    def wait(self, timeout=None):
        return self.returncode

    def terminate(self):
        self.killed = True

    def kill(self):
        self.killed = True


class _SlowProc(_Proc):
    def __init__(self):
        super().__init__([])
        self.stdout = self._gen()

    def _gen(self):
        while True:
            time.sleep(0.2)
            yield '{"stage": "downloading", "pct": 1}\n'


def test_disabled_by_default(monkeypatch):
    monkeypatch.setitem(config.ENV, "ARIA2_VPS_ENABLED", "0")
    assert aria2_vps.enabled() is False
    r = aria2_vps.run_job(1, "magnet:?xt=urn:btih:a", "magnet", "电影", "s", "", 1, 1,
                          "1080p", "mkv", "", TOKEN, 0)
    assert r["ok"] is False and r["fallback"] is False
    assert "ARIA2_VPS_ENABLED" in r["error"]


def test_required_config_reports_missing_keys(monkeypatch):
    for k in ("ARIA2_VPS_SSH_HOST", "ARIA2_VPS_SSH_USER", "ARIA2_VPS_SSH_KEY"):
        monkeypatch.setitem(config.ENV, k, "")
    missing = aria2_vps.check_required_config()
    assert "ARIA2_VPS_SSH_HOST" in missing and "ARIA2_VPS_SSH_KEY" in missing
    with pytest.raises(RuntimeError) as ei:
        aria2_vps.require_config()
    assert "ARIA2_VPS_SSH_HOST" in str(ei.value)


def test_ssh_args_include_key_port_user(monkeypatch):
    _cfg(monkeypatch)
    a = aria2_vps._ssh_args()
    assert a[0] == "ssh"
    assert "-p" in a and "10022" in a
    assert "-i" in a and "/k/id_rsa" in a
    assert a[-1] == "root@1.2.3.4"
    assert "BatchMode=yes" in a


def test_deploy_worker_writes_source_once(monkeypatch):
    _cfg(monkeypatch)
    aria2_vps._DEPLOYED.clear()
    calls = []

    class _R:
        returncode = 0
        stdout = "SUBHUB_ARIA2_DEPLOYED\n"
        stderr = ""

    def _run(args, **kw):
        calls.append(kw.get("input") or "")
        return _R()

    monkeypatch.setattr(aria2_vps.subprocess, "run", _run)
    r1 = aria2_vps.deploy_worker()
    assert r1["ok"] is True and r1["deployed"] is True
    script = calls[0]
    assert "cat > /opt/aria2/aria2_job.py" in script
    assert "chmod 600 /opt/aria2/aria2_job.py" in script
    assert "def main():" in script  # worker 源码整体写入
    r2 = aria2_vps.deploy_worker()
    assert r2["ok"] is True and r2["deployed"] is False
    assert len(calls) == 1


def test_payload_keeps_token_out_of_argv(monkeypatch):
    _cfg(monkeypatch, ARIA2_VPS_TIMEOUT="60")
    monkeypatch.setattr(aria2_vps, "deploy_worker",
                        lambda force=False, timeout=90: {"ok": True, "path": "/opt/aria2/aria2_job.py"})
    seen = {}

    def _popen(args, **kw):
        seen["args"] = args
        p = _Proc(['{"stage": "downloading", "pct": 50, "downloaded": 5, "size": 10}\n',
                   '{"ok": true, "file_id": "54605009", "size": 10}\n'])
        seen["proc"] = p
        return p

    monkeypatch.setattr(aria2_vps.subprocess, "Popen", _popen)
    monkeypatch.setattr(aria2_vps.common, "update_job", lambda *a, **k: None)
    r = aria2_vps.run_job(9, "magnet:?xt=urn:btih:x", "magnet", "日番", "某剧", "2026",
                          2, 3, "1080p", "mkv", "某剧 (2026) - S02E03 [1080p].mkv",
                          TOKEN, 1893456000)
    assert r["ok"] is True and r["file_id"] == "54605009"
    assert TOKEN not in " ".join(seen["args"])
    payload = json.loads(seen["proc"].stdin.text())
    assert payload["token"] == TOKEN
    assert payload["kind"] == "magnet" and payload["season"] == 2
    assert payload["target_name"].endswith("S02E03 [1080p].mkv")
    assert seen["proc"].stdin.closed is True


def test_stage_progress_updates_job(monkeypatch):
    _cfg(monkeypatch, ARIA2_VPS_TIMEOUT="60")
    monkeypatch.setattr(aria2_vps, "deploy_worker",
                        lambda force=False, timeout=90: {"ok": True, "path": "/opt/aria2/aria2_job.py"})
    monkeypatch.setattr(aria2_vps.subprocess, "Popen", lambda a, **k: _Proc([
        '{"stage": "downloading", "pct": 42.5, "downloaded": 425, "size": 1000, "speed": 1024}\n',
        '{"stage": "renaming", "file": "a.mkv"}\n',
        '{"stage": "uploading", "file": "a.mkv", "size": 1000}\n',
        '{"ok": true, "file_id": "1", "size": 1000}\n']))
    msgs = []
    monkeypatch.setattr(aria2_vps.common, "update_job",
                        lambda jid, msg, detail=None: msgs.append((msg, detail)))
    r = aria2_vps.run_job(2, "magnet:?xt=urn:btih:y", "magnet", "日番", "剧", "2026",
                          1, 1, "1080p", "mkv", "x.mkv", TOKEN, 0)
    assert r["ok"] is True
    joined = " | ".join(m for m, _ in msgs)
    assert "42.5%" in joined and "重命名" in joined and "上传 123" in joined


def test_worker_failure_propagates_without_fallback(monkeypatch):
    _cfg(monkeypatch, ARIA2_VPS_TIMEOUT="60")
    monkeypatch.setattr(aria2_vps, "deploy_worker",
                        lambda force=False, timeout=90: {"ok": True, "path": "/opt/aria2/aria2_job.py"})
    monkeypatch.setattr(aria2_vps.subprocess, "Popen", lambda a, **k: _Proc([
        '{"ok": false, "error": "123 上传失败：no space"}\n']))
    errs = []
    monkeypatch.setattr(aria2_vps.log, "err", lambda *a, **k: errs.append(a))
    r = aria2_vps.run_job(3, "magnet:?xt=urn:btih:z", "magnet", "日番", "剧", "", 1, 1,
                          "", "mkv", "", TOKEN, 0)
    assert r["ok"] is False and r["fallback"] is False
    assert "no space" in r["error"]
    assert errs


def test_timeout_kills_worker(monkeypatch):
    _cfg(monkeypatch, ARIA2_VPS_TIMEOUT="1")
    monkeypatch.setattr(aria2_vps, "deploy_worker",
                        lambda force=False, timeout=90: {"ok": True, "path": "/opt/aria2/aria2_job.py"})
    proc = _SlowProc()
    monkeypatch.setattr(aria2_vps.subprocess, "Popen", lambda a, **k: proc)
    monkeypatch.setattr(aria2_vps.common, "update_job", lambda *a, **k: None)
    t0 = time.time()
    r = aria2_vps.run_job(4, "magnet:?xt=urn:btih:t", "magnet", "日番", "剧", "", 1, 1,
                          "", "mkv", "", TOKEN, 0)
    assert r["ok"] is False and r["timeout"] is True
    assert proc.killed is True
    assert time.time() - t0 < 15


def test_missing_result_is_failure(monkeypatch):
    _cfg(monkeypatch, ARIA2_VPS_TIMEOUT="30")
    monkeypatch.setattr(aria2_vps, "deploy_worker",
                        lambda force=False, timeout=90: {"ok": True, "path": "/opt/aria2/aria2_job.py"})
    monkeypatch.setattr(aria2_vps.subprocess, "Popen", lambda a, **k: _Proc(["noise line\n"]))
    r = aria2_vps.run_job(5, "magnet:?xt=urn:btih:n", "magnet", "日番", "剧", "", 1, 1,
                          "", "mkv", "", TOKEN, 0)
    assert r["ok"] is False and "未返回结果" in r["error"]
    assert r["detail"]["tail"] == ["noise line"]


def test_magnet_dispatch_prefers_aria2(monkeypatch):
    monkeypatch.setattr(magnet_download, "_on",
                        lambda k, d="1": False if k == "XUNLEI_LOCAL_DOWNLOAD_ENABLED" else True)
    monkeypatch.setattr(magnet_download.aria2_vps, "enabled", lambda: True)
    monkeypatch.setattr(magnet_download, "_aria2_token", lambda: (TOKEN, 0.0))
    called = {}

    def _run(jid, url, kind, cat, show, year, season, ep, q, ext, target, tok, exp,
             cancel=None, name_map=None, pack=False):
        called.update({"jid": jid, "target": target, "tok": tok,
                       "name_map": name_map, "pack": pack})
        return {"ok": True, "file_id": "1"}

    monkeypatch.setattr(magnet_download.aria2_vps, "run_job", _run)
    monkeypatch.setattr(magnet_download.qbt_vps, "run_job",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("不应走 qbt")))
    monkeypatch.setattr(magnet_download.cd2_offline, "run_job",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("不应走 CD2")))
    monkeypatch.setattr(magnet_download.db, "update_job", lambda *a, **k: None)
    monkeypatch.setattr(magnet_download.db, "set_job_remote", lambda *a, **k: None)
    r = magnet_download.run_job(6, "magnet:?xt=urn:btih:m", "某剧 S01E02 [1080p].mkv", "日番")
    assert r["ok"] is True
    assert called["jid"] == 6 and called["tok"] == TOKEN
    assert "S01E02" in called["target"]


def test_magnet_aria2_failure_does_not_fall_back(monkeypatch):
    monkeypatch.setattr(magnet_download, "_on",
                        lambda k, d="1": False if k == "XUNLEI_LOCAL_DOWNLOAD_ENABLED" else True)
    monkeypatch.setattr(magnet_download.aria2_vps, "enabled", lambda: True)
    monkeypatch.setattr(magnet_download, "_aria2_token", lambda: (TOKEN, 0.0))
    monkeypatch.setattr(magnet_download.aria2_vps, "run_job",
                        lambda *a, **k: {"ok": False, "error": "aria2 boom", "fallback": False})
    monkeypatch.setattr(magnet_download.cd2_offline, "run_job",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("不应回退 CD2")))
    monkeypatch.setattr(magnet_download.qbt_vps, "run_job",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("不应回退 qbt")))
    jobs = []
    monkeypatch.setattr(magnet_download.db, "update_job",
                        lambda jid, st, msg, detail=None: jobs.append((st, msg)))
    monkeypatch.setattr(magnet_download.db, "set_job_remote", lambda *a, **k: None)
    r = magnet_download.run_job(7, "magnet:?xt=urn:btih:f", "无集号名称", "日番")
    assert r["ok"] is False and r["fallback"] is False
    assert "aria2 boom" in r["error"]
    assert any(st == "fail" for st, _ in jobs)


def test_worker_source_compiles():
    src = aria2_vps.worker_source()
    compile(src, "aria2_worker.py", "exec")
    assert "aria2.addTorrent" in src and "p123.upload_file" in src


def test_aria2_plan_builds_std_name():
    p = magnet_download._aria2_plan("某剧 S02E03 [1080p].mkv", "日番")
    assert p["season"] == 2 and p["episode"] == 3
    assert "S02E03" in p["target_name"] and p["target_name"].endswith(".mkv")
    p2 = magnet_download._aria2_plan("无集号名称", "日番")
    assert p2["target_name"] == ""


# ---------------- task-76：容器路径映射 + 磁力命名计划 ----------------
from services import aria2_worker  # noqa: E402


def test_host_path_maps_container_prefix(tmp_path):
    root = tmp_path / "downloads"
    root.mkdir()
    f = root / "a.mkv"
    f.write_bytes(b"x")
    assert aria2_worker._host_path("/downloads/a.mkv", str(root)) == str(f)


def test_host_path_keeps_existing_and_reports_both(monkeypatch):
    monkeypatch.setattr(aria2_worker.os.path, "exists", lambda p: p == "/downloads/x.mkv")
    assert aria2_worker._host_path("/downloads/x.mkv", "/opt/aria2/downloads") == "/downloads/x.mkv"

    monkeypatch.setattr(aria2_worker.os.path, "exists", lambda p: False)
    with pytest.raises(RuntimeError) as ei:
        aria2_worker._host_path("/downloads/x.mkv", "/opt/aria2/downloads")
    msg = str(ei.value)
    assert "/downloads/x.mkv" in msg and "/opt/aria2/downloads/x.mkv" in msg


def test_run_maps_container_path_before_rename(monkeypatch, tmp_path):
    root = tmp_path / "dl"
    root.mkdir()
    mapped = root / "a.mkv"
    mapped.write_bytes(b"x")

    def _rpc(url, secret, method, params, timeout=30):
        if method == "aria2.addUri":
            return "g1"
        if method == "aria2.tellStatus":
            return {"status": "complete", "completedLength": "10", "totalLength": "10"}
        if method == "aria2.getFiles":
            return [{"path": "/downloads/a.mkv", "length": "10"}]
        return None

    real_exists = os.path.exists
    monkeypatch.setattr(aria2_worker, "_read_secret", lambda p: "s")
    monkeypatch.setattr(aria2_worker, "_rpc", _rpc)
    monkeypatch.setattr(aria2_worker.os.path, "exists",
                        lambda p: True if str(p) == str(mapped) else real_exists(p))
    seen = {}

    def _rename(path, target):
        seen["path"] = path
        return path

    class _P:
        def ensure_folder_path(self, parent, path):
            seen["folder"] = path
            return 123

        def upload_file(self, path, fid, name, timeout=1800):
            return True, "f1", "ok"

    monkeypatch.setattr(aria2_worker, "_rename_to", _rename)
    monkeypatch.setattr(aria2_worker, "_pan123", lambda cfg: _P())
    r = aria2_worker.run({"source": "magnet:?xt=urn:btih:a", "kind": "magnet",
                          "download_root": str(root), "category": "日番", "show": "剧",
                          "year": "2026", "season": 1, "target_name": "剧 - S01E01.mkv",
                          "emby_cid": 6543013})
    assert r["ok"] is True and r["file_id"] == "f1"
    assert seen["path"] == str(mapped)
    assert seen["folder"] == "日番/剧 (2026)/Season 1"


def test_aria2_plan_show_name_examples():
    p1 = magnet_download._aria2_plan(
        "[Erai-raws] Dragon Ball Super: Beerus - 01 [1080p][Multiple Subtitle].mkv", "日番")
    assert p1["show"] == "Dragon Ball Super: Beerus"
    assert p1["target_name"] == "Dragon Ball Super: Beerus - S01E01 [1080p].mkv"

    p2 = magnet_download._aria2_plan("葬送的芙莉莲 S01E01 1080p.7³ACG.mkv", "日番")
    assert p2["show"] == "葬送的芙莉莲"
    assert p2["target_name"] == "葬送的芙莉莲 - S01E01 [1080p].mkv"

    p3 = magnet_download._aria2_plan("七龙珠超：比鲁斯", "日番")
    assert p3["show"] == "七龙珠超：比鲁斯" and p3["target_name"] == ""


# ── task-78：addTorrent 必须传 base64 内容，不是 VPS 文件路径 ──
def _rpc_recorder(calls):
    def _rpc(url, secret, method, params, timeout=30):
        calls.append((method, params))
        if method in ("aria2.addTorrent", "aria2.addUri"):
            return "g1"
        if method == "aria2.tellStatus":
            return {"status": "complete", "completedLength": "10", "totalLength": "10"}
        if method == "aria2.getFiles":
            return [{"path": "/downloads/a.mkv", "length": "10"}]
        return None
    return _rpc


def _run_with(monkeypatch, cfg):
    calls = []
    monkeypatch.setattr(aria2_worker, "_read_secret", lambda p: "s")
    monkeypatch.setattr(aria2_worker, "_rpc", _rpc_recorder(calls))
    monkeypatch.setattr(aria2_worker, "_rename_to", lambda path, target: path)
    monkeypatch.setattr(aria2_worker.os.path, "exists", lambda p: True)

    class _P:
        def ensure_folder_path(self, parent, path):
            return 123

        def upload_file(self, path, fid, name, timeout=1800):
            return True, "f1", "ok"

    monkeypatch.setattr(aria2_worker, "_pan123", lambda c: _P())
    r = aria2_worker.run(cfg)
    return r, calls


def _base_cfg(**kw):
    c = {"download_root": "/opt/aria2/downloads", "category": "日番", "show": "剧",
         "year": "2026", "season": 1, "target_name": "剧 - S01E01.mkv", "emby_cid": 6543013}
    c.update(kw)
    return c


def test_torrent_submitted_as_base64_content(monkeypatch, tmp_path):
    import base64
    src = tmp_path / "ep01.torrent"
    raw = b"d8:announce4:http4://tracker\x00\xffbinary"
    src.write_bytes(raw)

    r, calls = _run_with(monkeypatch, _base_cfg(source=str(src), kind="torrent",
                                                download_root=str(tmp_path)))
    assert r["ok"] is True
    methods = [m for m, _ in calls]
    assert "aria2.addTorrent" in methods
    params = [p for m, p in calls if m == "aria2.addTorrent"][0]
    assert isinstance(params[0], str)
    assert params[0] != str(src)                      # 不是路径
    assert base64.b64decode(params[0]) == raw          # 是文件内容
    assert params[1] == [] and isinstance(params[2], dict)


def test_magnet_still_uses_add_uri(monkeypatch, tmp_path):
    magnet = "magnet:?xt=urn:btih:abc&dn=x"
    r, calls = _run_with(monkeypatch, _base_cfg(source=magnet, kind="magnet",
                                                download_root=str(tmp_path)))
    assert r["ok"] is True
    methods = [m for m, _ in calls]
    assert "aria2.addTorrent" not in methods
    params = [p for m, p in calls if m == "aria2.addUri"][0]
    assert params[0] == [magnet]           # addUri 的 uris 数组
    assert params[0][0] == magnet          # 仍是原始 URL，未做任何编码


def test_missing_torrent_file_raises(monkeypatch, tmp_path):
    monkeypatch.setattr(aria2_worker, "_read_secret", lambda p: "s")
    monkeypatch.setattr(aria2_worker, "_rpc",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("不应发起 RPC")))
    with pytest.raises(RuntimeError) as ei:
        aria2_worker.run(_base_cfg(source=str(tmp_path / "nope.torrent"), kind="torrent",
                                   download_root=str(tmp_path)))
    assert "torrent 文件不存在" in str(ei.value)


def test_empty_torrent_file_raises(monkeypatch, tmp_path):
    src = tmp_path / "empty.torrent"
    src.write_bytes(b"")
    monkeypatch.setattr(aria2_worker, "_read_secret", lambda p: "s")
    monkeypatch.setattr(aria2_worker, "_rpc",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("不应发起 RPC")))
    with pytest.raises(RuntimeError) as ei:
        aria2_worker.run(_base_cfg(source=str(src), kind="torrent",
                                   download_root=str(tmp_path)))
    assert "torrent 文件为空" in str(ei.value)


# ── task-79：嵌套目录兜底（live：aria2 path 与实际落盘目录不一致）──
def test_host_path_finds_nested_unique_basename(tmp_path):
    root = tmp_path / "downloads"
    job = root / "job_x"
    job.mkdir(parents=True)
    real = job / "a.mkv"
    real.write_bytes(b"x" * 10)
    assert aria2_worker._host_path(str(root / "a.mkv"), str(root)) == str(real)


def test_host_path_picks_largest_among_nested_duplicates(tmp_path):
    root = tmp_path / "downloads"
    for sub, size in (("job_x", 5), ("job_y", 40)):
        d = root / sub
        d.mkdir(parents=True)
        (d / "a.mkv").write_bytes(b"x" * size)
    got = aria2_worker._host_path(str(root / "a.mkv"), str(root))
    assert got == str(root / "job_y" / "a.mkv")
    assert os.path.getsize(got) == 40


def test_host_path_missing_basename_raises_with_root(tmp_path):
    root = tmp_path / "downloads"
    (root / "job_z").mkdir(parents=True)
    (root / "job_z" / "other.mkv").write_bytes(b"x")
    missing = str(root / "nope.mkv")
    with pytest.raises(RuntimeError) as ei:
        aria2_worker._host_path(missing, str(root))
    msg = str(ei.value)
    assert missing in msg and str(root) in msg


def test_host_path_absolute_path_outside_root_uses_basename(tmp_path):
    """live 形态：path 是宿主机绝对路径但目录不存在，按 basename 找回。"""
    root = tmp_path / "downloads"
    (root / "job_ep01").mkdir(parents=True)
    real = root / "job_ep01" / "ep01.mkv"
    real.write_bytes(b"x" * 7)
    assert aria2_worker._host_path("/opt/aria2/downloads/ep01.mkv", str(root)) == str(real)


# ── task-80：任务级独立 dir（让 getFiles 路径天然落在 job 目录）──
def test_run_uses_job_scoped_dir(monkeypatch, tmp_path):
    """RPC dir 必须是容器路径 /downloads/job_<id>，宿主目录只用于保证落盘位置存在。"""
    r, calls = _run_with(monkeypatch, _base_cfg(
        source="magnet:?xt=urn:btih:job123", kind="magnet",
        download_root=str(tmp_path), job_id="123"))
    assert r["ok"] is True
    opts = [p for m, p in calls if m == "aria2.addUri"][0][1]
    assert opts["dir"] == "/downloads/job_123"            # 容器路径，不是宿主路径
    assert not opts["dir"].startswith(str(tmp_path))
    assert os.path.isdir(os.path.join(str(tmp_path), "job_123"))  # 宿主目录已建
    assert opts["seed-time"] == "0" and opts["follow-torrent"] == "mem"


def test_run_without_job_id_uses_manual_dir(monkeypatch, tmp_path):
    r, calls = _run_with(monkeypatch, _base_cfg(
        source="magnet:?xt=urn:btih:nojob", kind="magnet",
        download_root=str(tmp_path)))
    assert r["ok"] is True
    opts = [p for m, p in calls if m == "aria2.addUri"][0][1]
    d = opts["dir"]
    assert d.startswith("/downloads/job_manual_")
    name = d[len("/downloads/"):]
    assert os.path.isdir(os.path.join(str(tmp_path), name))


def test_run_job_dir_sanitizes_job_id(monkeypatch, tmp_path):
    r, calls = _run_with(monkeypatch, _base_cfg(
        source="magnet:?xt=urn:btih:san", kind="magnet",
        download_root=str(tmp_path), job_id="../../etc/passwd"))
    assert r["ok"] is True
    opts = [p for m, p in calls if m == "aria2.addUri"][0][1]
    assert opts["dir"].startswith("/downloads/job_")       # 不能跳出 /downloads
    assert ".." not in opts["dir"] and opts["dir"].count("/") == 2
    assert os.path.isdir(os.path.join(str(tmp_path), opts["dir"][len("/downloads/"):]))


def test_host_path_maps_job_scoped_container_path(tmp_path):
    """task-80 RPC dir 为 /downloads/job_<id>，_host_path 仍以 root 映射回宿主。"""
    root = tmp_path / "downloads"
    job = root / "job_123"
    job.mkdir(parents=True)
    real = job / "a.mkv"
    real.write_bytes(b"x" * 3)
    assert aria2_worker._host_path("/downloads/job_123/a.mkv", str(root)) == str(real)


# ── task-81：aria2 分支 dry-run 不得真下载 ──
def test_magnet_aria2_dry_run_does_not_download(monkeypatch):
    monkeypatch.setattr(magnet_download, "_on",
                        lambda k, d="1": False if k == "XUNLEI_LOCAL_DOWNLOAD_ENABLED" else True)
    monkeypatch.setattr(magnet_download.aria2_vps, "enabled", lambda: True)

    def _no_token():
        raise AssertionError("dry_run 不应获取 123 登录态")

    monkeypatch.setattr(magnet_download, "_aria2_token", _no_token)
    monkeypatch.setattr(magnet_download.aria2_vps, "run_job",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("dry_run 不应调用 aria2")))
    monkeypatch.setattr(magnet_download.qbt_vps, "run_job",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("不应走 qbt")))
    monkeypatch.setattr(magnet_download.cd2_offline, "run_job",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("不应走 CD2")))
    seen = {}
    monkeypatch.setattr(magnet_download.db, "update_job",
                        lambda jid, st, msg=None, detail=None: seen.update(
                            {"jid": jid, "status": st, "msg": msg, "detail": detail}))
    monkeypatch.setattr(magnet_download.db, "set_job_remote", lambda *a, **k: None)

    r = magnet_download.run_job(9, "magnet:?xt=urn:btih:d", "葬送的芙莉莲 S01E02 [1080p].mkv",
                                "日番", dry_run=True)
    assert r["ok"] is True and r["dry_run"] is True and r["mode"] == "aria2_vps"
    assert r["detail"]["phase"] == "aria2_dry_run"
    assert r["detail"]["plan"]["show"] == "葬送的芙莉莲"
    assert "S01E02" in r["detail"]["plan"]["target_name"]
    assert seen["jid"] == 9 and seen["status"] == "done"
    assert seen["msg"] == "VPS aria2 预演完成"
    assert seen["detail"]["phase"] == "aria2_dry_run"


# ── task-82：磁力跟随 followedBy（[METADATA] 只是元数据）──
def test_magnet_follows_followed_by_gid(monkeypatch, tmp_path):
    calls, uploaded = [], []

    def _rpc(url, secret, method, params, timeout=30):
        calls.append((method, params))
        if method == "aria2.addUri":
            return "g1"
        if method == "aria2.tellStatus":
            gid = params[0]
            if gid == "g1":
                return {"status": "complete", "completedLength": "14522",
                        "totalLength": "14522", "followedBy": ["g2"]}
            return {"status": "complete", "completedLength": "100",
                    "totalLength": "100", "followedBy": []}
        if method == "aria2.getFiles":
            assert params[0] == "g2"          # 只对真实 gid 取文件
            return [{"path": "/downloads/job_9/a.mkv", "length": "100"}]
        return None

    class _P:
        def ensure_folder_path(self, parent, path):
            return 7

        def upload_file(self, path, fid, name, timeout=1800):
            uploaded.append((path, name))
            return True, "f1", "ok"

    monkeypatch.setattr(aria2_worker, "_read_secret", lambda p: "s")
    monkeypatch.setattr(aria2_worker, "_rpc", _rpc)
    monkeypatch.setattr(aria2_worker, "_rename_to", lambda path, target: path)
    monkeypatch.setattr(aria2_worker.os.path, "exists", lambda p: True)
    monkeypatch.setattr(aria2_worker, "_pan123", lambda c: _P())

    r = aria2_worker.run(_base_cfg(source="magnet:?xt=urn:btih:fb", kind="magnet",
                                   download_root=str(tmp_path), job_id="9",
                                   target_name="剧 - S01E01.mkv"))
    assert r["ok"] is True
    assert [m for m, _ in calls].count("aria2.addUri") == 1
    assert ("aria2.getFiles", ["g2"]) in calls
    assert uploaded and uploaded[0][0].endswith("/downloads/job_9/a.mkv")


def test_pick_file_rejects_metadata_only():
    with pytest.raises(RuntimeError) as ei:
        aria2_worker._pick_file([
            {"path": "/downloads/job_9/[METADATA]abc", "length": "14522"},
        ])
    assert "仅返回磁力元数据" in str(ei.value)


def test_select_pack_files_maps_name_map(monkeypatch):
    calls = []
    files = [
        {"path": "/downloads/job/E01.mkv", "length": "10"},
        {"path": "/downloads/job/E02.mkv", "length": "20"},
        {"path": "/downloads/job/E03.mp4", "length": "30"},
        {"path": "/downloads/job/E04.mkv", "length": "40"},
    ]

    def _rpc(url, secret, method, params, timeout=30):
        calls.append((method, params))
        if method == "aria2.getFiles":
            return files
        return True

    monkeypatch.setattr(aria2_worker, "_rpc", _rpc)
    monkeypatch.setattr(aria2_worker, "emit", lambda obj: None)
    idx = aria2_worker._select_pack_files("http://aria2", "s", "g2", {
        "E02.mkv": {"src": "E02.mkv", "dst": "剧 - S01E02.mkv"},
        "E04.mkv": {"src": "E04.mkv", "dst": "剧 - S01E04.mkv"},
    })
    assert idx == ["2", "4"]
    assert ("aria2.changeOption", ["g2", {"select-file": "2,4"}]) in calls
