# -*- coding: utf-8 -*-
"""搜索准确度：来源放行、关键词归一化与相关性排序。"""
import api.search as search_api
from core import config


def _H(prefix="x"):
    class _H:
        def __init__(self):
            self.code = None
            self.obj = None

        def _json(self, code, obj):
            self.code, self.obj = code, obj
    return _H()


def test_allowed_link_trusts_123_url_even_channel_not_whitelisted():
    link = {"url": "https://www.123pan.com/s/abc-def", "channel": "pan_guangya"}
    assert search_api._allowed_link(link) is True


def test_clean_kw_strips_book_title_marks_and_spaces():
    assert search_api._clean_kw("《 三体  第一季 》") == "三体 第一季"


def test_rank_links_puts_exact_and_title_hits_first():
    links = [
        {"title": "无关资源", "shareCode": "a"},
        {"title": "三体", "shareCode": "b"},
        {"title": "三体 合集", "shareCode": "c"},
    ]
    ranked = search_api._rank_links(links, "三体")
    assert ranked[0]["title"] == "三体"
    assert ranked[1]["title"] == "三体 合集"


def test_api_search_ranks_before_truncating(monkeypatch):
    links = [{"title": "结果-%d" % i, "shareCode": "c%d" % i} for i in range(80)]
    links.append({"title": "目标片名", "shareCode": "hit"})
    monkeypatch.setattr(search_api.pan, "cs_search_links", lambda kw: links)
    monkeypatch.setattr(search_api.pan, "pansou_source_status", lambda: {"ok": True})
    h = _H()
    assert search_api.handle(h, "/api/search", "GET", {"kw": ["目标片名"]}, {}) is True
    assert h.code == 200 and h.obj["links"][0]["title"] == "目标片名"
