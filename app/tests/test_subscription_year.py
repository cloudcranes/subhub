# -*- coding: utf-8 -*-
"""订阅目录年份补全回归：新订阅/转存/磁力目标名统一为 `剧名 (年份)`。

根因：发现榜单/TMDB 新建订阅只存裸标题，后端 target_name 直接取 sub.name，
从未用 tmdb_id 查年份，导致新建 123/strm 目录只有剧名。
覆盖：
- normalize.subscription_year / subscription_show_name（tmdb_id 直查、不猜、异常降级）
- 目录匹配 dir_match_rank / pick_existing_dir（同剧同年优先，不跨年份合并）
- transfer._sub_target_name / _apply_movie 目标名补年份
- episodes.resolve_show_dir_multi 带年份目标的匹配
- 前端 search.js / subs.js 订阅入口预填年份
"""
import json
import os
import shutil
import subprocess

import pytest

from services import episodes, normalize, tmdb
from services import transfer as T

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_JS = os.path.join(_ROOT, "static", "js", "pages")


# ── normalize 年份 helper ────────────────────────────────────────────────
def test_subscription_show_name_appends_tmdb_year(monkeypatch):
    seen = {}

    def _details(title, media_type="tv", tmdb_id=0):
        seen.update({"title": title, "media_type": media_type, "tmdb_id": tmdb_id})
        return {"year": "2025"}

    monkeypatch.setattr(tmdb, "details", _details)
    sub = {"name": "卧底高中", "keyword": "卧底高中", "media_type": "tv", "tmdb_id": 248244}
    assert normalize.subscription_show_name(sub) == "卧底高中 (2025)"
    assert seen == {"title": "卧底高中", "media_type": "tv", "tmdb_id": 248244}


def test_subscription_show_name_movie_media_type(monkeypatch):
    seen = {}

    def _details(title, media_type="tv", tmdb_id=0):
        seen.update({"media_type": media_type, "tmdb_id": tmdb_id})
        return {"year": "2021"}

    monkeypatch.setattr(tmdb, "details", _details)
    sub = {"name": "007 无暇赴死", "media_type": "movie", "tmdb_id": 370172}
    assert normalize.subscription_show_name(sub) == "007 无暇赴死 (2021)"
    assert seen["media_type"] == "movie"


def test_subscription_show_name_keeps_existing_year():
    # 已带半角/全角年份：原样返回，不重复追加
    assert normalize.subscription_show_name({"name": "沧元图 (2023)", "tmdb_id": 1}) == "沧元图 (2023)"
    assert normalize.subscription_show_name({"name": "有药（2020）", "tmdb_id": 1}) == "有药（2020）"


def test_subscription_show_name_no_id_or_tmdb_failure_keeps_name(monkeypatch):
    assert normalize.subscription_show_name({"name": "有药"}) == "有药"
    monkeypatch.setattr(tmdb, "details", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("net")))
    assert normalize.subscription_show_name({"name": "有药", "tmdb_id": 105929}) == "有药"
    monkeypatch.setattr(tmdb, "details", lambda *a, **k: {})
    assert normalize.subscription_show_name({"name": "有药", "tmdb_id": 105929}) == "有药"


# ── 目录匹配：不跨年份合并 ────────────────────────────────────────────────
def test_pick_existing_dir_year_aware():
    names = ["有药 (2024)", "有药（2020）", "有药"]
    # 同剧同年份（全角兼容）优先于无年份旧目录
    assert normalize.pick_existing_dir(names, "有药 (2020)") == "有药（2020）"
    # 只有无年份原名时复用旧目录，避免新建平行目录
    assert normalize.pick_existing_dir(["有药"], "有药 (2020)") == "有药"
    # 只有不同年份目录时绝不误合并
    assert normalize.pick_existing_dir(["有药 (2024)"], "有药 (2020)") is None
    # 无年份目标沿用旧行为：命中带年份同名目录
    assert normalize.pick_existing_dir(["有药 (2020)"], "有药") == "有药 (2020)"
    assert normalize.pick_existing_dir(["别的剧"], "有药 (2020)") is None


def test_resolve_show_dir_multi_year_aware(monkeypatch):
    monkeypatch.setattr(episodes, "_list_show_dirs",
                        lambda *a, **k: {"某剧 (2020)": "f20", "某剧 (2025)": "f25"})
    assert episodes.resolve_show_dir_multi("日番", ["某剧 (2025)"]) == ("f25", "某剧 (2025)")
    # 目标年份不存在时不匹配到别的年份
    assert episodes.resolve_show_dir_multi("日番", ["某剧 (2026)"]) == (None, "某剧 (2026)")
    # 只有无年份旧目录时仍复用
    monkeypatch.setattr(episodes, "_list_show_dirs", lambda *a, **k: {"某剧": "f0"})
    assert episodes.resolve_show_dir_multi("日番", ["某剧 (2026)"]) == ("f0", "某剧")


# ── transfer 目标名 ───────────────────────────────────────────────────────
def test_sub_target_name_uses_tmdb_year(monkeypatch):
    monkeypatch.setattr(tmdb, "details", lambda *a, **k: {"year": "2023"})
    sub = {"name": "十方武圣", "keyword": "十方武圣", "media_type": "tv", "tmdb_id": 238975}
    assert T._sub_target_name(sub) == "十方武圣 (2023)"
    assert T._sub_target_name({"name": "十方武圣"}) == "十方武圣"


def test_apply_movie_uses_canonical_target_name(monkeypatch):
    monkeypatch.setattr(tmdb, "details", lambda *a, **k: {"year": "2021"})
    seen = {}

    class _Dest:
        def save_group(self, t, picks, category, target_name):
            seen.update({"category": category, "target": target_name})
            return {"ok": True, "moved": ["007.无暇赴死.mkv"], "skipped": []}

    monkeypatch.setattr(T._clouds, "dest", lambda: _Dest())
    monkeypatch.setattr(T, "is_cancelled", lambda *a, **k: False)
    tree = {"shareCode": "s1", "receiveCode": "", "via": "123",
            "tree": [{"rel": "007 无暇赴死 (2021)/007.无暇赴死.mkv", "isDir": False, "size": 100}],
            "items": {"007 无暇赴死 (2021)/007.无暇赴死.mkv": {"size": 100}}}
    sub = {"id": 7, "name": "007 无暇赴死", "category": "华语电影",
           "media_type": "movie", "tmdb_id": 370172}
    r = T._apply_movie(sub, [tree], "007 无暇赴死", [])
    assert seen["target"] == "007 无暇赴死 (2021)"
    assert r["ok"] is True


# ── 前端：订阅入口预填年份 ────────────────────────────────────────────────
def _read_js(name):
    with open(os.path.join(_JS, name), encoding="utf-8") as f:
        return f.read()


def test_frontend_subscription_creation_entries_removed_mp_sync():
    """v2.57.0：搜索/发现页不再提供建订阅入口，订阅页改为 MoviePilot 同步。"""
    s = _read_js("search.js")
    for gone in ("subTitleWithYear", "function discSub(", "function tmdbSub(",
                 "subFromResult(", "openAddSub", "订阅此条目", "建订阅"):
        assert gone not in s, gone
    sub = _read_js("subs.js")
    for gone in ("function openAddSub(", "archiveSub(", "panDel(", "batchEnable(",
                 "batchDisable(", "batchDelete(", "importSubs", "upload"):
        assert gone not in sub, gone
    assert "async function syncMoviePilot(" in sub
    assert "async function loadMpStatus(" in sub
    assert "/api/mp/sync" in sub and "/api/mp/status" in sub
    idx = open(os.path.join(os.path.dirname(_JS), "..", "index.html"), encoding="utf-8").read()
    assert "syncMoviePilot(this)" in idx
    assert "新增订阅" not in idx
    assert "importSubs" not in idx and "batchEnable" not in idx and "batchDelete" not in idx
