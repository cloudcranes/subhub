"""v2.49.0 智能巡检与报告回归测试（不触网）。"""
import json
import os
import threading
import time
import types

import pytest

from api import inspection as insp_api
from core import db as core_db
from services import inspection as insp
from services import notify


def _ts(s):
    return time.mktime(time.strptime(s, "%Y-%m-%d %H:%M:%S"))


def _now_str(ts):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))


def _usage(total_gib, free_gib):
    total = int(total_gib * (1024 ** 3))
    free = int(free_gib * (1024 ** 3))
    return types.SimpleNamespace(total=total, used=total - free, free=free)


@pytest.fixture(autouse=True)
def _isolated_inspection(tmp_path, monkeypatch):
    monkeypatch.setattr(insp, "SETTINGS_FILE", str(tmp_path / "inspection_settings.json"))
    monkeypatch.setattr(insp, "REPORT_FILE", str(tmp_path / "inspection.json"))
    insp._SET_MEM.update({"path": None, "mtime": None, "data": None})
    insp._REP_MEM.update({"path": None, "mtime": None, "data": None})
    insp._JOB.update({"jid": 0, "started": 0.0, "running": False})
    insp._LAST_FAIL["ts"] = 0.0
    yield
    insp._SET_MEM.update({"path": None, "mtime": None, "data": None})
    insp._REP_MEM.update({"path": None, "mtime": None, "data": None})


class _H:
    def __init__(self):
        self.code = None
        self.obj = None

    def _json(self, code, obj):
        self.code = code
        self.obj = obj


def _call(path, method="GET", body=None):
    h = _H()
    insp_api.handle(h, path, method, {}, body or {})
    return h


def _empty_sp():
    return {
        "summary": {"channels": 0, "ok": 0, "fail": 0, "total": 0,
                    "success_rate": None, "blocked": 0, "recent_failures": 0,
                    "updated": 0},
        "channels": [], "failures": [], "updated": 0,
    }


def _patch_sources(monkeypatch, *, subs=None, cal_rep=None, cal_st=None,
                   heal_rep=None, heal_st=None, facets=None, jobs=None,
                   sp_state=None, disk=None, comps=None):
    comps = comps or {}
    monkeypatch.setattr(insp.db, "list_pan_subs", lambda *a, **k: list(subs or []))
    monkeypatch.setattr(insp.substat, "get_cached_completion",
                        lambda key: dict(comps.get(key[0] if isinstance(key, tuple) else key) or {}))
    monkeypatch.setattr(insp.release_calendar, "load_report",
                        lambda: dict(cal_rep or {}))
    monkeypatch.setattr(insp.release_calendar, "get_settings",
                        lambda: dict(cal_st or {"enabled": False, "refresh_hours": 6}))
    monkeypatch.setattr(insp.sub_heal, "load_report",
                        lambda: dict(heal_rep or {}))
    monkeypatch.setattr(insp.sub_heal, "load_state",
                        lambda: dict(heal_st or {"enabled": False, "interval_hours": 12}))
    monkeypatch.setattr(insp.db, "episode_correction_facets",
                        lambda: dict(facets or {"total": 0, "enabled": 0, "disabled": 0,
                                                "hits": 0, "shows": 0, "sources": []}))
    monkeypatch.setattr(insp.db, "list_jobs_light", lambda *a, **k: list(jobs or []))
    monkeypatch.setattr(insp.source_pick, "public_state",
                        lambda: dict(sp_state or _empty_sp()))
    monkeypatch.setattr(insp, "_disk_usage",
                        lambda path=None: disk or _usage(100, 20))


def _wait_for(pred, timeout=3.0):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.01)
    return bool(pred())


# ── 设置 / API ──────────────────────────────────────────────────────────────
def test_settings_defaults_validation_persistence_and_api(monkeypatch):
    st = insp.get_settings()
    assert st == {"enabled": True, "interval_hours": 12, "notify": True,
                  "notify_min_level": "warn", "notify_clean": False}

    st, err = insp.save_settings({
        "enabled": False, "interval_hours": 6, "notify": False,
        "notify_min_level": "error", "notify_clean": True,
    })
    assert err == ""
    assert st == {"enabled": False, "interval_hours": 6, "notify": False,
                  "notify_min_level": "error", "notify_clean": True}
    assert insp.get_settings() == st

    for patch, needle in (
        ({"interval_hours": 0}, "interval_hours"),
        ({"interval_hours": 721}, "interval_hours"),
        ({"interval_hours": "x"}, "interval_hours"),
        ({"interval_hours": True}, "interval_hours"),
        ({"notify_min_level": "info"}, "notify_min_level"),
        ({"bogus": 1}, "bogus"),
    ):
        cur, err = insp.save_settings(patch)
        assert err and needle in err
        assert cur == insp.get_settings() == st

    monkeypatch.setattr(insp, "start_run_job", lambda source="manual": 9)
    h = _call("/api/inspection")
    assert h.code == 200
    assert h.obj["ok"] is True and h.obj["report"] is None
    assert h.obj["settings"] == st and h.obj["running"] is False and h.obj["job"] == 0

    h = _call("/api/inspection/run", "POST", {})
    assert h.code == 200 and h.obj == {"ok": True, "running": True, "job": 9}

    h = _call("/api/inspection/settings", "POST", {"interval_hours": 8})
    assert h.code == 200 and h.obj["settings"]["interval_hours"] == 8
    h = _call("/api/inspection/settings", "POST", {"interval_hours": 0})
    assert h.code == 400 and h.obj["ok"] is False

    assert notify.TASK_TYPES.count("inspection") == 1
    from api import settings as settings_api
    assert settings_api._chk_notify_types("NOTIFY_TASK_TYPES", "ok,inspection") is None


# ── 报告聚合 ────────────────────────────────────────────────────────────────
def test_build_report_aggregates_anomalies_across_sources(monkeypatch):
    now = _ts("2026-03-10 12:00:00")
    subs = [
        {"id": 1, "name": "甲剧", "category": "日番", "media_type": "tv",
         "enabled": 1, "archived": 0, "season": 1, "last_status": "fail",
         "fail_count": 2, "last_run": "2026-03-10 10:00:00",
         "next_retry": "2026-03-10 18:00:00"},
        {"id": 2, "name": "乙剧", "category": "日番", "media_type": "tv",
         "enabled": 1, "archived": 0, "season": 1, "last_status": "ok"},
        {"id": 3, "name": "丙剧", "category": "国漫", "media_type": "tv",
         "enabled": 1, "archived": 0, "season": 1, "last_status": "ok"},
        {"id": 4, "name": "停用剧", "category": "日番", "media_type": "tv",
         "enabled": 0, "archived": 0, "season": 1, "last_status": "fail"},
        {"id": 5, "name": "归档剧", "category": "日番", "media_type": "tv",
         "enabled": 1, "archived": 1, "season": 1, "last_status": "fail"},
    ]
    comps = {
        1: {"expected": 12, "existing": 10, "missing": 2, "extra": 0,
            "complete": False, "scan_error": False},
        2: {"expected": 12, "existing": 9, "missing": 3, "extra": 0,
            "complete": False, "scan_error": False},
        3: {"expected": 12, "existing": 14, "missing": 0, "extra": 2,
            "complete": True, "scan_error": False},
        4: {"expected": 12, "existing": 0, "missing": 12, "extra": 0},
        5: {"expected": 12, "existing": 0, "missing": 12, "extra": 0},
    }
    cal_rep = {
        "generated_at": _now_str(now - 1800), "generated_ts": int(now - 1800),
        "errors": [{"sid": 9, "name": "某剧", "error": "TMDB 限流"}],
        "summary": {"today": 1, "week": 2, "missing": 5, "overdue": 2,
                    "next_air": {"name": "甲剧", "label": "S01E02", "ts": int(now + 3600)}},
    }
    heal_rep = {
        "generated_at": _now_str(now - 3600), "items": [
            {"subscription_id": 2, "name": "乙剧", "scan_error": True,
             "counts": {}, "issues": [{"code": "scan_error", "level": "error",
                                        "title": "自愈检查失败", "detail": "123 限流"}],
             "season_suggestion": {"season_map": "1:12", "reason": "集数不符",
                                   "confidence": "high"},
             "season_diagnosis": {}, "needs_attention": True},
            {"subscription_id": 3, "name": "丙剧", "scan_error": False,
             "counts": {"wrong_episode": 1, "duplicate_episode": 2,
                        "out_of_range": 0, "missing_episode": 3},
             "issues": [{"code": "wrong_episode", "level": "warn",
                         "title": "错集", "detail": "发现 1 个错集"}],
             "season_suggestion": None,
             "season_diagnosis": {"issues": [
                 {"code": "season_gap", "level": "warn", "title": "缺季",
                  "detail": "库内缺第 2 季"}]},
             "needs_attention": True},
            {"subscription_id": 4, "name": "丁剧", "scan_error": False,
             "counts": {}, "issues": [],
             "season_suggestion": {"season_map": "1:28,2:10", "reason": "拆分",
                                   "confidence": "medium"},
             "season_diagnosis": {}, "needs_attention": True},
        ],
        "summary": {"total": 3, "needs_attention": 3, "scan_error": 1},
    }
    facets = {"total": 5, "enabled": 4, "disabled": 1, "hits": 12,
              "shows": 3, "sources": []}
    jobs = [
        {"id": 30, "kind": "inspection", "target": "智能巡检", "status": "fail",
         "ts": _now_str(now - 600), "message": "忽略本次巡检自身", "sid": 0},
        {"id": 31, "kind": "pan_run", "target": "某剧", "status": "fail",
         "ts": _now_str(now - 1200), "message": "token=SECRET_TOKEN_ABC123 失败",
         "sid": 0},
        {"id": 32, "kind": "magnet", "target": "另一剧", "status": "timeout",
         "ts": _now_str(now - 2400), "message": "Bearer SECRETBEARER456", "sid": 7},
    ]
    sp_state = {
        "summary": {"channels": 2, "ok": 4, "fail": 4, "total": 8,
                    "success_rate": 0.5, "blocked": 2, "recent_failures": 2,
                    "updated": int(now)},
        "channels": [
            {"channel": "pan123", "ok": 1, "fail": 4, "total": 5,
             "success_rate": 0.2, "last_error": "HTTP 403 token=SECRET_SRC_TOKEN_987"},
            {"channel": "jiaofu", "ok": 3, "fail": 0, "total": 3,
             "success_rate": 1.0, "last_error": ""},
        ],
        "failures": [], "updated": int(now),
    }
    _patch_sources(monkeypatch, subs=subs, comps=comps, cal_rep=cal_rep,
                   cal_st={"enabled": True, "refresh_hours": 6},
                   heal_rep=heal_rep,
                   heal_st={"enabled": True, "interval_hours": 12},
                   facets=facets, jobs=jobs, sp_state=sp_state,
                   disk=_usage(100, 0.5))

    rep = insp.build_report(now=now)
    assert rep["ok"] is True and rep["version"] == 1
    assert rep["generated_at"] == "2026-03-10 12:00:00"
    assert rep["generated_ts"] == int(now)
    assert rep["truncated"] is False

    items = rep["items"]
    by_code = {}
    for it in items:
        by_code.setdefault(it["code"], []).append(it)
    assert len(items) == 15 and rep["items_total"] == 15
    assert {k: len(v) for k, v in by_code.items()} == {
        "sub_fail": 1, "sub_missing": 1, "sub_extra": 1,
        "calendar_errors": 1, "calendar_overdue": 1,
        "heal_scan_error": 1, "heal_attention": 1,
        "season_suggestion": 2, "season_issue": 1,
        "corrections_disabled": 1, "job_failed": 2,
        "source_channel_low": 1, "disk_low": 1,
    }
    sm = rep["summary"]
    assert sm["total"] == 15 and sm["error"] == 5 and sm["warn"] == 9 and sm["info"] == 1
    assert sm["level"] == "error" and sm["healthy"] is False
    assert sm["subs_total"] == 3 and sm["subs_attention"] == 3
    assert sm["jobs_failed"] == 2
    assert sm["disk_free_gb"] == 0.5 and sm["disk_free_percent"] == 0.5
    assert sm["sources_ok"] == 8 and sm["sources_error"] == 0
    assert rep["categories"] == {
        "subscription": 3, "calendar": 2, "heal": 2, "season": 3,
        "correction": 1, "task": 2, "source": 1, "disk": 1,
    }
    assert len(rep["sources"]) == 8 and all(s["ok"] for s in rep["sources"])
    assert rep["errors"] == []

    ranks = {"error": 0, "warn": 1, "info": 2}
    order = [ranks[it["severity"]] for it in items]
    assert order == sorted(order)
    assert items[0]["severity"] == "error"

    sub_fail = by_code["sub_fail"][0]
    assert sub_fail["sid"] == 1 and sub_fail["category"] == "subscription"
    assert "甲剧" in sub_fail["title"]
    assert "2" in sub_fail["detail"]
    assert sub_fail["actions"][0] == {"type": "open_sub", "label": "查看订阅", "sid": 1}
    sub_missing = by_code["sub_missing"][0]
    assert sub_missing["count"] == 3 and "乙剧" in sub_missing["title"]
    sub_extra = by_code["sub_extra"][0]
    assert sub_extra["count"] == 2 and "丙剧" in sub_extra["title"]

    cal_errors = by_code["calendar_errors"][0]
    assert "TMDB 限流" in cal_errors["detail"]
    assert any(a.get("page") == "calendar" for a in cal_errors["actions"])
    cal_overdue = by_code["calendar_overdue"][0]
    assert cal_overdue["count"] == 2

    heal_scan = by_code["heal_scan_error"][0]
    assert heal_scan["severity"] == "error" and "乙剧" in heal_scan["title"]
    heal_att = by_code["heal_attention"][0]
    assert heal_att["severity"] == "warn" and "丙剧" in heal_att["title"]
    assert "丁剧" not in json.dumps(heal_att, ensure_ascii=False)

    season_items = by_code["season_suggestion"]
    assert {x["sid"] for x in season_items} == {2, 4}
    for x in season_items:
        assert any(a.get("page") == "diagnosis" for a in x["actions"])
    season_issue = by_code["season_issue"][0]
    assert season_issue["sid"] == 3 and "缺季" in season_issue["detail"]

    assert by_code["corrections_disabled"][0]["severity"] == "info"
    job_items = by_code["job_failed"]
    assert {x["job_id"] for x in job_items} == {31, 32}
    assert all(x["severity"] == "error" and x["category"] == "task" for x in job_items)
    assert any(any(a.get("type") == "open_sub" and a.get("sid") == 7
                   for a in x["actions"]) for x in job_items)

    src_item = by_code["source_channel_low"][0]
    assert "pan123" in src_item["title"] and "20%" in src_item["detail"]
    assert by_code["disk_low"][0]["severity"] == "error"

    blob = json.dumps(rep, ensure_ascii=False)
    for secret in ("SECRET_TOKEN_ABC123", "SECRETBEARER456", "SECRET_SRC_TOKEN_987"):
        assert secret not in blob
    allowed = {"open_sub", "open_page", "run_calendar", "run_heal"}
    for it in items:
        assert it["severity"] in ranks
        assert it["category"] in rep["categories"]
        assert isinstance(it["actions"], list)
        for a in it["actions"]:
            assert a.get("type") in allowed
            if a["type"] == "open_sub":
                assert isinstance(a.get("sid"), int) and a["sid"] > 0
            if a["type"] == "open_page":
                assert a.get("page") in ("subs", "calendar", "heal", "diagnosis",
                                         "corrections", "tasks", "sources", "inspect")


def test_build_report_staleness_missing_and_clean_health(monkeypatch):
    now = _ts("2026-03-10 12:00:00")

    _patch_sources(monkeypatch)
    rep = insp.build_report(now=now)
    assert rep["items"] == [] and rep["items_total"] == 0
    assert rep["summary"]["healthy"] is True and rep["summary"]["level"] == "ok"
    assert rep["categories"] == {}
    assert len(rep["sources"]) == 8 and all(s["ok"] for s in rep["sources"])

    # 日历启用但无报告
    _patch_sources(monkeypatch, cal_st={"enabled": True, "refresh_hours": 6})
    rep = insp.build_report(now=now)
    cal = [x for x in rep["items"] if x["code"] == "calendar_missing"]
    assert len(cal) == 1 and cal[0]["severity"] == "warn"
    assert {a["type"] for a in cal[0]["actions"]} == {"run_calendar", "open_page"}

    # 日历报告过期（refresh_hours=2 → 4h 阈值）
    _patch_sources(monkeypatch, cal_st={"enabled": True, "refresh_hours": 2},
                   cal_rep={"generated_at": _now_str(now - 10 * 3600),
                            "generated_ts": int(now - 10 * 3600),
                            "errors": [], "summary": {"missing": 0, "overdue": 0}})
    rep = insp.build_report(now=now)
    codes = [x["code"] for x in rep["items"]]
    assert "calendar_stale" in codes and "calendar_missing" not in codes

    # 日历未逾期缺集 → 仅提示，不破坏健康判定
    _patch_sources(monkeypatch, cal_st={"enabled": True, "refresh_hours": 6},
                   cal_rep={"generated_at": _now_str(now - 600),
                            "generated_ts": int(now - 600),
                            "errors": [],
                            "summary": {"today": 0, "week": 1, "missing": 3,
                                        "overdue": 0}})
    rep = insp.build_report(now=now)
    assert len(rep["items"]) == 1
    it = rep["items"][0]
    assert it["code"] == "calendar_missing" and it["severity"] == "info"
    assert rep["summary"]["healthy"] is True and rep["summary"]["level"] == "ok"

    # 自愈启用但无报告
    _patch_sources(monkeypatch, heal_st={"enabled": True, "interval_hours": 12})
    rep = insp.build_report(now=now)
    heal = [x for x in rep["items"] if x["code"] == "heal_missing"]
    assert len(heal) == 1 and heal[0]["severity"] == "warn"
    assert any(a["type"] == "run_heal" for a in heal[0]["actions"])

    # 自愈报告过期
    _patch_sources(monkeypatch, heal_st={"enabled": True, "interval_hours": 12},
                   heal_rep={"generated_at": _now_str(now - 100 * 3600),
                             "items": [], "summary": {"total": 0}})
    rep = insp.build_report(now=now)
    codes = [x["code"] for x in rep["items"]]
    assert "heal_stale" in codes and "heal_missing" not in codes


def test_collectors_degrade_independently_and_redact(monkeypatch):
    now = _ts("2026-03-10 12:00:00")
    _patch_sources(monkeypatch)

    def _boom(msg):
        def _f(*a, **k):
            raise RuntimeError(msg)
        return _f

    monkeypatch.setattr(insp.db, "list_pan_subs",
                        _boom("db down token=DB_TOKEN_XYZ"))
    monkeypatch.setattr(insp.release_calendar, "load_report",
                        _boom("cal boom Bearer CALBEARER789"))
    monkeypatch.setattr(insp.source_pick, "public_state", _boom("source boom"))
    monkeypatch.setattr(insp, "_disk_usage", _boom("disk read failed"))

    progress = []
    rep = insp.build_report(now=now, progress=lambda m: progress.append(m))
    assert rep["ok"] is True
    assert rep["summary"]["error"] == 4 and rep["summary"]["total"] == 4
    assert rep["summary"]["sources_ok"] == 4 and rep["summary"]["sources_error"] == 4
    assert {e["source"] for e in rep["errors"]} == {"subscriptions", "calendar", "source", "disk"}
    failed = [s for s in rep["sources"] if not s["ok"]]
    assert {s["key"] for s in failed} == {"subscriptions", "calendar", "source", "disk"}
    assert all(s["error"] for s in failed)
    assert all(x["code"] == "collector_failed" and x["category"] == "system"
               and x["severity"] == "error" for x in rep["items"])
    assert len(progress) >= 8 and any("订阅" in m for m in progress)
    blob = json.dumps(rep, ensure_ascii=False)
    for secret in ("DB_TOKEN_XYZ", "CALBEARER789"):
        assert secret not in blob


def test_report_save_validation_truncation_and_atomic(monkeypatch, tmp_path):
    now = _ts("2026-03-10 12:00:00")
    assert insp._MAX_ITEMS == 200
    assert insp.save_report({"bad": 1}) is False
    assert insp.save_report({"items": "x"}) is False

    monkeypatch.setattr(insp, "_MAX_ITEMS", 2)
    subs = [
        {"id": i, "name": "剧%d" % i, "category": "日番", "media_type": "tv",
         "enabled": 1, "archived": 0, "season": 1, "last_status": "fail"}
        for i in range(1, 4)
    ]
    _patch_sources(monkeypatch, subs=subs)
    rep = insp.build_report(now=now)
    assert rep["items_total"] == 3 and len(rep["items"]) == 2
    assert rep["truncated"] is True and rep["summary"]["total"] == 3
    assert insp.save_report(rep) is True
    loaded = insp.load_report()
    assert loaded["items"] == rep["items"] and loaded["truncated"] is True
    assert loaded["summary"] == rep["summary"]

    # 非法保存不覆盖已存报告
    assert insp.save_report({"items": "bad"}) is False
    assert insp.load_report()["items_total"] == 3

    # 最小报告字段补齐
    assert insp.save_report({"items": [{"title": "x"}]}) is True
    loaded = insp.load_report()
    assert loaded["ok"] is True and loaded["version"] == 1
    assert loaded["generated_at"] and loaded["generated_ts"] > 0
    assert loaded["summary"] == {} and loaded["truncated"] is False
    assert not any(f.startswith(".inspection.")
                   for f in os.listdir(tmp_path))


# ── 通知 ────────────────────────────────────────────────────────────────────
def test_notifications_threshold_redaction_inapp_and_failure_isolation(
        fresh_db, monkeypatch):
    sent = []
    monkeypatch.setattr(insp.notify, "send_task",
                        lambda *a, **k: sent.append((a, k)) or {"ok": True})

    def _rep(err=0, warn=0, info=0, items=None):
        return {
            "items": items or [],
            "summary": {"total": err + warn + info, "error": err, "warn": warn,
                        "info": info, "level": "error" if err else ("warn" if warn else "ok"),
                        "healthy": err == 0 and warn == 0, "subs_total": 2,
                        "subs_attention": 1, "sources_ok": 8, "sources_error": 0,
                        "jobs_failed": 0, "disk_free_gb": 20.0,
                        "disk_free_percent": 20.0},
        }

    def _st(**over):
        out = {"enabled": True, "interval_hours": 12, "notify": True,
               "notify_min_level": "warn", "notify_clean": False}
        out.update(over)
        return out

    assert insp.maybe_notify(_rep(err=1), _st(notify=False)) is False
    assert sent == [] and fresh_db.list_notifs(kind="pan_inspect") == []

    assert insp.maybe_notify(_rep(warn=1), _st(notify_min_level="error")) is False
    assert sent == []

    assert insp.maybe_notify(_rep(err=1), _st(notify_min_level="error")) is True
    assert len(sent) == 1
    args, kw = sent[-1]
    assert args[0] == "inspection" and args[1] == "巡检报告"
    assert "发现 1 项异常" in args[2]
    assert "发现 1 项异常" in kw["title_suffix"]
    assert any(k == "异常" for k, _v in kw["stats"])
    notifs = fresh_db.list_notifs(kind="pan_inspect")
    assert len(notifs) == 1 and notifs[0]["target"] == "inspect"
    assert notifs[0]["level"] == "err" and "发现 1 项异常" in notifs[0]["text"]

    assert insp.maybe_notify(_rep(warn=2), _st()) is True
    assert fresh_db.list_notifs(kind="pan_inspect")[0]["level"] == "warn"

    assert insp.maybe_notify(_rep(), _st()) is False
    assert insp.maybe_notify(_rep(), _st(notify_clean=True)) is True
    args, kw = sent[-1]
    assert "未发现异常" in args[2] and "未发现异常" in kw["title_suffix"]
    assert fresh_db.list_notifs(kind="pan_inspect")[0]["level"] == "ok"

    before = len(sent)
    secret_items = [{"title": "任务失败 token=SECRET_TOKEN_ABC123",
                     "detail": "Authorization: Bearer SECRETBEARER456"}]
    assert insp.maybe_notify(_rep(err=1, items=secret_items), _st()) is True
    args, kw = sent[-1]
    blob = json.dumps([args, kw], ensure_ascii=False)
    blob += fresh_db.list_notifs(kind="pan_inspect")[0]["text"]
    assert "SECRET_TOKEN_ABC123" not in blob and "SECRETBEARER456" not in blob
    assert len(sent) == before + 1

    # 写入/推送失败不影响巡检结果
    monkeypatch.setattr(insp.notify, "send_task",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("push down")))
    monkeypatch.setattr(insp.db, "add_notif",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db down")))
    assert insp.maybe_notify(_rep(err=1), _st()) is True


# ── 后台任务 / 调度 ─────────────────────────────────────────────────────────
def test_start_run_job_singleton_reports_done(fresh_db, monkeypatch):
    started = threading.Event()
    release = threading.Event()
    notified = []

    def fake_build(now=None, progress=None):
        if progress:
            progress("正在巡检：测试")
        started.set()
        assert release.wait(3.0)
        return {
            "ok": True, "version": 1,
            "generated_at": "2026-03-10 12:00:00", "generated_ts": 1773115200,
            "items": [], "items_total": 0, "truncated": False,
            "summary": {"total": 0, "error": 0, "warn": 0, "info": 0,
                        "level": "ok", "healthy": True, "subs_total": 0,
                        "subs_attention": 0, "sources_ok": 8, "sources_error": 0,
                        "jobs_failed": 0, "disk_free_gb": 20.0,
                        "disk_free_percent": 20.0},
            "categories": {}, "sources": [], "errors": [],
        }

    monkeypatch.setattr(insp, "build_report", fake_build)
    monkeypatch.setattr(insp, "maybe_notify",
                        lambda rep, settings=None: notified.append(rep) or True)
    insp._LAST_FAIL["ts"] = time.time() - 1000

    try:
        jid = insp.start_run_job(source="manual")
        assert jid > 0
        assert started.wait(2.0)
        assert insp.start_run_job(source="manual") == jid
        running, rjid = insp.run_running()
        assert running is True and rjid == jid
        res = insp.maybe_run_scheduled(now=time.time() + 10)
        assert res["ran"] is False and res["reason"] == "running" and res["job"] == jid
        job = core_db.get_job(jid)
        assert job and job["status"] == "running"
    finally:
        release.set()

    assert _wait_for(lambda: not insp.run_running()[0])
    job = core_db.get_job(jid)
    assert job and job["status"] == "done"
    assert "智能巡检完成" in job["message"] and "未发现异常" in job["message"]
    det = job["detail"]
    if isinstance(det, str):
        det = json.loads(det)
    assert det["summary"]["healthy"] is True
    assert len(notified) == 1
    assert insp._LAST_FAIL["ts"] == 0.0


def test_start_run_job_failure_resets_state_and_redacts(fresh_db, monkeypatch):
    def boom(now=None, progress=None):
        raise RuntimeError("boom token=SECRET_JOB_TOKEN_999")

    monkeypatch.setattr(insp, "build_report", boom)
    monkeypatch.setattr(insp, "maybe_notify", lambda *a, **k: True)
    jid = insp.start_run_job(source="scheduled")
    assert jid > 0
    assert _wait_for(lambda: (core_db.get_job(jid) or {}).get("status") == "fail")
    job = core_db.get_job(jid)
    assert "智能巡检失败" in job["message"]
    assert "SECRET_JOB_TOKEN_999" not in job["message"]
    assert insp._LAST_FAIL["ts"] > 0
    assert insp.run_running()[0] is False


def test_start_run_job_thread_start_failure(monkeypatch):
    calls = []
    monkeypatch.setattr(insp.db, "add_job", lambda *a, **k: 88)
    monkeypatch.setattr(insp.db, "update_job",
                        lambda jid, status, msg, detail=None, guard=None:
                        calls.append((jid, status, msg)))
    monkeypatch.setattr(insp.db, "get_job", lambda jid: {"id": jid, "status": "running"})

    class _BadThread:
        def __init__(self, *a, **k):
            pass

        def start(self):
            raise RuntimeError("cannot start thread")

    monkeypatch.setattr(insp.threading, "Thread", _BadThread)
    jid = insp.start_run_job(source="manual")
    assert jid == 88
    assert any(c[1] == "fail" and "启动失败" in c[2] for c in calls)
    assert insp.run_running()[0] is False
    assert insp._LAST_FAIL["ts"] > 0


def test_maybe_run_scheduled_due_disabled_backoff_and_running(monkeypatch):
    now = _ts("2026-03-10 12:00:00")
    started = []

    def fake_start(source="manual"):
        started.append(source)
        return 55

    monkeypatch.setattr(insp, "start_run_job", fake_start)
    _st, err = insp.save_settings({"enabled": True, "interval_hours": 2})
    assert err == ""

    r = insp.maybe_run_scheduled(now=now)
    assert r == {"ran": True, "job": 55} and started == ["scheduled"]

    assert insp.save_report({"items": [], "generated_at": _now_str(now - 1800),
                             "generated_ts": int(now - 1800)}) is True
    r = insp.maybe_run_scheduled(now=now)
    assert r == {"ran": False, "reason": "not_due"} and len(started) == 1

    insp.save_report({"items": [], "generated_at": _now_str(now - 3 * 3600),
                      "generated_ts": int(now - 3 * 3600)})
    monkeypatch.setattr(insp, "run_running", lambda: (True, 7))
    r = insp.maybe_run_scheduled(now=now)
    assert r == {"ran": False, "reason": "running", "job": 7}
    assert len(started) == 1

    monkeypatch.setattr(insp, "run_running", lambda: (False, 0))
    r = insp.maybe_run_scheduled(now=now)
    assert r == {"ran": True, "job": 55} and started[-1] == "scheduled"

    insp._LAST_FAIL["ts"] = now
    r = insp.maybe_run_scheduled(now=now + 60)
    assert r == {"ran": False, "reason": "failed_backoff"}
    insp._LAST_FAIL["ts"] = 0.0

    insp.save_settings({"enabled": False})
    r = insp.maybe_run_scheduled(now=now)
    assert r == {"ran": False, "reason": "disabled"}


# ── 磁盘 / 片源阈值 ─────────────────────────────────────────────────────────
def test_disk_thresholds_and_source_channel_rates(monkeypatch):
    now = _ts("2026-03-10 12:00:00")

    def _disk_item(disk):
        _patch_sources(monkeypatch, disk=disk)
        rep = insp.build_report(now=now)
        return [x for x in rep["items"] if x["category"] == "disk"], rep

    its, rep = _disk_item(_usage(100, 0.5))
    assert len(its) == 1 and its[0]["severity"] == "error" and its[0]["code"] == "disk_low"
    assert rep["summary"]["disk_free_gb"] == 0.5
    its, _ = _disk_item(_usage(20, 1.5))
    assert len(its) == 1 and its[0]["severity"] == "warn"
    its, _ = _disk_item(_usage(100, 8))
    assert len(its) == 1 and its[0]["severity"] == "warn"
    its, rep = _disk_item(_usage(100, 20))
    assert its == [] and rep["summary"]["disk_free_gb"] == 20.0
    assert rep["summary"]["disk_free_percent"] == 20.0

    channels = []
    for i in range(6):
        channels.append({"channel": "low%d" % i, "ok": 1, "fail": 3, "total": 4,
                         "success_rate": 0.25 - i * 0.01, "last_error": "err%d" % i})
    channels.append({"channel": "okchan", "ok": 5, "fail": 0, "total": 5,
                     "success_rate": 1.0, "last_error": ""})
    # total<3 与成功率恰好 50% 都不告警
    channels.append({"channel": "tiny", "ok": 0, "fail": 2, "total": 2,
                     "success_rate": 0.0, "last_error": ""})
    channels.append({"channel": "half", "ok": 1, "fail": 1, "total": 2,
                     "success_rate": 0.5, "last_error": ""})
    sp_state = {
        "summary": {"channels": len(channels), "ok": 6, "fail": 20,
                    "total": 26, "success_rate": 0.23, "blocked": 2,
                    "recent_failures": 6, "updated": int(now)},
        "channels": channels, "failures": [], "updated": int(now),
    }
    _patch_sources(monkeypatch, sp_state=sp_state)
    rep = insp.build_report(now=now)
    low = [x for x in rep["items"] if x["code"] == "source_channel_low"]
    more = [x for x in rep["items"] if x["code"] == "source_channel_more"]
    assert len(low) == 5 and len(more) == 1 and more[0]["severity"] == "info"
    names = {x["title"].rsplit("：", 1)[-1] for x in low}
    assert "okchan" not in names and "tiny" not in names and "half" not in names
    assert "low0" not in names and "low5" in names  # 保留成功率最低的前 5 个

    # 无低于阈值的渠道时不告警
    _patch_sources(monkeypatch, sp_state={
        "summary": {"channels": 2, "ok": 2, "fail": 2, "total": 4,
                    "success_rate": 0.5, "blocked": 0, "recent_failures": 0,
                    "updated": int(now)},
        "channels": [
            {"channel": "a", "ok": 1, "fail": 1, "total": 2, "success_rate": 0.5,
             "last_error": ""},
            {"channel": "b", "ok": 1, "fail": 1, "total": 2, "success_rate": 0.5,
             "last_error": ""},
        ], "failures": [], "updated": int(now),
    })
    rep = insp.build_report(now=now)
    assert [x for x in rep["items"] if x["category"] == "source"] == []


# ── 前端与文档接线 ──────────────────────────────────────────────────────────
def test_frontend_and_docs_wired():
    app_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    root = os.path.dirname(app_dir)
    for rel in ("services/inspection.py", "api/inspection.py",
                "static/js/pages/inspect.js"):
        assert os.path.exists(os.path.join(app_dir, rel)), rel

    index = open(os.path.join(app_dir, "static", "index.html"), encoding="utf-8").read()
    assert 'data-t="inspect"' in index
    assert '<section id="inspect">' in index
    from core.version import VERSION
    assert "var V='%s'" % VERSION in index
    manifest = open(os.path.join(root, "manifest"), encoding="utf-8").read()
    assert "version = %s" % VERSION in manifest
    for loc in ("zh-CN", "en-US"):
        txt = open(os.path.join(root, "i18n", loc), encoding="utf-8").read()
        assert ("changelog = %s " % VERSION) in txt

    boot = open(os.path.join(app_dir, "static", "js", "boot.js"), encoding="utf-8").read()
    # 页面脚本懒加载：inspect.js 由 boot.js 的 PAGE_SCRIPTS 登记，不再写死在 index.html
    assert "js/pages/inspect.js" in boot
    assert "'inspect'" in boot.split("PAGE_IDS = [", 1)[1].split("]", 1)[0]
    assert "inspect: 'inspect'" in boot
    assert "inspection: 'inspect'" in boot
    assert "['inspect'" in boot

    ui = open(os.path.join(app_dir, "static", "js", "ui.js"), encoding="utf-8").read()
    assert "inspect:'智能巡检'" in ui
    assert "inspect:" in ui.split("const LOADERS = {", 1)[1].split("};", 1)[0]
    assert "loadInspection" in ui

    settings_js = open(os.path.join(app_dir, "static", "js", "pages", "settings.js"),
                       encoding="utf-8").read()
    assert "['inspection','智能巡检']" in settings_js
    env = open(os.path.join(app_dir, ".env.example"), encoding="utf-8").read()
    assert "inspection" in env
    inspect_js = open(os.path.join(app_dir, "static", "js", "pages", "inspect.js"),
                      encoding="utf-8").read()
    for needle in ("/api/inspection", "/api/inspection/run",
                   "/api/inspection/settings", "loadInspection"):
        assert needle in inspect_js
