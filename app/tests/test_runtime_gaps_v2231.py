# -*- coding: utf-8 -*-
"""v2.23.1 Phase7 运行链路缺口修复：strm 可配置超时 / partial。

本机 qBittorrent 与迅雷下载链路（及其 _launch/cleanup_temp_ttl 用例）已删除。
"""
import types

from services import strm


def test_strm_timeout_configurable_and_partial(monkeypatch):
    seen = {}

    def _g(k, d=""):
        seen[k] = d
        return "300" if k == "STRM_WAIT_TIMEOUT" else d
    monkeypatch.setattr(strm.config, "g", _g)
    monkeypatch.setattr(strm, "_strm_count_for", lambda c, n: 0)
    monkeypatch.setattr(strm, "trigger", lambda c, n: {"ok": 1})
    # 假时间：每次 time() 前进 400s，秒过 deadline，避免真实等待
    clock = {"t": 0.0}

    def _time():
        clock["t"] += 400
        return clock["t"]
    monkeypatch.setattr(strm, "time", types.SimpleNamespace(time=_time, sleep=lambda s: None))
    r = strm.trigger_and_wait("电影", "x")
    assert "STRM_WAIT_TIMEOUT" in seen
    assert r["ok"] is False and r.get("partial") is True and r.get("retry") == "strm"
