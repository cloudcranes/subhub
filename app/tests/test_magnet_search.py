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


def test_fp213_partial_failure_not_cached(monkeypatch):
    """F-P2-13：部分源失败时不写缓存（避免冻结失败态），并标 partial=True。"""
    calls = {"a": 0, "b": 0}

    def _ok(q):
        calls["a"] += 1
        return [_mk("A", "a" * 40, 3)]

    def _bad(q):
        calls["b"] += 1
        raise RuntimeError("upstream down")

    monkeypatch.setattr(magnet_search, "_FETCHERS", {"a": _ok, "b": _bad})
    monkeypatch.setattr(magnet_search, "_CACHE", magnet_search.LRUDict(8))
    r1 = magnet_search.search("fp213-unique", limit=10, sources=["a", "b"])
    assert r1["ok"] is True and r1["partial"] is True and len(r1["errors"]) >= 1
    # 第二次调用仍应真实再跑（未命中缓存）→ calls 累加
    r2 = magnet_search.search("fp213-unique", limit=10, sources=["a", "b"])
    assert r2.get("cached") is not True
    assert calls["b"] == 2


def test_fp213_success_cached(monkeypatch):
    """全部源成功且有结果时才写缓存。"""
    calls = {"n": 0}

    def _ok(q):
        calls["n"] += 1
        return [_mk("A", "a" * 40, 3)]

    monkeypatch.setattr(magnet_search, "_FETCHERS", {"a": _ok})
    monkeypatch.setattr(magnet_search, "_CACHE", magnet_search.LRUDict(8))
    r1 = magnet_search.search("fp213-ok-unique", limit=10, sources=["a"])
    assert r1["partial"] is False
    r2 = magnet_search.search("fp213-ok-unique", limit=10, sources=["a"])
    assert r2.get("cached") is True
    assert calls["n"] == 1
