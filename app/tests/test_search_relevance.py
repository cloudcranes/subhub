# -*- coding: utf-8 -*-
"""搜索准确度：来源放行、关键词归一化、相关性排序、磁力季号解析。"""
from api import search as search_api
from integrations import jiaofu
from services import magnet_search


class _H:
    def __init__(self):
        self.code = None
        self.obj = None

    def _json(self, code, obj):
        self.code = code
        self.obj = obj
        return True


def test_allowed_link_trusts_123_url_even_channel_not_whitelisted():
    # CloudSaver 频道名不一定含「123」（pan_guangya / taoxgzy），但 URL 已是 123 分享。
    assert search_api._allowed_link({
        "url": "https://www.123pan.com/s/AbCd", "channel": "pan_guangya"}) is True
    assert search_api._allowed_link({"channel": "夸克网盘"}) is False


def test_clean_kw_strips_book_title_marks_and_spaces():
    assert search_api._clean_kw(" 《 七龙珠 》 ") == "七龙珠"
    assert search_api._clean_kw("三体   第二季") == "三体 第二季"


def test_rank_links_puts_exact_and_title_hits_first():
    links = [
        {"title": "无关资源", "shareCode": "c"},
        {"title": "七龙珠 全集", "shareCode": "b"},
        {"title": "七龙珠", "shareCode": "a"},
        {"title": "其它", "desc": "七龙珠 4K 修复", "shareCode": "d"},
    ]
    out = search_api._rank_links(links, "七龙珠")
    assert [x["shareCode"] for x in out] == ["a", "b", "d", "c"]


def test_api_search_ranks_before_truncating(monkeypatch):
    # 61 条结果，目标条目原本排最后；截断前应先排序把它提到前 60。
    links = [{"title": "填充 %d" % i, "shareCode": "s%d" % i,
              "url": "https://www.123pan.com/s/s%d" % i} for i in range(60)]
    links.append({"title": "目标剧", "shareCode": "hit",
                  "url": "https://www.123pan.com/s/hit"})
    monkeypatch.setattr(search_api.pan, "cs_search_links", lambda kw: links)
    monkeypatch.setattr(search_api.pan, "pansou_source_status", lambda timeout=3: {"ok": True})
    h = _H()
    search_api.handle(h, "/api/search", "GET", {"kw": ["目标剧"]}, {})
    assert h.code == 200
    assert any(x["shareCode"] == "hit" for x in h.obj["links"])


def test_parse_season_query_explicit_markers():
    assert magnet_search.parse_season_query("大理寺日志 第三季") == ("大理寺日志", 3)
    assert magnet_search.parse_season_query("大理寺日志 S03") == ("大理寺日志", 3)
    assert magnet_search.parse_season_query("Spider-Man Season 2") == ("Spider-Man", 2)
    assert magnet_search.parse_season_query("三体2") == ("三体2", 0)
    assert magnet_search.parse_season_query("第3季") == ("第3季", 0)


def test_api_magnet_search_parses_season(monkeypatch):
    seen = {}

    def fake_search(q, limit=20, sources=None, season=0):
        seen.update({"q": q, "season": season})
        return {"ok": True, "query": q, "season": season, "items": []}

    monkeypatch.setattr(search_api.magnet_search, "search", fake_search)
    h = _H()
    search_api.handle(h, "/api/magnet/search", "GET", {"q": ["大理寺日志 第三季"]}, {})
    assert h.code == 200
    assert seen == {"q": "大理寺日志", "season": 3}


def test_pick_shows_prefers_exact_title():
    shows = [{"id": "1", "dir": "ac", "title": "七龙珠Z"},
             {"id": "2", "dir": "ac", "title": "七龙珠"},
             {"id": "3", "dir": "ac", "title": "七龙珠超"}]
    picked = jiaofu._pick_shows(shows, "七龙珠", 0, 3)
    assert [x["title"] for x in picked][0] == "七龙珠"


def test_search_magnets_season_filters_mixed_rows(monkeypatch):
    # 站内未按季拆条的 show：行内能解析出别的季就丢弃，解析不出季号的保留。
    monkeypatch.setattr(jiaofu, "_search_shows",
                        lambda kw: [{"id": "a", "dir": "ac", "title": "大理寺日志"}])

    def _rows(d, i):
        return [
            {"title": "S01E01.mkv", "magnet": "magnet:?xt=urn:btih:" + "a" * 40,
             "size": "1 GB", "filename": "S01E01.mkv", "files": []},
            {"title": "S03E01.mkv", "magnet": "magnet:?xt=urn:btih:" + "b" * 40,
             "size": "1 GB", "filename": "S03E01.mkv", "files": []},
            {"title": "ep04.mkv", "magnet": "magnet:?xt=urn:btih:" + "c" * 40,
             "size": "1 GB", "filename": "ep04.mkv", "files": []},
        ]

    monkeypatch.setattr(jiaofu, "_detail_magnets", _rows)
    rows = jiaofu.search_magnets("大理寺日志", season=3)
    assert [x["title"] for x in rows] == ["S03E01.mkv", "ep04.mkv"]


def test_search_magnets_carries_show_title(monkeypatch):
    monkeypatch.setattr(jiaofu, "_search_shows",
                        lambda kw: [{"id": "c", "dir": "ac", "title": "大理寺日志3"}])
    monkeypatch.setattr(jiaofu, "_detail_magnets", lambda d, i: [{
        "title": "ep01.mkv", "magnet": "magnet:?xt=urn:btih:" + "a" * 40,
        "size": "1 GB", "size_bytes": 1024 ** 3, "filename": "ep01.mkv", "files": []}])
    rows = jiaofu.search_magnets("大理寺日志", season=3)
    assert len(rows) == 1 and rows[0]["show"] == "大理寺日志3"
    it = magnet_search._fetch_jiaofu("大理寺日志", season=3)[0]
    assert it["show"] == "大理寺日志3"
