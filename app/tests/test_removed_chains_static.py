# -*- coding: utf-8 -*-
"""删除与静态边界：迅雷 / CD2 离线 / aria2 / VPS qBittorrent 链路，以及手动磁力入口。

v2.52.0 曾允许本机迅雷死链兜底与 qBittorrent 手动磁力下载；v2.55.0 删除订阅磁力补全，
v2.56.0 起手动磁力搜索/粘贴/下载入口与后端链路也彻底移除。
"""
import importlib
import os
import re
import sys

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_REPO = os.path.dirname(_ROOT)
_STATIC = os.path.join(_ROOT, "static")

REMOVED_SERVICE_MODULES = ["xunlei_trash", "cd2_offline",
                           "aria2_vps", "aria2_worker", "qbt_vps",
                           "magnet_search", "magnet_download",
                           "qbt_local", "xunlei_local", "sub_magnet"]
REMOVED_API_MODULES = ["xunlei"]

REMOVED_ROUTES = [("/api/xunlei/download", "POST"),
                  ("/api/xunlei/import", "POST"),
                  ("/api/xunlei/status", "GET"),
                  ("/api/xunlei/tasks", "GET"),
                  ("/api/xunlei/offline", "POST"),
                  ("/api/xunlei/trash", "GET"),
                  ("/api/xunlei/trash/clear", "POST"),
                  ("/api/xunlei/magnet", "POST"),
                  ("/api/xunlei/stop", "POST"),
                  ("/api/xunlei/cancel", "POST"),
                  ("/api/magnet/search", "GET")]

_REMOVED_KEY_PREFIXES = ("XUNLEI_", "QBT_LOCAL_", "QBT_VPS_", "MAGNET_",
                         "CD2_OFFLINE_", "ARIA2_", "PAN123_OFFLINE_",
                         "SUBHUB_MAGNET_", "SUBHUB_XUNLEI_", "SUBHUB_FASTLOCAL_")


class _H:
    def __init__(self):
        self.last = None

    def _json(self, code, obj):
        self.last = (code, obj)


def _read(rel):
    with open(os.path.join(_ROOT, rel), encoding="utf-8") as f:
        return f.read()


# ---------------------------------------------------------------- A1
@pytest.mark.parametrize("name", REMOVED_SERVICE_MODULES)
def test_removed_service_modules_absent(name):
    path = os.path.join(_ROOT, "services", name + ".py")
    assert not os.path.exists(path), "services/%s.py 仍存在" % name
    sys.modules.pop("services." + name, None)
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("services." + name)


@pytest.mark.parametrize("name", REMOVED_API_MODULES)
def test_removed_api_modules_absent(name):
    path = os.path.join(_ROOT, "api", name + ".py")
    assert not os.path.exists(path), "api/%s.py 仍存在" % name
    sys.modules.pop("api." + name, None)
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("api." + name)


# ---------------------------------------------------------------- A2
def test_search_api_no_longer_handles_magnet_route():
    import api.search as search_api
    h = _H()
    assert search_api.handle(h, "/api/magnet/search", "GET", {"q": ["三体"]}, {}) is False
    assert "/api/magnet" not in _read("api/search.py")


def test_jiaofu_magnet_search_helpers_removed():
    from integrations import jiaofu
    for attr in ("search_magnets", "_detail_magnets", "_fetch_magnet_code",
                 "_pick_shows", "_show_season", "_magnet_payload", "_MAGNET_CACHE"):
        assert not hasattr(jiaofu, attr), attr
    # 123 分享搜索仍保留
    assert hasattr(jiaofu, "search_links") and hasattr(jiaofu, "status")


# ---------------------------------------------------------------- A3
def test_removed_routes_unhandled_by_api_groups():
    """任何仍在册的 API 组都不应处理已删除的手动磁力路由。

    不直接 import app（其中 UnixStreamServer 在 Windows 不可用）；从源码解析 _API_GROUPS。
    """
    src = _read("app.py")
    m = re.search(r"_API_GROUPS\s*=\s*\(([^)]*)\)", src)
    assert m, "app.py 缺少 _API_GROUPS"
    names = [x.strip() for x in m.group(1).split(",") if x.strip()]
    alias = {"reap_api": "reap", "source_pick_api": "source_pick",
             "calendar_api": "calendar", "season_renew_api": "season_renew",
             "inspection_api": "inspection"}
    h = _H()
    for name in names:
        modname = alias.get(name, name)
        assert modname != "xunlei", "xunlei API 组仍在 _API_GROUPS"
        mod = importlib.import_module("api." + modname)
        for path, method in REMOVED_ROUTES:
            handled = mod.handle(h, path, method, {}, {}) is True
            assert not handled, "%s 仍被 %s 处理" % (path, name)


# ---------------------------------------------------------------- A4
def test_fastlocal_route_removed():
    import api.downloads as dl
    assert not hasattr(dl, "_local_upload_allowed")
    h = _H()
    assert dl.handle(h, "/api/downloads/fastlocal", "POST", {}, {}) is False


# ---------------------------------------------------------------- A5
def test_app_startup_has_no_xunlei_or_manual_magnet():
    src = _read("app.py")
    for tok in ("xunlei_trash", "xunlei_local", "qbt_vps", "qbt_local",
                "magnet_download", "magnet_search", "xunlei"):
        assert tok not in src, "app.py 仍含 %s" % tok
    assert "cleanup_temp_ttl" not in src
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
def test_config_defaults_removed():
    from core import config
    bad = [k for k in config._DEFAULTS if k.startswith(_REMOVED_KEY_PREFIXES)]
    assert bad == [], "已删除链路默认键仍存在：%s" % bad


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
        bad = [k for k in keys if k.startswith(_REMOVED_KEY_PREFIXES)]
        assert bad == [], "%s 仍含已删除链路键：%s" % (name, bad)
    # 保留的教父 / TMDB 校验仍在
    assert "JIAOFU_COOKIE_FILE" in st._ENV_CHECKS
    assert "TMDB_API_BASE" in st._ENV_CHECKS


# ---------------------------------------------------------------- A9
_FORBIDDEN_FRONTEND = ("xunlei_dl", "xunlei_import", "xunlei_offline",
                       "xunlei_trash_clean", "xunlei_magnet",
                       "/api/xunlei/", "/api/magnet/",
                       "searchMagnet", "openMagnetDownload", "submitMagnet",
                       "jobMagnetStop", "jobMagnetRetry",
                       "MAGNET_SEARCH", "QBT_LOCAL", "XUNLEI_LOCAL",
                       "set-magnet", "magnetres", "qBittorrent",
                       "aria2", "ARIA2_", "QBT_VPS", "CD2_OFFLINE",
                       "XUNLEI_", "迅雷云盘",
                       "min_seeders", "spseeders", "做种",
                       "seeders", "seeders_known", "info_hash")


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
    for tok in ("QBT_LOCAL", "XUNLEI_LOCAL", "MAGNET_SEARCH", "ARIA2_",
                "QBT_VPS_", "CD2_OFFLINE_", "XUNLEI_SPOOL", "XUNLEI_TIMEOUT",
                "XUNLEI_CD2_MOUNT", "XUNLEI_LOCAL_DOWNLOAD_ENABLED"):
        assert tok not in env, ".env.example 仍含 %s" % tok
    readme = open(os.path.join(_REPO, "README.md"), encoding="utf-8").read()
    manifest = open(os.path.join(_REPO, "manifest"), encoding="utf-8").read()
    for name, text in (("README.md", readme), ("manifest", manifest)):
        low = text.lower()
        assert "qBittorrent" not in low, "%s 仍提及 qBittorrent" % name
        assert "磁力" not in text, "%s 仍提及磁力" % name
        assert "aria2" not in low, "%s 仍提及 aria2" % name
        assert "做种" not in text, "%s 仍提及做种" % name


def test_upgrade_and_deploy_purge_removed_modules_and_sync_env_example(tmp_path):
    """原地升级与 --manual 部署都要清理已删模块并同步新的 .env.example。"""
    import shutil
    import subprocess

    targets = {
        "cmd/self_update": open(os.path.join(_REPO, "cmd", "self_update"),
                                encoding="utf-8").read(),
        "deploy_subhub.sh": open(os.path.join(_REPO, "deploy_subhub.sh"),
                                 encoding="utf-8").read(),
    }
    rels = ["api/xunlei.py", "services/qbt_local.py", "services/xunlei_local.py",
            "services/magnet_search.py", "services/magnet_download.py",
            "services/sub_magnet.py"]
    bash = shutil.which("bash")
    for name, txt in targets.items():
        assert "REMOVED_PATHS=(" in txt, "%s 缺少 REMOVED_PATHS" % name
        assert "if ! _purge_removed; then" in txt, "%s 未调用 _purge_removed" % name
        for rel in rels:
            assert rel in txt, "%s 未列出待清理旧模块 %s" % (name, rel)
        inc = txt.find("--include=.env.example")
        if inc < 0:
            inc = txt.find("--include='.env.example'")
        assert inc >= 0, "%s 未放行 .env.example 同步" % name
        exc = txt.find("--exclude=.env.*")
        if exc < 0:
            exc = txt.find("--exclude='.env.*'")
        assert exc > inc, "%s 的 .env.example include 必须在 .env.* exclude 之前" % name
        assert ("--exclude=.env " in txt) or ("--exclude='.env'" in txt), \
            "%s 仍必须排除真实 .env" % name
        if name == "deploy_subhub.sh":
            assert "PREV_VER=" in txt and 'verify_health "$PREV_VER"' in txt, \
                "回滚后的健康校验必须按旧版本断言，避免把健康回滚误报为失败"

    if not bash:
        pytest.skip("bash 不可用，跳过脚本语法与清理函数实测")
    for name, txt in targets.items():
        script_path = os.path.join(_REPO, *name.split("/"))
        assert subprocess.run([bash, "-n", script_path]).returncode == 0, name
        m_paths = re.search(r"REMOVED_PATHS=\((.*?)\)", txt, re.S)
        m_fn = re.search(r"_purge_removed\s*\(\)\s*\{(.*?)\n\}", txt, re.S)
        assert m_paths and m_fn, name
        dest = tmp_path / name.replace("/", "_").replace(".", "_")
        for rel in rels:
            (dest / rel).parent.mkdir(parents=True, exist_ok=True)
            (dest / rel).write_text("old", encoding="utf-8")
            pyc = dest / os.path.dirname(rel) / "__pycache__" / (
                os.path.basename(rel)[:-3] + ".cpython-311.pyc")
            pyc.parent.mkdir(parents=True, exist_ok=True)
            pyc.write_bytes(b"old")
        keep_pyc = dest / "services" / "__pycache__" / "keep.cpython-311.pyc"
        keep_pyc.write_bytes(b"keep")
        cloud_pyc = (dest / "services" / "clouds" / "__pycache__" /
                     "xunlei.cpython-311.pyc")
        cloud_pyc.parent.mkdir(parents=True, exist_ok=True)
        cloud_pyc.write_bytes(b"keep")
        keep_env = dest / ".env"
        keep_env.write_text("KEEP=1\n", encoding="utf-8")
        snippet = ('APPDEST="$TEST_APPDEST"\nREMOVED_PATHS=(%s)\n'
                   '_purge_removed() {%s\n}\n_purge_removed\n'
                   % (m_paths.group(1), m_fn.group(1)))
        env = dict(os.environ, TEST_APPDEST=dest.as_posix())
        r = subprocess.run([bash, "-c", snippet], env=env)
        assert r.returncode == 0, name
        for rel in rels:
            assert not (dest / rel).exists(), "%s 未清理 %s" % (name, rel)
            pyc_dir = dest / os.path.dirname(rel) / "__pycache__"
            base = os.path.basename(rel)[:-3]
            if pyc_dir.exists():
                assert not list(pyc_dir.glob(base + ".*.pyc"))
        assert keep_pyc.exists(), name
        assert cloud_pyc.exists(), name
        assert keep_env.exists(), name
