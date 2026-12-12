# -*- coding: utf-8 -*-
"""v2.24.1 Phase11：配置安全默认与可配置性收口（R1–R5）回归测试。

覆盖：
- R1：PAN_TRANSFER_SOURCES 默认只含 123（迅雷链路不再默认开启）。
- R2：QBT_LOCAL_ENABLED 默认关闭；WebUI 凭据默认置空；启用但缺配置时抛清晰
  RuntimeError（含缺失键名），不静默回退到别的后端。
- R3：/api/settings 保存期语义校验（绝对路径/`..`/空白、http(s)、开关 0/1），
  命中即拒绝并给明确中文错误。
- R4：五个运行参数进入 _DEFAULTS + 数值范围校验，POST 不再静默忽略。
- R5：magnet_download 文档与实际门控一致（单后端、不回退）。
"""
import os

import pytest

from core import config
from services import qbt_local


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
def test_r2_qbt_local_defaults_are_off_and_empty(monkeypatch):
    assert config._DEFAULTS["QBT_LOCAL_ENABLED"] == "0"
    assert config._DEFAULTS["QBT_LOCAL_URL"] == "http://192.168.1.170:8079"
    assert config._DEFAULTS["QBT_LOCAL_USER"] == ""
    assert config._DEFAULTS["QBT_LOCAL_PASS"] == ""
    assert config._DEFAULTS["QBT_LOCAL_TRANSFER_DIR"] == ""
    for k in ("QBT_LOCAL_ENABLED", "QBT_LOCAL_URL", "QBT_LOCAL_USER",
              "QBT_LOCAL_PASS", "QBT_LOCAL_TRANSFER_DIR"):
        monkeypatch.setitem(config.ENV, k, config._DEFAULTS[k])
    assert qbt_local.enabled() is False


def test_r2_required_config_lists_missing_keys(monkeypatch):
    monkeypatch.setitem(config.ENV, "QBT_LOCAL_ENABLED", "1")
    monkeypatch.setitem(config.ENV, "QBT_LOCAL_TRANSFER_DIR", "")
    assert qbt_local.check_required_config() == ["QBT_LOCAL_TRANSFER_DIR"]
    with pytest.raises(RuntimeError) as ei:
        qbt_local.require_config()
    msg = str(ei.value)
    assert "QBT_LOCAL_TRANSFER_DIR" in msg and "请在" in msg


def test_r2_run_job_config_error_is_readable_and_no_fallback(monkeypatch, fresh_db):
    monkeypatch.setitem(config.ENV, "QBT_LOCAL_ENABLED", "1")
    monkeypatch.setitem(config.ENV, "QBT_LOCAL_TRANSFER_DIR", "")
    out = qbt_local.run_job(1, "magnet:?xt=urn:btih:x", "n", "电影")
    assert out["ok"] is False
    assert "QBT_LOCAL_TRANSFER_DIR" in out["error"]
    assert not out.get("fallback") and not out.get("fallback_from")
    assert out["detail"]["phase"] == "qbt_config"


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
    h = _post(monkeypatch, tmp_path, "QBT_LOCAL_DOWNLOAD_DIR", "vol/qb2")
    assert h.obj["ok"] is False and "绝对路径" in h.obj["error"]
    h = _post(monkeypatch, tmp_path, "QBT_LOCAL_DOWNLOAD_DIR", "/vol/../etc/x")
    assert h.obj["ok"] is False and ".." in h.obj["error"]
    h = _post(monkeypatch, tmp_path, "QBT_LOCAL_DOWNLOAD_DIR", "/vol/qb 2")
    assert h.obj["ok"] is False and "空白" in h.obj["error"]


def test_r3_transfer_dir_optional_but_must_be_absolute(monkeypatch, tmp_path):
    # 留空 = 未配置（提交磁力时才提示补齐）；非空必须是绝对路径。
    h = _post(monkeypatch, tmp_path, "QBT_LOCAL_TRANSFER_DIR", "")
    assert h.obj["ok"] is not False, h.obj
    h = _post(monkeypatch, tmp_path, "QBT_LOCAL_TRANSFER_DIR", "/vol/transfer")
    assert h.obj["ok"] is not False, h.obj
    h = _post(monkeypatch, tmp_path, "QBT_LOCAL_TRANSFER_DIR", "transfer")
    assert h.obj["ok"] is False and "绝对路径" in h.obj["error"]


def test_r3_qbt_url_requires_http(monkeypatch, tmp_path):
    h = _post(monkeypatch, tmp_path, "QBT_LOCAL_URL", "ftp://127.0.0.1:8091")
    assert h.obj["ok"] is False and "http://" in h.obj["error"]
    h = _post(monkeypatch, tmp_path, "QBT_LOCAL_URL", "http://127.0.0.1:8091")
    assert h.obj["ok"] is not False


def test_r3_switches_are_binary(monkeypatch, tmp_path):
    for key in ("SUBHUB_ENABLE_LEGACY_DOWNLOADER", "QBT_LOCAL_ENABLED",
                "SUBHUB_REQUIRE_AUTH"):
        h = _post(monkeypatch, tmp_path, key, "on")
        assert h.obj["ok"] is False and "只能是 0 或 1" in h.obj["error"], key


def test_r3_post_never_writes_source_env(monkeypatch, tmp_path):
    """P1 回归：保存设置只写 SUBHUB_ENV 指向的临时文件，源 .env 必须逐字节不变。"""
    import os as _os
    from api import settings as st
    src = _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))), ".env")
    before = open(src, "rb").read() if _os.path.exists(src) else None
    monkeypatch.setenv("SUBHUB_ENV", str(tmp_path / ".env"))
    monkeypatch.setitem(config.ENV, "QBT_LOCAL_URL", "")
    h = _H()
    st.handle(h, "/api/settings", "POST", {}, {"QBT_LOCAL_URL": "http://127.0.0.1:8091"})
    assert h.obj["ok"] is not False
    after = open(src, "rb").read() if _os.path.exists(src) else None
    assert after == before, "源 .env 被测试写入污染"
    tmp_env = tmp_path / ".env"
    assert tmp_env.exists(), "写入未落到 SUBHUB_ENV 指定的临时文件"
    assert "QBT_LOCAL_URL=http://127.0.0.1:8091" in tmp_env.read_text(encoding="utf-8")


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


# ────────────────────────── R5 ──────────────────────────
def test_r5_magnet_download_docstring_matches_gating():
    from services import magnet_download
    doc = magnet_download.__doc__ or ""
    assert "qBittorrent" in doc and "QBT_LOCAL_ENABLED=0" in doc
    assert "不回退" in doc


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
