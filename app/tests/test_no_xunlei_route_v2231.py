# -*- coding: utf-8 -*-
"""Phase8：彻底停用迅雷云盘链路（磁力 CD2 离线回退开关）回归。

覆盖：
1. 默认 CD2_OFFLINE_ENABLED=0 → qbt 失败不回退 cd2_offline，直接失败并给出可读文案；
2. 显式 CD2_OFFLINE_ENABLED=1 → 仍可回退 CD2（兼容保留）；
3. qbt 关闭 + CD2 停用 → 可读错误，且绝不调用 xunlei_local.run_job；
4. api/xunlei /api/xunlei/magnet 的 mode 与实际链路一致（qbt_vps / qbt_vps_then_cd2 /
   nas_xunlei / cd2_offline），全关时 503；/api/xunlei/offline 停用时 403；
5. core/config 默认值为 "0"，api/settings 保存非法值被拒。
"""
import threading

import pytest

import api.xunlei as xu
from core import config
from services import magnet_download


class _H:
    def __init__(self):
        self.last = None

    def _json(self, code, obj):
        self.last = (code, obj)


def _no_job(*a, **k):
    return None


def _boom(what):
    def _f(*a, **k):
        raise AssertionError("不应调用 %s" % what)
    return _f


# ---------------------------------------------------------------- config 默认值


def test_config_default_cd2_offline_disabled():
    assert config._DEFAULTS.get("CD2_OFFLINE_ENABLED") == "0"
    assert config.g("CD2_OFFLINE_ENABLED", "0") == "0"


def test_settings_rejects_non_binary_cd2_offline(monkeypatch):
    import api.settings as st
    h = _H()
    monkeypatch.setitem(st.config.ENV, "CD2_OFFLINE_ENABLED", "0")
    assert st.handle(h, "/api/settings", "POST", {}, {"CD2_OFFLINE_ENABLED": "yes"}) is True
    assert h.last[0] == 200 and h.last[1]["ok"] is False
    assert "CD2_OFFLINE_ENABLED" in h.last[1]["error"]


# ---------------------------------------------------------------- magnet_download


def test_default_no_cd2_fallback_on_qbt_failure(monkeypatch):
    monkeypatch.setitem(magnet_download.config.ENV, "XUNLEI_LOCAL_DOWNLOAD_ENABLED", "0")
    monkeypatch.setitem(magnet_download.config.ENV, "QBT_VPS_ENABLED", "1")
    monkeypatch.setitem(magnet_download.config.ENV, "CD2_OFFLINE_ENABLED", "0")
    monkeypatch.setattr(magnet_download.db, "update_job", _no_job)
    monkeypatch.setattr(magnet_download.db, "set_job_remote", _no_job)
    monkeypatch.setattr(magnet_download.qbt_vps, "run_job",
                        lambda *a, **k: {"ok": False, "fallback": True, "error": "VPS 无种子"})
    monkeypatch.setattr(magnet_download.cd2_offline, "run_job", _boom("cd2_offline"))
    monkeypatch.setattr(magnet_download.xunlei_local, "run_job", _boom("xunlei_local"))

    r = magnet_download.run_job(101, "magnet:?xt=urn:btih:a", "a", "动画电影")
    assert r["ok"] is False
    assert r["error"] == "VPS qBittorrent 失败；迅雷云盘 CD2 离线路径已停用（CD2_OFFLINE_ENABLED=0）"
    # detail 保留回退上下文，便于排障
    assert r["detail"]["fallback_from"] == "qbt_vps"
    assert "VPS 无种子" in r["detail"]["fallback_error"]
    assert r["detail"]["cd2_offline_enabled"] is False


def test_explicit_enable_allows_cd2_fallback(monkeypatch):
    monkeypatch.setitem(magnet_download.config.ENV, "XUNLEI_LOCAL_DOWNLOAD_ENABLED", "0")
    monkeypatch.setitem(magnet_download.config.ENV, "QBT_VPS_ENABLED", "1")
    monkeypatch.setitem(magnet_download.config.ENV, "CD2_OFFLINE_ENABLED", "1")
    monkeypatch.setattr(magnet_download.db, "update_job", _no_job)
    monkeypatch.setattr(magnet_download.db, "set_job_remote", _no_job)
    monkeypatch.setattr(magnet_download.qbt_vps, "run_job",
                        lambda *a, **k: {"ok": False, "fallback": True, "error": "VPS 无种子"})
    monkeypatch.setattr(magnet_download.cd2_offline, "run_job",
                        lambda *a, **k: {"ok": True, "msg": "CD2完成"})
    r = magnet_download.run_job(102, "magnet:?xt=urn:btih:b", "b", "动画电影")
    assert r["ok"] is True
    assert r["fallback_from"] == "qbt_vps"
    assert "VPS 无种子" in r["qbt_error"]


def test_all_routes_off_returns_readable_error(monkeypatch):
    monkeypatch.setitem(magnet_download.config.ENV, "XUNLEI_LOCAL_DOWNLOAD_ENABLED", "0")
    monkeypatch.setitem(magnet_download.config.ENV, "QBT_VPS_ENABLED", "0")
    monkeypatch.setitem(magnet_download.config.ENV, "CD2_OFFLINE_ENABLED", "0")
    monkeypatch.setattr(magnet_download.db, "update_job", _no_job)
    monkeypatch.setattr(magnet_download.cd2_offline, "run_job", _boom("cd2_offline"))
    monkeypatch.setattr(magnet_download.xunlei_local, "run_job", _boom("xunlei_local"))
    r = magnet_download.run_job(103, "magnet:?xt=urn:btih:c", "c", "动画电影")
    assert r["ok"] is False
    assert "QBT_VPS_ENABLED=0" in r["error"]
    assert "迅雷云盘 CD2 离线路径已停用（CD2_OFFLINE_ENABLED=0）" in r["error"]


def test_nas_xunlei_failure_does_not_fall_back_when_cd2_disabled(monkeypatch):
    monkeypatch.setitem(magnet_download.config.ENV, "XUNLEI_LOCAL_DOWNLOAD_ENABLED", "1")
    monkeypatch.setitem(magnet_download.config.ENV, "QBT_VPS_ENABLED", "0")
    monkeypatch.setitem(magnet_download.config.ENV, "CD2_OFFLINE_ENABLED", "0")
    monkeypatch.setattr(magnet_download.db, "update_job", _no_job)
    monkeypatch.setattr(magnet_download.xunlei_local, "run_job",
                        lambda *a, **k: {"ok": False, "fallback": True,
                                         "reason": "local_slow", "error": "太慢"})
    monkeypatch.setattr(magnet_download.cd2_offline, "run_job", _boom("cd2_offline"))
    r = magnet_download.run_job(104, "magnet:?xt=urn:btih:d", "d", "动画电影")
    assert r["ok"] is False
    assert "已停用" in r["error"]
    assert r["detail"]["fallback_from"] == "nas_xunlei"
    assert r["detail"]["fallback_reason"] == "local_slow"


# ---------------------------------------------------------------- api/xunlei mode


def _launch_stub(captured):
    def _l(kind, target, dedup, runner):
        captured["runner"] = runner
        captured["kind"] = kind
        return 7, False
    return _l


def test_magnet_mode_is_qbt_vps_when_cd2_disabled(monkeypatch):
    monkeypatch.setattr(xu, "_local_download_enabled", lambda: False)
    monkeypatch.setitem(xu.config.ENV, "QBT_VPS_ENABLED", "1")
    monkeypatch.setitem(xu.config.ENV, "CD2_OFFLINE_ENABLED", "0")
    captured = {}
    monkeypatch.setattr(xu, "_launch", _launch_stub(captured))
    called = []
    monkeypatch.setattr(xu.magnet_download, "run_job",
                        lambda *a, **k: called.append(a) or {"ok": True})
    h = _H()
    assert xu.handle(h, "/api/xunlei/magnet", "POST", {}, {"url": "magnet:?xt=urn:btih:e", "name": "n"}) is True
    assert h.last[0] == 200
    assert h.last[1]["mode"] == "qbt_vps"
    out = captured["runner"](7, threading.Event())
    assert out["ok"] is True and called


def test_magnet_mode_is_qbt_vps_then_cd2_when_enabled(monkeypatch):
    monkeypatch.setattr(xu, "_local_download_enabled", lambda: False)
    monkeypatch.setitem(xu.config.ENV, "QBT_VPS_ENABLED", "1")
    monkeypatch.setitem(xu.config.ENV, "CD2_OFFLINE_ENABLED", "1")
    monkeypatch.setattr(xu, "_launch", _launch_stub({}))
    h = _H()
    assert xu.handle(h, "/api/xunlei/magnet", "POST", {}, {"url": "magnet:?xt=urn:btih:f"}) is True
    assert h.last[1]["mode"] == "qbt_vps_then_cd2"


def test_magnet_mode_is_nas_xunlei_without_cd2(monkeypatch):
    monkeypatch.setattr(xu, "_local_download_enabled", lambda: True)
    monkeypatch.setitem(xu.config.ENV, "QBT_VPS_ENABLED", "1")
    monkeypatch.setitem(xu.config.ENV, "CD2_OFFLINE_ENABLED", "0")
    monkeypatch.setattr(xu, "_launch", _launch_stub({}))
    h = _H()
    assert xu.handle(h, "/api/xunlei/magnet", "POST", {}, {"url": "magnet:?xt=urn:btih:g"}) is True
    assert h.last[1]["mode"] == "nas_xunlei"


def test_magnet_mode_is_cd2_offline_when_only_cd2(monkeypatch):
    monkeypatch.setattr(xu, "_local_download_enabled", lambda: False)
    monkeypatch.setitem(xu.config.ENV, "QBT_VPS_ENABLED", "0")
    monkeypatch.setitem(xu.config.ENV, "CD2_OFFLINE_ENABLED", "1")
    monkeypatch.setattr(xu, "_launch", _launch_stub({}))
    h = _H()
    assert xu.handle(h, "/api/xunlei/magnet", "POST", {}, {"url": "magnet:?xt=urn:btih:h"}) is True
    assert h.last[1]["mode"] == "cd2_offline"


def test_magnet_route_503_when_all_disabled(monkeypatch):
    monkeypatch.setattr(xu, "_local_download_enabled", lambda: False)
    monkeypatch.setitem(xu.config.ENV, "QBT_VPS_ENABLED", "0")
    monkeypatch.setitem(xu.config.ENV, "CD2_OFFLINE_ENABLED", "0")
    launched = []
    monkeypatch.setattr(xu, "_launch", lambda *a, **k: launched.append(a) or (7, False))
    h = _H()
    assert xu.handle(h, "/api/xunlei/magnet", "POST", {}, {"url": "magnet:?xt=urn:btih:i"}) is True
    assert h.last[0] == 503
    assert "不可用" in h.last[1]["error"] and "已停用" in h.last[1]["error"]
    assert launched == []  # 不建必然失败的 job


def test_offline_route_403_when_cd2_disabled(monkeypatch):
    monkeypatch.setitem(xu.config.ENV, "CD2_OFFLINE_ENABLED", "0")
    launched = []
    monkeypatch.setattr(xu, "_launch", lambda *a, **k: launched.append(a) or (7, False))
    h = _H()
    assert xu.handle(h, "/api/xunlei/offline", "POST", {}, {"url": "magnet:?xt=urn:btih:j"}) is True
    assert h.last[0] == 403
    assert "已停用" in h.last[1]["error"]
    assert "请使用 VPS qBittorrent 磁力下载" in h.last[1]["error"]
    assert launched == []


def test_offline_route_ok_when_cd2_enabled(monkeypatch):
    monkeypatch.setitem(xu.config.ENV, "CD2_OFFLINE_ENABLED", "1")
    monkeypatch.setattr(xu, "_launch", _launch_stub({}))
    h = _H()
    assert xu.handle(h, "/api/xunlei/offline", "POST", {}, {"url": "magnet:?xt=urn:btih:k"}) is True
    assert h.last[0] == 200 and h.last[1]["mode"] == "cd2_offline"


def test_download_and_import_403_text_unchanged(monkeypatch):
    monkeypatch.setattr(xu, "_local_download_enabled", lambda: False)
    h = _H()
    assert xu.handle(h, "/api/xunlei/download", "POST", {}, {"url": "magnet:?xt=urn:btih:l"}) is True
    assert h.last[0] == 403 and "请使用 VPS qBittorrent 磁力下载" in h.last[1]["error"]
    h2 = _H()
    assert xu.handle(h2, "/api/xunlei/import", "POST", {}, {"path": "/tmp/x.mkv"}) is True
    assert h2.last[0] == 403 and "请使用 VPS qBittorrent 磁力下载" in h2.last[1]["error"]
