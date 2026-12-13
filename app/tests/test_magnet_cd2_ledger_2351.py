# -*- coding: utf-8 -*-
"""2.35.1 回归：CD2 等待台账、转移目录分层、取消与通知口径。

覆盖本次线上复核的第 2、6 项及同一链路的前置修复：
- 磁力移入转移目录后台账记 moved（短冷却），CD2 上传失败可重试；
- 转移目录按分类/剧名分层，并保留 123 已有 show_dir 原文；
- 整季包内未进 name_map 的字幕等文件随包移走；
- 订阅停止后不再新起磁力下载；
- 空壳 strm 目录不能遮蔽真实目录。
"""
import os
import time

import pytest

from core import config
from services import magnet_download, qbt_local, strm, sub_magnet, substat
from services import transfer as T


# ── 转移目录分层 ──────────────────────────────────────────────────────────

def test_dest_dir_prefers_show_dir_verbatim(tmp_path):
    dest = qbt_local._dest_dir(
        str(tmp_path), "日番",
        {"show_dir": "剧名（2026）", "show": "剧名", "year": "2026", "season": 1})
    assert dest == os.path.join(str(tmp_path), "日番", "剧名（2026）", "Season 1")


def test_dest_dir_falls_back_to_show_year(tmp_path):
    dest = qbt_local._dest_dir(
        str(tmp_path), "日番", {"show": "某剧", "year": "2024", "season": 2})
    assert dest == os.path.join(str(tmp_path), "日番", "某剧 (2024)", "Season 2")


def test_pack_moves_leftover_files_with_subdirs(tmp_path):
    host = tmp_path / "job"
    (host / "Show.S01" / "Subs").mkdir(parents=True)
    (host / "Show.S01" / "E01.mkv").write_bytes(b"video")
    (host / "Show.S01" / "Subs" / "E01.ass").write_bytes(b"sub")
    files = [{"name": "Show.S01/E01.mkv", "progress": 1},
             {"name": "Show.S01/Subs/E01.ass", "progress": 1}]
    items, failed = qbt_local._plan_moves(
        files, str(host), str(tmp_path / "dest"), {},
        [{"src": "E01.mkv", "dst": "剧 - S01E01.mkv", "label": "S01E01"}], True)
    assert failed == []
    got = {rel: dst for rel, _src, dst, _label in items}
    assert got["Show.S01/E01.mkv"] == "剧 - S01E01.mkv"
    # 种子公共根目录去掉，包内子目录保留。
    assert got["Show.S01/Subs/E01.ass"].replace("\\", "/") == "Subs/E01.ass"


def test_pack_skips_incomplete_leftover(tmp_path):
    host = tmp_path / "job"
    host.mkdir()
    (host / "E01.mkv").write_bytes(b"video")
    (host / "E02.mkv.part").write_bytes(b"partial")
    files = [{"name": "E01.mkv", "progress": 1},
             {"name": "E02.mkv.part", "progress": 0.4}]
    items, _failed = qbt_local._plan_moves(
        files, str(host), str(tmp_path / "dest"), {}, [], True)
    assert [rel for rel, _s, _d, _l in items] == ["E01.mkv"]


# ── show_dir 原文与单文件重命名 ───────────────────────────────────────────

def test_override_plan_keeps_show_dir_and_recomputes_target():
    plan = magnet_download._magnet_plan("大理寺日志3 S01E05 1080p.mkv", "日番")
    assert plan["target_name"].startswith("大理寺日志3")
    p2 = magnet_download._recompute_target(
        magnet_download._override_plan(plan, show_dir="大理寺日志（2020）",
                                       season=1, episode=5))
    assert p2["show"] == "大理寺日志" and p2["year"] == "2020"
    assert p2["show_dir"] == "大理寺日志（2020）"
    assert p2["target_name"] == "大理寺日志 (2020) - S01E05 [1080p].mkv"


# ── 台账 moved ────────────────────────────────────────────────────────────

def test_magnet_moved_ttl_expires_but_ok_does_not(fresh_db):
    h = "d" * 40
    fresh_db.magnet_mark(5, h, "剧 S01E01", "moved", 1, 1)
    seen, st = fresh_db.magnet_seen(5, h, moved_ttl_hours=12)
    assert seen is True and st == "moved"
    with fresh_db.connx() as c:
        c.execute("UPDATE magnet_ledger SET ts=? WHERE sid=? AND info_hash=?",
                  (time.strftime("%Y-%m-%d %H:%M:%S",
                                 time.localtime(time.time() - 13 * 3600)), 5, h))
    assert fresh_db.magnet_seen(5, h, moved_ttl_hours=12)[0] is False

    h2 = "e" * 40
    fresh_db.magnet_mark(5, h2, "剧 S01E02", "ok", 1, 2)
    with fresh_db.connx() as c:
        c.execute("UPDATE magnet_ledger SET ts=? WHERE sid=? AND info_hash=?",
                  (time.strftime("%Y-%m-%d %H:%M:%S",
                                 time.localtime(time.time() - 13 * 3600)), 5, h2))
    # ok 仍是 720h：已确认入库的记录不因 moved 的短冷却被误放行。
    assert fresh_db.magnet_seen(5, h2)[0] is True


def _plan(episodes=("S01E01",)):
    eps = list(episodes)
    magnets = [{"title": "剧 %s" % lb,
                "magnet": "magnet:?xt=urn:btih:" + ("%040d" % (i + 1)),
                "info_hash": "%040d" % (i + 1), "episodes": [lb], "season": 1,
                "episode": i + 1, "pack": False, "files": []}
               for i, lb in enumerate(eps)]
    return {
        "ok": True, "dry": False, "target_name": "剧", "show_dir": "剧 (2026)",
        "missing": eps, "covered": eps,
        "missing_count": len(eps), "still_missing": [],
        "existing": [], "existing_count": 0,
        "magnet": magnets,
        "shares": [], "shares_count": 0, "ranking": [], "via": "magnet",
        "ledger_skipped": 0, "msg": "磁力源 · 教父 · 可补 %d 集" % len(eps),
    }


def _sub():
    return {"id": 7, "name": "剧", "keyword": "剧", "category": "日番", "season": 1}


def test_apply_success_marks_moved_and_done(fresh_db, monkeypatch):
    monkeypatch.setattr(sub_magnet, "plan_for_sub", lambda sub, apply=True: _plan())
    monkeypatch.setattr(
        sub_magnet.magnet_download, "run_job",
        lambda *a, **k: {"ok": True, "msg": "已移入转移目录，等待 CD2 上传 123",
                        "labels": ["S01E01"], "detail": {"phase": "qbt_done"}})
    r = sub_magnet.apply_for_sub(_sub())
    assert r["ok"] is True and r["moved"] == ["S01E01"] and r["moved_count"] == 1
    assert "等待 CD2 上传" in r["msg"]
    seen, st = fresh_db.magnet_seen(7, "%040d" % 1, moved_ttl_hours=12)
    assert seen is True and st == "moved"
    jobs = [j for j in fresh_db.list_jobs(50) if j.get("kind") == "magnet"]
    assert jobs and jobs[0]["status"] == "done"


def test_apply_partial_success_is_ok(fresh_db, monkeypatch):
    monkeypatch.setattr(sub_magnet, "plan_for_sub",
                        lambda sub, apply=True: _plan(("S01E01", "S01E02")))
    seq = iter([{"ok": True, "labels": ["S01E01"]},
                {"ok": False, "error": "boom"}])
    monkeypatch.setattr(sub_magnet.magnet_download, "run_job",
                        lambda *a, **k: next(seq))
    r = sub_magnet.apply_for_sub(_sub())
    assert r["ok"] is True and r["partial"] is True
    assert r["moved_count"] == 1 and r["errors"][0]["error"] == "boom"


def test_apply_cancel_before_first_magnet(fresh_db, monkeypatch):
    called = []
    monkeypatch.setattr(sub_magnet, "plan_for_sub", lambda sub, apply=True: _plan())
    monkeypatch.setattr(sub_magnet.magnet_download, "run_job",
                        lambda *a, **k: called.append(1) or {"ok": True})
    r = sub_magnet.apply_for_sub(_sub(), cancel=lambda: True)
    assert r["stopped"] is True and called == []
    assert not [j for j in fresh_db.list_jobs(50) if j.get("kind") == "magnet"]


def test_apply_passes_cancel_to_run_job(fresh_db, monkeypatch):
    seen = {}
    monkeypatch.setattr(sub_magnet, "plan_for_sub", lambda sub, apply=True: _plan())

    def _run(*a, **k):
        seen["cancel"] = k.get("cancel")
        return {"ok": True, "labels": ["S01E01"]}

    monkeypatch.setattr(sub_magnet.magnet_download, "run_job", _run)
    sub_magnet.apply_for_sub(_sub(), cancel=lambda: False)
    assert callable(seen.get("cancel")) and seen["cancel"]() is False


def test_magnet_apply_skips_when_cancelled(monkeypatch):
    called = []
    monkeypatch.setattr(T, "is_cancelled", lambda key=None: True)
    from services import sub_magnet as sm
    monkeypatch.setattr(sm, "apply_for_sub", lambda *a, **k: called.append(1))
    assert T._magnet_apply({"id": 1, "name": "剧"}) is None
    assert called == []


def test_magnet_apply_passes_cancel(monkeypatch):
    seen = {}
    monkeypatch.setattr(T, "is_cancelled", lambda key=None: False)
    from services import sub_magnet as sm
    monkeypatch.setattr(
        sm, "apply_for_sub",
        lambda sub, job_id=None, cancel=None: seen.update(cancel=cancel) or {"ok": True})
    assert T._magnet_apply({"id": 1, "name": "剧"}) == {"ok": True}
    assert callable(seen["cancel"]) and seen["cancel"]() is False


# ── 等待文案 / 开关 / infra ───────────────────────────────────────────────

def test_pending_plan_message_distinguishes_moved(fresh_db, monkeypatch):
    item = {"title": "剧 S01E01 1080p.mkv",
            "magnet": "magnet:?xt=urn:btih:" + "a" * 40,
            "info_hash": "a" * 40, "size_bytes": 1, "seeders": 1, "files": []}
    monkeypatch.setitem(config.ENV, "MAGNET_SEARCH_ENABLED", "1")
    monkeypatch.setattr(sub_magnet.qbt_local, "enabled", lambda: True)
    monkeypatch.setattr(sub_magnet.episodes, "resolve_show_dir",
                        lambda category, name: (None, name))
    monkeypatch.setattr(sub_magnet.magnet_search, "search",
                        lambda q, limit=50, season=0: {"ok": True, "items": [item]})
    fresh_db.magnet_mark(7, "a" * 40, "某剧 S01E01", "moved", 1, 1)
    sub = {"id": 7, "name": "某剧", "keyword": "某剧", "category": "日番", "season": 1}
    p = sub_magnet.plan_for_sub(sub, apply=False)
    assert p and p.get("pending_ledger") is True
    assert "CD2 上传" in p.get("msg")


def test_enabled_requires_qbt(monkeypatch):
    monkeypatch.setitem(config.ENV, "MAGNET_SEARCH_ENABLED", "1")
    monkeypatch.setattr(sub_magnet.qbt_local, "enabled", lambda: False)
    assert sub_magnet._enabled() is False
    monkeypatch.setattr(sub_magnet.qbt_local, "enabled", lambda: True)
    assert sub_magnet._enabled() is True
    monkeypatch.setitem(config.ENV, "MAGNET_SEARCH_ENABLED", "0")
    assert sub_magnet._enabled() is False


@pytest.mark.parametrize("msg", [
    "qBittorrent 连接失败（http://192.168.1.170:8079）：[Errno 111] Connection refused",
    "OSError: [Errno 28] No space left on device",
    "QBT_LOCAL_DOWNLOAD_DIR 未配置，无法定位 qB 下载文件",
    "qBittorrent 登录失败：Fails.",
    "qBittorrent HTTP 403：/api/v2/torrents/add",
])
def test_infra_error_patterns(msg):
    assert magnet_download._infra_error(msg) is True


def test_content_error_not_infra():
    assert magnet_download._infra_error("qBittorrent 下载失败（state=error）") is False
    assert magnet_download._infra_error("") is False


# ── strm 空壳目录 ─────────────────────────────────────────────────────────

def test_strm_dir_prefers_directory_with_strm(tmp_path, monkeypatch):
    root = tmp_path / "strm"
    cat = root / "日番"
    shell = cat / "剧"
    real = cat / "剧 (2026)"
    (real / "Season 1").mkdir(parents=True)
    shell.mkdir()
    (real / "Season 1" / "剧 - S01E01.strm").write_text("x", encoding="utf-8")
    monkeypatch.setattr(strm.config, "g",
                        lambda k, d="": str(root) if k == "STRM_ROOT" else d)
    assert strm._strm_dir_for("日番", "剧") == str(real)


# ── substat 真实目录名 ────────────────────────────────────────────────────

def test_existing_set_reports_resolved_folder(monkeypatch):
    monkeypatch.setattr(substat.episodes, "resolve_show_dir_multi",
                        lambda category, names: ("fid-1", "剧 (2026)"))
    monkeypatch.setattr(substat.episodes, "_scan_eps_strict",
                        lambda folder: {("S01", 1)})
    out = {}
    got = substat._existing_set({"name": "剧", "category": "日番"}, None, out=out)
    assert got == {("S01", 1)}
    assert out["folder"] == "剧 (2026)"


def test_movie_completion_carries_strm_ok(monkeypatch):
    monkeypatch.setattr(substat, "_movie_present", lambda sub, detail: (True, "strm"))
    out = substat._describe_movie({"name": "电影"}, {})
    assert out["completion"]["strm_ok"] is True
