# -*- coding: utf-8 -*-
"""订阅目录年份补全回归：新订阅/转存/磁力目标名统一为 `剧名 (年份)`。

根因：发现榜单/TMDB 新建订阅只存裸标题，后端 target_name 直接取 sub.name，
从未用 tmdb_id 查年份，导致新建 123/strm 目录只有剧名。
覆盖：
- normalize.subscription_year / subscription_show_name（tmdb_id 直查、不猜、异常降级）
- 目录匹配 dir_match_rank / pick_existing_dir（同剧同年优先，不跨年份合并）
- transfer._sub_target_name / _apply_movie 目标名补年份
- episodes.resolve_show_dir_multi 带年份目标的匹配
- sub_magnet._show_dir / _target_name 磁力落点补年份
- 前端 search.js / subs.js 订阅入口预填年份
"""
import json
import os
import shutil
import subprocess

import pytest

from services import episodes, normalize, sub_magnet, tmdb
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


# ── 磁力落点 ──────────────────────────────────────────────────────────────
def test_sub_magnet_show_dir_uses_canonical_name_when_no_existing_dir(monkeypatch):
    monkeypatch.setattr(tmdb, "details", lambda *a, **k: {"year": "2020"})
    monkeypatch.setattr(sub_magnet.episodes, "resolve_show_dir", lambda c, n: (None, n))
    sub = {"name": "有药", "keyword": "有药", "category": "国漫", "media_type": "tv", "tmdb_id": 105929}
    assert sub_magnet._show_dir(sub) == "有药 (2020)"


def test_sub_magnet_show_dir_prefers_existing_yearless_dir(monkeypatch):
    monkeypatch.setattr(tmdb, "details", lambda *a, **k: {"year": "2020"})
    monkeypatch.setattr(sub_magnet.episodes, "resolve_show_dir", lambda c, n: ("fid", "有药"))
    sub = {"name": "有药", "keyword": "有药", "category": "国漫", "media_type": "tv", "tmdb_id": 105929}
    assert sub_magnet._show_dir(sub) == "有药"


def test_sub_magnet_target_name_has_year_from_show_dir(monkeypatch):
    monkeypatch.setattr(tmdb, "details", lambda *a, **k: {"year": "2020"})
    sub = {"name": "有药", "keyword": "有药", "category": "国漫", "media_type": "tv",
           "tmdb_id": 105929, "quality": "1080p"}
    out = sub_magnet._target_name(sub, "有药 (2020)", 2, 1, "有药.S02E01.1080p.mkv")
    assert out == "有药 (2020) - S02E01 [1080p].mkv"


# ── 前端：订阅入口预填年份 ────────────────────────────────────────────────
def _read_js(name):
    with open(os.path.join(_JS, name), encoding="utf-8") as f:
        return f.read()


def test_frontend_sub_entries_prefill_year():
    s = _read_js("search.js")
    assert "function subTitleWithYear(title, year)" in s
    disc = s.split("function discSub(", 1)[1].split("\n}", 1)[0]
    assert "subTitleWithYear(t, year || c.year)" in disc
    assert "pk.value = t;" in disc
    tmdb_fn = s.split("function tmdbSub(", 1)[1].split("\n}", 1)[0]
    assert "subTitleWithYear(t, c.year)" in tmdb_fn
    res = s.split("async function subFromResult(", 1)[1].split("\n}", 1)[0]
    assert "SEARCH_CTX" in res and "subTitleWithYear(base, year)" in res
    assert "SEARCH_CTX = c;" in s
    sub = _read_js("subs.js")
    assert 'placeholder="例如：末路兼职 (2025)"' in sub
    auto = sub.split("function autoPickCatFromForm()", 1)[1].split("\n}", 1)[0]
    assert "#ptmdb" in auto


def test_sub_title_with_year_js():
    node = shutil.which("node")
    if not node:
        pytest.skip("node 不可用")
    s = _read_js("search.js")
    start = s.index("function subTitleWithYear(")
    end = s.index("\n}", start) + 2
    fn = s[start:end]
    cases = [
        ("卧底高中", "2025", "卧底高中 (2025)"),
        ("沧元图 (2023)", "2023", "沧元图 (2023)"),
        ("有药（2020）", "2021", "有药（2020）"),
        ("1917", "2019", "1917 (2019)"),
        ("某剧", "", "某剧"),
        ("", "2025", ""),
    ]
    script = fn + "\nconst cases = " + json.dumps(cases, ensure_ascii=False) + ";\n" \
             "for (const [t, y, want] of cases) { const got = subTitleWithYear(t, y);" \
             " if (got !== want) { console.error(JSON.stringify({t, y, got, want})); process.exit(1); } }"
    r = subprocess.run([node, "-e", script], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
