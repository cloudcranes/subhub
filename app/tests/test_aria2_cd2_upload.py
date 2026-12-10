"""v2.30.2：aria2 worker 改用 CD2 复制上传 —— 定向测试。"""
import json
import os
import sys
import types

import pytest

from core import config
from services import aria2_vps as V
from services import aria2_worker as W


# ---------------- 1. 配置默认值 ----------------
def test_default_upload_mode_is_cd2():
    assert config._DEFAULTS["ARIA2_VPS_UPLOAD_MODE"] == "cd2"
    assert config._DEFAULTS["ARIA2_VPS_CD2_BASE"] == "http://127.0.0.1:19798"
    assert config._DEFAULTS["ARIA2_VPS_CD2_ROOT"] == "/123云盘/EMBY"
    assert config._DEFAULTS["ARIA2_VPS_CD2_TIMEOUT"] == "900"
    assert config._DEFAULTS["ARIA2_VPS_CD2_TOKEN"] == ""
    assert config._DEFAULTS["ARIA2_VPS_CD2_LOCAL_ROOT"] == "/aria2-downloads"


# ---------------- 2. payload 五字段 ----------------
def _cfg_env(monkeypatch, **kw):
    env = {
        "ARIA2_VPS_SSH_HOST": "1.2.3.4", "ARIA2_VPS_SSH_USER": "root",
        "ARIA2_VPS_SSH_KEY": "/k", "ARIA2_VPS_WORKER": "/opt/aria2/aria2_job.py",
        "ARIA2_VPS_DOWNLOAD_ROOT": "/opt/aria2/downloads",
        "ARIA2_VPS_RPC_SECRET_FILE": "/opt/aria2/rpc-secret",
        "ARIA2_VPS_UPLOAD_MODE": "cd2",
        "ARIA2_VPS_CD2_BASE": "http://127.0.0.1:19798",
        "ARIA2_VPS_CD2_TOKEN": "", "ARIA2_VPS_CD2_ROOT": "/123云盘/EMBY",
        "ARIA2_VPS_CD2_TIMEOUT": "900",
    }
    env.update(kw)
    for k, v in env.items():
        monkeypatch.setitem(config.ENV, k, v)


def test_build_payload_has_cd2_fields(monkeypatch):
    _cfg_env(monkeypatch)
    p = V._build_payload(1, "magnet:?xt=urn:btih:x", "magnet", "日番", "剧", "2026",
                         1, 1, "1080p", "mkv", "x.mkv", "tok", 0)
    assert p["upload_mode"] == "cd2"
    assert p["cd2_base"] == "http://127.0.0.1:19798"
    assert p["cd2_token"] == ""
    assert p["cd2_root"] == "/123云盘/EMBY"
    assert p["cd2_timeout"] == 900
    assert p["cd2_local_root"] == "/aria2-downloads"


# ---------------- 3. deploy 同时部署 worker 与 cd2 ----------------
def test_deploy_worker_ships_worker_and_cd2(monkeypatch):
    _cfg_env(monkeypatch)
    V._DEPLOYED.clear()
    scripts = []

    class _R:
        returncode = 0
        stdout = "SUBHUB_ARIA2_DEPLOYED\n"
        stderr = ""

    monkeypatch.setattr(V.subprocess, "run", lambda a, **k: (scripts.append(k.get("input") or ""), _R())[1])
    r = V.deploy_worker()
    assert r["ok"] is True and r["deployed"] is True
    assert r["cd2_path"] == "/opt/aria2/cd2.py"
    s = scripts[0]
    assert "cat > /opt/aria2/aria2_job.py" in s
    assert "cat > /opt/aria2/cd2.py" in s
    assert "chmod 600 /opt/aria2/cd2.py" in s
    assert "def copy_file(" in s          # cd2.py 源码确被写入
    assert "def main():" in s             # worker 源码确被写入
    # 缓存键包含两个文件哈希
    keys = list(V._DEPLOYED.keys())
    assert keys and len(keys[0]) == 4
    assert V.deploy_worker()["deployed"] is False
    assert len(scripts) == 1


# ---------------- 4/5/6/7. _cd2_upload ----------------
class _P123:
    def __init__(self, listing=None):
        self.ensure = []
        self.listing = listing or []

    def ensure_folder_path(self, parent, path):
        self.ensure.append((parent, path))
        return 777

    def _list_dir(self, fid):
        return self.listing


class _FakeCD2(types.ModuleType):
    def __init__(self, copy_res=None, listings=None):
        super().__init__("cd2")
        self.BASE = ""
        self.TOKEN = ""
        self.copy_res = copy_res or {"status": "0", "success": True}
        self.listings = list(listings or [[]])
        self.copy_calls = []
        self.list_calls = []

    def copy_file(self, paths, dest, conflict=1, token=None):
        self.copy_calls.append({"paths": paths, "dest": dest, "conflict": conflict})
        return dict(self.copy_res)

    def list_dir(self, path, force=False):
        self.list_calls.append(path)
        if len(self.listings) > 1:
            return {"status": "0", "files": self.listings.pop(0)}
        return {"status": "0", "files": self.listings[0]}


def _fake_time(clock, step=None):
    calls = {"n": 0}

    def _time():
        calls["n"] += 1
        return clock[0] + (step or 1) * calls["n"]

    return types.SimpleNamespace(time=_time, sleep=lambda s: None)


def _cfg(**kw):
    c = {"category": "日番", "show": "剧", "year": "2026", "season": 1,
         "emby_cid": 6543013, "cd2_root": "/123云盘/EMBY", "cd2_timeout": 900,
         "cd2_base": "http://127.0.0.1:19798", "cd2_token": ""}
    c.update(kw)
    return c


def test_cd2_upload_dest_is_existing_dir_not_file(monkeypatch, tmp_path):
    f = tmp_path / "a.mkv"
    f.write_bytes(b"12345")
    fake = _FakeCD2(listings=[[],
                              [{"name": "a.mkv", "size": 5, "fullPath": "x", "isDirectory": False}]])
    monkeypatch.setitem(sys.modules, "cd2", fake)
    monkeypatch.setattr(W, "time", _fake_time([1000.0]))
    p123 = _P123(listing=[{"FileName": "a.mkv", "FileId": "999"}])
    out = W._cd2_upload(_cfg(download_root=str(tmp_path)), p123, str(f), 777)
    assert out["how"] == "cd2" and out["file_id"] == "999" and out["size"] == 5
    dest = fake.copy_calls[0]["dest"]
    assert dest == "/123云盘/EMBY/日番/剧 (2026)/Season 1"
    assert not dest.endswith(".mkv")          # 目标是目录而非文件
    assert fake.copy_calls[0]["paths"] == ["/aria2-downloads/a.mkv"]
    assert p123.ensure and p123.ensure[0][1] == "日番/剧 (2026)/Season 1"


def test_cd2_upload_waits_for_file_to_appear(monkeypatch, tmp_path):
    f = tmp_path / "a.mkv"
    f.write_bytes(b"1234567890")
    fake = _FakeCD2(listings=[
        [],                                                   # 首次：还没出现
        [{"name": "a.mkv", "size": 10}],                      # 第二次：出现且大小匹配
    ])
    monkeypatch.setitem(sys.modules, "cd2", fake)
    monkeypatch.setattr(W, "time", _fake_time([1000.0]))
    out = W._cd2_upload(_cfg(download_root=str(tmp_path)), _P123(), str(f), 777)
    assert out["how"] == "cd2" and out["size"] == 10
    assert len(fake.list_calls) == 2


def test_cd2_copy_failure_raises(monkeypatch, tmp_path):
    f = tmp_path / "a.mkv"
    f.write_bytes(b"1")
    fake = _FakeCD2(copy_res={"status": "13", "success": False,
                              "errmsg": "permission denied"})
    monkeypatch.setitem(sys.modules, "cd2", fake)
    monkeypatch.setattr(W, "time", _fake_time([1000.0]))
    with pytest.raises(RuntimeError) as ei:
        W._cd2_upload(_cfg(download_root=str(tmp_path)), _P123(), str(f), 777)
    msg = str(ei.value)
    assert "CD2 复制失败" in msg and "13" in msg and "permission denied" in msg


def test_cd2_upload_timeout_raises(monkeypatch, tmp_path):
    f = tmp_path / "a.mkv"
    f.write_bytes(b"1")
    fake = _FakeCD2(listings=[[]])       # 永远不出现
    monkeypatch.setitem(sys.modules, "cd2", fake)
    monkeypatch.setattr(W, "time", _fake_time([1000.0], step=100))
    with pytest.raises(RuntimeError) as ei:
        W._cd2_upload(_cfg(cd2_timeout=30, download_root=str(tmp_path)), _P123(), str(f), 777)
    assert "CD2 复制超时" in str(ei.value)


# ---------------- 8. pan123 模式仍走 upload_file，不碰 cd2 ----------------
def test_pan123_mode_uses_upload_file_not_cd2(monkeypatch, tmp_path):
    f = tmp_path / "a.mkv"
    f.write_bytes(b"12345")

    class _P(_P123):
        def upload_file(self, path, folder_id, name, timeout=None):
            self.uploaded = (path, folder_id, name)
            return True, "FID123", "pan123-ok"

    p = _P()
    monkeypatch.setattr(W, "_read_secret", lambda p: "s")
    monkeypatch.setattr(W, "_pan123", lambda cfg: p)
    monkeypatch.setattr(W, "_host_path", lambda path, root, job_dir=None: str(f))
    monkeypatch.setattr(W, "_rename_to", lambda path, target: str(f))

    def _rpc(url, secret, method, params, timeout=None):
        if method == "aria2.tellStatus":
            return {"status": "complete", "completedLength": "5", "totalLength": "5",
                    "followedBy": []}
        if method == "aria2.getFiles":
            return [{"path": "/downloads/job_1/a.mkv", "length": "5"}]
        return "gid1"

    monkeypatch.setattr(W, "_rpc", _rpc)

    def _no_cd2(cfg):
        raise AssertionError("pan123 模式不应加载 cd2")

    monkeypatch.setattr(W, "_load_cd2", _no_cd2)
    cfg = _cfg(upload_mode="pan123", download_root=str(tmp_path), job_id="1",
               kind="magnet", source="magnet:?xt=urn:btih:x", target_name="剧 (2026) - S01E01.mkv")
    out = W.run(cfg)
    assert out["ok"] is True and out["how"] == "pan123-ok" and out["file_id"] == "FID123"
    assert p.uploaded[1] == 777


# ---------------- 9. run 默认走 cd2 ----------------
def test_run_default_mode_uses_cd2_upload(monkeypatch, tmp_path):
    f = tmp_path / "a.mkv"
    f.write_bytes(b"12345")
    fake = _FakeCD2(listings=[[{"name": "a.mkv", "size": 5}]])
    monkeypatch.setitem(sys.modules, "cd2", fake)
    monkeypatch.setattr(W, "time", _fake_time([1000.0]))
    p = _P123()
    monkeypatch.setattr(W, "_read_secret", lambda p: "s")
    monkeypatch.setattr(W, "_pan123", lambda cfg: p)
    monkeypatch.setattr(W, "_host_path", lambda path, root, job_dir=None: str(f))
    monkeypatch.setattr(W, "_rename_to", lambda path, target: str(f))

    def _rpc(url, secret, method, params, timeout=None):
        if method == "aria2.tellStatus":
            return {"status": "complete", "completedLength": "5", "totalLength": "5",
                    "followedBy": []}
        if method == "aria2.getFiles":
            return [{"path": "/downloads/job_1/a.mkv", "length": "5"}]
        return "gid1"

    monkeypatch.setattr(W, "_rpc", _rpc)
    cfg = _cfg(download_root=str(tmp_path), job_id="1", kind="magnet",
               source="magnet:?xt=urn:btih:x", target_name="剧 (2026) - S01E01.mkv")
    out = W.run(cfg)
    assert out["ok"] is True and out["how"] == "cd2"
    assert fake.copy_calls and fake.copy_calls[0]["dest"].startswith("/123云盘/EMBY/日番/")


# ---------------- 10. 源路径必须是 CD2 容器挂载路径 ----------------
def test_cd2_source_uses_container_mount_path(monkeypatch, tmp_path):
    sub = tmp_path / "job_1"
    sub.mkdir()
    f = sub / "a.mkv"
    f.write_bytes(b"12345")
    fake = _FakeCD2(listings=[[{"name": "a.mkv", "size": 5}]])
    monkeypatch.setitem(sys.modules, "cd2", fake)
    monkeypatch.setattr(W, "time", _fake_time([1000.0]))
    W._cd2_upload(_cfg(download_root=str(tmp_path), cd2_local_root="/aria2-downloads"),
                  _P123(), str(f), 777)
    src = fake.copy_calls[0]["paths"][0]
    assert src == "/aria2-downloads/job_1/a.mkv"
    assert not src.startswith("/opt/aria2/downloads")

    # 自定义挂载点也生效
    fake2 = _FakeCD2(listings=[[{"name": "a.mkv", "size": 5}]])
    monkeypatch.setitem(sys.modules, "cd2", fake2)
    monkeypatch.setattr(W, "time", _fake_time([2000.0]))
    W._cd2_upload(_cfg(download_root=str(tmp_path), cd2_local_root="/custom-mnt/"),
                  _P123(), str(f), 777)
    assert fake2.copy_calls[0]["paths"][0] == "/custom-mnt/job_1/a.mkv"


# ---------------- 11. 源不在 download_root 下 → 明确报错 ----------------
def test_cd2_source_outside_download_root_raises(monkeypatch, tmp_path):
    other = tmp_path / "elsewhere"
    other.mkdir()
    f = other / "a.mkv"
    f.write_bytes(b"1")
    fake = _FakeCD2(listings=[[]])
    monkeypatch.setitem(sys.modules, "cd2", fake)
    monkeypatch.setattr(W, "time", _fake_time([1000.0]))
    root = tmp_path / "downloads"
    root.mkdir()
    with pytest.raises(RuntimeError) as ei:
        W._cd2_upload(_cfg(download_root=str(root)), _P123(), str(f), 777)
    assert "CD2 源路径不在下载根目录内" in str(ei.value)
    assert fake.copy_calls == []          # 未发起 CD2 复制


# ---------------- 12. cfg 未给 cd2_local_root 时回落默认 /aria2-downloads ----------------
def test_cd2_local_root_defaults_when_absent(monkeypatch, tmp_path):
    f = tmp_path / "a.mkv"
    f.write_bytes(b"12345")
    fake = _FakeCD2(listings=[[{"name": "a.mkv", "size": 5}]])
    monkeypatch.setitem(sys.modules, "cd2", fake)
    monkeypatch.setattr(W, "time", _fake_time([1000.0]))
    c = _cfg(download_root=str(tmp_path))
    c.pop("cd2_local_root", None)
    W._cd2_upload(c, _P123(), str(f), 777)
    assert fake.copy_calls[0]["paths"][0] == "/aria2-downloads/a.mkv"
