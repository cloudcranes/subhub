# -*- coding: utf-8 -*-
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import api.settings as st
from core import categories


class FakeH:
    def __init__(self):
        self.client_address = ("127.0.0.1", 1)
        self.out = None

    def _json(self, code, obj):
        self.out = (code, obj)


def _patch(monkeypatch, tmp_path):
    monkeypatch.setattr(categories, "_FILE", str(tmp_path / "category_paths.json"))


def test_defaults_cover_ten_categories():
    assert len(categories.CATEGORIES) == 10
    assert categories.CATEGORIES == ["国漫", "日番", "国产剧", "欧美剧", "日韩剧",
                                     "纪录片", "演唱会", "华语电影", "外语电影", "动画电影"]
    assert categories.base("日番") == "/123云盘/EMBY/日番"
    assert categories.base("电影/动画电影") == "/123云盘/EMBY/电影/动画电影"
    assert categories.base("华语电影") == "/123云盘/EMBY/电影/华语电影"


def test_save_custom_location(monkeypatch, tmp_path):
    _patch(monkeypatch, tmp_path)
    ok, err = categories.save({"国漫": "/123云盘/EMBY/动画/国漫", "动画电影": "EMBY/动画/剧场版"})
    assert ok and not err
    assert categories.base("国漫") == "/123云盘/EMBY/动画/国漫"
    assert categories.base("电影/动画电影") == "/123云盘/EMBY/动画/剧场版"
    assert categories.rel("电影/动画电影") == "动画/剧场版"
    # 其它分类仍为默认
    assert categories.base("日番") == "/123云盘/EMBY/日番"


def test_save_rejects_outside_emby(monkeypatch, tmp_path):
    _patch(monkeypatch, tmp_path)
    ok, err = categories.save({"国漫": "/123云盘/其它/国漫"})
    assert not ok and "EMBY" in err
    ok2, err2 = categories.save({"国漫": "/tmp/x"})
    assert not ok2 and "123云盘" in err2
    ok3, err3 = categories.save({"不存在": "/123云盘/EMBY/x"})
    assert not ok3 and "未知分类" in err3


def test_api_get_and_post(monkeypatch, tmp_path):
    _patch(monkeypatch, tmp_path)
    h = FakeH()
    assert st.handle(h, "/api/settings/categories", "GET", {}, {}) is True
    code, obj = h.out
    assert code == 200 and obj["ok"] and len(obj["categories"]) == 10
    h2 = FakeH()
    assert st.handle(h2, "/api/settings/categories", "POST", {},
                     {"paths": {"演唱会": "/123云盘/EMBY/Live/演唱会"}}) is True
    code2, obj2 = h2.out
    assert code2 == 200 and obj2["ok"]
    hit = [c for c in obj2["categories"] if c["name"] == "演唱会"][0]
    assert hit["path"] == "/123云盘/EMBY/Live/演唱会"


def test_save_can_revert_to_default(monkeypatch, tmp_path):
    _patch(monkeypatch, tmp_path)
    assert categories.save({"演唱会": "/123云盘/EMBY/Live/演唱会"})[0]
    assert categories.base("演唱会") == "/123云盘/EMBY/Live/演唱会"
    assert categories.save({"演唱会": "/123云盘/EMBY/演唱会"})[0]
    assert categories.base("演唱会") == "/123云盘/EMBY/演唱会"
    import json
    data = json.load(open(categories._FILE, encoding="utf-8"))
    assert "演唱会" not in data


def test_strm_trigger_uses_emby_relative_path(monkeypatch):
    import services.strm as strm
    import integrations.pan as pan
    seen = {}
    monkeypatch.setattr(pan, "ss_trigger_a_task", lambda p: seen.setdefault("p", p) or {"ok": True})
    strm.trigger("动画电影", "测试剧")
    assert seen["p"] == "/EMBY/电影/动画电影/测试剧"
