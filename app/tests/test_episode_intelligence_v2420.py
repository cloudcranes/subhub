"""v2.42.0 集号与多季智能识别回归测试。

覆盖：文件名新格式解析、统一编号 Resolver（season_map/绝对集号/跨季/合并单季/
越界 gate/人工纠偏优先）、人工纠偏学习、拼图与缺集规划、命名换算、API 与完成度覆盖。
全部本地可跑，不触网。
"""

import pytest

from core import db
from services import (episode_learning, episode_numbering, episodes, normalize,
                      substat, transfer_backends)
from api import subs as subsapi


class _H:
    def __init__(self):
        self.code = None
        self.obj = None

    def _json(self, code, obj):
        self.code = code
        self.obj = obj


def _call(path, method="GET", q=None, body=None):
    h = _H()
    subsapi.handle(h, path, method, q or {}, body or {})
    return h


# ── 1. 文件名新格式解析 ──────────────────────────────────────────────────────


@pytest.mark.parametrize("name,season,ep", [
    ("Show.S02.E05.1080p.mkv", 2, 5),
    ("Show Season 2 Episode 5 1080p.mkv", 2, 5),
    ("Show Season 2 - EP05.mkv", 2, 5),
    ("Show S2 Episode 5.mkv", 2, 5),
    ("Show S02_E05.mkv", 2, 5),
    ("Show S02.Ep.05.mkv", 2, 5),
    ("Show Episode 5.mkv", None, 5),
    ("Show [05v2] 1080p.mkv", None, 5),
    ("Show - 05v2 [1080p].mkv", None, 5),
    ("Show.S2-05.mkv", 2, 5),
])
def test_parse_season_episode_new_formats(name, season, ep):
    assert normalize._season_or_none(name) == season
    assert normalize._parse_episode(name) == ep


def test_parse_season_episode_s00_kept():
    assert episodes.parse_season_episode("Show S00E02.mkv") == (0, 2, True)
    assert episodes.parse_season_episode("Show Season 0 Episode 2.mkv") == (0, 2, True)
    assert normalize._season_or_none("Show 第0季") is None or \
        normalize._season_or_none("Show 第0季") == 0


@pytest.mark.parametrize("name", [
    "Show S02E05-E06.mkv",
    "Show S02.E05~E06.mkv",
])
def test_parse_range_sxx(name):
    assert normalize._parse_episode_range(name) == (5, 6)


def test_parse_range_bare_and_cn():
    assert normalize._parse_episode_range("Show E05-E06.mkv") == (5, 6)
    assert normalize._parse_episode_range("Show EP05-06.mkv") == (5, 6)
    assert normalize._parse_episode_range("Show 第5-6集.mkv") == (5, 6)
    assert normalize._parse_episode_range("Show 第五至六话.mkv") == (5, 6)
    # 非区间不误判
    assert normalize._parse_episode_range("Show S01E05 1080p.mkv") is None


def test_episodes_add_expands_bare_range():
    eps = set()
    episodes._add(eps, "Show E05-E06.mkv", 2)
    assert eps == {(2, 5), (2, 6)}
    eps2 = set()
    episodes._add(eps2, "Show 第5-6集.mkv", 2)
    assert eps2 == {(2, 5), (2, 6)}


# ── 2. season_map 解析/规范化 ────────────────────────────────────────────────


def test_parse_season_counts_formats():
    assert episode_numbering.parse_season_counts("1:28,2:10") == {1: 28, 2: 10}
    assert episode_numbering.parse_season_counts("1:28；2:10") == {1: 28, 2: 10}
    assert episode_numbering.parse_season_counts('{"1":28,"2":10}') == {1: 28, 2: 10}
    assert episode_numbering.parse_season_counts("") == {}
    assert episode_numbering.parse_season_counts("bogus") == {}
    assert episode_numbering.parse_season_counts("0:5,2:-1") == {}


def test_normalize_season_map():
    assert episode_numbering.normalize_season_map(" 2:10, 1:28 ") == '{"1":28,"2":10}'
    assert episode_numbering.normalize_season_map('{"2":10,"1":28}') == '{"1":28,"2":10}'
    assert episode_numbering.normalize_season_map("") == ""
    for bad in ("bogus", "1:0", "0:10", "1:28,2:10,3:0", "[1,2]", '{"a":1}'):
        with pytest.raises(ValueError):
            episode_numbering.normalize_season_map(bad)


# ── 3. 统一 Resolver ─────────────────────────────────────────────────────────


def _res_sub(**kw):
    d = {"id": 1, "name": "测试剧", "keyword": "测试剧", "category": "剧集",
         "media_type": "tv", "season": 2, "season_map": "1:28,2:10", "episode_offset": 0}
    d.update(kw)
    return d


def test_resolver_season_map_absolute():
    r = episode_numbering.Resolver(_res_sub())
    assert r.resolve(2, 29) == {
        "season": 2, "episode": 1, "remapped_from": (2, 29), "skipped": False,
        "method": "absolute", "reason": ""}
    rr = r.resolve(2, 39)
    assert rr["skipped"] is True and rr["reason"] == "out_of_range"
    assert r.resolve(2, 10)["episode"] == 10
    assert r.resolve(2, 10)["remapped_from"] is None


def test_resolver_explicit_s00_preserved():
    r = episode_numbering.Resolver(_res_sub())
    rr = r.resolve(0, 2)
    assert rr["season"] == 0 and rr["episode"] == 2
    assert rr["skipped"] is False and rr["method"] == "special"


def test_resolver_unknown_season_with_target_uses_merged_and_absolute():
    r = episode_numbering.Resolver(_res_sub(), counts={1: 28, 2: 10})
    rr = r.resolve(None, 30, season_known=False)
    assert rr["season"] == 2 and rr["episode"] == 2
    assert rr["remapped_from"] == (2, 30)
    # 无季标记超过总数 → gate，而不是静默保留
    rr2 = r.resolve(None, 39, season_known=False)
    assert rr2["skipped"] is True and rr2["reason"] == "out_of_range"


def test_resolver_unknown_season_all_series_absolute():
    r = episode_numbering.Resolver(
        {"name": "剧", "season": 0, "season_map": "1:28,2:10"})
    rr = r.resolve(None, 38, season_known=False)
    assert rr["season"] == 2 and rr["episode"] == 10
    assert rr["method"] == "absolute_all"
    assert rr["remapped_from"] == (1, 38)
    assert r.resolve(None, 39, season_known=False)["skipped"] is True


def test_resolver_cross_season_explicit():
    r = episode_numbering.Resolver(_res_sub())
    rr = r.resolve(1, 29)
    assert rr["season"] == 2 and rr["episode"] == 1
    assert rr["remapped_from"] == (1, 29)
    assert rr["method"] == "absolute_cross_season"
    rr2 = r.resolve(3, 1)
    assert rr2["skipped"] is True and rr2["reason"] == "other_season"


def test_resolver_s00_other_only_when_explicit():
    r = episode_numbering.Resolver(_res_sub())
    # 未知季不是特别篇：按订阅季处理
    rr = r.resolve(None, 5, season_known=False)
    assert rr["season"] == 2 and rr["episode"] == 5


def test_resolver_merged_single_season_fallback():
    sub = {"name": "葬送的芙莉莲", "season": 2, "season_map": ""}
    ex = {(1, e) for e in range(1, 29)} | {(2, e) for e in range(1, 9)}
    r = episode_numbering.Resolver(sub, counts={1: 38}, ex_pairs=ex)
    rr = r.resolve(2, 37)
    assert rr["season"] == 2 and rr["episode"] == 9
    assert rr["method"] == "merged_fallback"
    assert r.resolve(2, 39)["skipped"] is True


def test_resolver_merged_rejects_incomplete_prior():
    sub = {"name": "剧", "season": 2, "season_map": ""}
    ex = {(1, e) for e in range(1, 11)} | {(2, e) for e in range(1, 10)}
    r = episode_numbering.Resolver(sub, counts={1: 38}, ex_pairs=ex)
    rr = r.resolve(2, 29)
    assert rr["episode"] == 29 and rr["skipped"] is False
    assert rr["method"] == "no_counts"


def test_resolver_library_absolute_convention_kept():
    sub = {"name": "黑色五叶草", "season": 2, "season_map": ""}
    r = episode_numbering.Resolver(sub, counts={1: 170, 2: 26}, ex_pairs={(2, 181)})
    rr = r.resolve(2, 182)
    assert rr["episode"] == 182 and rr["skipped"] is False
    assert rr["method"] == "library_absolute"


def test_resolver_offset_priority_and_invalid():
    r = episode_numbering.Resolver(_res_sub(episode_offset=-170))
    rr = r.resolve(2, 181)
    assert rr["episode"] == 11 and rr["method"] == "episode_offset"
    assert rr["remapped_from"] == (2, 181)
    bad = episode_numbering.Resolver(_res_sub(episode_offset=-200)).resolve(2, 181)
    assert bad["skipped"] is True and bad["reason"] == "offset_invalid"


def test_resolver_learned_exact_and_generalized(fresh_db):
    episode_learning.record_correction(
        show="测试剧", season=2, from_episode=29, to_season=2, to_episode=7,
        source="review", show_name="测试剧")
    r = episode_numbering.Resolver(_res_sub(season_map="1:28,2:10"))
    rr = r.resolve(2, 29)
    assert rr["season"] == 2 and rr["episode"] == 7
    assert rr["method"] == "learned"  # 优先于自动 29→1

    # 同季两条同偏移 → 泛化到其它源集号
    episode_learning.record_correction(
        show="测试剧", season=2, from_episode=30, to_season=2, to_episode=8,
        source="review", show_name="测试剧")
    episode_learning.record_correction(
        show="测试剧", season=2, from_episode=31, to_season=2, to_episode=9,
        source="review", show_name="测试剧")
    rr2 = episode_numbering.Resolver(_res_sub(season_map="1:28,2:10")).resolve(2, 32)
    assert rr2["season"] == 2 and rr2["episode"] == 10
    assert rr2["method"] == "learned"


# ── 4. 人工纠偏学习/DB/API ──────────────────────────────────────────────────


def test_db_episode_correction_crud(fresh_db):
    assert fresh_db.add_episode_correction(
        "name:测试剧", show_name="测试剧", season=2, from_episode=181,
        to_season=2, to_episode=11, source="cloud_rename") is True
    fresh_db.add_episode_correction(
        "name:测试剧", show_name="测试剧", season=2, from_episode=181,
        to_season=2, to_episode=11, source="review")
    rows = fresh_db.find_episode_corrections(["name:测试剧"])
    assert len(rows) == 1
    assert rows[0]["from_episode"] == 181 and rows[0]["to_episode"] == 11
    assert rows[0]["hits"] == 2
    items = fresh_db.list_episode_corrections()
    assert len(items) == 1 and fresh_db.del_episode_correction(items[0]["id"]) is True
    assert fresh_db.list_episode_corrections() == []


def test_observe_rename_and_cloud_rename(fresh_db):
    assert episode_learning.observe_rename(
        "银魂 S02E181.mkv", "银魂 S02E11.mkv", show="银魂", source="manual") is True
    rows = fresh_db.find_episode_corrections(["name:银魂"])
    assert rows and rows[0]["season"] == 2 and rows[0]["from_episode"] == 181
    assert rows[0]["to_episode"] == 11
    # 同目标不记录
    assert episode_learning.observe_rename(
        "银魂 S02E11.mkv", "银魂 S02E11.mkv", show="银魂") is False

    fresh_db.add_pan_sub("测试剧", "测试剧", "剧集", tmdb_id=777)
    ok = episode_learning.observe_cloud_rename(
        "/123云盘/EMBY/剧集/测试剧 (2025)/Season 2/测试剧 S02E181.mkv",
        "测试剧 - S02E11.mkv")
    assert ok is True
    rows = fresh_db.find_episode_corrections(["tmdb:777"])
    assert len(rows) == 1
    assert (rows[0]["season"], rows[0]["from_episode"],
            rows[0]["to_season"], rows[0]["to_episode"]) == (2, 181, 2, 11)
    assert rows[0]["source"] == "cloud_rename"


def test_observe_review(fresh_db):
    fresh_db.add_pan_sub("复核剧", "复核剧", "剧集", tmdb_id=888)
    item = {"name": "复核剧 S01E181.mkv", "raw_name": "复核剧 S01E181.mkv",
            "season": 1, "episode": 181,
            "cd2_path": "/123云盘/EMBY/剧集/复核剧 (2025)/Season 1/复核剧 S01E181.mkv"}
    assert episode_learning.observe_review(
        item, new_season=2, new_episode=11, new_name="复核剧 - S02E11.mkv",
        source="review") is True
    rows = fresh_db.find_episode_corrections(["tmdb:888"])
    assert len(rows) == 1
    assert (rows[0]["season"], rows[0]["from_episode"],
            rows[0]["to_season"], rows[0]["to_episode"]) == (1, 181,2, 11)
    # 无新季/集但新文件名带正确集号时也能学习
    item2 = dict(item, name="复核剧 S01E182.mkv", raw_name="复核剧 S01E182.mkv",
                 episode=182)
    assert episode_learning.observe_review(
        item2, new_name="复核剧 - S01E12.mkv", source="review") is True
    rows = fresh_db.find_episode_corrections(["tmdb:888"])
    assert any(r["from_episode"] == 182 and r["to_episode"] == 12 for r in rows)


def test_api_episode_corrections_list_delete(fresh_db):
    fresh_db.add_episode_correction(
        "name:剧A", show_name="剧A", season=1, from_episode=5,
        to_season=1, to_episode=4, source="review")
    h = _call("/api/pan/episode_corrections")
    assert h.code == 200 and h.obj["ok"] is True and h.obj["count"] == 1
    cid = h.obj["items"][0]["id"]
    d = _call("/api/pan/episode_corrections/%d" % cid, method="DELETE")
    assert d.code == 200 and d.obj["ok"] is True
    assert fresh_db.list_episode_corrections() == []


def test_api_subscription_season_map_validate_and_export(fresh_db):
    # v2.57.0：订阅创建归 MoviePilot，season_map 通过更新接口校验/保存。
    created = _call("/api/pan/subscriptions", "POST", {},
                    {"name": "季图剧", "keyword": "季图剧", "category": "日番",
                     "season_map": "1:28, 2:10"})
    assert created.code == 403
    sid = fresh_db.add_pan_sub("季图剧", "季图剧", "日番", "tv", 3)
    bad = _call("/api/pan/subscriptions/%d" % sid, "POST", {},
                {"season_map": "bad"})
    assert bad.code == 400
    upd = _call("/api/pan/subscriptions/%d" % sid, "POST", {},
                {"season_map": "1:28, 2:10"})
    assert upd.code == 200 and fresh_db.get_pan_sub(sid)["season_map"] == '{"1":28,"2":10}'
    upd2 = _call("/api/pan/subscriptions/%d" % sid, "POST", {},
                 {"season_map": "1:10"})
    assert upd2.code == 200 and fresh_db.get_pan_sub(sid)["season_map"] == '{"1":10}'
    exp = _call("/api/pan/subscriptions/export")
    assert exp.code == 200 and exp.obj["items"][0]["season_map"] == '{"1":10}'


# ── 5. 拼图/缺集规划与命名换算 ───────────────────────────────────────────────


def _node(name, rel=None):
    return {"name": name, "rel": rel or ("Show/" + name), "isDir": False}


def _tree(nodes, sc="s1"):
    return {"shareCode": sc, "receiveCode": "", "tree": nodes}


def test_plan_puzzle_remaps_and_filters(monkeypatch):
    monkeypatch.setattr(episodes, "existing_episodes", lambda c, n: set())
    sub = _res_sub()
    trees = [_tree([
        _node("Show S02E29.mkv"),
        _node("Show S02E30.mkv"),
        _node("Show S02E39.mkv"),   # 越界 gate
        _node("Show S03E01.mkv"),   # 非限定季
        _node("Show S02E05-E06.mkv"),  # 范围文件按首集
    ])]
    pz = episodes.plan_puzzle(trees, "剧集", "Show", sub=sub)
    assert pz["covered"] == ["S02E01", "S02E02", "S02E05"]
    assert {"from": "S02E29", "to": "S02E01"} in pz["remapped"]
    assert {"from": "S02E30", "to": "S02E02"} in pz["remapped"]
    g = pz["picks_by_share"][0]
    assert len(g["picks"]) == len(g["episodes"]) == 3
    assert list(zip(g["picks"], g["episodes"])) == [
        ("Show/Show S02E29.mkv", "S02E01"),
        ("Show/Show S02E30.mkv", "S02E02"),
        ("Show/Show S02E05-E06.mkv", "S02E05"),
    ]


def test_plan_puzzle_dedup_existing(monkeypatch):
    monkeypatch.setattr(episodes, "existing_episodes", lambda c, n: {(2, 1)})
    sub = _res_sub()
    trees = [_tree([_node("Show S02E29.mkv"), _node("Show S02E30.mkv")])]
    pz = episodes.plan_puzzle(trees, "剧集", "Show", sub=sub)
    assert pz["covered"] == ["S02E02"]
    assert pz["existing"] == ["S02E01"]


def test_plan_missing_remaps(monkeypatch):
    monkeypatch.setattr(episodes, "existing_episodes", lambda c, n: {(2, 1)})
    sub = _res_sub()
    tree = [
        _node("Show S02E29.mkv"),
        _node("Show S02E30.mkv"),
        _node("Show S02E39.mkv"),
        _node("Show S03E01.mkv"),
    ]
    picks, missing, existing = episodes.plan_missing(tree, "剧集", "Show", sub=sub)
    assert picks == ["Show/Show S02E30.mkv"]
    assert missing == ["S02E02"]
    assert existing == ["S02E01"]


def test_plan_puzzle_merged_fallback_uses_full_seasons(monkeypatch):
    """限定季上下文下仍要用全季已有集做合并单季推断（不能只看当前季）。"""
    from services import episode_numbering as numbering
    sub = {"id": 7, "name": "葬送的芙莉莲", "keyword": "葬送的芙莉莲",
           "category": "日番", "media_type": "tv", "season": 2,
           "season_map": "", "episode_offset": 0}
    raw = {(1, e) for e in range(1, 29)} | {(2, e) for e in range(1, 9)}

    def _ex(c, n, all_seasons=False):
        if all_seasons:
            return set(raw)
        return {(a, b) for (a, b) in raw if a == 2}
    monkeypatch.setattr(episodes, "existing_episodes", _ex)
    monkeypatch.setattr(numbering, "tmdb_counts", lambda s: {1: 38})
    episodes.set_plan_context(sub, 2)
    try:
        trees = [_tree([_node("Show S02E37.mkv"), _node("Show S02E38.mkv")])]
        pz = episodes.plan_puzzle(trees, "日番", "Show", sub=sub)
    finally:
        episodes.clear_plan_context()
    assert pz["covered"] == ["S02E09", "S02E10"]
    assert pz["existing"] == ["S02E%02d" % e for e in range(1, 9)]
    assert {"from": "S02E37", "to": "S02E09"} in pz["remapped"]


def test_want_name_for_uses_plan_context(monkeypatch):
    sub = _res_sub()
    episodes.set_plan_context(sub, 2)
    try:
        name = transfer_backends._want_name_for(
            "Show", "Show.S02.E29.1080p.mkv", "Show/Season 2/Show.S02.E29.1080p.mkv")
        assert name and "S02E01" in name and "29" not in name.split("S02E01")[0][-3:]
        skipped = transfer_backends._want_name_for(
            "Show", "Show.S02.E39.1080p.mkv", "Show/Season 2/Show.S02.E39.1080p.mkv")
        assert skipped is episodes.SKIP_WANT
    finally:
        episodes.clear_plan_context()


def test_reorganize_show_preview_uses_season_map(monkeypatch):
    from services import normalize as nz
    show_item = {"FileId": "SHOW1", "FileName": "测试剧 (2021)", "Type": 1}
    plans = [({"FileName": "测试剧.S02E29.mkv", "FileId": "f1", "Size": 100, "Type": 0},
              "测试剧 (2021)", 0, "SHOW1")]
    monkeypatch.setattr(nz.config, "g", lambda k, d=None: "EMBY1" if k == "EMBY_CID" else d)
    monkeypatch.setattr(nz.pan123, "ensure_folder_path", lambda a, b: "CAT1")
    monkeypatch.setattr(nz, "_pan_items",
                        lambda fid: [{"Type": 1, "FileName": "剧集", "FileId": "CAT1"}]
                        if fid == "EMBY1" else [show_item])
    monkeypatch.setattr(nz, "_pan_find_dir", lambda fid, name: show_item)
    monkeypatch.setattr(nz, "_pan_collect", lambda did, dname: list(plans))
    sub = {"name": "测试剧", "season": 2, "season_map": "1:28,2:10", "tmdb_id": 0}
    res = nz.reorganize_show("剧集", "测试剧 (2021)", apply=False, sub=sub)
    assert res["ok"] is True, res
    new_name = res["plans"][0]["new"]
    assert "S02E01" in new_name and "S02E29" not in new_name


# ── 6. 完成度 season_map 覆盖 ────────────────────────────────────────────────


def test_substat_season_map_overrides_tmdb(monkeypatch):
    sub = {"id": 990101, "name": "季图测试", "category": "日番",
           "media_type": "tv", "season": 2, "tmdb_id": 5,
           "season_map": '{"1":28,"2":10}'}
    detail = {"media_type": "tv", "seasons": [{
        "season_number": 1, "episode_count": 38, "air_date": "2020-01-01",
        "_season_total": 38, "name": "第 1 季"}]}
    monkeypatch.setattr(substat.tmdb, "details", lambda *a, **k: detail)
    substat._CACHE.clear()
    ex = {(2, e) for e in range(1, 11)}
    out = substat._describe(sub, existing_labels=ex)
    c = out["completion"]
    assert c["expected"] == 10 and c["existing"] == 10 and c["complete"] is True
    assert [int(s["season_number"]) for s in out["seasons"]] == [2]
    assert substat.completion_key(sub) != substat.completion_key(
        dict(sub, season_map=""))
