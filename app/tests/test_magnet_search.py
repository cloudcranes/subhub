# -*- coding: utf-8 -*-
"""磁力搜索聚合与去重单测。"""
from services import magnet_search


def _mk(title, h, seeders=0):
    return magnet_search._item(title, "magnet:?xt=urn:btih:%s" % h, h, seeders=seeders)


def test_search_merges_and_dedupes(monkeypatch):
    monkeypatch.setattr(magnet_search, "_FETCHERS", {
        "a": lambda q: [_mk("A", "a" * 40, 3), _mk("dup", "b" * 40, 1)],
        "b": lambda q: [_mk("B", "b" * 40, 9)],
    })
    monkeypatch.setattr(magnet_search, "_CACHE", magnet_search.LRUDict(8))
    r = magnet_search.search("unit-test-unique", limit=10, sources=["a", "b"])
    assert r["ok"] is True
    assert r["count"] == 2
    assert [x["title"] for x in r["items"]] == ["B", "A"]
    assert r["items"][0]["seeders"] == 9


def test_search_empty_and_unknown_source(monkeypatch):
    monkeypatch.setattr(magnet_search, "_FETCHERS", {})
    r = magnet_search.search("x", sources=["nope"])
    assert r["ok"] is True and r["count"] == 0 and r["errors"] == []
