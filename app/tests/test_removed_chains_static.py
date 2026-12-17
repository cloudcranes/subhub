# -*- coding: utf-8 -*-
"""A 组：删除与静态边界 —— 迅雷 / CD2 离线 / aria2 / VPS qBittorrent 链路彻底移除。

对应规格第 7 节 A1–A10；I2/I3（文档与 .env.example）的静态断言也在本文件。
"""
import importlib
import os
import sys

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_REPO = os.path.dirname(_ROOT)
_STATIC = os.path.join(_ROOT, "static")

REMOVED_MODULES = ["xunlei_trash", "cd2_offline",
                   "aria2_vps", "aria2_worker", "qbt_vps"]

REMOVED_ROUTES = [("/api/xunlei/download", "POST"),
                  ("/api/xunlei/import", "POST"),
                  ("/api/xunlei/status", "GET"),
                  ("/api/xunlei/tasks", "GET"),
                  ("/api/xunlei/offline", "POST"),
                  ("/api/xunlei/trash", "GET"),
                  ("/api/xunlei/trash/clear", "POST")]

# 死磁力兜底（v2.52.0）：只允许这一组本机迅雷配置键回归；旧链路键仍必须缺席。
_XL_FALLBACK_KEYS = frozenset({
    "XUNLEI_LOCAL_ENABLED", "XUNLEI_LOCAL_BASE", "XUNLEI_LOCAL_SPOOL",
    "XUNLEI_LOCAL_TIMEOUT", "XUNLEI_LOCAL_STALL", "XUNLEI_LOCAL_META_TIMEOUT",
    "XUNLEI_LOCAL_POLL",
})


class _H:
    def __init__(self):
        self.last = None

    def _json(self, code, obj):
        self.last = (code, obj)


def _read(rel):
    with open(os.path.join(_ROOT, rel), encoding="utf-8") as f:
        return f.read()


def _quiet_legacy_modules(monkeypatch):
    """旧模块尚存在时屏蔽其本机迅雷 API 调用，让失败原因落在「路由仍被处理」。

    实现完成后这些模块已删除，导入失败直接返回。
    """
    try:
        from services import xunlei_trash as xt
    except ImportError:
        # 模块已删除：`from services import x` 可能抛 ModuleNotFoundError，也可能因
        # sys.modules 里残留同名条目而抛 ImportError: cannot import name ... from 'services'
        return
    monkeypatch.setattr(xt, "stats", lambda: {"ok": True})


# ---------------------------------------------------------------- A1
@pytest.mark.parametrize("name", REMOVED_MODULES)
def test_removed_modules_absent(name):
    path = os.path.join(_ROOT, "services", name + ".py")
    assert not os.path.exists(path), "%s.py 仍存在" % name
    sys.modules.pop("services." + name, None)
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("services." + name)


# ---------------------------------------------------------------- A2
def test_magnet_download_has_no_removed_backends():
    src = _read("services/magnet_download.py")
    for token in ("aria2", "cd2_offline", "qbt_vps"):
        assert token not in src, "magnet_download.py 仍引用 %s" % token
    from services import magnet_download
    for attr in ("aria2_vps", "cd2_offline", "qbt_vps"):
        assert not hasattr(magnet_download, attr), "magnet_download 仍有属性 %s" % attr
    assert hasattr(magnet_download, "xunlei_local"), "死磁力兜底应引用 xunlei_local"


# ---------------------------------------------------------------- A3 / C1–C7
def test_removed_xunlei_routes_unhandled(monkeypatch):
    import api.xunlei as xu
    _quiet_legacy_modules(monkeypatch)
    h = _H()
    for path, method in REMOVED_ROUTES:
        assert xu.handle(h, path, method, {}, {}) is False, "%s 仍被处理" % path


def test_kept_magnet_routes_handled(monkeypatch):
    import threading
    import api.xunlei as xu
    monkeypatch.setitem(xu.config.ENV, "QBT_LOCAL_ENABLED", "1")
    monkeypatch.setitem(xu.config.ENV, "QBT_LOCAL_TRANSFER_DIR", "/tmp/subhub-transfer")
    monkeypatch.setattr(xu, "_launch", lambda *a, **k: (7, False))
    ev = threading.Event()
    monkeypatch.setattr(xu, "_ACTIVE", {"k": {"job_id": 9, "event": ev}})
    h = _H()
    assert xu.handle(h, "/api/xunlei/magnet", "POST", {},
                     {"url": "magnet:?xt=urn:btih:a", "name": "n"}) is True
    assert xu.handle(h, "/api/xunlei/stop", "POST", {}, {"job_id": 9}) is True
    assert ev.is_set()
    assert xu.handle(h, "/api/xunlei/cancel", "POST", {}, {"job_id": 9}) is True


# ---------------------------------------------------------------- A4
def test_fastlocal_route_removed():
    import api.downloads as dl
    assert not hasattr(dl, "_local_upload_allowed")
    h = _H()
    assert dl.handle(h, "/api/downloads/fastlocal", "POST", {}, {}) is False


# ---------------------------------------------------------------- A5
def test_app_startup_has_no_xunlei():
    src = _read("app.py")
    assert "xunlei_trash" not in src
    assert "xunlei_local" not in src
    assert "qbt_vps" not in src
    assert "qbt_local" in src and "cleanup_temp_ttl" in src
    assert "/api/xunlei/trash" not in src


# ---------------------------------------------------------------- A6
def test_runtime_has_no_xunlei_prefix():
    src = _read("api/runtime.py")
    assert "_XUNLEI_KIND_PREFIX" not in src
    assert "_xunlei_active" not in src
    from api import runtime
    assert not hasattr(runtime, "_XUNLEI_KIND_PREFIX")
    assert not hasattr(runtime, "_xunlei_active")
    counts = runtime._counts()
    assert set(("running", "queued", "stopping")) <= set(counts.keys())


# ---------------------------------------------------------------- A7
def test_config_defaults_removed_and_added():
    from core import config
    bad = [k for k in config._DEFAULTS
           if k.startswith(("XUNLEI_", "CD2_OFFLINE_", "ARIA2_", "QBT_VPS_"))
           and k not in _XL_FALLBACK_KEYS]
    assert bad == [], "旧链路默认键仍存在：%s" % bad
    assert config._DEFAULTS.get("XUNLEI_LOCAL_ENABLED") == "1"
    assert config._DEFAULTS.get("QBT_LOCAL_ENABLED") == "0"
    assert config._DEFAULTS.get("QBT_LOCAL_URL") == "http://192.168.1.170:8079"


# ---------------------------------------------------------------- A8
def test_settings_schema_has_no_removed_keys():
    from api import settings as st
    tables = {
        "_ENV_RANGES": set(st._ENV_RANGES),
        "_ENV_FLAGS": set(st._ENV_FLAGS),
        "_ENV_ABS_PATHS": set(st._ENV_ABS_PATHS),
        "_ENV_REL_PATHS": set(st._ENV_REL_PATHS),
        "_LOCAL_ONLY_KEYS": set(st._LOCAL_ONLY_KEYS),
        "_ENV_CHECKS": set(st._ENV_CHECKS),
    }
    for name, keys in tables.items():
        bad = [k for k in keys
               if k.startswith(("XUNLEI_", "CD2_OFFLINE_", "ARIA2_", "QBT_VPS_"))
               and k not in _XL_FALLBACK_KEYS]
        assert bad == [], "%s 仍含旧链路键：%s" % (name, bad)
    assert "QBT_LOCAL_ENABLED" in st._ENV_FLAGS
    assert "QBT_LOCAL_POLL" in st._ENV_RANGES
    assert "QBT_LOCAL_URL" in st._ENV_CHECKS
    assert "QBT_LOCAL_TRANSFER_DIR" in st._ENV_ABS_PATHS
    assert "QBT_LOCAL_URL" in st._LOCAL_ONLY_KEYS
    assert "XUNLEI_LOCAL_ENABLED" in st._ENV_FLAGS
    assert "XUNLEI_LOCAL_POLL" in st._ENV_RANGES
    assert "XUNLEI_LOCAL_BASE" in st._ENV_CHECKS
    assert "XUNLEI_LOCAL_SPOOL" in st._ENV_ABS_PATHS
    assert "XUNLEI_LOCAL_BASE" in st._LOCAL_ONLY_KEYS
    assert "XUNLEI_LOCAL_SPOOL" in st._LOCAL_ONLY_KEYS


# ---------------------------------------------------------------- A9
_FORBIDDEN_FRONTEND = ("xunlei_dl", "xunlei_import", "xunlei_offline",
                       "xunlei_trash_clean", "xunlei_magnet",
                       "/api/xunlei/download", "/api/xunlei/import",
                       "/api/xunlei/offline", "/api/xunlei/trash",
                       "aria2", "ARIA2_", "QBT_VPS", "CD2_OFFLINE",
                       "XUNLEI_", "迅雷云盘")


def _static_texts():
    out = []
    for dirpath, _dirs, files in os.walk(_STATIC):
        for fn in files:
            if not fn.lower().endswith((".js", ".html", ".css")):
                continue
            p = os.path.join(dirpath, fn)
            with open(p, encoding="utf-8") as f:
                out.append((p, f.read()))
    return out


def test_frontend_has_no_removed_chain_copy():
    for path, text in _static_texts():
        low = text.lower()
        for tok in _FORBIDDEN_FRONTEND:
            assert tok.lower() not in low, "%s 仍含 %s" % (path, tok)


# ---------------------------------------------------------------- A10
def test_docs_and_env_example_synced():
    env = _read(".env.example")
    assert "QBT_LOCAL_ENABLED=0" in env
    assert "QBT_LOCAL_URL=http://192.168.1.170:8079" in env
    assert "XUNLEI_LOCAL_ENABLED=1" in env
    for tok in ("ARIA2_", "QBT_VPS_", "CD2_OFFLINE_", "XUNLEI_SPOOL",
                "XUNLEI_TIMEOUT", "XUNLEI_CD2_MOUNT", "XUNLEI_LOCAL_DOWNLOAD_ENABLED"):
        assert tok not in env, ".env.example 仍含 %s" % tok
    readme = open(os.path.join(_REPO, "README.md"), encoding="utf-8").read()
    assert "本机 qBittorrent" in readme
    assert "CD2" in readme
    assert "aria2" not in readme.lower()
    manifest = open(os.path.join(_REPO, "manifest"), encoding="utf-8").read()
    assert "aria2" not in manifest.lower()
    assert "本机 qBittorrent" in manifest
    assert "CD2" in manifest


# ---------------------------------------------------------------- I2
def test_env_example_qbt_local():
    env = _read(".env.example")
    assert "QBT_LOCAL_ENABLED=0" in env
    assert "QBT_LOCAL_URL=http://192.168.1.170:8079" in env
    assert "QBT_LOCAL_TRANSFER_DIR=" in env
    assert "XUNLEI_LOCAL_ENABLED=1" in env
    for tok in ("CD2_OFFLINE_", "ARIA2_", "QBT_VPS_", "XUNLEI_SPOOL",
                "XUNLEI_TIMEOUT", "XUNLEI_CD2_MOUNT", "XUNLEI_LOCAL_DOWNLOAD_ENABLED"):
        assert tok not in env, ".env.example 仍含 %s" % tok


# ---------------------------------------------------------------- I3
def test_docs_mention_qbt_local():
    readme = open(os.path.join(_REPO, "README.md"), encoding="utf-8").read()
    manifest = open(os.path.join(_REPO, "manifest"), encoding="utf-8").read()
    for text in (readme, manifest):
        assert "本机 qBittorrent" in text
        assert "CD2" in text
        assert "aria2" not in text.lower()
