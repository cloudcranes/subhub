"""v2.44.0 季结构诊断回归测试。全部本地可跑，不触网。"""

from api import subs as subsapi
from services import season_diagnosis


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


def _lib(*ranges):
    out = set()
    for sn, end in ranges:
        out |= {(sn, ep) for ep in range(1, end + 1)}
    return out


def test_diagnose_merged_single_season():
    sub = {"id": 1, "name": "芙莉莲", "season": 2, "media_type": "tv"}
    r = season_diagnosis.diagnose_sub(
        sub, raw_counts={1: 38}, base_counts={1: 38},
        lib_eps=_lib((1, 28), (2, 10)))
    assert r["suggested_season_map"] == "1:28,2:10"
    assert r["suggestion_confidence"] == "high"
    assert r["needs_attention"] is True
    assert any(i["code"] == "merged_tmdb" for i in r["issues"])
    assert r["season_rows"][1]["status"] == "merged"


def test_diagnose_count_above_and_suggestion_preserves_other_seasons():
    sub = {"id": 2, "name": "剧", "season": 2, "media_type": "tv"}
    r = season_diagnosis.diagnose_sub(
        sub, raw_counts={1: 28, 2: 10}, base_counts={1: 28, 2: 10},
        lib_eps=_lib((1, 28), (2, 12)))
    assert r["suggested_season_map"] == "1:28,2:12"
    assert "S02 库内 12 集高于 TMDB 10 集" in r["suggestion_reason"]
    assert any(i["code"] == "count_above" and i["season"] == 2 for i in r["issues"])


def test_diagnose_missing_target_season():
    sub = {"id": 3, "name": "剧", "season": 2, "media_type": "tv"}
    r = season_diagnosis.diagnose_sub(
        sub, raw_counts={1: 28, 2: 10}, base_counts={1: 28, 2: 10},
        lib_eps=_lib((1, 28)))
    assert r["suggested_season_map"] == ""
    assert any(i["code"] == "missing_season" and i["season"] == 2 for i in r["issues"])
    assert any(row["status"] == "missing" and row["season"] == 2
               for row in r["season_rows"])


def test_diagnose_non_contiguous_absolute_numbering_not_suggested():
    sub = {"id": 4, "name": "长篇", "season": 2, "media_type": "tv"}
    lib = {(1, ep) for ep in range(1, 171)} | {(2, ep) for ep in range(157, 182)}
    r = season_diagnosis.diagnose_sub(
        sub, raw_counts={1: 170, 2: 26}, base_counts={1: 170, 2: 26},
        lib_eps=lib)
    assert r["suggested_season_map"] == ""
    assert any(i["code"] == "absolute_numbering" and i["season"] == 2
               for i in r["issues"])


def test_diagnose_scan_error_and_existing_map_covered():
    sub = {"id": 5, "name": "剧", "season": 2, "media_type": "tv"}
    err = season_diagnosis.diagnose_sub(
        sub, raw_counts={1: 28, 2: 10}, base_counts={1: 28, 2: 10},
        lib_eps=None, scan_error="boom")
    assert err["scan_error"] is True
    assert any(i["code"] == "scan_error" for i in err["issues"])

    covered = season_diagnosis.diagnose_sub(
        sub, raw_counts={1: 38}, base_counts={1: 28, 2: 10},
        lib_eps=_lib((1, 28), (2, 10)))
    assert covered["suggested_season_map"] == ""
    assert covered["ok"] is True


def test_api_diagnosis_and_apply(fresh_db, monkeypatch):
    sid = fresh_db.add_pan_sub("诊断剧", "诊断剧", "日番", tmdb_id=1001, season=2)
    monkeypatch.setattr(season_diagnosis, "diagnose", lambda sub: {
        "subscription_id": sid, "name": sub.get("name"), "season": 2,
        "suggested_season_map": "1:28,2:10", "needs_attention": True,
        "issues": [], "season_rows": [], "scan_error": False,
    })
    h = _call("/api/pan/season_diagnosis", q={"sid": [str(sid)]})
    assert h.code == 200 and h.obj["result"]["suggested_season_map"] == "1:28,2:10"

    a = _call("/api/pan/season_diagnosis/apply", method="POST",
              body={"subscription_id": sid, "season_map": "1:28, 2:10"})
    assert a.code == 200, a.obj
    assert fresh_db.get_pan_sub(sid)["season_map"] == '{"1":28,"2":10}'

    bad = _call("/api/pan/season_diagnosis/apply", method="POST",
                body={"subscription_id": sid, "season_map": "bad"})
    assert bad.code == 400
    missing = _call("/api/pan/season_diagnosis", q={"sid": ["999999"]})
    assert missing.code == 404
