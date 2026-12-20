# -*- coding: utf-8 -*-
"""v2.24.1 Phase11：配置安全默认与可配置性收口（R1–R5）回归测试。

覆盖：
- R1：PAN_TRANSFER_SOURCES 默认只含 123（迅雷链路不再默认开启）。
- R2：v2.56.0 起手动磁力下载与搜索配置键已移除（QBT_LOCAL_* / MAGNET_SEARCH_* 缺席）。
- R3：/api/settings 保存期语义校验（绝对路径/`..`/空白、http(s)、开关 0/1），
  命中即拒绝并给明确中文错误。
- R4：五个运行参数进入 _DEFAULTS + 数值范围校验，POST 不再静默忽略。
"""
import os

import pytest

from core import config


class _H:
    def __init__(self, addr=("127.0.0.1", 12345)):
        self.client_address = addr
        self.code = None
        self.obj = None

    def _json(self, code, obj):
        self.code = code
        self.obj = obj
        return True


# ────────────────────────── R1 ──────────────────────────
def test_r1_default_transfer_sources_is_123_only(monkeypatch):
    assert config._DEFAULTS["PAN_TRANSFER_SOURCES"] == "123"
    from services import transfer
    monkeypatch.setitem(config.ENV, "PAN_TRANSFER_SOURCES",
                        config._DEFAULTS["PAN_TRANSFER_SOURCES"])
    assert transfer._transfer_sources() == ["123"]
    assert transfer._src_allowed("123") is True
    assert transfer._src_allowed("xunlei") is False
    assert transfer._xl_enabled() is False


# ────────────────────────── R2 ──────────────────────────
def test_r2_manual_magnet_config_defaults_removed():
    for k in config._DEFAULTS:
        assert not k.startswith(("QBT_LOCAL_", "XUNLEI_LOCAL_", "MAGNET_SEARCH_")), k


def test_r2_removed_env_keys_ignored_on_load(tmp_path, monkeypatch):
    removed = ("QBT_LOCAL_URL", "XUNLEI_LOCAL_ENABLED", "MAGNET_SEARCH_TIMEOUT",
               "CD2_OFFLINE_ENABLED", "ARIA2_VPS_ENABLED", "QBT_VPS_ENABLED",
               "MAGNET_MAX_PACK_GB", "MAGNET_MOVED_TTL_H", "XUNLEI_SPOOL",
               "MAGNET_MIN_SIZE_MB", "MAGNET_DEAD_RETRY_ROUNDS", "MAGNET_RETRY_H",
               "MAGNET_PENDING_RETRY_MIN", "MAGNET_INFRA_RETRY_MIN",
               "SUBHUB_MAGNET_WORKERS", "SUBHUB_XUNLEI_WORKERS",
               "SUBHUB_FASTLOCAL_ROOTS", "PAN123_OFFLINE_ENABLED")
    p = tmp_path / ".env"
    p.write_text("KEEP_TEST_KEY=ok\n" + "\n".join("%s=1" % k for k in removed) + "\n",
                 encoding="utf-8")
    monkeypatch.setenv("SUBHUB_ENV", str(p))
    d = config._build_env(config._DEFAULTS)
    for k in removed:
        assert k not in d, k
    assert d.get("KEEP_TEST_KEY") == "ok"


def test_r2_g_ignores_removed_process_env(monkeypatch):
    for k in ("QBT_LOCAL_URL", "MAGNET_RETRY_H", "SUBHUB_MAGNET_WORKERS",
              "PAN123_OFFLINE_ENABLED", "XUNLEI_TRASH_AUTO"):
        monkeypatch.setenv(k, "1")
        assert config.g(k, "default") == "default", k


def test_r2_settings_write_drops_removed_env_keys(tmp_path):
    from api import settings as st
    p = tmp_path / ".env"
    p.write_text("QBT_LOCAL_URL=http://127.0.0.1:8080\nXUNLEI_LOCAL_ENABLED=1\n"
                 "PAN123_OFFLINE_TIMEOUT=5\nKEEP=old\n", encoding="utf-8")
    st._write_env_kv(str(p), {"KEEP": "new", "MAGNET_RETRY_H": "99",
                              "SUBHUB_MAGNET_WORKERS": "4"})
    txt = p.read_text(encoding="utf-8")
    for k in ("QBT_LOCAL_URL", "XUNLEI_LOCAL_ENABLED", "PAN123_OFFLINE_TIMEOUT",
              "MAGNET_RETRY_H", "SUBHUB_MAGNET_WORKERS"):
        assert k not in txt, k
    assert "KEEP=new" in txt


def test_r2_reload_hides_removed_keys_from_env_and_settings_api(tmp_path, monkeypatch):
    from api import settings as st
    p = tmp_path / ".env"
    p.write_text("QBT_LOCAL_URL=http://127.0.0.1:8080\nKEEP_TEST_KEY=ok\n", encoding="utf-8")
    monkeypatch.setenv("SUBHUB_ENV", str(p))
    monkeypatch.setattr(config, "_ENV_PATH", str(tmp_path / "missing.env"))
    config.reload()
    assert "QBT_LOCAL_URL" not in config.ENV
    assert config.ENV.get("KEEP_TEST_KEY") == "ok"
    h = _H()
    st.handle(h, "/api/settings", "GET", {}, {})
    assert h.code == 200 and "QBT_LOCAL_URL" not in h.obj


# ────────────────────────── R3 ──────────────────────────
def _post(monkeypatch, tmp_path, key, value):
    """P1：把 .env 写入重定向到 tmp_path，测试绝不触碰源/生产 .env。"""
    from api import settings as st
    monkeypatch.setenv("SUBHUB_ENV", str(tmp_path / ".env"))
    monkeypatch.setitem(config.ENV, key, "")
    h = _H()
    st.handle(h, "/api/settings", "POST", {}, {key: value})
    return h


def test_r3_abs_path_rejects_relative_and_traversal(monkeypatch, tmp_path):
    h = _post(monkeypatch, tmp_path, "JIAOFU_COOKIE_FILE", "vol/cookies.json")
    assert h.obj["ok"] is False and "绝对路径" in h.obj["error"]
    h = _post(monkeypatch, tmp_path, "JIAOFU_COOKIE_FILE", "/vol/../etc/x")
    assert h.obj["ok"] is False and ".." in h.obj["error"]
    h = _post(monkeypatch, tmp_path, "JIAOFU_COOKIE_FILE", "/vol/cookie s.json")
    assert h.obj["ok"] is False and "空白" in h.obj["error"]


def test_r3_optional_abs_path_allows_empty(monkeypatch, tmp_path):
    # JIAOFU_COOKIE_FILE 允许留空（使用默认路径）；非空必须是绝对路径。
    h = _post(monkeypatch, tmp_path, "JIAOFU_COOKIE_FILE", "")
    assert h.obj["ok"] is not False, h.obj
    h = _post(monkeypatch, tmp_path, "JIAOFU_COOKIE_FILE", "/vol/jiaofu_cookies.json")
    assert h.obj["ok"] is not False, h.obj
    h = _post(monkeypatch, tmp_path, "JIAOFU_COOKIE_FILE", "jiaofu_cookies.json")
    assert h.obj["ok"] is False and "绝对路径" in h.obj["error"]


def test_r3_http_url_requires_http(monkeypatch, tmp_path):
    h = _post(monkeypatch, tmp_path, "TMDB_API_BASE", "ftp://api.example.com")
    assert h.obj["ok"] is False and "http://" in h.obj["error"]
    h = _post(monkeypatch, tmp_path, "TMDB_API_BASE", "http://127.0.0.1:8091")
    assert h.obj["ok"] is not False


def test_r3_switches_are_binary(monkeypatch, tmp_path):
    for key in ("SUBHUB_ENABLE_LEGACY_DOWNLOADER", "SUBHUB_REQUIRE_AUTH"):
        h = _post(monkeypatch, tmp_path, key, "on")
        assert h.obj["ok"] is False and "只能是 0 或 1" in h.obj["error"], key


def test_r3_post_never_writes_source_env(monkeypatch, tmp_path):
    """P1 回归：保存设置只写 SUBHUB_ENV 指向的临时文件，源 .env 必须逐字节不变。"""
    import os as _os
    from api import settings as st
    src = _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))), ".env")
    before = open(src, "rb").read() if _os.path.exists(src) else None
    monkeypatch.setenv("SUBHUB_ENV", str(tmp_path / ".env"))
    monkeypatch.setitem(config.ENV, "JIAOFU_COOKIE_FILE", "")
    h = _H()
    st.handle(h, "/api/settings", "POST", {}, {"JIAOFU_COOKIE_FILE": "/tmp/subhub-cookies.json"})
    assert h.obj["ok"] is not False
    after = open(src, "rb").read() if _os.path.exists(src) else None
    assert after == before, "源 .env 被测试写入污染"
    tmp_env = tmp_path / ".env"
    assert tmp_env.exists(), "写入未落到 SUBHUB_ENV 指定的临时文件"
    assert "JIAOFU_COOKIE_FILE=/tmp/subhub-cookies.json" in tmp_env.read_text(encoding="utf-8")


# ────────────────────────── R4 ──────────────────────────
_R4_KEYS = {
    "SUBHUB_ENABLE_LEGACY_DOWNLOADER": ("0", None),
    "SUBHUB_BATCH_PLAN_WAIT": ("8", (3, 10)),
    "SUBHUB_META_WARM_INTERVAL": ("600", (60, 86400)),
    "STRM_WAIT_TIMEOUT": ("300", (30, 3600)),
    "SUBHUB_SOCK_TIMEOUT": ("30", (5, 300)),
}


def test_r4_keys_are_declared_defaults_and_ranges():
    from api import settings as st
    for k, (default, rng) in _R4_KEYS.items():
        assert config._DEFAULTS[k] == default, k
        if rng:
            assert st._ENV_RANGES[k] == rng, k


def test_r4_post_no_longer_silently_ignored(monkeypatch, tmp_path):
    # 越界必须被拒绝（此前因 k not in ENV 被静默丢弃，前端以为已保存）
    h = _post(monkeypatch, tmp_path, "SUBHUB_SOCK_TIMEOUT", "1")
    assert h.obj["ok"] is False and "越界" in h.obj["error"]
    h = _post(monkeypatch, tmp_path, "SUBHUB_BATCH_PLAN_WAIT", "99")
    assert h.obj["ok"] is False and "越界" in h.obj["error"]
    h = _post(monkeypatch, tmp_path, "SUBHUB_META_WARM_INTERVAL", "abc")
    assert h.obj["ok"] is False and "越界" in h.obj["error"]


def test_r4_settings_ui_exposes_new_keys():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    js = open(os.path.join(root, "static/js/pages/settings.js"), encoding="utf-8").read()
    assert "SUBHUB_ENABLE_LEGACY_DOWNLOADER" in js
    assert "旧直链下载器" in js
    for k in ("SUBHUB_BATCH_PLAN_WAIT", "SUBHUB_META_WARM_INTERVAL",
              "STRM_WAIT_TIMEOUT", "SUBHUB_SOCK_TIMEOUT"):
        assert k in js, k
    assert "RUN_KEYS" in js and "DL_KEYS" in js


def test_r3_bind_accepts_all_interfaces_and_requires_restart(monkeypatch, tmp_path):
    h = _post(monkeypatch, tmp_path, "SUBHUB_BIND", "0.0.0.0")
    assert h.obj.get("ok") is True, h.obj
    assert h.obj.get("restart_required") is True
    h = _post(monkeypatch, tmp_path, "SUBHUB_BIND", "not a host")
    assert h.obj.get("ok") is False and "IP 或域名" in h.obj.get("error", "")
    h = _post(monkeypatch, tmp_path, "SUBHUB_BIND", "localhost")
    assert h.obj.get("ok") is True, h.obj


# ────────────────────────── P1-7 热更新诚实性 ──────────────────────────
def test_p17_subhub_auto_syncs_auto_state(monkeypatch, tmp_path):
    """改 SUBHUB_AUTO 必须同步调度器实际读取的 AUTO_STATE，且 hot_reloaded 不谎报重启需求。"""
    from api import settings as st
    from core import state
    _orig = state.AUTO_STATE.get("auto")
    try:
        h = _post(monkeypatch, tmp_path, "SUBHUB_AUTO", "1")
        assert h.obj.get("ok") is True, h.obj
        assert state.AUTO_STATE["auto"] is True
        assert h.obj.get("restart_required") is False
        assert h.obj.get("hot_reloaded") is True
        h = _post(monkeypatch, tmp_path, "SUBHUB_AUTO", "0")
        assert state.AUTO_STATE["auto"] is False
    finally:
        state.AUTO_STATE["auto"] = _orig


def test_p17_frozen_key_reports_restart_required(monkeypatch, tmp_path):
    """STRM_ROOT 是导入期固化常量，改动后 hot_reloaded 必须为 False、restart_required True。"""
    h = _post(monkeypatch, tmp_path, "STRM_ROOT", "/tmp/strm-p17")
    assert h.obj.get("ok") is True, h.obj
    assert h.obj.get("restart_required") is True
    assert h.obj.get("hot_reloaded") is False
