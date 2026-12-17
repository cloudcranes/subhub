"""task-83：教父（jiaofu）磁力搜索源接入。"""
import json

import pytest

from core import config
from integrations import jiaofu
from services import magnet_search

H1 = "a" * 40
H2 = "b" * 40


class _Resp:
    def __init__(self, text="", obj=None):
        self.text = text
        self._obj = obj

    def json(self):
        if self._obj is None:
            raise ValueError("no json")
        return self._obj


def _bt_html(pairs):
    """pairs: [(magnet, filename, size)] → 含 _obj.d 的伪 HTML。"""
    d = {"title": "七龙珠超：比鲁斯", "magnet": [p[0] for p in pairs],
         "filename": [p[1] for p in pairs], "size": [p[2] for p in pairs]}
    return "<script>var _obj={};_obj.d=" + json.dumps(d, ensure_ascii=False) + ";</script>"


def test_detail_magnets_parses_and_skips_non_magnet(monkeypatch):
    jiaofu._DETAIL_CACHE.clear()
    detail = {"downlist": {"list": {"u": ["myeoO"]}}}
    page = _bt_html([
        ("magnet:?xt=urn:btih:" + H1 + "&dn=ep01", "ep01.mkv", "600 MB"),
        ("https://not-a-magnet/x", "bad.mkv", "1 MB"),          # 非磁力：跳过
        ("magnet:?xt=urn:btih:" + H2 + "&dn=ep02", "ep02.mkv", "620 MB"),
    ])

    def fake_get(s, path):
        if path.startswith("/res/downurl/"):
            return _Resp(obj=detail)
        if path.startswith("/bt/myeoO"):
            return _Resp(text=page)
        raise AssertionError("unexpected path " + path)

    monkeypatch.setattr(jiaofu, "_session", lambda: object())
    monkeypatch.setattr(jiaofu, "_get", fake_get)
    rows = jiaofu._detail_magnets("ac", "abb2")
    assert len(rows) == 2
    assert rows[0]["title"] == "ep01.mkv" and rows[0]["size"] == "600 MB"
    assert rows[0]["magnet"].startswith("magnet:?xt=urn:btih:" + H1)
    assert rows[1]["filename"] == "ep02.mkv"


def test_search_magnets_strips_brackets_and_filters_by_keyword(monkeypatch):
    calls = []

    def fake_shows(kw):
        calls.append(kw)
        # 前 7 个标题都含关键词；最后一个无关，用来验证关键词过滤。
        return ([{"id": str(i), "dir": "tv", "title": "七龙珠 show%d" % i} for i in range(7)]
                + [{"id": "x", "dir": "tv", "title": "无关电影"}])

    def fake_detail(d, i):
        return [{"title": "t%s" % i, "magnet": "magnet:?xt=urn:btih:%s" % (("%040d" % int(i))),
                 "size": "1 GB", "filename": "f%s.mkv" % i}]

    monkeypatch.setattr(jiaofu, "_search_shows", fake_shows)
    monkeypatch.setattr(jiaofu, "_detail_magnets", fake_detail)
    monkeypatch.setitem(magnet_search.config.ENV, "JIAOFU_MAGNET_SHOWS", "5")
    rows = jiaofu.search_magnets("《七龙珠》", limit=50)
    assert calls and calls[0] == "七龙珠"          # 《》已去除
    assert len(rows) == 5                          # 最多 5 个 show（本次显式设 5）
    assert all(r["source"] == "jiaofu" for r in rows)


def test_search_magnets_single_show_failure_skipped(monkeypatch):
    def fake_shows(kw):
        return [{"id": "1", "dir": "tv", "title": "x 坏"},
                {"id": "2", "dir": "tv", "title": "x 好"}]

    def fake_detail(d, i):
        if i == "1":
            raise RuntimeError("boom")
        return [{"title": "ok.mkv", "magnet": "magnet:?xt=urn:btih:" + H1,
                 "size": "1 GB", "filename": "ok.mkv"}]

    monkeypatch.setattr(jiaofu, "_search_shows", fake_shows)
    monkeypatch.setattr(jiaofu, "_detail_magnets", fake_detail)
    rows = jiaofu.search_magnets("x")
    assert len(rows) == 1 and rows[0]["title"] == "ok.mkv"


def test_search_magnets_season_picks_numbered_show(monkeypatch):
    """「剧名+数字」的续季条目：season=3 时只保留 大理寺日志3。"""
    shows = [{"id": "a", "dir": "ac", "title": "大理寺日志"},
             {"id": "b", "dir": "ac", "title": "大理寺日志2"},
             {"id": "c", "dir": "ac", "title": "大理寺日志3"}]

    def fake_detail(d, i):
        return [{"title": "pack-%s" % i,
                 "magnet": "magnet:?xt=urn:btih:" + ("%040d" % (ord(i) - 96)),
                 "size": "3.51G", "size_bytes": 3768833802, "filename": "", "files": []}]

    monkeypatch.setattr(jiaofu, "_search_shows", lambda kw: shows)
    monkeypatch.setattr(jiaofu, "_detail_magnets", fake_detail)
    rows = jiaofu.search_magnets("大理寺日志", season=3)
    assert len(rows) == 1 and rows[0]["title"] == "pack-c"
    assert rows[0]["size_bytes"] == 3768833802
    # season=0 时三季都会取到
    assert len(jiaofu.search_magnets("大理寺日志")) == 3


def test_detail_magnets_scalar_pack_from_downlist(monkeypatch):
    """整季包：downlist.list 给 infohash，/bt 页给 filelist（标量结构）。"""
    jiaofu._DETAIL_CACHE.clear()
    detail = {"downlist": {"list": {
        "u": ["7LmrP"], "m": [H1],
        "t": ["大理寺日志3[全16集]"], "s": ["3.51G"]}}}
    pack = {"title": "大理寺日志3", "magnet": "magnet:?xt=urn:btih:" + H1,
            "s": "3.51GB",
            "filelist": ["大理寺日志第三季.S03E01.1080p.mkv (151.36MB)",
                         "大理寺日志第三季.S03E01.1080p.mp4 (97.32MB)",
                         "说明.txt (1KB)"]}
    page = "<script>var _obj={};_obj.d=" + json.dumps(pack, ensure_ascii=False) + ";</script>"

    def fake_get(s, path):
        if path.startswith("/res/downurl/"):
            return _Resp(obj=detail)
        if path.startswith("/bt/7LmrP"):
            return _Resp(text=page)
        raise AssertionError("unexpected path " + path)

    monkeypatch.setattr(jiaofu, "_session", lambda: object())
    monkeypatch.setattr(jiaofu, "_get", fake_get)
    rows = jiaofu._detail_magnets("ac", "MgoA")
    assert len(rows) == 1                        # 标量 magnet 不重复计入
    r = rows[0]
    assert r["magnet"] == "magnet:?xt=urn:btih:" + H1
    assert r["title"] == "大理寺日志3[全16集]"
    assert r["size_bytes"] == 3768833802         # 3.51G → 字节
    names = [f["name"] for f in r["files"]]
    assert "大理寺日志第三季.S03E01.1080p.mkv" in names
    assert "说明.txt" in names
    mkv = [f for f in r["files"] if f["name"].endswith(".mkv")][0]
    assert mkv["size_bytes"] == int(151.36 * 1024 * 1024)


def test_detail_magnets_lazy_fetch_hash_and_cache(monkeypatch):
    """站点 downlist.m 与 /bt magnet 为空时，按 /res/magnet/<code> 懒加载并缓存。"""
    jiaofu._DETAIL_CACHE.clear()
    jiaofu._MAGNET_CACHE.clear()
    jiaofu._MAGNET_LAST[0] = 0.0
    monkeypatch.setitem(config.ENV, "JIAOFU_MAGNET_INTERVAL", "0")
    detail = {"downlist": {"list": {
        "u": ["Pd5xV"], "m": [""],
        "t": ["[DBD-Raws][死神少爷与黑女仆 第二季][01-12TV全集]"],
        "s": ["6.91G"]}}}
    pack = {"title": "[DBD-Raws][死神少爷与黑女仆 第二季][01-12TV全集]",
            "type": "", "i": "Pd5xV", "magnet": "",
            "filelist": ["S02E01.mkv (151.36MB)"]}
    page = "<script>var _obj={};_obj.d=" + json.dumps(pack, ensure_ascii=False) + ";</script>"
    calls = []

    def fake_get(s, path):
        calls.append(path)
        if path.startswith("/res/downurl/"):
            return _Resp(obj=detail)
        if path.startswith("/bt/Pd5xV"):
            return _Resp(text=page)
        if path == "/res/magnet/Pd5xV":
            return _Resp(obj={"code": 200, "hash": H1})
        raise AssertionError("unexpected path " + path)

    monkeypatch.setattr(jiaofu, "_session", lambda: object())
    monkeypatch.setattr(jiaofu, "_get", fake_get)
    rows = jiaofu._detail_magnets("ac", "LvXd")
    assert len(rows) == 1
    assert rows[0]["magnet"] == "magnet:?xt=urn:btih:" + H1
    assert rows[0]["title"].endswith("[01-12TV全集]")
    assert rows[0]["size"] == "6.91G"
    assert rows[0]["files"][0]["name"] == "S02E01.mkv"
    # 清掉详情缓存后重查，/res/magnet 命中缓存不再请求。
    jiaofu._DETAIL_CACHE.clear()
    rows2 = jiaofu._detail_magnets("ac", "LvXd")
    assert len(rows2) == 1
    assert calls.count("/res/magnet/Pd5xV") == 1


def test_detail_magnets_lazy_fetch_list_for_downs(monkeypatch):
    """downs 多文件条目：/res/magnet 返回 list{idx: hash}，逐项补全。"""
    jiaofu._DETAIL_CACHE.clear()
    jiaofu._MAGNET_CACHE.clear()
    jiaofu._MAGNET_LAST[0] = 0.0
    monkeypatch.setitem(config.ENV, "JIAOFU_MAGNET_INTERVAL", "0")
    detail = {"downlist": {"list": {
        "u": ["downs1"], "m": [""], "t": ["合集"], "s": ["2G"]}}}
    pack = {"title": "合集", "type": "downs", "i": "downs1",
            "magnet": ["", ""], "filename": ["ep01.mkv", "ep02.mkv"],
            "size": ["1G", "1G"], "filelist": ["ep01.mkv (1G)", "ep02.mkv (1G)"]}
    page = "<script>var _obj={};_obj.d=" + json.dumps(pack, ensure_ascii=False) + ";</script>"

    def fake_get(s, path):
        if path.startswith("/res/downurl/"):
            return _Resp(obj=detail)
        if path.startswith("/bt/downs1"):
            return _Resp(text=page)
        if path == "/res/magnet/downs1":
            return _Resp(obj={"code": 200, "list": {"0": H1, "1": H2}})
        raise AssertionError("unexpected path " + path)

    monkeypatch.setattr(jiaofu, "_session", lambda: object())
    monkeypatch.setattr(jiaofu, "_get", fake_get)
    rows = jiaofu._detail_magnets("ac", "Show1")
    assert len(rows) == 2
    assert rows[0]["magnet"] == "magnet:?xt=urn:btih:" + H1
    assert rows[0]["title"] == "ep01.mkv"
    assert rows[1]["magnet"] == "magnet:?xt=urn:btih:" + H2
    assert rows[1]["title"] == "ep02.mkv"


def test_fetch_magnet_code_retries_429_and_parses_magnet(monkeypatch):
    jiaofu._MAGNET_CACHE.clear()
    jiaofu._MAGNET_LAST[0] = 0.0
    monkeypatch.setitem(config.ENV, "JIAOFU_MAGNET_INTERVAL", "2")
    sleeps = []
    monkeypatch.setattr(jiaofu.time, "sleep", lambda x: sleeps.append(x))
    responses = [
        _Resp(obj={"code": 429, "msg": "操作过于频繁，请 2 秒后再试"}),
        _Resp(obj={"code": 200, "magnet": "magnet:?xt=urn:btih:" + H2 + "&dn=ok"}),
    ]
    calls = []

    def fake_get(s, path):
        calls.append(path)
        return responses.pop(0)

    monkeypatch.setattr(jiaofu, "_get", fake_get)
    out = jiaofu._fetch_magnet_code(object(), "abc")
    assert len(calls) == 2
    assert out["single"] == "magnet:?xt=urn:btih:" + H2 + "&dn=ok"
    assert sleeps and sleeps[0] > 0


def test_fetch_magnet_code_non_200_returns_empty(monkeypatch):
    jiaofu._MAGNET_CACHE.clear()
    jiaofu._MAGNET_LAST[0] = 0.0
    monkeypatch.setitem(config.ENV, "JIAOFU_MAGNET_INTERVAL", "0")
    monkeypatch.setattr(jiaofu, "_get",
                        lambda s, path: _Resp(obj={"code": 404, "msg": "not found"}))
    out = jiaofu._fetch_magnet_code(object(), "missing")
    assert out == {"single": "", "list": {}}
    assert ("magnet", "missing") not in jiaofu._MAGNET_CACHE


def test_search_magnets_empty_keyword(monkeypatch):
    monkeypatch.setattr(jiaofu, "_search_shows", lambda kw: pytest.fail("不应调用"))
    assert jiaofu.search_magnets("《》") == []


def test_get_retry_retries_timeout_then_succeeds(monkeypatch):
    calls = []

    class _R:
        status_code = 200
        text = "ok"

    def fake_get(s, path):
        calls.append(path)
        if len(calls) == 1:
            raise TimeoutError("timed out")
        return _R()

    monkeypatch.setattr(jiaofu, "_get", fake_get)
    monkeypatch.setattr(jiaofu.time, "sleep", lambda _x: None)
    r = jiaofu._get_retry(object(), "/search?q=x", tries=2)
    assert r.text == "ok"
    assert len(calls) == 2


def test_fetch_jiaofu_maps_size_source(monkeypatch):
    seen = {}

    def _sm(q, limit=50, season=0):
        seen["season"] = season
        return [
            {"title": "ep01.mkv", "magnet": "magnet:?xt=urn:btih:" + H1, "size": "4.67 GB",
             "files": [{"name": "ep01.mkv", "size_bytes": 123}]},
            {"title": "bad", "magnet": "http://x", "size": "1 GB"},   # _item 会丢弃
        ]

    monkeypatch.setattr(jiaofu, "search_magnets", _sm)
    rows = magnet_search._fetch_jiaofu("七龙珠", season=3)
    assert seen["season"] == 3
    assert len(rows) == 1
    it = rows[0]
    assert it["source"] == "jiaofu" and it["category"] == "教父"
    assert it["info_hash"] == H1
    assert it["size_bytes"] == int(4.67 * 1024 ** 3)
    assert it["files"] == [{"name": "ep01.mkv", "size_bytes": 123}]   # 整季包清单透传


def test_sources_default_is_jiaofu(monkeypatch):
    monkeypatch.setitem(magnet_search.config.ENV, "MAGNET_SEARCH_SOURCES", "jiaofu")
    assert magnet_search._sources() == ["jiaofu"]


def test_sources_fallback_when_empty(monkeypatch):
    monkeypatch.setitem(magnet_search.config.ENV, "MAGNET_SEARCH_SOURCES", "")
    assert magnet_search._sources() == ["jiaofu"]


def test_search_dedupes_and_sorts(monkeypatch):
    def fake(q, season=0):
        return [
            magnet_search._item("A", "magnet:?xt=urn:btih:" + H1, H1,
                                size_bytes=2 * 1024 ** 3, seeders=10, source="jiaofu"),
            magnet_search._item("A2", "magnet:?xt=urn:btih:" + H1, H1,
                                size_bytes=2 * 1024 ** 3, seeders=99, source="jiaofu"),
            magnet_search._item("B", "magnet:?xt=urn:btih:" + H2, H2,
                                size_bytes=3 * 1024 ** 3, seeders=5, source="jiaofu"),
        ]

    monkeypatch.setitem(magnet_search._FETCHERS, "jiaofu", fake)
    monkeypatch.setitem(magnet_search.config.ENV, "MAGNET_SEARCH_SOURCES", "jiaofu")
    monkeypatch.setitem(magnet_search.config.ENV, "MAGNET_SEARCH_ENABLED", "1")
    magnet_search._CACHE.clear()
    out = magnet_search.search("七龙珠", limit=20)
    assert out["ok"] is True
    assert out["count"] == 2                       # 同 infohash 去重
    assert out["items"][0]["info_hash"] == H1       # seeders 高者在前
    assert out["items"][0]["seeders"] == 99
