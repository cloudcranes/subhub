# -*- coding: utf-8 -*-
"""NAS 迅雷本地下载 → CD2 上传 123 链路关闭回归。"""
import threading

import api.xunlei as xu


class _H:
    def __init__(self):
        self.last = None

    def _json(self, code, obj):
        self.last = (code, obj)


def test_xunlei_download_route_disabled(monkeypatch):
    monkeypatch.setattr(xu, "_local_download_enabled", lambda: False)
    h = _H()
    assert xu.handle(h, "/api/xunlei/download", "POST", {}, {"url": "magnet:?xt=urn:btih:x"}) is True
    assert h.last[0] == 403
    assert "已禁用" in h.last[1]["error"]


def test_xunlei_import_route_disabled(monkeypatch):
    monkeypatch.setattr(xu, "_local_download_enabled", lambda: False)
    h = _H()
    assert xu.handle(h, "/api/xunlei/import", "POST", {}, {"path": "/tmp/x.mkv"}) is True
    assert h.last[0] == 403
    assert "已禁用" in h.last[1]["error"]


def test_magnet_route_goes_to_qbt_vps_when_disabled(monkeypatch):
    monkeypatch.setattr(xu, "_local_download_enabled", lambda: False)
    monkeypatch.setitem(xu.config.ENV, "QBT_VPS_ENABLED", "1")
    captured = {}
    monkeypatch.setattr(xu, "_launch", lambda kind, target, dedup, runner: (captured.setdefault("runner", runner) and 7, False))
    called = []
    monkeypatch.setattr(xu.magnet_download, "run_job", lambda *a, **k: called.append((a, k)) or {"ok": True, "msg": "done"})
    h = _H()
    assert xu.handle(h, "/api/xunlei/magnet", "POST", {}, {"url": "magnet:?xt=urn:btih:y", "name": "n"}) is True
    assert h.last[0] == 200 and h.last[1]["mode"] == "qbt_vps"  # Phase8：CD2 离线默认停用
    out = captured["runner"](7, threading.Event())
    assert out["ok"] is True
    assert called and called[0][0][1].startswith("magnet:?")


def test_fastlocal_route_disabled(monkeypatch):
    import api.downloads as dl
    monkeypatch.setattr(dl.config, "g", lambda key, default=None: "0" if key == "XUNLEI_LOCAL_DOWNLOAD_ENABLED" else default)
    h = _H()
    assert dl.handle(h, "/api/downloads/fastlocal", "POST", {}, {"path": "/tmp/x.mkv"}) is True
    assert h.last[0] == 403
    assert "已禁用" in h.last[1]["error"]
