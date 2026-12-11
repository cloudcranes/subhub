# -*- coding: utf-8 -*-
"""磁力下载编排：VPS qBittorrent 优先；本机链路与 CD2 离线回退均需显式开启。

Phase8：迅雷云盘 CD2 离线路径默认停用（CD2_OFFLINE_ENABLED=0）。本文件保留的
「回退 CD2」断言全部在显式开启 CD2_OFFLINE_ENABLED=1 的前提下验证；默认不回退的
行为由 tests/test_no_xunlei_route_v2231.py 覆盖。
"""
import pytest
from services import magnet_download


@pytest.fixture(autouse=True)
def _legacy_local_path(monkeypatch):
    # 这批用例验证「本机迅雷 → CD2 回退」旧链路，因此显式开启本机开关与 CD2 离线开关。
    monkeypatch.setitem(magnet_download.config.ENV, "XUNLEI_LOCAL_DOWNLOAD_ENABLED", "1")
    monkeypatch.setitem(magnet_download.config.ENV, "QBT_VPS_ENABLED", "0")
    monkeypatch.setitem(magnet_download.config.ENV, "CD2_OFFLINE_ENABLED", "1")


def _no_job(*a, **k):
    return None


def test_local_success_does_not_touch_cd2(monkeypatch):
    monkeypatch.setattr(magnet_download.db, "update_job", _no_job)
    monkeypatch.setattr(magnet_download.xunlei_local, "run_job",
                        lambda *a, **k: {"ok": True, "msg": "本地完成"})
    monkeypatch.setattr(magnet_download.cd2_offline, "run_job",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("不应调用 CD2")))
    r = magnet_download.run_job(1, "magnet:?xt=urn:btih:abc", "x", "动画电影")
    assert r["ok"] is True


def test_slow_local_falls_back_to_cd2(monkeypatch):
    monkeypatch.setattr(magnet_download.db, "update_job", _no_job)
    monkeypatch.setattr(magnet_download.xunlei_local, "run_job",
                        lambda *a, **k: {"ok": False, "fallback": True,
                                         "reason": "local_slow", "error": "太慢"})
    monkeypatch.setattr(magnet_download.cd2_offline, "run_job",
                        lambda *a, **k: {"ok": True, "msg": "CD2完成"})
    r = magnet_download.run_job(2, "magnet:?xt=urn:btih:def", "y", "电影")
    assert r["ok"] is True
    assert r["fallback_from"] == "nas_xunlei"
    assert r["fallback_reason"] == "local_slow"


def test_both_paths_fail_reports_both(monkeypatch):
    monkeypatch.setattr(magnet_download.db, "update_job", _no_job)
    monkeypatch.setattr(magnet_download.xunlei_local, "run_job",
                        lambda *a, **k: {"ok": False, "fallback": True,
                                         "reason": "local_submit_failed", "error": "额度不足"})
    monkeypatch.setattr(magnet_download.cd2_offline, "run_job",
                        lambda *a, **k: {"ok": False, "error": "空间不足"})
    r = magnet_download.run_job(3, "magnet:?xt=urn:btih:ghi", "z", "剧集")
    assert r["ok"] is False
    assert "额度不足" in r["error"] and "空间不足" in r["error"]


def test_task_speed_helpers():
    from services import xunlei_local
    assert xunlei_local._to_int("1.5 GB") == int(1.5 * 1024 ** 3)
    assert xunlei_local._to_int("42%") == 42
    assert xunlei_local._task_speed_bps({"speed": 1024 * 1024}, None, 0, 0) == 1024 * 1024
    assert xunlei_local._task_speed_bps({"params": {"speed": "2048"}}, None, 0, 0) == 2048


def test_local_and_qbt_off_calls_cd2(monkeypatch):
    monkeypatch.setitem(magnet_download.config.ENV, "XUNLEI_LOCAL_DOWNLOAD_ENABLED", "0")
    monkeypatch.setitem(magnet_download.config.ENV, "QBT_VPS_ENABLED", "0")
    monkeypatch.setattr(magnet_download.db, "update_job", _no_job)
    monkeypatch.setattr(magnet_download.xunlei_local, "run_job",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("本机链路已关闭")))
    monkeypatch.setattr(magnet_download.cd2_offline, "run_job",
                        lambda *a, **k: {"ok": True, "msg": "CD2完成"})
    r = magnet_download.run_job(9, "magnet:?xt=urn:btih:xyz", "x", "电影")
    assert r["ok"] is True


def test_qbt_vps_is_default_and_skips_local(monkeypatch):
    monkeypatch.setitem(magnet_download.config.ENV, "XUNLEI_LOCAL_DOWNLOAD_ENABLED", "0")
    monkeypatch.setitem(magnet_download.config.ENV, "QBT_VPS_ENABLED", "1")
    monkeypatch.setattr(magnet_download.db, "update_job", _no_job)
    monkeypatch.setattr(magnet_download.xunlei_local, "run_job",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("本机链路已关闭")))
    monkeypatch.setattr(magnet_download.cd2_offline, "run_job",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("不应回退 CD2")))
    monkeypatch.setattr(magnet_download.qbt_vps, "run_job",
                        lambda *a, **k: {"ok": True, "msg": "VPS完成"})
    r = magnet_download.run_job(11, "magnet:?xt=urn:btih:q", "q", "电影")
    assert r["ok"] is True


def test_qbt_vps_failure_falls_back_to_cd2(monkeypatch):
    monkeypatch.setitem(magnet_download.config.ENV, "XUNLEI_LOCAL_DOWNLOAD_ENABLED", "0")
    monkeypatch.setitem(magnet_download.config.ENV, "QBT_VPS_ENABLED", "1")
    monkeypatch.setattr(magnet_download.db, "update_job", _no_job)
    monkeypatch.setattr(magnet_download.qbt_vps, "run_job",
                        lambda *a, **k: {"ok": False, "fallback": True, "error": "VPS 无种子"})
    monkeypatch.setattr(magnet_download.cd2_offline, "run_job",
                        lambda *a, **k: {"ok": True, "msg": "CD2完成"})
    r = magnet_download.run_job(12, "magnet:?xt=urn:btih:r", "r", "电影")
    assert r["ok"] is True
    assert r["fallback_from"] == "qbt_vps"


def test_qbt_and_cd2_both_fail_reports_both(monkeypatch):
    monkeypatch.setitem(magnet_download.config.ENV, "XUNLEI_LOCAL_DOWNLOAD_ENABLED", "0")
    monkeypatch.setitem(magnet_download.config.ENV, "QBT_VPS_ENABLED", "1")
    monkeypatch.setattr(magnet_download.db, "update_job", _no_job)
    monkeypatch.setattr(magnet_download.qbt_vps, "run_job",
                        lambda *a, **k: {"ok": False, "fallback": True, "error": "VPS 超时"})
    monkeypatch.setattr(magnet_download.cd2_offline, "run_job",
                        lambda *a, **k: {"ok": False, "error": "空间不足"})
    r = magnet_download.run_job(13, "magnet:?xt=urn:btih:s", "s", "电影")
    assert r["ok"] is False
    assert "VPS 超时" in r["error"] and "空间不足" in r["error"]


def test_qbt_failure_does_not_fall_back_when_cd2_disabled(monkeypatch):
    """Phase8：CD2_OFFLINE_ENABLED=0 时 qbt 失败直接失败，不调用 cd2_offline。"""
    monkeypatch.setitem(magnet_download.config.ENV, "XUNLEI_LOCAL_DOWNLOAD_ENABLED", "0")
    monkeypatch.setitem(magnet_download.config.ENV, "QBT_VPS_ENABLED", "1")
    monkeypatch.setitem(magnet_download.config.ENV, "CD2_OFFLINE_ENABLED", "0")
    monkeypatch.setattr(magnet_download.db, "update_job", _no_job)
    monkeypatch.setattr(magnet_download.qbt_vps, "run_job",
                        lambda *a, **k: {"ok": False, "fallback": True, "error": "VPS 无种子"})
    monkeypatch.setattr(magnet_download.cd2_offline, "run_job",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("CD2 离线已停用")))
    r = magnet_download.run_job(21, "magnet:?xt=urn:btih:t", "t", "电影")
    assert r["ok"] is False
    assert "已停用" in r["error"] and "CD2_OFFLINE_ENABLED=0" in r["error"]
    assert r["detail"]["fallback_from"] == "qbt_vps"
    assert "VPS 无种子" in r["detail"]["fallback_error"]


def test_local_and_qbt_off_reports_readable_error_when_cd2_disabled(monkeypatch):
    """Phase8：三条链路全关时返回可读错误，且绝不调用 xunlei_local / cd2_offline。"""
    monkeypatch.setitem(magnet_download.config.ENV, "XUNLEI_LOCAL_DOWNLOAD_ENABLED", "0")
    monkeypatch.setitem(magnet_download.config.ENV, "QBT_VPS_ENABLED", "0")
    monkeypatch.setitem(magnet_download.config.ENV, "CD2_OFFLINE_ENABLED", "0")
    monkeypatch.setattr(magnet_download.db, "update_job", _no_job)
    monkeypatch.setattr(magnet_download.xunlei_local, "run_job",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("本机链路已关闭")))
    monkeypatch.setattr(magnet_download.cd2_offline, "run_job",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("CD2 离线已停用")))
    r = magnet_download.run_job(22, "magnet:?xt=urn:btih:u", "u", "电影")
    assert r["ok"] is False
    assert "QBT_VPS_ENABLED=0" in r["error"] and "已停用" in r["error"]


def test_cp227_dispatch_rolls_back_active_on_thread_start_failure(monkeypatch):
    """C-P2-27：Thread.start() 抛异常时回滚 _ACTIVE 槽位，避免 id 永久泄漏不再调度。"""
    import services.downloader as dl
    monkeypatch.setattr(dl, "_cfg", lambda k, d=None: "2")
    monkeypatch.setattr(dl, "_q", lambda sql, args=(): [{"id": 123, "status": "queued"}])
    dl._ACTIVE.clear()
    class _BadThread:
        def __init__(self, *a, **k): pass
        def start(self): raise RuntimeError("can't start new thread")
    monkeypatch.setattr(dl.threading, "Thread", _BadThread)
    dl._dispatch()
    assert 123 not in dl._ACTIVE
