"""v2.43.0 纠偏记忆管理回归测试。

覆盖：纠偏筛选/启停/统计、season_map 反推、建议 API 与一键应用。
全部本地可跑，不触网。
"""

from api import subs as subsapi
from services import episode_learning, episode_numbering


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


def _add_rules(fresh_db):
    fresh_db.add_episode_correction(
        "name:剧A", show_name="剧A", season=2, from_episode=181,
        to_season=2, to_episode=11, source="cloud_rename")
    fresh_db.add_episode_correction(
        "name:剧B", show_name="剧B", season=1, from_episode=29,
        to_season=2, to_episode=1, source="review")
    fresh_db.add_episode_correction(
        "name:剧C", show_name="剧C", season=1, from_episode=5,
        to_season=1, to_episode=4, source="manual")


def test_db_correction_filters_and_toggle(fresh_db):
    _add_rules(fresh_db)
    assert len(fresh_db.list_episode_corrections(query="剧A")) == 1
    assert len(fresh_db.list_episode_corrections(source="review")) == 1
    assert len(fresh_db.list_episode_corrections(enabled=True)) == 3
    assert len(fresh_db.list_episode_corrections(enabled=False)) == 0

    rows = fresh_db.list_episode_corrections(query="剧B")
    cid = int(rows[0]["id"])
    assert fresh_db.set_episode_correction_enabled(cid, False) is True
    assert fresh_db.find_episode_corrections(["name:剧B"]) == []
    facets = fresh_db.episode_correction_facets()
    assert facets["total"] == 3 and facets["enabled"] == 2 and facets["disabled"] == 1
    assert len(fresh_db.list_episode_corrections(enabled=False)) == 1
    assert fresh_db.set_episode_correction_enabled(cid, True) is True
    assert len(fresh_db.find_episode_corrections(["name:剧B"])) == 1


def test_infer_season_map_from_absolute_corrections():
    rules = [{"season": 2, "from_episode": 181, "to_season": 2,
              "to_episode": 11, "hits": 1}]
    got = episode_learning.infer_season_map(rules, 2, {2: 10}, "TMDB")
    assert got["season_map_text"] == "1:170,2:10"
    assert got["counts"] == {1: 170, 2: 10}
    assert got["confidence"] == "medium"
    assert got["current_source"] == "TMDB"
    assert "S01 共 170 集" in got["reason"]

    observed = episode_learning.infer_season_map(rules, 2, {}, "")
    assert observed["season_map_text"] == "1:170,2:11"
    assert observed["current_source"] == "observed"
    assert observed["confidence"] == "low"


def test_infer_season_map_multiple_seasons_and_ambiguous():
    rules = [
        {"season": 1, "from_episode": 29, "to_season": 2, "to_episode": 1, "hits": 1},
        {"season": 2, "from_episode": 51, "to_season": 3, "to_episode": 1, "hits": 1},
        {"season": 2, "from_episode": 52, "to_season": 3, "to_episode": 2, "hits": 1},
    ]
    got = episode_learning.infer_season_map(rules, 3, {3: 12}, "现有季图")
    assert got["season_map_text"] == "1:28,2:22,3:12"
    assert got["confidence"] == "high"

    # 同目标季两个候选势均力敌 → 拒绝猜测
    ambiguous = [
        {"season": 2, "from_episode": 29, "to_season": 2, "to_episode": 1, "hits": 1},
        {"season": 2, "from_episode": 40, "to_season": 2, "to_episode": 2, "hits": 1},
    ]
    assert episode_learning.infer_season_map(ambiguous, 2, {2: 10}, "TMDB") is None

    # 普通同季小幅改号（5→4）不足以推断前季集数
    assert episode_learning.infer_season_map(
        [{"season": 2, "from_episode": 5, "to_season": 2, "to_episode": 4}],
        2, {2: 10}, "TMDB") is None


def test_api_correction_filters_toggle_and_facets(fresh_db):
    _add_rules(fresh_db)
    h = _call("/api/pan/episode_corrections", q={"q": ["剧A"], "enabled": ["1"]})
    assert h.code == 200 and h.obj["count"] == 1
    assert h.obj["facets"]["total"] == 3
    cid = int(h.obj["items"][0]["id"])
    t = _call("/api/pan/episode_corrections/%d" % cid, method="POST",
              body={"enabled": 0})
    assert t.code == 200 and t.obj["ok"] is True and t.obj["enabled"] == 0
    off = _call("/api/pan/episode_corrections", q={"enabled": ["0"]})
    assert off.obj["count"] == 1 and off.obj["items"][0]["id"] == cid
    on = _call("/api/pan/episode_corrections", q={"enabled": ["1"]})
    assert on.obj["count"] == 2


def test_api_suggestions_and_apply(fresh_db, monkeypatch):
    sid = fresh_db.add_pan_sub("测试剧", "测试剧", "日番", tmdb_id=999, season=2)
    fresh_db.add_episode_correction(
        "tmdb:999", show_name="测试剧", season=2, from_episode=181,
        to_season=2, to_episode=11, source="review")
    monkeypatch.setattr(episode_numbering, "tmdb_counts", lambda s: {2: 10})
    got = _call("/api/pan/episode_corrections/suggestions")
    assert got.code == 200 and got.obj["count"] == 1
    item = got.obj["items"][0]
    assert item["subscription_id"] == sid
    assert item["season_map_text"] == "1:170,2:10"
    assert item["already"] is False

    applied = _call("/api/pan/episode_corrections/apply", method="POST",
                    body={"subscription_id": sid, "show_key": "tmdb:999"})
    assert applied.code == 200, applied.obj
    assert fresh_db.get_pan_sub(sid)["season_map"] == '{"1":170,"2":10}'

    # 再次建议时标记已应用；显式非法 season_map 被拒绝
    again = _call("/api/pan/episode_corrections/suggestions")
    assert again.obj["items"][0]["already"] is True
    bad = _call("/api/pan/episode_corrections/apply", method="POST",
                body={"subscription_id": sid, "season_map": "bad"})
    assert bad.code == 400
    blank = _call("/api/pan/episode_corrections/apply", method="POST",
                  body={"subscription_id": sid, "season_map": ""})
    assert blank.code == 400
