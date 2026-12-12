# -*- coding: utf-8 -*-
"""复核真改名 + 自动转存改名 manifest 回归。"""
import json
import os

from core import db
from api import review as reviewapi
from services import library_apply, rename_manifest, transfer


class _H:
    def __init__(self):
        self.code = None
        self.obj = None

    def _json(self, code, obj):
        self.code = code
        self.obj = obj


def _seed(fresh_db, file_id="F1"):
    sid = fresh_db.add_pan_sub("复核剧", "复核", "日番")
    jid = fresh_db.add_job("pan_transfer", "原始分享名", "partial", "集号解析失败", sid=sid)
    fresh_db.record_item(
        "shareA", "旧名.mkv", sid=sid, raw_name="原始分享名", season=1, episode=1,
        category="tv", cd2_path="/123云盘/EMBY/tv/复核剧/旧名.mkv",
        file_id=file_id, job_id=jid)
    fresh_db.flag_review(
        jid, "待人工复核", {"raw_name": "原始分享名", "category": "tv",
                            "path": "/123云盘/EMBY/tv/复核剧/旧名.mkv"})
    return jid


def test_review_rename_uses_file_id(fresh_db, monkeypatch):
    jid = _seed(fresh_db)
    calls = []
    monkeypatch.setattr(reviewapi.pan123, "rename",
                        lambda fid, name: calls.append((fid, name)) or True)
    monkeypatch.setattr(reviewapi, "_trigger_strm", lambda *a: "skipped")
    h = _H()
    assert reviewapi.handle(h, "/api/review/resolve", "POST", {},
                            {"job_id": jid, "season": 2, "episode": 3,
                             "name": "新名.mkv"}) is True
    assert h.code == 200 and h.obj["ok"] is True
    assert h.obj["renamed"] is True and h.obj["via"] == "pan123"
    assert calls == [("F1", "新名.mkv")]
    assert fresh_db.review_count() == 0
    with db.connx() as c:
        row = dict(c.execute("SELECT * FROM transferred_item WHERE raw_name='原始分享名'").fetchone())
    assert row["name"] == "新名.mkv"


def test_review_rename_falls_back_to_cd2_path(fresh_db, monkeypatch):
    jid = _seed(fresh_db, file_id="")
    calls = []
    monkeypatch.setattr(reviewapi.cd2, "rename_file",
                        lambda p, n: calls.append((p, n)) or {"success": True})
    monkeypatch.setattr(reviewapi, "_trigger_strm", lambda *a: "skipped")
    h = _H()
    reviewapi.handle(h, "/api/review/resolve", "POST", {},
                     {"job_id": jid, "name": "新名.mkv"})
    assert h.code == 200 and h.obj["renamed"] is True and h.obj["via"] == "cd2"
    assert calls == [("/123云盘/EMBY/tv/复核剧/旧名.mkv", "新名.mkv")]


def test_review_rename_failure_keeps_review_open(fresh_db, monkeypatch):
    jid = _seed(fresh_db)
    monkeypatch.setattr(reviewapi.pan123, "rename", lambda fid, name: False)
    monkeypatch.setattr(reviewapi.cd2, "rename_file", lambda p, n: {"success": False})
    h = _H()
    reviewapi.handle(h, "/api/review/resolve", "POST", {},
                     {"job_id": jid, "name": "新名.mkv"})
    assert h.code == 409 and h.obj["code"] == "rename_failed"
    assert fresh_db.review_count() == 1
    with db.connx() as c:
        row = dict(c.execute("SELECT * FROM transferred_item WHERE raw_name='原始分享名'").fetchone())
    assert row["name"] == "旧名.mkv"


def test_review_rename_rejects_path_separator(fresh_db):
    jid = _seed(fresh_db)
    h = _H()
    reviewapi.handle(h, "/api/review/resolve", "POST", {},
                     {"job_id": jid, "name": "a/b.mkv"})
    assert h.code == 400 and fresh_db.review_count() == 1


def test_transfer_manifest_records_and_rolls_back(tmp_path, monkeypatch):
    monkeypatch.setattr(library_apply, "MANIFEST_DIR", str(tmp_path))
    mf = rename_manifest.RenameManifest(
        kind="auto_transfer", title="tv/剧", category="tv", target="剧", job_id=7)
    mf.record("rename", file_id="F1", old="a.mkv", new="b.mkv")
    mid = mf.finish(ok=True)
    assert mid
    with open(os.path.join(str(tmp_path), mid + ".json"), "r", encoding="utf-8") as f:
        man = json.load(f)
    assert man["kind"] == "auto_transfer" and man["status"] == "done"
    assert man["ops"][0]["old"] == "a.mkv" and man["ops"][0]["new"] == "b.mkv"

    calls = []

    class _Pan:
        def rename(self, fid, name):
            calls.append((fid, name))
            return True

    r = library_apply.rollback(mid, confirm=True, pan=_Pan())
    assert r["ok"] is True and calls == [("F1", "a.mkv")]


def test_transfer_manifest_rollback_rename_path(tmp_path, monkeypatch):
    monkeypatch.setattr(library_apply, "MANIFEST_DIR", str(tmp_path))
    mf = rename_manifest.RenameManifest(title="tv/剧", category="tv", target="剧")
    mf.record("rename_path", old_path="/x/a.mkv", new_path="/x/b.mkv")
    mid = mf.finish(ok=False)
    calls = []
    from integrations import cd2
    monkeypatch.setattr(cd2, "rename_file",
                        lambda p, n: calls.append((p, n)) or {"success": True})
    r = library_apply.rollback(mid, confirm=True)
    assert r["ok"] is True and calls == [("/x/b.mkv", "a.mkv")]


def test_manifest_write_failure_does_not_break_transfer(tmp_path, monkeypatch):
    monkeypatch.setattr(library_apply, "MANIFEST_DIR", str(tmp_path))
    monkeypatch.setattr(library_apply, "_atomic_json",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    mf = rename_manifest.RenameManifest(title="tv/剧", category="tv", target="剧")
    # 留痕失败只记日志，不得把异常抛回转存主流程
    mf.record("rename", file_id="F1", old="a.mkv", new="b.mkv")
    assert mf.finish(ok=True)


def test_post_save_reorganize_passes_recorder(monkeypatch):
    from services import normalize
    seen = {}

    def fake(cat, name, year=None, apply=True, template=None, rename_regex=None,
             rename_repl=None, recorder=None):
        seen["recorder"] = recorder
        return {"ok": True, "msg": "ok"}

    monkeypatch.setattr(normalize, "reorganize_show", fake)
    rec = lambda *a, **k: None
    failed, _ = transfer._post_save_reorganize("tv", "剧", ["a.mkv"], {}, ["a.mkv"], recorder=rec)
    assert not failed and seen["recorder"] is rec
