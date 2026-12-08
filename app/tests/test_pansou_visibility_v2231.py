# -*- coding: utf-8 -*-
"""v2.29.0：PanSou 源可见性与排除（后端）。

覆盖：源名排除匹配、递归过滤、pansou_search 默认/显式关闭过滤、health 解析与 TTL 缓存、
失败不抛、source_status 摘要、/api/search 逐源记账与 source_error 语义、设置保存校验。
"""
import io
import json
import os

import pytest

from core import config
from integrations import pan
from api import search as searchapi

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REAL_ENV = os.path.join(APP_DIR, ".env")


class _H:
    def __init__(self, addr=("127.0.0.1", 12345)):
        self.client_address = addr
        self.code = None
        self.obj = None

    def _json(self, code, obj):
        self.code = code
        self.obj = obj
        return True


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _json_resp(obj):
    return _Resp(json.dumps(obj).encode("utf-8"))


# ────────────────────── 1) _source_excluded ──────────────────────
def test_source_excluded_matches_bare_plugin_tg_and_case():
    ex = {"dy4k", "kkv"}
    assert pan._source_excluded("dy4k", ex) is True
    assert pan._source_excluded("plugin:dy4k", ex) is True
    assert pan._source_excluded("PLUGIN:DY4K", ex) is True
    assert pan._source_excluded("tg:kkv", ex) is True
    assert pan._source_excluded("plugin:5266ys", ex) is False
    assert pan._source_excluded("", ex) is False
    assert pan._source_excluded("dy4k", set()) is False


# ────────────────────── 2) filter_source_items ──────────────────────
def test_filter_source_items_drops_excluded_and_keeps_others():
    obj = {
        "data": {
            "merged_by_type": {
                "123": [
                    {"source": "plugin:dy4k", "url": "a"},
                    {"source": "plugin:5266ys", "url": "b"},
                    {"source": "tg:kkv", "url": "c"},
                    {"url": "no-source"},
                ]
            }
        }
    }
    out = pan.filter_source_items(obj, {"dy4k", "kkv"})
    lst = out["data"]["merged_by_type"]["123"]
    urls = [x.get("url") for x in lst]
    assert urls == ["b", "no-source"]
    # 原对象不被就地污染
    assert len(obj["data"]["merged_by_type"]["123"]) == 4


# ────────────────────── 3) pansou_search 默认过滤 ──────────────────────
def test_pansou_search_filters_by_default(monkeypatch):
    monkeypatch.setitem(config.ENV, "PANSOU_EXCLUDE_SOURCES", "dy4k,kkv")
    payload = {"data": {"merged_by_type": {"123": [
        {"source": "plugin:dy4k", "url": "x"},
        {"source": "plugin:ok", "url": "y"},
    ]}}}
    monkeypatch.setattr(pan.urllib.request, "urlopen", lambda *a, **k: _json_resp(payload))
    d = pan.pansou_search("kw")
    lst = d["data"]["merged_by_type"]["123"]
    assert [x["url"] for x in lst] == ["y"]


# ────────────────────── 4) exclude=[] 不过滤 ──────────────────────
def test_pansou_search_explicit_empty_exclude_disables_filter(monkeypatch):
    monkeypatch.setitem(config.ENV, "PANSOU_EXCLUDE_SOURCES", "dy4k,kkv")
    payload = {"data": {"merged_by_type": {"123": [
        {"source": "plugin:dy4k", "url": "x"},
        {"source": "plugin:ok", "url": "y"},
    ]}}}
    monkeypatch.setattr(pan.urllib.request, "urlopen", lambda *a, **k: _json_resp(payload))
    d = pan.pansou_search("kw", exclude=[])
    lst = d["data"]["merged_by_type"]["123"]
    assert [x["url"] for x in lst] == ["x", "y"]


# ────────────────────── 5) health 解析 + TTL 缓存 ──────────────────────
def test_pansou_health_parses_and_caches(monkeypatch):
    calls = {"n": 0}
    health = {"ok": True, "liveness": {"plugin_status": {"failing": 1, "ok": 23}}}

    def _u(*a, **k):
        calls["n"] += 1
        return _json_resp(health)

    monkeypatch.setattr(pan.urllib.request, "urlopen", _u)
    monkeypatch.setitem(config.ENV, "PANSOU_HEALTH_TTL", "60")
    pan._HEALTH_CACHE["data"] = None
    pan._HEALTH_CACHE["ts"] = 0
    a = pan.pansou_health()
    b = pan.pansou_health()
    assert a["ok"] is True and b["liveness"]["plugin_status"]["ok"] == 23
    assert calls["n"] == 1  # 第二次走缓存


# ────────────────────── 6) health 失败不抛 ──────────────────────
def test_pansou_health_failure_returns_not_raise(monkeypatch):
    def _boom(*a, **k):
        raise OSError("conn refused")

    monkeypatch.setattr(pan.urllib.request, "urlopen", _boom)
    pan._HEALTH_CACHE["data"] = None
    pan._HEALTH_CACHE["ts"] = 0
    d = pan.pansou_health()
    assert d["ok"] is False and "conn refused" in d["error"]


# ────────────────────── 7) source_status 摘要 ──────────────────────
def test_pansou_source_status_summary(monkeypatch):
    monkeypatch.setattr(pan, "pansou_health", lambda timeout=3: {
        "ok": True,
        "liveness": {
            "plugin_status": {"failing": ["dy4k"], "degraded": ["kkv"], "ok": 23},
            "plugins": [
                {"name": "dy4k", "status": "failing",
                 "last_error": "[dy4k] 第1页搜索请求失败: 状态码 500"},
                {"name": "kkv", "status": "degraded", "last_error": "[kkv] HTTP 500"},
            ],
        },
    })
    monkeypatch.setitem(config.ENV, "PANSOU_EXCLUDE_SOURCES", "dy4k,kkv")
    s = pan.pansou_source_status()
    assert s["ok"] is True
    assert s["plugin_failing"] == ["dy4k"]
    assert s["plugin_degraded"] == ["kkv"]
    assert s["plugins"] == 23 + 1 + 1
    assert {x["name"] for x in s["failing_sources"]} == {"dy4k", "kkv"}
    assert s["excluded"] == ["dy4k", "kkv"]
    assert len(s["failing_sources"]) <= 10


# ────────────────────── 8) /api/search 两源都异常 ──────────────────────
def _call_search(monkeypatch, q):
    monkeypatch.setattr(pan, "pansou_source_status",
                        lambda timeout=3: {"ok": False, "error": "down"})
    h = _H()
    searchapi.handle(h, "/api/search", "GET", q, {})
    return h


def test_api_search_both_sources_fail_returns_200(monkeypatch):
    def _raise(*a, **k):
        raise RuntimeError("boom")

    monkeypatch.setattr(pan, "cs_search_links", _raise)
    monkeypatch.setattr(pan, "pansou_search", _raise)
    h = _call_search(monkeypatch, {"kw": ["x"]})
    assert h.code == 200
    assert h.obj["source_error"] is True
    assert len(h.obj["errors"]) == 2
    assert {e["source"] for e in h.obj["errors"]} == {"cloudsaver", "pansou"}
    assert "pansou" in h.obj and h.obj["pansou"].get("ok") is False
    assert h.obj["count"] == 0


# ────────────────────── 9) cloudsaver 正常 ──────────────────────
def test_api_search_cloudsaver_ok(monkeypatch):
    monkeypatch.setattr(pan, "cs_search_links",
                        lambda kw: [{"url": "https://www.123pan.com/s/abc", "pwd": "", "channel": "123"}])
    h = _call_search(monkeypatch, {"kw": ["x"]})
    assert h.code == 200
    assert h.obj["source_error"] is False
    assert any(s["name"] == "cloudsaver" and s["ok"] for s in h.obj["sources"])
    assert h.obj["count"] == 1


# ────────────────────── 10) cloudsaver 异常 + pansou 有结果 ──────────────────────
def test_api_search_cloudsaver_fail_pansou_ok(monkeypatch):
    def _raise(kw):
        raise RuntimeError("cs down")

    monkeypatch.setattr(pan, "cs_search_links", _raise)
    monkeypatch.setattr(pan, "pansou_search", lambda kw, **k: {"data": {}})
    monkeypatch.setattr(pan, "extract_123_links", lambda d: [
        {"url": "https://www.123pan.com/s/good", "pwd": "", "note": "", "channel": "123"},
    ])
    h = _call_search(monkeypatch, {"kw": ["x"]})
    assert h.code == 200
    assert h.obj["source_error"] is False
    assert len(h.obj["errors"]) == 1 and h.obj["errors"][0]["source"] == "cloudsaver"
    assert h.obj["count"] == 1  # 只保留 good（bad 被排除）


# ────────────────────── 11/12) 设置校验 ──────────────────────
def _post(monkeypatch, tmp_path, payload):
    from api import settings as st
    monkeypatch.setenv("SUBHUB_ENV", str(tmp_path / ".env"))
    h = _H()
    st.handle(h, "/api/settings", "POST", {}, payload)
    return h


def test_pansou_exclude_sources_validation(monkeypatch, tmp_path, fresh_db):
    h = _post(monkeypatch, tmp_path, {"PANSOU_EXCLUDE_SOURCES": "dy4k, kkv,plugin:abc"})
    assert h.code == 200 and h.obj["ok"] is True, h.obj
    assert "PANSOU_EXCLUDE_SOURCES=dy4k, kkv,plugin:abc" in (tmp_path / ".env").read_text(encoding="utf-8")
    # 空串允许
    h2 = _post(monkeypatch, tmp_path, {"PANSOU_EXCLUDE_SOURCES": ""})
    assert h2.obj["ok"] is True, h2.obj
    # 非法：含空格斜杠等
    h3 = _post(monkeypatch, tmp_path, {"PANSOU_EXCLUDE_SOURCES": "bad name/xx"})
    assert h3.obj["ok"] is False
    assert "PANSOU_EXCLUDE_SOURCES" in h3.obj["error"]


def test_pansou_health_ttl_range_rejected(monkeypatch, tmp_path, fresh_db):
    assert "PANSOU_HEALTH_TTL" in __import__("api.settings", fromlist=["x"])._ENV_RANGES
    h = _post(monkeypatch, tmp_path, {"PANSOU_HEALTH_TTL": "99999"})
    assert h.obj["ok"] is False
    assert "越界" in h.obj["error"] or "范围" in h.obj["error"]


# ─────────────── task-87：live 兼容（channel 白名单 + 健康名单字段）───────────────
def test_allowed_link_pansou_and_empty_channel():
    assert searchapi._allowed_link({"channel": "PanSou"}) is True
    assert searchapi._allowed_link({"channel": "pansou"}) is True
    assert searchapi._allowed_link({"channel": ""}) is True
    assert searchapi._allowed_link({}) is True
    assert searchapi._allowed_link({"channel": "xunlei"}) is True
    assert searchapi._allowed_link({"channel": "baidu"}) is False


def test_pansou_source_status_reads_live_lists(monkeypatch):
    monkeypatch.setattr(pan, "pansou_health", lambda timeout=3: {
        "ok": True,
        "liveness": {
            "plugin_status": {"failing": 32, "zero_yield": 12, "degraded": 4, "ok": 23},
            "failing_plugins": [{"name": "dy4k", "last_error": "[dy4k] 状态码 500"}],
            "degraded_plugins": [{"name": "kkv", "last_error": "[kkv] HTTP 500"}],
            "failing_channels": [{"name": "MCPH02"}],
        },
    })
    s = pan.pansou_source_status()
    assert s["ok"] is True
    assert s["plugin_failing"] == ["dy4k"]
    assert s["plugin_degraded"] == ["kkv"]
    assert s["channel_failing"] == ["MCPH02"]
    names = [x["name"] for x in s["failing_sources"]]
    assert names[:2] == ["dy4k", "kkv"]
    assert "500" in s["failing_sources"][0]["error"]
    assert s["plugins"] == 32 + 12 + 4 + 23


def test_api_search_pansou_channel_passes(monkeypatch):
    monkeypatch.setattr(pan, "pansou_source_status", lambda timeout=3: {"ok": True})
    monkeypatch.setattr(pan, "cs_search_links",
                        lambda kw: [{"url": "https://123865.com/s/x", "channel": "PanSou"}])
    h = _H()
    searchapi.handle(h, "/api/search", "GET", {"kw": ["银魂"]}, {})
    assert h.code == 200
    assert h.obj["count"] == 1
    assert h.obj["source_error"] is False
    assert any(s["name"] == "cloudsaver" and s["ok"] for s in h.obj["sources"])


def test_api_search_extract_without_channel_passes(monkeypatch):
    monkeypatch.setattr(pan, "pansou_source_status", lambda timeout=3: {"ok": True})
    monkeypatch.setattr(pan, "cs_search_links", lambda kw: [])
    monkeypatch.setattr(pan, "pansou_search", lambda kw, **k: {
        "data": {"merged_by_type": {"123": [{"url": "https://123684.com/s/y"}]}}})
    monkeypatch.setattr(pan, "extract_123_links",
                        lambda d: [{"url": "https://123684.com/s/y", "pwd": "", "note": ""}])
    h = _H()
    searchapi.handle(h, "/api/search", "GET", {"kw": ["银魂"]}, {})
    assert h.code == 200
    assert h.obj["count"] == 1
    assert h.obj["source_error"] is False
