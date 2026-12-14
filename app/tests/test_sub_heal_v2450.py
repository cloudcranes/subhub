"""v2.45.0 订阅自愈与错集修复回归测试。全部本地可跑，不触网。"""
from api import heal as healapi
from services import sub_heal


class _H:
    def __init__(self):
        self.code = None
        self.obj = None

    def _json(self, code, obj):
        self.code = code
        self.obj = obj


def _call(path, method="GET", q=None, body=None):
    h = _H()
    healapi.handle(h, path, method, q or {}, body or {})
    return h


def _detail(counts):
    return {"media_type": "tv", "seasons": [
        {"season_number": sn, "episode_count": cnt, "air_date": "2020-01-01"}
        for sn, cnt in sorted(counts.items())
    ]}


def _files(*rows):
    out = []
    for i, row in enumerate(rows):
        name, size = row[0], row[1]
        season = row[2] if len(row) > 2 else 2
        out.append({
            "file_id": "f%d" % (i + 1), "parent_id": "p1",
            "dir_name": "Season %d" % season, "name": name,
            "size": size, "depth": 1,
        })
    return out


def test_plan_wrong_duplicate_out_of_range_missing():
    sub = {"id": 1, "name": "长篇", "category": "日番", "media_type": "tv",
           "season": 2, "season_map": "1:12,2:10"}
    files = _files(
        ("长篇 - S02E15 [1080p].mp4", 100),
        ("长篇 - S02E01 [1080p].mp4", 100),
        ("长篇 - S02E01 [1080p] copy.mp4", 100),
        ("长篇 - S02E99 [1080p].mp4", 100),
    )
    p = sub_heal.build_plan_from(sub, files, detail=_detail({1: 12, 2: 10}),
                                 folder_id="d1", folder_name="长篇",
                                 today="2026-12-14")
    assert p["counts"]["wrong_episode"] == 1
    assert p["counts"]["duplicate_episode"] == 1
    assert p["counts"]["out_of_range"] == 1
    assert p["counts"]["missing_episode"] > 0
    assert p["wrong_episodes"][0]["raw_episode"] == 15
    assert p["wrong_episodes"][0]["episode"] == 3
    rename = next(a for a in p["actions"] if a["type"] == "rename")
    new_names = [x["new"] for x in rename["plans"]]
    assert any("S02E03" in n for n in new_names)
    assert "S02E03" not in p["missing_episodes"]
    assert "S02E02" in p["missing_episodes"]
    assert all(x.startswith("S02") for x in p["missing_episodes"])
    assert any(a["type"] == "supplement" for a in p["actions"])
    assert any(a["type"] == "dedup" for a in p["actions"])
    assert any(a["type"] == "manual" and not a["executable"] for a in p["actions"])


def test_plan_parallel_versions_not_auto_dedup():
    sub = {"id": 2, "name": "剧", "category": "日番", "media_type": "tv",
           "season": 1, "season_map": "1:3"}
    files = _files(
        ("剧 - S01E01 [1080p].mp4", 100, 1),
        ("剧 - S01E01 [2160p].mp4", 200, 1),
    )
    p = sub_heal.build_plan_from(sub, files, detail=_detail({1: 3}),
                                 folder_id="d2", folder_name="剧",
                                 today="2026-12-14")
    assert p["counts"]["duplicate_episode"] == 0
    assert p["counts"]["parallel_versions"] == 1
    assert not any(a["type"] == "dedup" for a in p["actions"])


def test_plan_learned_correction_maps_absolute_episode(fresh_db):
    fresh_db.add_episode_correction(
        show_key="tmdb:2002", show_name="芙莉莲", season=2,
        from_episode=181, to_season=2, to_episode=11, source="rename")
    sub = {"id": 3, "name": "芙莉莲", "category": "日番", "media_type": "tv",
           "season": 2, "tmdb_id": 2002}
    files = _files(("芙莉莲 - S02E181 [1080p].mp4", 100))
    p = sub_heal.build_plan_from(sub, files, detail=_detail({1: 28, 2: 11}),
                                 folder_id="d3", folder_name="芙莉莲",
                                 today="2026-12-14")
    assert p["counts"]["wrong_episode"] == 1
    assert p["wrong_episodes"][0]["method"] == "learned"
    assert p["wrong_episodes"][0]["episode"] == 11
    rename = next(a for a in p["actions"] if a["type"] == "rename")
    assert any("S02E11" in x["new"] for x in rename["plans"])
    assert "S02E11" not in p["missing_episodes"]


def test_plan_season_map_suggestion_from_diagnosis():
    sub = {"id": 4, "name": "芙莉莲", "category": "日番", "media_type": "tv",
           "season": 2}
    files = _files(
        *[("芙莉莲 - S01E%02d [1080p].mp4" % e, 100, 1) for e in range(1, 29)],
        *[("芙莉莲 - S02E%02d [1080p].mp4" % e, 100, 2) for e in range(1, 11)],
    )
    p = sub_heal.build_plan_from(sub, files, detail=_detail({1: 38}),
                                 folder_id="d4", folder_name="芙莉莲",
                                 today="2026-12-14")
    assert p["season_suggestion"]["season_map"] == "1:28,2:10"
    assert any(a["type"] == "season_map" for a in p["actions"])
    assert p["counts"]["missing_episode"] == 0


def test_api_get_settings_run_and_apply(fresh_db, monkeypatch):
    fresh_db.add_pan_sub("自愈剧", "自愈剧", "日番", tmdb_id=3003)
    monkeypatch.setattr(sub_heal, "load_report", lambda: {
        "ok": True, "items": [{"subscription_id": 1, "name": "自愈剧"}],
        "summary": {"total": 1}, "generated_at": "2026-12-14 10:00:00"})
    monkeypatch.setattr(sub_heal, "load_state", lambda: {
        "enabled": False, "interval_hours": 12, "last_run": "", "last_job": 0})
    monkeypatch.setattr(sub_heal, "scan_running", lambda: (False, 0))
    r = _call("/api/selfheal")
    assert r.code == 200 and r.obj["report"]["items"][0]["name"] == "自愈剧"

    called = {}

    def _fake_state(patch=None):
        called["patch"] = patch
        return {"enabled": True, "interval_hours": 6, "last_run": "", "last_job": 0}

    monkeypatch.setattr(sub_heal, "save_state", _fake_state)
    s = _call("/api/selfheal/settings", method="POST",
              body={"enabled": True, "interval_hours": 6})
    assert s.code == 200 and called["patch"] == {"enabled": True, "interval_hours": 6}
    bad = _call("/api/selfheal/settings", method="POST", body={"interval_hours": 0})
    assert bad.code == 400

    monkeypatch.setattr(sub_heal, "start_scan_job", lambda sids=None, source="manual": 88)
    run = _call("/api/selfheal/run", method="POST", body={"sids": [1]})
    assert run.code == 200 and run.obj["job"] == 88

    no_confirm = _call("/api/selfheal/apply", method="POST",
                       body={"items": [{"subscription_id": 1, "actions": ["rename"]}]})
    assert no_confirm.code == 400

    seen = {}

    def _fake_batch(items, confirm=False, **kw):
        seen["items"] = items
        seen["confirm"] = confirm
        return {"ok": True, "results": [{"ok": True, "subscription_id": 1}]}

    monkeypatch.setattr(sub_heal, "apply_batch", _fake_batch)
    ap = _call("/api/selfheal/apply", method="POST", body={
        "items": [{"subscription_id": 1, "actions": ["rename", "supplement"]}],
        "confirm": True})
    assert ap.code == 200 and ap.obj["ok"] is True
    assert seen["confirm"] is True and seen["items"][0]["actions"] == ["rename", "supplement"]

    bad_act = _call("/api/selfheal/apply", method="POST", body={
        "items": [{"subscription_id": 1, "actions": ["drop_all"]}], "confirm": True})
    assert bad_act.code == 400


def test_apply_actions_season_map_dedup_rename_supplement(fresh_db, monkeypatch, tmp_path):
    sid = fresh_db.add_pan_sub("修复剧", "修复剧", "日番", tmdb_id=4004, season=2)
    monkeypatch.setattr(sub_heal.library_apply, "MANIFEST_DIR", str(tmp_path))
    plan = {
        "subscription_id": sid, "name": "修复剧", "category": "日番",
        "folder_id": "d1", "folder_name": "修复剧 (2025)",
        "season_suggestion": {"season_map": "1:28,2:10"},
        "actions": [
            {"id": "%d:season_map" % sid, "type": "season_map",
             "executable": True, "season_map": "1:28,2:10"},
        ],
        "duplicates": [{
            "file_id": "dup1", "name": "修复剧 - S02E01 copy.mp4",
            "parent_id": "p1", "size": 100,
        }],
        "missing": [[2, 10]],
    }
    trashed = []

    class _Pan:
        def _list_dir(self, parent):
            assert parent == "p1"
            return [{"FileId": "dup1", "FileName": "修复剧 - S02E01 copy.mp4",
                     "Size": 100}]

        def trash_item(self, it):
            trashed.append(it["FileId"])
            return True

    seen = {}

    def _reorg(cat, folder, year=None, apply=True, recorder=None, source_name=None, sub=None):
        seen["sub"] = dict(sub or {})
        seen["folder"] = folder
        if callable(recorder):
            recorder("rename", file_id="f1", old="a", new="b")
        return {"ok": True, "msg": "ok", "plans": [{"file_id": "f1"}]}

    def _supp(sid2):
        seen["supp"] = sid2
        return {"ok": True, "started": True}

    r = sub_heal.apply_actions(
        sid, ["supplement", "rename", "dedup", "season_map"], confirm=True,
        plan_item=plan, pan=_Pan(), reorganize_fn=_reorg,
        supplement_fn=_supp, strm_fn=lambda *a: None)
    assert r["ok"] is True, r
    assert fresh_db.get_pan_sub(sid)["season_map"] == '{"1":28,"2":10}'
    assert seen["sub"]["season_map"] == '{"1":28,"2":10}'
    assert trashed == ["dup1"]
    assert seen["supp"] == sid
    assert r["manifest_id"]
    # 动作顺序：季图先于改名，去重先于改名，补集最后
    assert [x["action"] for x in r["results"]] == ["season_map", "dedup", "rename", "supplement"]


def test_scheduled_state(monkeypatch):
    monkeypatch.setattr(sub_heal, "HEAL_FILE", sub_heal.HEAL_FILE + ".unused")
    monkeypatch.setattr(sub_heal, "STATE_FILE", sub_heal.STATE_FILE + ".test")
    monkeypatch.setattr(sub_heal, "scan_running", lambda: (False, 0))
    started = []
    monkeypatch.setattr(sub_heal, "start_scan_job",
                        lambda sids=None, source="manual": started.append(source) or 99)
    try:
        sub_heal.save_state({"enabled": False, "interval_hours": 6, "last_run": ""})
        assert sub_heal.maybe_run_scheduled(now=1000)["reason"] == "disabled"
        sub_heal.save_state({"enabled": True})
        r = sub_heal.maybe_run_scheduled(now=1000)
        assert r["ran"] is True and started == ["scheduled"]
        sub_heal.save_state({"last_run": "2026-12-14 10:00:00"})
        import time as _t
        t0 = _t.mktime(_t.strptime("2026-12-14 10:00:00", "%Y-%m-%d %H:%M:%S"))
        assert sub_heal.maybe_run_scheduled(now=t0 + 60)["reason"] == "not_due"
    finally:
        try:
            import os
            os.remove(sub_heal.STATE_FILE)
        except Exception:
            pass
