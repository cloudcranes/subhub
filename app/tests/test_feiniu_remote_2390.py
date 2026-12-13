# -*- coding: utf-8 -*-
"""2.39.0：飞牛影视 HTTP API 客户端与媒体库回退。

覆盖：authx 签名、媒体库/条目映射、搜索、详情季集、海报校验与 API 失败回退。
"""
import hashlib

import pytest

import api.feiniu as fapi
from integrations import feiniu_media as fm


def _md5(s):
    return hashlib.md5(s.encode("utf-8")).hexdigest()


def test_authx_signature(monkeypatch):
    monkeypatch.setattr(fm.random, "randint", lambda a, b: 123456)
    monkeypatch.setattr(fm.time, "time", lambda: 1700000000.123)
    got = fm._authx("GET", "/v/api/v1/mediadb/list", {}, b"")
    raw = "_".join([fm._SIGN_PREFIX, "/v/api/v1/mediadb/list",
                    "123456", "1700000000123", _md5(""), fm._API_KEY])
    assert got == "nonce=123456&timestamp=1700000000123&sign=" + _md5(raw)


def test_http_signs_path_with_base_prefix(monkeypatch):
    seen = {}

    class _Resp:
        headers = {"Content-Type": "application/json"}

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self, n=-1):
            return b'{"code":0,"data":[]}'

    def fake_urlopen(req, timeout=20):
        return _Resp()

    def fake_authx(method, path, query, body):
        seen["path"] = path
        return "x"

    monkeypatch.setattr(fm.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(fm, "_authx", fake_authx)
    fm._http("GET", "http://127.0.0.1:5666/v", "/api/v1/mediadb/list",
             token="tok")
    assert seen["path"] == "/v/api/v1/mediadb/list"


def test_libraries_mapping(monkeypatch):
    def fake(method, path, query=None, body=None):
        if path.endswith("/mediadb/list"):
            return [{"guid": "g1", "title": "国漫"},
                    {"guid": "g2", "title": "电影"}]
        if path.endswith("/mediadb/sum"):
            return {"g1": 88, "g2": "12"}
        raise AssertionError(path)

    monkeypatch.setattr(fm, "_request", fake)
    out = fm.libraries()
    assert out[0]["guid"] == "g1"
    assert out[0]["count"] == 88
    assert out[1]["count"] == 12


def test_items_filter_and_poster_marker(monkeypatch):
    calls = []

    def fake(method, path, query=None, body=None):
        calls.append((method, path, body))
        return {"list": [{"guid": "i1", "type": "TV", "title": "仙逆",
                          "poster": "/x/y.jpg", "release_date": "2023-09-25",
                          "number_of_seasons": 1, "number_of_episodes": 200}],
                "total": 88}

    monkeypatch.setattr(fm, "_request", fake)
    out = fm.items("lib1", "", 0, 80)
    assert calls[0][0] == "POST"
    assert calls[0][2]["ancestor_guid"] == "lib1"
    assert calls[0][2]["tags"] == {"type": ["Movie", "TV"]}
    assert calls[0][2]["page_size"] == 80
    assert out["total"] == 88
    assert out["items"][0]["kind"] == "剧集"
    assert out["items"][0]["year"] == "2023"
    assert out["items"][0]["poster"].startswith(
        "/api/feiniu/poster?p=remote%3A")


def test_items_search_filters_top_level(monkeypatch):
    calls = []

    def fake(method, path, query=None, body=None):
        calls.append((method, path, query))
        return [{"guid": "i1", "type": "TV", "title": "仙逆"},
                {"guid": "e1", "type": "Episode", "title": "第一集"}]

    monkeypatch.setattr(fm, "_request", fake)
    out = fm.items("all", "仙逆", 0, 80)
    assert calls[0][1] == "/api/v1/search/list"
    assert calls[0][2]["q"] == "仙逆"
    assert [x["guid"] for x in out["items"]] == ["i1"]


def test_item_tv_detail(monkeypatch):
    def fake(method, path, query=None, body=None):
        if path == "/api/v1/item/g1":
            return {"guid": "g1", "type": "TV", "title": "仙逆",
                    "posters": "/p.jpg", "overview": "简介",
                    "release_date": "2023-09-25", "number_of_seasons": 1,
                    "number_of_episodes": 2}
        if path == "/api/v1/media/itemfile/g1":
            return [{"item_guid": "e1", "file_path": "/a/b/S01E01.strm"},
                    {"item_guid": "e2", "file_path": "/a/b/S01E02.strm"}]
        if path == "/api/v1/season/list/g1":
            return [{"guid": "s1", "title": "第 1 季", "season_number": 1}]
        if path == "/api/v1/episode/list/s1":
            return [{"guid": "e2", "title": "第二集", "season_number": 1,
                     "episode_number": 2},
                    {"guid": "e1", "title": "第一集", "season_number": 1,
                     "episode_number": 1}]
        raise AssertionError(path)

    monkeypatch.setattr(fm, "_request", fake)
    d = fm.item("g1")
    assert d["title"] == "仙逆"
    assert d["poster"].startswith("/api/feiniu/poster?p=remote%3A")
    assert d["seasons"][0]["season"] == 1
    assert [e["episode"] for e in d["seasons"][0]["episodes"]] == [1, 2]
    assert d["seasons"][0]["episodes"][0]["path"] == "S01E01.strm"
    assert len(d["files"]) == 2


def test_poster_validation(monkeypatch):
    monkeypatch.setattr(fm, "base_url", lambda: "http://127.0.0.1:5666/v")
    monkeypatch.setattr(fm, "_token", lambda base, force=False: "tok")
    monkeypatch.setattr(fm, "_http",
                        lambda *a, **k: (b"img", "image/jpeg"))
    assert fm.poster_bytes("/1/2.jpg") == (b"img", "image/jpeg")
    with pytest.raises(fm.Error):
        fm.poster_bytes("../x.jpg")
    with pytest.raises(fm.Error):
        fm.poster_bytes("/x\\y.jpg")


class _H:
    def __init__(self):
        self.code = None
        self.obj = None

    def _json(self, code, obj):
        self.code = code
        self.obj = obj


def test_api_falls_back_to_local(monkeypatch):
    class _C:
        def close(self):
            pass

    monkeypatch.setattr(fapi.feiniu_media, "configured", lambda: True)
    monkeypatch.setattr(fapi.feiniu_media, "libraries",
                        lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    monkeypatch.setattr(fapi, "_conn", lambda: _C())
    monkeypatch.setattr(fapi, "_libraries", lambda c: [])
    h = _H()
    assert fapi.handle(h, "/api/feiniu/libraries", "GET", {}, {}) is True
    assert h.code == 200
    assert h.obj["source"] == "local"
    assert "boom" in h.obj["warning"]
