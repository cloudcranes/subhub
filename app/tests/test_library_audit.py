"""库级整理：审计/匹配/重复判定/执行/回滚。"""
import json

import pytest

from services import library_apply, library_audit


def _entry(fid="f1", name="X (2026)", title="X", year="2026", cat="日番",
           tmdb=1, mt="tv", ep=1):
    return {
        "id": "id-" + fid, "category": cat, "folder_id": fid, "current_name": name,
        "title_hint": title, "year_hint": year, "kind": "tv" if mt == "tv" else "movie",
        "files": [{"file_id": "file-" + fid, "parent_id": fid, "name": "%s.S01E%02d.mkv" % (title, ep),
                   "size": 100}],
        "episodes": [{"file_id": "file-" + fid, "parent_id": fid,
                      "name": "%s.S01E%02d.mkv" % (title, ep), "size": 100,
                      "season": 1, "episode": ep, "quality": "1080p"}],
        "unparsed": [], "duplicate_episodes": [], "flat_files": 0,
        "seasons": [1], "episode_set": [(1, ep)], "total_files": 1,
        "match": {"status": "matched", "how": "auto", "score": 100, "tmdb_id": tmdb,
                  "media_type": mt, "title": title, "year": year,
                  "target_name": "%s (%s)" % (title, year), "target_category": cat,
                  "number_of_seasons": 1, "number_of_episodes": 1,
                  "seasons": [{"season_number": 1, "episode_count": 1}]},
        "actions": [{"id": "reorganize_files", "type": "reorganize_files", "label": "整理"}],
        "issues": [], "completion": {},
    }


def test_parse_dir_name_strips_year_and_quality():
    p = library_audit.parse_dir_name("苍兰诀 (2022) 2160p")
    assert p["title"] == "苍兰诀"
    assert p["year"] == "2022"
    assert library_audit.parse_dir_name("幻视任务")["year"] == ""


def test_same_title_different_media_are_parallel_not_duplicates():
    a = _entry("a", "苍兰诀 (2022)", "苍兰诀", "2022", "国漫", 100, "tv")
    b = _entry("b", "苍兰诀 (2022)", "苍兰诀", "2022", "国产剧", 200, "tv")
    b["match"]["media_type"] = "movie"
    library_audit._mark_duplicates([a, b])
    assert "parallel_versions" in a["issues"]
    assert "parallel_versions" in b["issues"]
    assert "duplicate_folder" not in a["issues"]
    assert not any(x.get("type") == "merge_folder" for x in b["actions"])


def test_audit_persists_full_entries_when_paged(monkeypatch, tmp_path):
    """R5C-04：limit/offset 只影响本次返回，落盘必须是完整 entries。"""
    monkeypatch.setattr(library_audit, "AUDIT_FILE", str(tmp_path / "audit.json"))
    monkeypatch.setattr(library_audit, "OVERRIDE_FILE", str(tmp_path / "ov.json"))
    monkeypatch.setattr(library_audit, "_CACHE", {})
    monkeypatch.setattr(library_audit, "scan_category",
                        lambda cat: [_entry("a", name="A (2026)", title="A"),
                                     _entry("b", name="B (2026)", title="B")])
    monkeypatch.setattr(library_audit, "match_entry",
                        lambda e, **kw: ({"status": "unmatched", "reason": "test"}, []))
    d = library_audit.audit_library(category="日番", refresh=True, limit=1, offset=0)
    assert d["total"] == 2 and len(d["items"]) == 1
    saved = json.loads(open(str(tmp_path / "audit.json"), encoding="utf-8").read())
    assert saved["total"] == 2 and len(saved["items"]) == 2


def test_same_tmdb_is_duplicate_with_merge_action():
    a = _entry("a", "X", "X", "2026", "日番", 1, "tv", 1)
    b = _entry("b", "X (2026)", "X", "2026", "日番", 1, "tv", 2)
    library_audit._mark_duplicates([a, b])
    assert "duplicate_folder" in a["issues"]
    assert "duplicate_folder" in b["issues"]
    # 目录名已经等于 TMDB target_name 的那一个才是规范目录：合并后最终目录名就是
    # target_name，规范目录若不叫这个名字，改名会和已存在的同名目录撞名。
    assert b.get("canonical") is True
    assert a.get("canonical") is None
    assert any(x.get("type") == "merge_folder" for x in a["actions"])
    assert not any(x.get("type") == "merge_folder" for x in b["actions"])


def test_canonical_falls_back_to_episode_count_without_exact_name():
    a = _entry("a", "X", "X", "2026", "日番", 1, "tv", 1)
    b = _entry("b", "Y (2026)", "X", "2026", "日番", 1, "tv", 2)
    b["episode_set"] = [(1, 1), (1, 2)]
    library_audit._mark_duplicates([a, b])
    # 两个目录名都不等于 target_name 时，回退到「集数多者优先」
    assert b.get("canonical") is True
    assert any(x.get("type") == "merge_folder" for x in a["actions"])


def test_same_title_same_type_different_tmdb_is_different_versions():
    a = _entry("a", "X", "X", "2026", "日番", 1, "tv")
    b = _entry("b", "X", "X", "2026", "日番", 2, "tv")
    library_audit._mark_duplicates([a, b])
    assert "different_versions" in a["issues"]
    assert "duplicate_folder" not in a["issues"]


def test_evaluate_missing_episode_and_flat_files():
    e = _entry()
    e["match"]["seasons"] = [{"season_number": 1, "episode_count": 2}]
    e["episode_set"] = [(1, 1)]
    e["flat_files"] = 1
    ev = library_audit.evaluate_entry(e, e["match"])
    assert "missing_episode" in ev["issues"]
    assert "flat_files" in ev["issues"]
    assert ev["completion"]["missing"] == 1
    assert any(a["type"] == "reorganize_files" for a in ev["actions"])


def test_file_target_name_has_single_year():
    e = _entry()
    name = library_audit._file_target_name(e["match"], e["episodes"][0])
    assert name.startswith("X (2026) - S01E01")
    assert name.count("(2026)") == 1


class _FakePan:
    def __init__(self):
        self.moves, self.renames, self.trashed = [], [], []
        self.dirs = {}

    def ensure_folder_path(self, parent, path):
        return "cat:" + path

    def ensure_folder(self, parent, name):
        return parent + "/" + name

    def move_files(self, ids, parent):
        self.moves.append((list(ids), parent))
        return True

    def rename(self, fid, name):
        self.renames.append((fid, name))
        return True

    def trash_item(self, item):
        self.trashed.append(item)
        return True

    def _list_dir(self, fid):
        return []


def test_dry_run_never_writes_and_previews_current_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(library_apply, "MANIFEST_DIR", str(tmp_path))
    e = _entry()
    e["actions"] = [{"id": "move_folder", "type": "move_folder", "label": "移动分类"}]
    calls = []

    def fake_reorg(cat, name, year=None, apply=False, recorder=None, source_name=None):
        calls.append((cat, name, apply))
        return {"ok": True, "plans": [{"old": "a", "new": "b"}]}

    pan = _FakePan()
    r = library_apply.apply_items([e["id"]], dry_run=True, audit={"items": [e]},
                                  pan=pan, reorganize_fn=fake_reorg)
    assert r["ok"] is True and r["dry_run"] is True
    assert calls and calls[0][0] == e["category"] and calls[0][2] is False
    assert pan.moves == [] and pan.renames == []


def test_apply_requires_confirm(tmp_path, monkeypatch):
    monkeypatch.setattr(library_apply, "MANIFEST_DIR", str(tmp_path))
    e = _entry()
    r = library_apply.apply_items([e["id"]], dry_run=False, confirm=False,
                                  audit={"items": [e]}, pan=_FakePan(),
                                  reorganize_fn=lambda *a, **k: {"ok": True, "plans": []})
    assert r["ok"] is False and "confirm" in r["error"]


def test_apply_records_manifest_and_rollback(tmp_path, monkeypatch):
    monkeypatch.setattr(library_apply, "MANIFEST_DIR", str(tmp_path))
    e = _entry()
    pan = _FakePan()

    def fake_reorg(cat, name, year=None, apply=False, recorder=None, source_name=None):
        if recorder:
            recorder("rename", file_id="file-f1", old="old.mkv", new="new.mkv")
        return {"ok": True, "plans": [{"old": "old.mkv", "new": "new.mkv"}]}

    r = library_apply.apply_items([e["id"]], dry_run=False, confirm=True,
                                  audit={"items": [e]}, pan=pan,
                                  reorganize_fn=fake_reorg, trigger_strm=False)
    assert r["ok"] is True and r["manifest_id"]
    mf = json.loads((tmp_path / (r["manifest_id"] + ".json")).read_text())
    assert mf["ops"] and mf["ops"][0]["op"] == "rename"
    rb = library_apply.rollback(r["manifest_id"], confirm=True, pan=pan)
    assert rb["ok"] is True
    assert pan.renames[-1] == ("file-f1", "old.mkv")

def test_same_tmdb_different_category_is_parallel_not_duplicate():
    a = _entry("a", "苍兰诀 (2022)", "苍兰诀", "2022", "国漫", 130368, "tv")
    b = _entry("b", "苍兰诀 (2022)", "苍兰诀", "2022", "国产剧", 130368, "tv")
    a["issues"] = ["wrong_category"]
    a["actions"] = [{"id": "move_folder", "type": "move_folder", "label": "移动分类：国产剧"}]
    library_audit._mark_duplicates([a, b])
    assert "parallel_versions" in a["issues"] and "parallel_versions" in b["issues"]
    assert "duplicate_folder" not in a["issues"] and "duplicate_folder" not in b["issues"]
    assert "wrong_category" not in a["issues"]
    assert not any(x.get("type") == "move_folder" for x in a["actions"])



def test_preview_uses_current_name_when_target_title_differs():
    e = _entry("f1", "挣扎吧，亚当 (2024)", "挣扎吧，亚当君", "2024", "日番", 1, "tv")
    e["match"]["target_name"] = "挣扎吧，亚当君 (2024)"
    calls = []

    def fake_reorg(cat, name, year=None, apply=False, recorder=None, source_name=None):
        calls.append((name, source_name))
        return {"ok": True, "plans": []}

    r = library_apply._preview_one(e, actions=[{"type": "reorganize_files"}],
                                   reorganize_fn=fake_reorg)
    assert r["ok"] is True
    assert calls == [("挣扎吧，亚当君 (2024)", "挣扎吧，亚当 (2024)")]


def test_file_target_name_keeps_special_season_zero():
    e = _entry("f1", "刺客伍六七 (2018)", "刺客伍六七", "2018", "国产剧", 1, "tv")
    e["episodes"] = [{"file_id": "x", "parent_id": "f1",
                      "name": "刺客伍六七 (2018) - S00E01 [2160p].mp4", "size": 1,
                      "season": 0, "episode": 1, "quality": "2160p"}]
    name = library_audit._file_target_name(e["match"], e["episodes"][0])
    assert "S00E01" in name
    assert "S01E01" not in name


def _dup_entry(sizes):
    """构造同集多文件的条目：sizes 决定是纯副本（全同）还是多版本（不同）。"""
    e = _entry("f1", "沧元图 (2023)", "沧元图", "2023", "国漫", 1, "tv", 104)
    files, eps = [], []
    for i, sz in enumerate(sizes):
        nm = "沧元图 S01E104 2160p.MWeb%s.mkv" % ("" if i == 0 else ".v%d" % i)
        files.append({"file_id": "f%d" % i, "parent_id": "f1", "name": nm, "size": sz})
        eps.append({"file_id": "f%d" % i, "parent_id": "f1", "name": nm, "size": sz,
                    "season": 1, "episode": 104, "episode_end": None, "quality": "2160p"})
    e["files"], e["episodes"] = files, eps
    e["episode_set"] = [(1, 104)]
    e["duplicate_episodes"] = eps[1:]
    e["duplicate_same"] = eps[1:] if len(set(sizes)) == 1 else []
    e["duplicate_diff"] = [] if len(set(sizes)) == 1 else eps[1:]
    return e


def test_same_size_duplicates_become_dedup_action():
    e = _dup_entry([100, 100])
    r = library_audit.evaluate_entry(e, e["match"])
    assert "duplicate_episode" in r["issues"]
    assert "parallel_versions" not in r["issues"]
    acts = [a for a in r["actions"] if a.get("type") == "dedup_files"]
    assert acts and acts[0]["file_ids"] == ["f1"]
    # 同尺寸副本不该再触发人工确认
    assert not any(a.get("type") == "manual_review" for a in r["actions"])


def test_different_size_duplicates_are_parallel_versions():
    e = _dup_entry([100, 200])
    r = library_audit.evaluate_entry(e, e["match"])
    assert "parallel_versions" in r["issues"]
    assert "duplicate_episode" not in r["issues"]
    assert not any(a.get("type") == "dedup_files" for a in r["actions"])


def test_movie_never_reports_unparsed_or_manual_review_files():
    e = _entry("m1", "毕正明的证明 (2025)", "毕正明的证明", "2025", "华语电影", 9, "movie")
    e["kind"] = "movie"
    e["unparsed"] = [{"file_id": "u1", "name": "毕正明的证明 (2025) - 2160p.mkv", "size": 1}]
    e["match"]["media_type"] = "movie"
    e["match"]["number_of_seasons"] = 0
    e["match"]["seasons"] = []
    r = library_audit.evaluate_entry(e, e["match"])
    assert "unparsed_file" not in r["issues"]
    assert not any(a.get("type") == "manual_review" for a in r["actions"])


def test_dedup_files_trashes_same_size_copy_only():
    """同尺寸副本走回收站：必须重新列目录拿完整 item（回收站接口要 Size/Etag）。"""
    from services import library_apply

    e = _dup_entry([100, 100])
    e["files"][1]["parent_id"] = "d1"
    ops = []

    class FakePan:
        def __init__(self):
            self.trashed = []

        def _list_dir(self, parent):
            if parent == "d1":
                return [{"FileId": "f1", "FileName": "沧元图 S01E104 2160p.MWeb.v1.mkv",
                         "Size": 100, "Type": 0, "S3KeyFlag": "x", "Etag": "e"}]
            return []

        def trash_item(self, item):
            self.trashed.append(item)
            return True

    pan = FakePan()
    n = library_apply._dedup_files(e, [{"type": "dedup_files", "file_ids": ["f1"]}],
                                   pan, lambda op, **kw: ops.append((op, kw)), [])
    assert n == 1
    assert pan.trashed[0]["FileId"] == "f1"
    assert ops[0][0] == "trash_file" and ops[0][1]["file_id"] == "f1"


def test_dedup_files_skips_missing_item():
    """列目录里找不到就报错跳过，绝不盲删。"""
    from services import library_apply

    e = _dup_entry([100, 100])

    class FakePan:
        def _list_dir(self, parent):
            return []

        def trash_item(self, item):
            raise AssertionError("不该调用")

    errs = []
    n = library_apply._dedup_files(e, [], FakePan(), lambda op, **kw: None, errs)
    assert n == 0
    assert errs and "找不到重复文件" in errs[0]


def test_rollback_records_trash_file_as_skipped(tmp_path, monkeypatch):
    from services import library_apply

    monkeypatch.setattr(library_apply, "MANIFEST_DIR", str(tmp_path))
    mid = "m1"
    library_apply._atomic_json(str(tmp_path / (mid + ".json")),
                               {"id": mid, "created_at": "x", "items": [], "status": "done",
                                "ops": [{"op": "trash_file", "file_id": "f1", "name": "a.mkv"}]})
    r = library_apply.rollback(mid, confirm=True, pan=object())
    assert r["ok"] is True
    assert r["skipped"][0]["reason"] == "回收站文件需手动恢复"


def test_audit_single_flight(fresh_db, monkeypatch):
    """同一时刻只允许一个审计任务：重复触发返回同一个 job，不并发扫 123。"""
    import threading
    import time as _t

    calls = []

    def fake_audit(category=None, refresh=True, limit=0, offset=0, progress=None):
        calls.append(1)
        _t.sleep(0.3)
        return {"summary": {"total": 0, "matched": 0, "ambiguous": 0, "unmatched": 0}}

    monkeypatch.setattr(library_audit, "audit_library", fake_audit)
    j1 = library_audit.start_audit_job()
    j2 = library_audit.start_audit_job()
    assert j1 == j2
    running, jid = library_audit.audit_running()
    assert running is True and jid == j1
    # 等任务收尾后放行下一轮
    for _ in range(40):
        if not library_audit.audit_running()[0]:
            break
        _t.sleep(0.05)
    assert library_audit.audit_running()[0] is False
    j3 = library_audit.start_audit_job()
    assert j3 != j1


def test_cp214_rollback_rejects_running_manifest(tmp_path, monkeypatch):
    """C-P2-14：manifest 仍处 running 时 rollback 必须拒绝（防与 in-flight apply 交错）。"""
    from services import library_apply
    monkeypatch.setattr(library_apply, "MANIFEST_DIR", str(tmp_path))
    mid = "m-running-1"
    (tmp_path / (mid + ".json")).write_text(
        '{"id": "%s", "status": "running", "ops": [{"op": "rename", "file_id": "f1", "old": "a"}]}' % mid)
    rb = library_apply.rollback(mid, confirm=True, pan=object())
    assert rb["ok"] is False and "running" in rb.get("error", "")


def test_cp214_rollback_and_apply_share_lock(tmp_path, monkeypatch):
    """C-P2-14：apply 持锁期间 rollback 因同一 _APPLY_LOCK 被拒。"""
    from services import library_apply
    monkeypatch.setattr(library_apply, "MANIFEST_DIR", str(tmp_path))
    mid = "m-lock-1"
    (tmp_path / (mid + ".json")).write_text('{"id": "%s", "status": "done", "ops": []}' % mid)
    library_apply._APPLY_LOCK.acquire()
    try:
        rb = library_apply.rollback(mid, confirm=True, pan=object())
    finally:
        library_apply._APPLY_LOCK.release()
    assert rb["ok"] is False and "执行" in rb.get("error", "")
