# -*- coding: utf-8 -*-
"""2.38.0：GitHub Actions 发布 + 应用内更新。

覆盖：
- 版本比较与 10 分钟检查缓存；
- install 拒绝非法/同版本/远端不匹配的请求；
- fpk 解包与版本/敏感文件校验（含路径穿越拒绝）；
- /api/update/* 路由委托。
"""
import importlib.util
import io
import json
import tarfile
from pathlib import Path

import pytest

import api.update as update_api
from services import updater

REPO = Path(__file__).resolve().parents[2]


def _tar_bytes(files):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in files.items():
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data))
    return buf.getvalue()


def _fake_fpk(path, ver="2.39.0", inner_ver=None, extra_outer=None):
    inner = _tar_bytes({
        ".env.example": b"PAN_XL=0\n",
        "app.py": b"print(1)\n",
        "core/version.py": ('VERSION = "%s"\n' % (inner_ver or ver)).encode(),
        "static/index.html": ("<script>var V='%s';</script>" % (inner_ver or ver)).encode(),
        "api/__init__.py": b"",
    })
    outer_files = {
        "app.tgz": inner,
        "manifest": ("appname = subhub\nversion = %s\n" % ver).encode(),
        "cmd/self_update": b"#!/bin/bash\n",
        "config/privilege": b"{}",
        "i18n/zh-CN": b"[common]\n",
        "ICON.PNG": b"png",
    }
    outer_files.update(extra_outer or {})
    path.write_bytes(_tar_bytes(outer_files))
    return path


@pytest.fixture(autouse=True)
def _clean_cache():
    updater._CACHE["ts"] = 0.0
    updater._CACHE["data"] = None
    updater._BUSY["on"] = False
    yield


def test_version_compare():
    assert updater.is_newer("2.38.0", "2.37.1")
    assert updater.is_newer("v2.38", "2.38.0") is False
    assert updater.is_newer("2.38.1", "2.38.0")
    assert updater.is_newer("2.37.1", "2.38.0") is False


def test_check_newer_and_cache(monkeypatch):
    monkeypatch.setattr(updater, "VERSION", "2.37.1")
    calls = []

    def fake_fetch(url, timeout=10):
        calls.append(url)
        return {
            "version": "2.38.0",
            "sha256": "a" * 64,
            "notes": "2.38.0 自动发布",
            "notes_en": "release",
        }, ""

    monkeypatch.setattr(updater, "_fetch_json", fake_fetch)
    r1 = updater.check(force=True)
    assert r1["ok"] is True
    assert r1["latest"] == "2.38.0"
    assert r1["update_available"] is True
    assert r1["sha256"] == "a" * 64
    r2 = updater.check()
    assert r2["cached"] is True
    assert len(calls) == 1, "缓存期内不应重复请求 GitHub"
    assert "?t=" in calls[0], "latest 请求必须带时间戳绕过 CDN 缓存"


def test_check_rejects_bad_sha(monkeypatch):
    monkeypatch.setattr(updater, "VERSION", "2.37.1")
    monkeypatch.setattr(updater, "_fetch_json",
                        lambda *a, **k: ({"version": "2.38.0", "sha256": "xyz"}, ""))
    r = updater.check(force=True)
    assert r["ok"] is False
    assert "SHA256" in r["error"]


def test_install_rejects_invalid_and_same(monkeypatch):
    monkeypatch.setattr(updater, "VERSION", "2.38.0")
    assert updater.install("bad")["ok"] is False
    r = updater.install("2.38.0")
    assert r["ok"] is False
    assert "最新" in r["error"]


def test_install_rejects_remote_mismatch(monkeypatch):
    monkeypatch.setattr(updater, "VERSION", "2.37.1")
    monkeypatch.setattr(updater, "check", lambda force=False: {
        "ok": True, "latest": "2.39.0", "sha256": "b" * 64})
    r = updater.install("2.38.0")
    assert r["ok"] is False
    assert "2.39.0" in r["error"]


def test_install_active_releases_after_failure(tmp_path, monkeypatch):
    status = tmp_path / "status.json"
    status.write_text(json.dumps({"state": "failed", "version": "2.39.0",
                                  "message": "boom", "ts": 0}), encoding="utf-8")
    monkeypatch.setattr(updater, "STATUS_FILE", str(status))
    updater._BUSY["on"] = True
    assert updater._install_active() is False
    assert updater._BUSY["on"] is False


def test_extract_and_validate_ok(tmp_path, monkeypatch):
    monkeypatch.setattr(updater, "UPDATE_DIR", str(tmp_path / "updates"))
    fpk = _fake_fpk(tmp_path / "subhub.fpk", "2.39.0")
    stage = updater._extract_and_validate(str(fpk), "2.39.0")
    assert (Path(stage) / "app" / "app.py").is_file()
    assert (Path(stage) / "app" / ".env.example").is_file()
    assert (Path(stage) / "root" / "manifest").is_file()
    assert (Path(stage) / "root" / "cmd" / "self_update").is_file()


def test_prepare_runner_prefers_stage_and_normalizes(tmp_path, monkeypatch):
    monkeypatch.setattr(updater, "UPDATE_DIR", str(tmp_path / "updates"))
    stage_cmd = tmp_path / "updates" / "2.39.0" / "stage" / "root" / "cmd"
    stage_cmd.mkdir(parents=True)
    (stage_cmd / "self_update").write_bytes(
        b"#!/bin/bash\r\nset -u\r\necho ok\r\n")
    here_cmd = tmp_path / "app" / "cmd"
    here_cmd.mkdir(parents=True)
    (here_cmd / "self_update").write_bytes(b"#!/bin/bash\nset -u\n")
    monkeypatch.setattr(updater, "HERE", str(tmp_path / "app"))
    dst = updater._prepare_runner("2.39.0")
    data = Path(dst).read_bytes()
    assert b"\r" not in data
    assert data == b"#!/bin/bash\nset -u\necho ok\n", "应优先使用安装包自带执行器"


def test_extract_rejects_wrong_version(tmp_path, monkeypatch):
    monkeypatch.setattr(updater, "UPDATE_DIR", str(tmp_path / "updates"))
    fpk = _fake_fpk(tmp_path / "subhub.fpk", "2.39.0", inner_ver="2.38.9")
    with pytest.raises(RuntimeError, match="版本"):
        updater._extract_and_validate(str(fpk), "2.39.0")


def test_extract_rejects_traversal(tmp_path, monkeypatch):
    monkeypatch.setattr(updater, "UPDATE_DIR", str(tmp_path / "updates"))
    fpk = _fake_fpk(tmp_path / "subhub.fpk", "2.39.0",
                    extra_outer={"../evil.txt": b"x"})
    with pytest.raises(RuntimeError, match="非法路径"):
        updater._extract_and_validate(str(fpk), "2.39.0")


def test_extract_rejects_token_file(tmp_path, monkeypatch):
    monkeypatch.setattr(updater, "UPDATE_DIR", str(tmp_path / "updates"))
    fpk = _fake_fpk(tmp_path / "subhub.fpk", "2.39.0",
                    extra_outer={"pan123_token.json": b"{}"})
    with pytest.raises(RuntimeError, match="敏感"):
        updater._extract_and_validate(str(fpk), "2.39.0")


class _H:
    def __init__(self):
        self.code = None
        self.obj = None

    def _json(self, code, obj):
        self.code = code
        self.obj = obj


def test_api_routes(monkeypatch):
    monkeypatch.setattr(updater, "status", lambda: {"ok": True, "current": "2.38.0"})
    monkeypatch.setattr(updater, "check", lambda force=False: {"ok": True, "force": force})
    monkeypatch.setattr(updater, "install", lambda v: {"ok": True, "version": v})

    h = _H()
    assert update_api.handle(h, "/api/update/status", "GET", {}, {}) is True
    assert h.obj["current"] == "2.38.0"

    h = _H()
    assert update_api.handle(h, "/api/update/check", "GET", {"force": ["1"]}, {}) is True
    assert h.obj["force"] is True

    h = _H()
    assert update_api.handle(h, "/api/update/install", "POST", {},
                             {"version": "2.39.0"}) is True
    assert h.obj["version"] == "2.39.0"

    assert update_api.handle(h, "/api/update/unknown", "GET", {}, {}) is False


def test_build_clean_excludes_github_dir():
    spec = importlib.util.spec_from_file_location(
        "subhub_build_clean_2380", str(REPO / "build_clean.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert ".github" in mod.EXCLUDE_DIRS
    assert ".github" in mod.FORBIDDEN_DIRS_IN_ARTIFACT
