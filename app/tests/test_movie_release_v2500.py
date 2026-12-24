"""v2.50.0 电影上映/数字发行窗口守卫回归测试（不触网）。"""
import os
import time

import pytest

from api import calendar as cal_api
from api import subs as subs_api
from core.cache import LRUDict
from services import notify
from services import release_calendar as rc
from services import tmdb


def _ts(s):
    return time.mktime(time.strptime(s, "%Y-%m-%d %H:%M:%S"))


def _fmt(ts):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))


@pytest.fixture(autouse=True)
def _isolated_movie(tmp_path, monkeypatch):
    monkeypatch.setattr(rc, "SETTINGS_FILE", str(tmp_path / "cal_settings.json"))
    monkeypatch.setattr(rc, "REPORT_FILE", str(tmp_path / "cal_report.json"))
    monkeypatch.setattr(rc, "MOVIE_OVERRIDES_FILE", str(tmp_path / "movie_overrides.json"))
    monkeypatch.setattr(rc, "MOVIE_NOTIFY_FILE", str(tmp_path / "movie_notify.json"))
    monkeypatch.setattr(rc, "MOVIE_WAKES_FILE", str(tmp_path / "movie_wakes.json"))
    for d in (rc._SET_MEM, rc._REP_MEM, rc._OVR_MEM, rc._NOTIFY_MEM, rc._WAKE_MEM):
        d.update({"path": None, "mtime": None, "data": None})
    rc._JOB.update({"jid": 0, "started": 0.0, "running": False})
    rc._LAST_FAIL["ts"] = 0.0
    monkeypatch.setattr(tmdb, "_CACHE_FILE", str(tmp_path / "tmdb_cache.json"))
    monkeypatch.setattr(tmdb, "_DISK", None)
    monkeypatch.setattr(tmdb, "_RELEASE", LRUDict(64))
    monkeypatch.setattr(tmdb, "_DETAIL", LRUDict(64))
    monkeypatch.setattr(tmdb, "_SEARCH", LRUDict(64))
    yield
    for d in (rc._SET_MEM, rc._REP_MEM, rc._OVR_MEM, rc._NOTIFY_MEM, rc._WAKE_MEM):
        d.update({"path": None, "mtime": None, "data": None})


class _H:
    def __init__(self):
        self.code = None
        self.obj = None

    def _json(self, code, obj):
        self.code = code
        self.obj = obj


def _call_cal(path, method="GET", body=None):
    h = _H()
    cal_api.handle(h, path, method, {}, body or {})
    return h


def _call_subs(path, method="GET", body=None):
    h = _H()
    subs_api.handle(h, path, method, {}, body or {})
    return h


def _movie_sub(sid=1, **kw):
    sub = {
        "id": sid, "name": "电影%d" % sid, "category": "外语电影",
        "media_type": "movie", "enabled": 1, "archived": 0, "season": 0,
        "tmdb_id": 1000 + sid, "interval_hours": 3, "last_run": "",
        "next_retry": "", "cron": "",
    }
    sub.update(kw)
    return sub


def _movie_entry(sub, release_date, in_library=False, **kw):
    rel_ts = int(rc._parse_date(release_date)) + 12 * 3600 if release_date else 0
    e = {
        "sid": int(sub["id"]), "fp": rc._sub_fp(sub),
        "name": sub.get("name") or "", "release_date": release_date,
        "release_kind": "digital", "release_label": "数字版",
        "release_region": "US", "source": "tmdb",
        "release_ts": rel_ts, "window_end_ts": rel_ts + 24 * 3600 if rel_ts else 0,
        "in_library": bool(in_library), "scan_error": False, "error": "",
        "override": "", "tmdb_date": release_date, "tmdb_kind": "digital",
        "tmdb_region": "US", "tmdb_error": "",
        "digital_date": release_date, "theatrical_date": "", "physical_date": "",
    }
    e.update(kw)
    return e


def _put_movie_report(now, entries):
    rep = {
        "days": [],
        "generated_at": _fmt(now),
        "generated_ts": int(now),
        "movies": {str(k): v for k, v in entries.items()},
    }
    assert rc.save_report(rep)


# ── TMDB 发行日期解析与选择 ─────────────────────────────────────────────────
def test_tmdb_movie_release_selection_regions_and_failures(monkeypatch):
    monkeypatch.setattr(tmdb, "_key", lambda: "test-key")
    monkeypatch.setattr(tmdb, "_search_item",
                        lambda title, media_type="tv", tmdb_id=0: {"id": tmdb_id or 900, "title": title})
    calls = []

    def fake_get(path, params):
        calls.append(path)
        return {"id": 900, "results": [
            {"iso_3166_1": "CN", "release_dates": [
                {"release_date": "2026-01-01T00:00:00.000Z", "type": 3},
                {"release_date": "2026-05-20T00:00:00.000Z", "type": 4},
            ]},
            {"iso_3166_1": "US", "release_dates": [
                {"release_date": "2025-12-25T00:00:00.000Z", "type": 3},
                {"release_date": "2026-02-10T00:00:00.000Z", "type": 4},
                {"release_date": "2026-03-01T00:00:00.000Z", "type": 5},
            ]},
        ]}

    monkeypatch.setattr(tmdb, "_get", fake_get)
    now = _ts("2026-01-15 00:00:00")
    r = tmdb.movie_release("测试电影", tmdb_id=900, now=now)
    assert calls == ["/movie/900/release_dates"]
    assert r["ok"] is True
    # 跨 CN/HK/TW/US 取最早可观看发行（数字/实体/电视），早于院线
    assert r["date"] == "2026-02-10" and r["kind"] == "digital" and r["region"] == "US"
    assert r["digital_date"] == "2026-02-10"
    assert r["theatrical_date"] == "2025-12-25"
    assert r["physical_date"] == "2026-03-01"
    # 12h 缓存命中，不再请求
    r2 = tmdb.movie_release("测试电影", tmdb_id=900, now=now + 3600)
    assert len(calls) == 1 and r2["date"] == "2026-02-10"

    # 只有院线时回退院线日期
    tmdb._RELEASE.clear()
    monkeypatch.setattr(tmdb, "_get", lambda path, params: {"results": [
        {"iso_3166_1": "TW", "release_dates": [
            {"release_date": "2026-06-01T00:00:00.000Z", "type": 3},
        ]},
    ]})
    r = tmdb.movie_release("院线片", tmdb_id=901, now=now)
    assert r["ok"] is True and r["date"] == "2026-06-01"
    assert r["kind"] == "theatrical" and r["region"] == "TW"

    # 成功但无任何发行日期 → 未知（不报失败）
    tmdb._RELEASE.clear()
    monkeypatch.setattr(tmdb, "_get", lambda path, params: {"results": []})
    r = tmdb.movie_release("无日期片", tmdb_id=902, now=now)
    assert r["ok"] is True and r["date"] == "" and r["kind"] == ""

    # 接口失败 → ok=False
    tmdb._RELEASE.clear()
    monkeypatch.setattr(tmdb, "_get", lambda path, params: None)
    r = tmdb.movie_release("失败片", tmdb_id=903, now=now)
    assert r["ok"] is False and r["date"] == "" and "失败" in r["error"]

    # 未配置 TMDB → 直接失败，不触网
    monkeypatch.setattr(tmdb, "_key", lambda: "")
    monkeypatch.setattr(tmdb, "_get", lambda path, params: (_ for _ in ()).throw(AssertionError("no net")))
    r = tmdb.movie_release("无key片", tmdb_id=904, now=now)
    assert r["ok"] is False and "未配置" in r["error"]


def test_tmdb_movie_release_region_priority_and_custom_regions(monkeypatch):
    monkeypatch.setattr(tmdb, "_key", lambda: "test-key")
    monkeypatch.setattr(tmdb, "_search_item",
                        lambda title, media_type="tv", tmdb_id=0: {"id": 910, "title": title})
    payload = {"results": [
        {"iso_3166_1": "US", "release_dates": [
            {"release_date": "2026-04-01T00:00:00.000Z", "type": 4}]},
        {"iso_3166_1": "CN", "release_dates": [
            {"release_date": "2026-04-01T00:00:00.000Z", "type": 4}]},
    ]}
    monkeypatch.setattr(tmdb, "_get", lambda path, params: payload)
    now = _ts("2026-01-01 00:00:00")
    # 同日时按 CN → HK → TW → US 区域顺序取 CN
    r = tmdb.movie_release("同日均", tmdb_id=910, now=now)
    assert r["date"] == "2026-04-01" and r["region"] == "CN"
    # 自定义区域仅 US
    r = tmdb.movie_release("同日均", tmdb_id=910, regions=("US",), now=now)
    assert r["date"] == "2026-04-01" and r["region"] == "US"


# ── 设置与手动覆盖 ──────────────────────────────────────────────────────────
def test_settings_movie_enabled_and_override_validation():
    st = rc.get_settings()
    assert st["movie_enabled"] is True
    st, err = rc.save_settings({"movie_enabled": False})
    assert err == "" and st["movie_enabled"] is False
    assert rc.get_settings()["movie_enabled"] is False

    assert rc.validate_movie_date("2026-03-10") == ("2026-03-10", "")
    assert rc.validate_movie_date("") == ("", "")
    for bad in ("2026-02-30", "2026-3-1", "abc", "2026-03-10T00:00:00", "2026-W01-1"):
        d, e = rc.validate_movie_date(bad)
        assert d == "" and e

    d, err = rc.set_movie_override(5, "2026-03-10")
    assert err == "" and d == "2026-03-10"
    assert rc.get_movie_override(5) == "2026-03-10"
    # 清缓存后从文件恢复
    rc._OVR_MEM.update({"path": None, "mtime": None, "data": None})
    assert rc.get_movie_override("5") == "2026-03-10"
    _, err = rc.set_movie_override(5, "bad")
    assert err and rc.get_movie_override(5) == "2026-03-10"
    _, err = rc.set_movie_override(0, "2026-03-10")
    assert err
    d, err = rc.set_movie_override(5, "")
    assert err == "" and d == ""
    assert rc.get_movie_override(5) == ""


# ── 报告汇总 ────────────────────────────────────────────────────────────────
def test_build_report_movie_states_summary_and_override(monkeypatch):
    now = _ts("2026-03-10 12:00:00")
    subs = [
        _movie_sub(10, name="待映片", tmdb_id=1001),
        _movie_sub(11, name="窗口片", tmdb_id=1002),
        _movie_sub(12, name="已发片", tmdb_id=1003),
        _movie_sub(13, name="未知片", tmdb_id=1004),
        _movie_sub(14, name="已入库片", tmdb_id=1005),
        _movie_sub(15, name="覆盖片", tmdb_id=1006),
        _movie_sub(16, name="扫描失败片", tmdb_id=1007),
        _movie_sub(17, name="停用片", tmdb_id=1008, enabled=0),
    ]
    releases = {
        1001: {"ok": True, "date": "2026-04-01", "kind": "digital", "region": "CN",
               "digital_date": "2026-04-01", "theatrical_date": "2026-01-10",
               "physical_date": "", "error": ""},
        1002: {"ok": True, "date": "2026-03-10", "kind": "digital", "region": "US",
               "digital_date": "2026-03-10", "theatrical_date": "", "physical_date": "",
               "error": ""},
        1003: {"ok": True, "date": "2026-02-01", "kind": "physical", "region": "US",
               "digital_date": "", "theatrical_date": "", "physical_date": "2026-02-01",
               "error": ""},
        1004: {"ok": False, "date": "", "kind": "", "region": "", "error": "TMDB 发行日期获取失败"},
        1005: {"ok": True, "date": "2026-04-01", "kind": "digital", "region": "US",
               "digital_date": "2026-04-01", "theatrical_date": "", "physical_date": "",
               "error": ""},
        1006: {"ok": True, "date": "2026-05-01", "kind": "digital", "region": "US",
               "digital_date": "2026-05-01", "theatrical_date": "", "physical_date": "",
               "error": ""},
        1007: {"ok": True, "date": "2026-06-01", "kind": "digital", "region": "US",
               "digital_date": "2026-06-01", "theatrical_date": "", "physical_date": "",
               "error": ""},
    }
    monkeypatch.setattr(tmdb, "movie_release",
                        lambda title, tmdb_id=0, regions=None, now=None:
                        dict(releases.get(int(tmdb_id or 0), {"ok": True, "date": "", "kind": "", "region": ""})))

    def fake_describe(sub):
        sid = int(sub["id"])
        if sid == 14:
            return {"completion": {"complete": True, "existing": 1},
                    "tmdb": {"title": "已入库片", "poster": "p14", "year": "2020"}}
        if sid == 16:
            raise RuntimeError("盘面失败")
        return {"completion": {"complete": False, "existing": 0},
                "tmdb": {"title": sub["name"], "poster": "p%d" % sid, "year": "2026"}}

    monkeypatch.setattr(rc.substat, "describe", fake_describe)
    assert rc.set_movie_override(15, "2026-03-11")[1] == ""

    rep = rc.build_report(subs=subs, now=now)
    movies = rep["movies"]
    assert set(movies.keys()) == {"10", "11", "12", "13", "14", "15", "16"}
    assert rep["subs"] == {}

    m10 = movies["10"]
    assert m10["state"] == "pending" and m10["release_date"] == "2026-04-01"
    assert m10["release_label"] == "数字版" and m10["source"] == "tmdb"
    assert m10["release_ts"] == int(rc._parse_date("2026-04-01")) + 12 * 3600
    assert m10["window_end_ts"] == m10["release_ts"] + 24 * 3600
    assert m10["release_at"] == "2026-04-01 12:00:00"
    assert m10["window_end_at"] == "2026-04-02 12:00:00"
    assert m10["poster"] == "p10" and m10["tmdb_title"] == "待映片"
    assert m10["in_library"] is False

    assert movies["11"]["state"] == "window"
    assert movies["12"]["state"] == "released" and movies["12"]["release_label"] == "实体版"
    assert movies["13"]["state"] == "unknown" and "失败" in movies["13"]["error"]
    assert movies["14"]["in_library"] is True and movies["14"]["state"] == "pending"
    m15 = movies["15"]
    assert m15["release_date"] == "2026-03-11" and m15["release_kind"] == "manual"
    assert m15["source"] == "override" and m15["override"] == "2026-03-11"
    assert m15["release_label"] == "手动覆盖" and m15["error"] == ""
    assert movies["16"]["scan_error"] is True

    sm = rep["summary"]
    assert sm["movies"] == 7
    assert sm["movies_pending"] == 4   # 10, 14, 15, 16
    assert sm["movies_window"] == 1
    assert sm["movies_released"] == 1
    assert sm["movies_unknown"] == 1
    assert sm["movies_in_library"] == 1
    assert any(e["sid"] == 13 for e in rep["errors"])

    # 报告视图实时重算覆盖与状态，不改动原报告
    assert rc.set_movie_override(15, "2026-03-10")[1] == ""
    view = rc.report_view(rep, now=now)
    assert view["movies"]["15"]["state"] == "window"
    assert view["summary"]["movies_window"] == 2 and view["summary"]["movies_pending"] == 3
    assert rep["movies"]["15"]["state"] == "pending"
    # 手动覆盖修复未知片后，视图错误列表与计数同步清除该片 TMDB 错误
    assert any(e.get("sid") == 13 for e in view["errors"])
    assert rc.set_movie_override(13, "2026-03-10")[1] == ""
    view2 = rc.report_view(rep, now=now)
    assert view2["movies"]["13"]["release_date"] == "2026-03-10"
    assert not any(e.get("sid") == 13 for e in view2["errors"])
    assert view2["summary"]["errors"] == len(view2["errors"])


# ── 调度门控与通知 ──────────────────────────────────────────────────────────
def test_movie_sched_override_pending_window_notify_and_fallbacks(monkeypatch):
    calls = {"nr": [], "notify": [], "notif": []}
    monkeypatch.setattr(rc.db, "set_pan_sched", lambda sid, **kw: calls["nr"].append((sid, kw)))
    monkeypatch.setattr(rc.db, "add_notif", lambda *a, **k: calls["notif"].append((a, k)))
    monkeypatch.setattr(rc.db, "bump_fail_count",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not bump fail_count")))
    monkeypatch.setattr(notify, "send_task", lambda *a, **k: calls["notify"].append((a, k)))

    now = _ts("2026-03-10 12:00:00")

    # 待上映：休眠并把 next_retry 预约到窗口起点（上映日 + 12h）
    sub = _movie_sub(1)
    _put_movie_report(now, {1: _movie_entry(sub, "2026-04-01")})
    due, why = rc.sched_override(sub, now)
    assert due is False and why == "待上映休眠"
    assert len(calls["nr"]) == 1
    sid, kw = calls["nr"][0]
    assert sid == 1 and kw["next_retry"] == "2026-04-01 12:00:00"
    # 已预约同一时间：不重复写库
    sub2 = dict(sub, next_retry="2026-04-01 12:00:00")
    due, why = rc.sched_override(sub2, now)
    assert due is False and len(calls["nr"]) == 1

    # 窗口开始：到期运行并通知一次（marker 去重）
    sub_w = _movie_sub(2)
    _put_movie_report(now, {2: _movie_entry(sub_w, "2026-03-10")})
    due, why = rc.sched_override(sub_w, now)
    assert due is True and why == "上映窗口开始"
    assert len(calls["notify"]) == 1 and len(calls["notif"]) == 1
    args, kwargs = calls["notify"][0]
    assert args[0] == "movie" and args[1] == sub_w["name"]
    assert "上映窗口" in kwargs.get("title_suffix", "")
    due2, why2 = rc.sched_override(sub_w, now)
    assert due2 is True and why2 == "上映窗口开始"
    assert len(calls["notify"]) == 1 and len(calls["notif"]) == 1

    # 窗口内轮询：按 air_poll_minutes（默认 60 分钟）加密
    sub_p = _movie_sub(3, last_run=_fmt(now - 3600 - 5))
    _put_movie_report(now, {3: _movie_entry(sub_p, "2026-03-10")})
    due, why = rc.sched_override(sub_p, now)
    assert due is True and why == "上映窗口轮询"
    sub_p2 = _movie_sub(3, last_run=_fmt(now - 60))
    due, why = rc.sched_override(sub_p2, now)
    assert due is False and why == "上映窗口未到期"

    # 已发行：交回常规间隔
    sub_r = _movie_sub(4)
    _put_movie_report(now, {4: _movie_entry(sub_r, "2026-02-01")})
    assert rc.sched_override(sub_r, now) is None

    # 降级：已入库 / 扫描失败 / 错误 / 未知 / 过期 / 指纹不符 / 开关关闭 / cron
    sub_x = _movie_sub(5)
    _put_movie_report(now, {5: _movie_entry(sub_x, "2026-04-01", in_library=True)})
    assert rc.sched_override(sub_x, now) is None

    sub_s = _movie_sub(6)
    _put_movie_report(now, {6: _movie_entry(sub_s, "2026-04-01", scan_error=True)})
    assert rc.sched_override(sub_s, now) is None

    sub_e = _movie_sub(7)
    _put_movie_report(now, {7: _movie_entry(sub_e, "", tmdb_error="TMDB 未匹配", error="TMDB 未匹配")})
    assert rc.sched_override(sub_e, now) is None

    sub_u = _movie_sub(8)
    _put_movie_report(now, {8: _movie_entry(sub_u, "")})
    assert rc.sched_override(sub_u, now) is None

    sub_st = _movie_sub(9)
    old = now - 13 * 3600
    assert rc.save_report({
        "days": [], "generated_at": _fmt(old), "generated_ts": int(old),
        "movies": {"9": _movie_entry(sub_st, "2026-04-01")},
    })
    assert rc.sched_override(sub_st, now) is None

    _put_movie_report(now, {9: _movie_entry(dict(sub_st, name="改名"), "2026-04-01")})
    assert rc.sched_override(sub_st, now) is None

    _put_movie_report(now, {9: _movie_entry(sub_st, "2026-04-01")})
    rc.save_settings({"movie_enabled": False})
    assert rc.sched_override(sub_st, now) is None
    rc.save_settings({"movie_enabled": True})
    rc.save_settings({"enabled": False})
    assert rc.sched_override(sub_st, now) is None
    rc.save_settings({"enabled": True})

    sub_c = _movie_sub(10, cron="0 4 * * *")
    _put_movie_report(now, {10: _movie_entry(sub_c, "2026-04-01")})
    assert rc.sched_override(sub_c, now) is None
    assert rc.sched_override({"id": 11, "media_type": "tv"}, now) is None

    # 报告生成后手动覆盖提前到当前窗口：门控按当前覆盖实时重算，不沿用报告旧日期
    sub_o = _movie_sub(12)
    _put_movie_report(now, {12: _movie_entry(sub_o, "2026-05-01")})
    assert rc.set_movie_override(12, "2026-03-10")[1] == ""
    due, why = rc.sched_override(sub_o, now)
    assert due is True and why in ("上映窗口开始", "上映窗口轮询")
    assert rc.set_movie_override(12, "")[1] == ""

    # 无报告条目时手动覆盖仍可立即驱动守卫：待上映休眠 / 窗口期到期
    monkeypatch.setattr(rc, "load_report", lambda: {})
    sub_no = _movie_sub(13)
    assert rc.set_movie_override(13, "2026-04-01")[1] == ""
    due, why = rc.sched_override(sub_no, now)
    assert due is False and why == "待上映休眠"
    assert rc.set_movie_override(13, "2026-03-10")[1] == ""
    due, why = rc.sched_override(sub_no, now)
    assert due is True and why in ("上映窗口开始", "上映窗口轮询")
    assert rc.set_movie_override(13, "")[1] == ""


def test_movie_pending_wake_cleared_on_override_and_settings(fresh_db):
    now = _ts("2026-03-10 12:00:00")
    sid = fresh_db.add_pan_sub("唤醒片", "唤醒片", "外语电影", "movie", 3)
    sub = fresh_db.get_pan_sub(sid)
    _put_movie_report(now, {sid: _movie_entry(sub, "2027-04-01")})
    fresh_db.set_pan_sched(sid, next_retry="2027-04-01 12:00:00")
    assert rc.set_movie_override(sid, "2027-03-10")[1] == ""
    assert (fresh_db.get_pan_sub(sid).get("next_retry") or "") == ""
    assert rc.set_movie_override(sid, "")[1] == ""
    # 关闭电影守卫时也清除待上映唤醒，避免旧 next_retry 阻塞常规调度
    fresh_db.set_pan_sched(sid, next_retry="2027-04-01 12:00:00")
    rc.save_settings({"movie_enabled": False})
    assert (fresh_db.get_pan_sub(sid).get("next_retry") or "") == ""
    rc.save_settings({"movie_enabled": True})


def test_movie_override_clear_clears_synthetic_pending_wake(fresh_db, monkeypatch):
    sid = fresh_db.add_pan_sub("电影22", "电影22", "外语电影", "movie", 3)
    assert rc.set_movie_override(sid, "2027-04-01")[1] == ""
    first = rc._now_str(rc._parse_date("2027-04-01") + 12 * 3600)
    fresh_db.set_pan_sched(sid, next_retry=first)
    monkeypatch.setattr(rc, "load_report", lambda: {})
    assert rc.set_movie_override(sid, "")[1] == ""
    assert (fresh_db.get_pan_sub(sid).get("next_retry") or "") == ""


def test_movie_wake_marker_clears_when_report_errors(fresh_db):
    now = _ts("2026-03-10 12:00:00")
    sid = fresh_db.add_pan_sub("异常回退片", "异常回退片", "外语电影", "movie", 3)
    sub = fresh_db.get_pan_sub(sid)
    _put_movie_report(now, {sid: _movie_entry(sub, "2027-04-01")})
    due, why = rc.sched_override(sub, now)
    assert due is False and why == "待上映休眠"
    sub = fresh_db.get_pan_sub(sid)
    assert sub["next_retry"] == "2027-04-01 12:00:00"
    assert rc.is_movie_pending_wake(sub, sub["next_retry"]) is True
    # 报告转为错误：守卫 fail-open，旧的守卫唤醒仍可按标记识别并清除
    _put_movie_report(now, {sid: _movie_entry(sub, "", tmdb_error="TMDB 未匹配", error="TMDB 未匹配")})
    assert rc.sched_override(sub, now) is None
    assert rc.clear_pending_movie_wake(sub) is True
    assert (fresh_db.get_pan_sub(sid).get("next_retry") or "") == ""


def test_movie_retry_ts_pending_window_and_released(monkeypatch):
    now = _ts("2026-03-10 12:00:00")
    sub_p = _movie_sub(1)
    _put_movie_report(now, {1: _movie_entry(sub_p, "2026-04-01")})
    rel_ts = int(rc._parse_date("2026-04-01")) + 12 * 3600
    assert rc.retry_ts(sub_p, now, default_hours=12) == rel_ts
    assert rc.movie_retry_ts(sub_p, now, 12) == rel_ts

    sub_w = _movie_sub(2)
    _put_movie_report(now, {2: _movie_entry(sub_w, "2026-03-10")})
    assert rc.retry_ts(sub_w, now, default_hours=12) == now + 3600

    sub_c = _movie_sub(3)
    now_c = _ts("2026-03-10 11:50:00")
    _put_movie_report(now_c, {3: _movie_entry(sub_c, "2026-03-09")})
    assert rc.movie_retry_ts(sub_c, now_c, 12) == now_c + 600

    sub_r = _movie_sub(4)
    _put_movie_report(now, {4: _movie_entry(sub_r, "2026-02-01")})
    assert rc.retry_ts(sub_r, now, default_hours=12) == now + 12 * 3600


# ── API、订阅注释与手动覆盖即时生效 ────────────────────────────────────────
def test_movie_override_api_and_entry_recompute(fresh_db, monkeypatch):
    sid = fresh_db.add_pan_sub("电影21", "电影21", "外语电影", "movie", 3)
    tv_sid = fresh_db.add_pan_sub("剧集21", "剧集21", "国产剧", "tv", 3)
    r = _call_cal("/api/calendar/movie_override", "POST", {"sid": sid, "date": "2026-03-10"})
    assert r.code == 200 and r.obj["ok"] is True and r.obj["date"] == "2026-03-10"
    assert rc.get_movie_override(sid) == "2026-03-10"
    r = _call_cal("/api/calendar/movie_override", "POST", {"sid": sid, "date": "2026-13-40"})
    assert r.code == 400 and "YYYY-MM-DD" in r.obj["error"]
    r = _call_cal("/api/calendar/movie_override", "POST", {"sid": 0, "date": "2026-03-10"})
    assert r.code == 400
    r = _call_cal("/api/calendar/movie_override", "POST", {"sid": sid + 99, "date": "2026-03-10"})
    assert r.code == 404
    r = _call_cal("/api/calendar/movie_override", "POST", {"sid": tv_sid, "date": "2026-03-10"})
    assert r.code == 400
    r = _call_cal("/api/calendar/movie_override", "POST", {"sid": sid, "date": ""})
    assert r.code == 200 and rc.get_movie_override(sid) == ""

    now = _ts("2026-03-10 12:00:00")
    sub = fresh_db.get_pan_sub(sid)
    monkeypatch.setattr(tmdb, "movie_release", lambda *a, **k: {
        "ok": True, "date": "2026-05-01", "kind": "digital", "region": "US",
        "digital_date": "2026-05-01", "theatrical_date": "", "physical_date": "",
        "error": ""})
    monkeypatch.setattr(rc.substat, "describe", lambda s: {
        "completion": {"complete": False}, "tmdb": {"title": "电影21"}})
    rep = rc.build_report(subs=[sub], now=now)
    assert rc.save_report(rep)
    e0 = rc.movie_entry_for(sub, now)
    assert e0["release_date"] == "2026-05-01" and e0["state"] == "pending"
    assert rc.set_movie_override(sid, "2026-03-10")[1] == ""
    e1 = rc.movie_entry_for(sub, now)
    assert e1["release_date"] == "2026-03-10" and e1["release_kind"] == "manual"
    assert e1["override"] == "2026-03-10" and e1["state"] == "window"
    assert rc.set_movie_override(sid, "")[1] == ""
    e2 = rc.movie_entry_for(sub, now)
    assert e2["release_date"] == "2026-05-01" and e2["override"] == ""
    # 报告缺失时覆盖合成条目仍应保留当前库内完成态，避免已入库电影误显待上映/窗口期
    assert rc.set_movie_override(sid, "2026-03-10")[1] == ""
    monkeypatch.setattr(rc, "load_report", lambda: {})
    e3 = rc.movie_entry_for(dict(sub, completion={"complete": True}), now)
    assert e3["in_library"] is True and e3["state"] == "window"


def test_subs_api_release_override_create_update_list_detail_export(fresh_db, monkeypatch):
    monkeypatch.setattr(tmdb, "movie_release", lambda *a, **k: {
        "ok": False, "error": "TMDB 未配置", "date": ""})
    monkeypatch.setattr(subs_api, "_detail_future", lambda sid, sub: None)

    # v2.57.0：创建/导入订阅已停用，统一 403；上映日期覆盖仍可通过更新接口维护。
    h = _call_subs("/api/pan/subscriptions", "POST", {
        "name": "测试电影", "keyword": "测试电影", "category": "外语电影",
        "media_type": "movie", "release_override": "2026-04-01"})
    assert h.code == 403 and "MoviePilot" in h.obj["error"]

    sid = fresh_db.add_pan_sub("测试电影", "测试电影", "外语电影", "movie", 3)
    assert rc.set_movie_override(sid, "2026-04-01")[1] == ""
    assert rc.get_movie_override(sid) == "2026-04-01"

    h = _call_subs("/api/pan/subscriptions", "GET")
    row = [x for x in h.obj if x["id"] == sid][0]
    assert row["release"]["release_date"] == "2026-04-01"
    assert row["release"]["override"] == "2026-04-01"

    h = _call_subs("/api/pan/subscriptions/%d" % sid, "POST", {"release_override": "2026-99-99"})
    assert h.code == 400 and "YYYY-MM-DD" in h.obj["error"]

    h = _call_subs("/api/pan/subscriptions/%d" % sid, "POST", {"release_override": "2026-05-02"})
    assert h.code == 200 and rc.get_movie_override(sid) == "2026-05-02"
    h = _call_subs("/api/pan/subscriptions/%d" % sid, "POST", {"release_override": "bad"})
    assert h.code == 400 and rc.get_movie_override(sid) == "2026-05-02"

    h = _call_subs("/api/pan/subscriptions/export", "GET")
    item = [x for x in h.obj["items"] if x["name"] == "测试电影"][0]
    assert item["release_override"] == "2026-05-02"

    h = _call_subs("/api/pan/subscriptions/%d/detail" % sid, "GET")
    assert h.code == 200 and h.obj["release"]["override"] == "2026-05-02"

    h = _call_subs("/api/pan/subscriptions/import", "POST", {"items": [{
        "name": "导入电影", "keyword": "导入电影", "category": "外语电影",
        "media_type": "movie", "release_override": "2026-06-01"}]})
    assert h.code == 403
    assert all(x["name"] != "导入电影" for x in fresh_db.list_pan_subs())


# ── 前端与文档接线 ──────────────────────────────────────────────────────────
def test_movie_release_frontend_and_docs_wiring():
    from api import settings as settings_api
    assert notify.TASK_TYPES.count("movie") == 1
    assert settings_api._chk_notify_types("NOTIFY_TASK_TYPES", "ok,movie") is None

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(root, "static", "index.html"), encoding="utf-8") as f:
        index = f.read()
    with open(os.path.join(root, "static", "js", "pages", "calendar.js"), encoding="utf-8") as f:
        cal_js = f.read()
    subs_js = ""
    for _sn in ("subs.js", "subs_ops.js", "subs_plan.js", "subs_form.js"):
        with open(os.path.join(root, "static", "js", "pages", _sn), encoding="utf-8") as f:
            subs_js += f.read()
    with open(os.path.join(root, "static", "js", "pages", "settings.js"), encoding="utf-8") as f:
        settings_js = f.read()
    with open(os.path.join(root, ".env.example"), encoding="utf-8") as f:
        env = f.read()

    assert 'id="calmovies"' in index and "待上映电影" in index
    for needle in ("calRenderMovies", "calmoviesum", "movie_enabled", "calmovieenabled",
                   "待上映", "窗口期"):
        assert needle in cal_js, needle
    for needle in ("待上映", "窗口期", "release_override", "prelfield", "手动覆盖"):
        assert needle in subs_js, needle
    assert "['movie','电影上映']" in settings_js
    assert "movie" in env
