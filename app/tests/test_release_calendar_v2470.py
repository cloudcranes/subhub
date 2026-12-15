"""v2.47.0 追更日历与开播感知调度回归测试（不触网）。"""
import datetime
import time

import pytest

from api import calendar as cal_api
from services import release_calendar as rc
from services import substat
from services import tmdb


def _ts(s):
    return time.mktime(time.strptime(s, "%Y-%m-%d %H:%M:%S"))


@pytest.fixture(autouse=True)
def _isolated_cal(tmp_path, monkeypatch):
    monkeypatch.setattr(rc, "SETTINGS_FILE", str(tmp_path / "cal_settings.json"))
    monkeypatch.setattr(rc, "REPORT_FILE", str(tmp_path / "cal_report.json"))
    rc._SET_MEM.update({"path": None, "mtime": None, "data": None})
    rc._REP_MEM.update({"path": None, "mtime": None, "data": None})
    rc._JOB.update({"jid": 0, "started": 0.0, "running": False})
    rc._LAST_FAIL["ts"] = 0.0
    yield
    rc._SET_MEM.update({"path": None, "mtime": None, "data": None})
    rc._REP_MEM.update({"path": None, "mtime": None, "data": None})


class _H:
    def __init__(self):
        self.code = None
        self.obj = None

    def _json(self, code, obj):
        self.code = code
        self.obj = obj


def _call(path, method="GET", body=None):
    h = _H()
    cal_api.handle(h, path, method, {}, body or {})
    return h


def _put_report(now, subs):
    rep = {
        "days": [],
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)),
        "generated_ts": int(now),
        "subs": subs,
    }
    assert rc.save_report(rep)


def test_settings_defaults_validation_and_persistence():
    st = rc.get_settings()
    assert st["enabled"] is True
    assert st["air_delay_hours"] == 12
    assert st["air_window_hours"] == 24
    assert st["air_poll_minutes"] == 60
    assert st["hibernate"] is True

    st, err = rc.save_settings({"air_poll_minutes": 30, "hibernate": False, "calendar_days": 7})
    assert err == ""
    assert st["air_poll_minutes"] == 30 and st["hibernate"] is False and st["calendar_days"] == 7
    assert rc.get_settings()["air_poll_minutes"] == 30

    _, err = rc.save_settings({"air_window_hours": 0})
    assert err and "air_window_hours" in err
    _, err = rc.save_settings({"air_delay_hours": "x"})
    assert err and "air_delay_hours" in err
    _, err = rc.save_settings({"bogus": 1})
    assert err and "bogus" in err
    # 失败的保存不改动已存设置
    assert rc.get_settings()["air_window_hours"] == 24


def test_build_report_calendar_missing_overdue_and_schedule(monkeypatch):
    now = _ts("2026-03-10 12:00:00")
    subs = [
        {"id": 1, "name": "甲剧", "category": "日番", "media_type": "tv",
         "enabled": 1, "archived": 0, "season": 1, "tmdb_id": 111},
        {"id": 2, "name": "乙剧", "category": "国漫", "media_type": "tv",
         "enabled": 1, "archived": 0, "season": 1, "tmdb_id": 222},
        {"id": 3, "name": "电影", "category": "外语电影", "media_type": "movie",
         "enabled": 1, "archived": 0, "season": 0, "tmdb_id": 333},
        {"id": 4, "name": "停用剧", "category": "日番", "media_type": "tv",
         "enabled": 0, "archived": 0, "season": 1, "tmdb_id": 444},
    ]
    details = {
        111: {"id": 111, "media_type": "tv", "title": "甲剧", "poster": "p1",
              "seasons": [{"season_number": 1, "air_date": "2026-01-01", "episode_count": 4}]},
        222: {"id": 222, "media_type": "tv", "title": "乙剧", "poster": "p2",
              "seasons": [{"season_number": 1, "air_date": "2026-02-01", "episode_count": 2}]},
    }

    def fake_details(title, media_type="tv", tmdb_id=0):
        return details.get(int(tmdb_id or 0), {})

    eps = {
        (111, 1): [
            {"episode_number": 1, "name": "第一集", "air_date": "2026-03-01"},
            {"episode_number": 2, "name": "第二集", "air_date": "2026-03-10"},
            {"episode_number": 3, "name": "第三集", "air_date": "2026-03-11"},
            {"episode_number": 4, "name": "第四集", "air_date": "2026-12-01"},
            {"episode_number": 5, "name": "未定档", "air_date": ""},
        ],
        (222, 1): [
            {"episode_number": 1, "name": "", "air_date": "2026-03-01"},
        ],
    }
    monkeypatch.setattr(tmdb, "details", fake_details)
    monkeypatch.setattr(tmdb, "season_episodes",
                        lambda tv_id, sn: eps.get((int(tv_id), int(sn)), []))

    def fake_describe(sub):
        if int(sub["id"]) == 1:
            return {
                "completion": {"scan_error": False},
                "seasons": [{"season_number": 1, "episodes": [
                    {"episode_number": 1, "existing": False},
                    {"episode_number": 2, "existing": True},
                    {"episode_number": 3, "existing": False},
                    {"episode_number": 4, "existing": False},
                ]}],
            }
        if int(sub["id"]) == 2:
            raise RuntimeError("123 限流")
        return {"completion": {}, "seasons": []}

    monkeypatch.setattr(rc.substat, "describe", fake_describe)

    rep = rc.build_report(subs=subs, now=now)
    assert rep["today"] == "2026-03-10"
    assert len(rep["days"]) == 14
    # 电影与停用订阅不参与
    assert set(rep["subs"].keys()) == {"1", "2"}

    row1 = rep["subs"]["1"]
    assert row1["error"] == "" and row1["scan_error"] is False
    assert row1["episode_count"] == 4          # 空 air_date 的占位集不计
    assert row1["missing_now"] == 1            # E1 缺；E2 已入库；E3 future
    assert row1["overdue_now"] == 1
    assert [x["ep"] for x in row1["sched"]] == [1, 3, 4]

    # 今日显示 E2（已入库）；未来日显示 E3
    today_items = rep["days"][0]["items"]
    assert [(x["label"], x["state"]) for x in today_items] == [("S01E02", "acquired")]
    day11 = next(d for d in rep["days"] if d["date"] == "2026-03-11")
    assert [(x["label"], x["state"]) for x in day11["items"]] == [("S01E03", "upcoming")]

    # 缺集列表：E1 逾期且给出迟延小时数
    assert len(rep["missing"]) == 1
    m = rep["missing"][0]
    assert m["label"] == "S01E01" and m["state"] == "missing" and m["overdue"] is True
    assert m["late_hours"] > 24
    assert len(rep["overdue"]) == 1

    # 扫描失败的订阅：仅展示，不计缺集，不写调度条目
    row2 = rep["subs"]["2"]
    assert row2["scan_error"] is True and row2["missing_now"] == 0
    assert row2["sched"] == []
    assert any(e["sid"] == 2 for e in rep["errors"])

    sm = rep["summary"]
    assert sm["missing"] == 1 and sm["overdue"] == 1
    assert sm["today"] == 1 and sm["today_pending"] == 0
    assert sm["next_air"]["label"] == "S01E03"
    assert sm["next_air"]["ts"] == int(_ts("2026-03-11 00:00:00") + 12 * 3600)


def test_build_report_keeps_unpicked_season_missing(monkeypatch):
    now = _ts("2026-03-10 12:00:00")
    subs = [{"id": 1, "name": "长剧", "category": "日番", "media_type": "tv",
             "enabled": 1, "archived": 0, "season": 0, "tmdb_id": 111}]
    detail = {"id": 111, "media_type": "tv", "title": "长剧", "poster": "",
              "seasons": [{"season_number": 1, "air_date": "2020-01-01", "episode_count": 12},
                          {"season_number": 2, "air_date": "2025-01-01", "episode_count": 12}]}
    monkeypatch.setattr(tmdb, "details", lambda title, media_type="tv", tmdb_id=0: detail)
    monkeypatch.setattr(tmdb, "season_episodes", lambda tv_id, sn: [
        {"episode_number": 1, "name": "新集", "air_date": "2026-03-01"},
    ])
    # describe 覆盖全季：S01E01 缺、S02E01 缺、S02E02 有；仅 S02 被选入排期
    monkeypatch.setattr(rc.substat, "describe", lambda sub: {
        "completion": {"scan_error": False},
        "seasons": [
            {"season_number": 1, "episodes": [
                {"episode_number": 1, "existing": False},
                {"episode_number": 2, "existing": True},
            ]},
            {"season_number": 2, "episodes": [
                {"episode_number": 1, "existing": False},
                {"episode_number": 2, "existing": True},
            ]},
        ],
    })
    rep = rc.build_report(subs=subs, now=now)
    row = rep["subs"]["1"]
    # S02E01 由排期判定缺集；S01E01 未取演出日期，但同样计入缺失总量并禁止休眠
    assert row["missing_now"] == 2 and row["missing_total"] == 2
    assert any(x.get("undated") for x in rep["missing"])
    assert rep["summary"]["missing"] == 2

    # 有 missing_total 时调度器不再进入休眠
    wake = int(now + 48 * 3600)
    _put_report(now, {"1": {"sid": 1, "episode_count": 2, "scan_error": False, "error": "",
                            "missing_total": 1,
                            "sched": [{"sn": 2, "ep": 1, "air_ts": wake}]}})
    assert rc.sched_override(_sched_sub(now - 3600), now) is None


def _sched_sub(last_run_ts, sid=1, **kw):
    sub = {"id": sid, "name": "甲", "media_type": "tv", "enabled": 1, "archived": 0,
           "interval_hours": 3, "cron": "",
           "last_run": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(last_run_ts))}
    sub.update(kw)
    return sub


def test_sched_override_air_window_hibernate_and_fallbacks():
    now = _ts("2026-03-10 00:00:00")
    wake = _ts("2026-03-12 00:00:00") + 12 * 3600  # air_date 03-12 + delay 12h
    _put_report(now, {"1": {"sid": 1, "episode_count": 2, "scan_error": False,
                            "error": "", "sched": [{"sn": 1, "ep": 1, "air_ts": int(wake)}]}})

    # 距下次开播尚远且无已播缺集：休眠
    due, why = rc.sched_override(_sched_sub(now - 3600), now)
    assert due is False and why == "停更休眠"
    # 超过最长休眠（默认 168h）：巡检一次
    due, why = rc.sched_override(_sched_sub(now - 8 * 86400), now)
    assert due is True and why == "休眠巡检"

    # 开播窗口内：窗口开始后首轮立即到期；其后按轮询间隔
    win_now = wake + 7200
    _put_report(win_now, {"1": {"sid": 1, "episode_count": 2, "scan_error": False,
                                "error": "", "sched": [{"sn": 1, "ep": 1, "air_ts": int(wake)}]}})
    due, why = rc.sched_override(_sched_sub(wake - 600), win_now)
    assert due is True and why == "开播窗口开始"
    due, why = rc.sched_override(_sched_sub(win_now - 1800), win_now)
    assert due is False and why == "开播窗口未到期"
    due, why = rc.sched_override(_sched_sub(win_now - 3700), win_now)
    assert due is True and why == "开播窗口轮询"

    # 窗口结束后仍缺：交回常规调度（None）
    late_now = wake + 25 * 3600
    _put_report(late_now, {"1": {"sid": 1, "episode_count": 2, "scan_error": False,
                                 "error": "", "sched": [{"sn": 1, "ep": 1, "air_ts": int(wake)}]}})
    assert rc.sched_override(_sched_sub(late_now - 3600), late_now) is None

    # 合法 cron 的订阅不受覆盖
    cron_sub = _sched_sub(now - 3600, cron="0 3 * * *")
    assert rc.sched_override(cron_sub, now) is None

    # 扫描失败：回落常规调度
    _put_report(now, {"1": {"sid": 1, "episode_count": 2, "scan_error": True,
                            "error": "", "sched": [{"sn": 1, "ep": 1, "air_ts": int(wake)}]}})
    assert rc.sched_override(_sched_sub(now - 3600), now) is None
    # 报告过期（超过 2×refresh_hours）：回落常规调度
    _put_report(now - 100 * 3600, {"1": {"sid": 1, "episode_count": 2, "scan_error": False,
                                         "error": "", "sched": [{"sn": 1, "ep": 1, "air_ts": int(wake)}]}})
    assert rc.sched_override(_sched_sub(now - 3600), now) is None

    # 关闭总开关：不覆盖
    _put_report(now, {"1": {"sid": 1, "episode_count": 2, "scan_error": False,
                            "error": "", "sched": [{"sn": 1, "ep": 1, "air_ts": int(wake)}]}})
    rc.save_settings({"enabled": False})
    assert rc.sched_override(_sched_sub(now - 3600), now) is None


def test_retry_ts_clamps_to_premiere_and_window_poll():
    now = _ts("2026-03-10 00:00:00")
    nxt = _ts("2026-03-10 02:00:00")  # 2 小时后开播
    _put_report(now, {"1": {"sid": 1, "episode_count": 1, "scan_error": False,
                            "error": "", "sched": [{"sn": 1, "ep": 1, "air_ts": int(nxt)}]}})
    sub = _sched_sub(now - 3600)
    # 默认 12h 退避提前到开播可检索时刻
    assert abs(rc.retry_ts(sub, now, default_hours=12) - nxt) < 1e-3

    # 窗口进行中：缩短为 next poll（默认 60 分钟）
    air = now - 3600
    _put_report(now, {"1": {"sid": 1, "episode_count": 1, "scan_error": False,
                            "error": "", "sched": [{"sn": 1, "ep": 1, "air_ts": int(air)}]}})
    assert abs(rc.retry_ts(sub, now, default_hours=12) - (now + 3600)) < 1e-3

    # 未启用或无报告：保持默认退避
    rc.save_settings({"enabled": False})
    assert abs(rc.retry_ts(sub, now, default_hours=12) - (now + 12 * 3600)) < 1e-3


def test_tmdb_season_episodes_parses_and_caches(monkeypatch):
    calls = {"n": 0}
    data = {"episodes": [
        {"episode_number": 2, "name": "二", "air_date": "2026-03-11"},
        {"episode_number": 1, "name": "一", "air_date": "2026-03-10"},
        {"episode_number": 0, "name": "skip", "air_date": ""},
    ]}

    def fake_get(path, params):
        calls["n"] += 1
        return data

    monkeypatch.setattr(tmdb, "_get", fake_get)
    tv_id = 987654321
    try:
        tmdb._EPISODES.pop((tv_id, 1), None)
        a = tmdb.season_episodes(tv_id, 1)
        b = tmdb.season_episodes(tv_id, 1)
        assert [x["episode_number"] for x in a] == [1, 2]
        assert a[0]["air_date"] == "2026-03-10" and a[0]["name"] == "一"
        assert a == b and calls["n"] == 1
    finally:
        tmdb._EPISODES.pop((tv_id, 1), None)

    # 失败返回 None 且不缓存
    monkeypatch.setattr(tmdb, "_get", lambda path, params: None)
    tv_id2 = 987654322
    tmdb._EPISODES.pop((tv_id2, 1), None)
    try:
        assert tmdb.season_episodes(tv_id2, 1) is None
        assert tmdb.season_episodes(tv_id2, 1) is None
    finally:
        tmdb._EPISODES.pop((tv_id2, 1), None)


def test_review_fixes_fingerprint_failure_status_and_freshness(monkeypatch):
    now = _ts("2026-03-10 00:00:00")
    wake = _ts("2026-03-12 00:00:00") + 12 * 3600
    sub = _sched_sub(now - 3600)
    row = {"sid": 1, "fp": rc._sub_fp(sub), "episode_count": 2, "scan_error": False,
           "error": "", "missing_total": 0,
           "sched": [{"sn": 1, "ep": 1, "air_ts": int(wake)}]}

    # 订阅身份变化（改名/换季/TMDB 变更）：旧报告条目失效，不覆盖调度
    _put_report(now, {"1": dict(row)})
    edited = _sched_sub(now - 3600, name="乙")
    assert rc.sched_override(edited, now) is None

    # 失败/待处理状态不得休眠：交回常规调度与退避
    _put_report(now, {"1": dict(row)})
    assert rc.sched_override(_sched_sub(now - 3600, fail_count=1), now) is None
    assert rc.sched_override(_sched_sub(now - 3600, last_status="error"), now) is None
    assert rc.sched_override(_sched_sub(now - 3600, last_status="pending"), now) is None
    due, why = rc.sched_override(sub, now)
    assert due is False and why == "停更休眠"

    # 新鲜度随 refresh_hours 收紧：1h 刷新时 3h 前报告不再生效
    rc.save_settings({"refresh_hours": 1})
    _put_report(now - 3 * 3600, {"1": dict(row)})
    assert rc.sched_override(sub, now) is None
    _put_report(now - 3600, {"1": dict(row)})
    assert rc.sched_override(sub, now) is not None

    # 无下一集休眠：max_hibernate_hours < 6 时也受上限约束
    rc.save_settings({"refresh_hours": 6, "max_hibernate_hours": 2})
    _put_report(now, {"1": {**row, "sched": []}})
    due, why = rc.sched_override(_sched_sub(now - 3 * 3600), now)
    assert due is True and why == "休眠巡检"
    due, why = rc.sched_override(_sched_sub(now - 1800), now)
    assert due is False and why == "停更休眠"


def test_review_fixes_partial_tmdb_failure_and_undated_missing(monkeypatch):
    now = _ts("2026-03-10 12:00:00")
    subs = [{"id": 1, "name": "双季", "category": "日番", "media_type": "tv",
             "enabled": 1, "archived": 0, "season": 0, "tmdb_id": 111}]
    detail = {"id": 111, "media_type": "tv", "title": "双季", "poster": "",
              "seasons": [{"season_number": 1, "air_date": "2026-01-01", "episode_count": 2},
                          {"season_number": 2, "air_date": "2026-03-01", "episode_count": 2}]}

    def fake_eps(tv_id, sn):
        if int(sn) == 1:
            return [
                {"episode_number": 1, "name": "一", "air_date": "2026-03-01"},
                {"episode_number": 2, "name": "空档", "air_date": ""},
            ]
        return None  # 第二季拉取失败

    monkeypatch.setattr(tmdb, "details", lambda title, media_type="tv", tmdb_id=0: detail)
    monkeypatch.setattr(tmdb, "season_episodes", fake_eps)
    monkeypatch.setattr(rc.substat, "describe", lambda sub: {
        "completion": {"scan_error": False},
        "seasons": [{"season_number": 1, "episodes": [
            {"episode_number": 1, "existing": True},
            {"episode_number": 2, "existing": False},
        ]}],
    })
    rep = rc.build_report(subs=subs, now=now)
    row = rep["subs"]["1"]
    # 任一入选季失败即标记错误，调度器拒绝该不完整排期
    assert row["error"] == "TMDB 分集获取失败"
    assert any(e["sid"] == 1 for e in rep["errors"])
    assert rc._fresh_entry(subs[0], now, rc.get_settings())[0] is None
    # 排期季中空 air_date 的真实缺集仍计入 missing_total（undated）
    assert row["missing_now"] == 1 and row["missing_total"] == 1
    assert any(x.get("undated") for x in rep["missing"])


def test_review_fixes_refresh_failure_backoff_and_thread_fail(monkeypatch):
    now = _ts("2026-03-10 12:00:00")
    rc._LAST_FAIL["ts"] = now
    r = rc.maybe_refresh(now=now + 60)
    assert r["ran"] is False and r["reason"] == "failed_backoff"

    calls = []
    monkeypatch.setattr(rc.db, "add_job", lambda *a, **k: 77)
    monkeypatch.setattr(rc.db, "update_job",
                        lambda jid, status, msg, detail=None, guard=None:
                        calls.append((jid, status, msg)))

    class _BadThread:
        def __init__(self, *a, **k):
            pass

        def start(self):
            raise RuntimeError("cannot start thread")

    monkeypatch.setattr(rc.threading, "Thread", _BadThread)
    jid = rc.start_refresh_job(source="manual")
    assert jid == 77
    assert any(c[1] == "fail" and "启动失败" in c[2] for c in calls)
    assert rc.refresh_running()[0] is False


def _daily_eps(start, count):
    d0 = datetime.date.fromisoformat(start)
    return [{"episode_number": i + 1, "name": "第%d集" % (i + 1),
             "air_date": (d0 + datetime.timedelta(days=i)).isoformat()}
            for i in range(count)]


def test_build_report_season_map_split_and_locked_with_real_describe(monkeypatch):
    now = _ts("2026-03-10 12:00:00")
    raw_eps = _daily_eps("2026-01-01", 38)
    detail = {"id": 500, "media_type": "tv", "title": "分季剧", "poster": "",
              "seasons": [{"season_number": 1, "name": "S1", "air_date": "2025-12-01",
                           "episode_count": 38}]}
    calls = []

    def fake_eps(tv_id, sn):
        calls.append(int(sn))
        return list(raw_eps) if int(sn) == 1 else None

    monkeypatch.setattr(tmdb, "details", lambda title, media_type="tv", tmdb_id=0: detail)
    monkeypatch.setattr(tmdb, "season_episodes", fake_eps)
    labels = (["S01E%02d" % i for i in range(1, 29)]
              + ["S02E%02d" % i for i in range(1, 11)])
    monkeypatch.setattr(rc.substat, "describe",
                        lambda sub: substat._describe(sub, existing_labels=labels, force=True))
    sub = {"id": 1, "name": "分季剧", "category": "日番", "media_type": "tv",
           "enabled": 1, "archived": 0, "season": 0, "tmdb_id": 500,
           "season_map": "1:28,2:10"}
    rep = rc.build_report(subs=[sub], now=now)
    row = rep["subs"]["1"]
    assert row["error"] == "" and row["scan_error"] is False
    assert row["missing_now"] == 0 and row["missing_total"] == 0
    assert row["episode_count"] == 38
    assert rep["missing"] == []
    # 有效 S2 由原始 S1 拆分而来，不请求不存在的原始 S2
    assert calls == [1]

    # 锁定第 2 季：库内只有 S1，S2 的 10 集应按原始 S1 第 29-38 集给出日期
    calls.clear()
    labels2 = ["S01E%02d" % i for i in range(1, 29)]
    monkeypatch.setattr(rc.substat, "describe",
                        lambda sub: substat._describe(sub, existing_labels=labels2, force=True))
    sub2 = dict(sub, season=2)
    rep2 = rc.build_report(subs=[sub2], now=now)
    row2 = rep2["subs"]["1"]
    assert row2["error"] == ""
    assert row2["missing_now"] == 10 and row2["episode_count"] == 10
    miss = {x["label"]: x for x in rep2["missing"]}
    assert set(miss) == {"S02E%02d" % i for i in range(1, 11)}
    assert miss["S02E01"]["air_date"] == raw_eps[28]["air_date"]
    assert miss["S02E10"]["air_date"] == raw_eps[37]["air_date"]
    assert calls == [1]


def test_build_report_override_seasons_map_raw_stream(monkeypatch):
    now = _ts("2026-03-10 12:00:00")
    ov = tmdb._season_override("地狱乐")
    assert ov and len(ov) == 2
    raw_eps = _daily_eps("2026-01-01", 25)
    detail = {"id": 777, "media_type": "tv", "title": "地狱乐", "poster": "",
              "seasons": ov}
    calls = []

    def fake_eps(tv_id, sn):
        calls.append(int(sn))
        return list(raw_eps) if int(sn) == 1 else None

    monkeypatch.setattr(tmdb, "details", lambda title, media_type="tv", tmdb_id=0: detail)
    monkeypatch.setattr(tmdb, "season_episodes", fake_eps)
    labels = ["S01E%02d" % i for i in range(1, 14)]  # S2 库内全缺
    monkeypatch.setattr(rc.substat, "describe",
                        lambda sub: substat._describe(sub, existing_labels=labels, force=True))
    sub = {"id": 1, "name": "地狱乐", "category": "日番", "media_type": "tv",
           "enabled": 1, "archived": 0, "season": 0, "tmdb_id": 777,
           "season_map": ""}
    rep = rc.build_report(subs=[sub], now=now)
    row = rep["subs"]["1"]
    assert row["error"] == ""
    miss = {x["label"]: x for x in rep["missing"]}
    assert set(miss) == {"S02E%02d" % i for i in range(1, 13)}
    assert miss["S02E01"]["air_date"] == raw_eps[13]["air_date"]
    assert miss["S02E12"]["air_date"] == raw_eps[24]["air_date"]
    assert row["missing_now"] == 12
    assert 2 in calls and 1 in calls


def test_build_report_respects_capped_expected_and_keeps_contiguous_upcoming(monkeypatch):
    now = _ts("2026-03-10 12:00:00")
    sub = {"id": 1, "name": "连播剧", "category": "日番", "media_type": "tv",
           "enabled": 1, "archived": 0, "season": 0, "tmdb_id": 600,
           "season_map": ""}
    labels = ["S01E%02d" % i for i in range(1, 6)]

    def run(detail, eps, lab=None):
        monkeypatch.setattr(tmdb, "details", lambda title, media_type="tv", tmdb_id=0: detail)
        monkeypatch.setattr(tmdb, "season_episodes",
                            lambda tv_id, sn: list(eps) if int(sn) == 1 else None)
        use_labels = labels if lab is None else lab
        monkeypatch.setattr(rc.substat, "describe",
                            lambda sub: substat._describe(sub, existing_labels=use_labels, force=True))
        return rc.build_report(subs=[sub], now=now)

    # 场景 1：E1-E5 已播，E6-E9 未定档占位，E10 标了过去的日期但不在应集内
    detail = {"id": 600, "media_type": "tv", "title": "连播剧", "poster": "",
              "seasons": [{"season_number": 1, "name": "S1", "air_date": "2026-03-01",
                           "episode_count": 5, "_season_total": 12}]}
    eps = _daily_eps("2026-03-01", 5) + [
        {"episode_number": n, "name": "占位", "air_date": ""} for n in range(6, 10)
    ] + [{"episode_number": 10, "name": "穿越集", "air_date": "2026-03-06"}]
    rep = run(detail, eps)
    row = rep["subs"]["1"]
    assert row["error"] == ""
    assert row["missing_now"] == 0 and row["episode_count"] == 5
    assert row["sched"] == [] and rep["missing"] == []

    # 场景 2：E6-E8 紧接已播集且定档未来 → 纳入日历与调度
    detail2 = dict(detail, seasons=[dict(detail["seasons"][0], episode_count=5,
                                         _season_total=8)])
    eps2 = _daily_eps("2026-03-01", 5) + _daily_eps("2026-03-15", 3)
    for i, e in enumerate(eps2[5:]):
        e["episode_number"] = 6 + i
    rep2 = run(detail2, eps2)
    row2 = rep2["subs"]["1"]
    assert row2["error"] == "" and row2["missing_now"] == 0
    assert [x["ep"] for x in row2["sched"]] == [6, 7, 8]
    assert row2["episode_count"] == 8
    assert rep2["summary"]["next_air"]["label"] == "S01E06"

    # 场景 3：高编号特番 E100 未来集不参与连续续排
    detail3 = dict(detail, seasons=[dict(detail["seasons"][0], episode_count=12,
                                         _season_total=101)])
    labels12 = ["S01E%02d" % i for i in range(1, 13)]
    eps3 = _daily_eps("2026-03-01", 12) + [
        {"episode_number": 100, "name": "特番", "air_date": "2026-04-01"}]
    rep3 = run(detail3, eps3, lab=labels12)
    row3 = rep3["subs"]["1"]
    assert row3["error"] == "" and row3["missing_now"] == 0
    assert row3["episode_count"] == 12 and row3["sched"] == []


def test_summary_week_uses_seven_day_horizon_when_calendar_days_small(monkeypatch):
    rc.save_settings({"calendar_days": 3})
    now = _ts("2026-03-10 00:00:00")
    detail = {"id": 610, "media_type": "tv", "title": "日更剧", "poster": "",
              "seasons": [{"season_number": 1, "air_date": "2026-03-01",
                           "episode_count": 5}]}
    eps = _daily_eps("2026-03-10", 5)
    monkeypatch.setattr(tmdb, "details", lambda title, media_type="tv", tmdb_id=0: detail)
    monkeypatch.setattr(tmdb, "season_episodes", lambda tv_id, sn: list(eps))
    monkeypatch.setattr(rc.substat, "describe", lambda sub: {
        "completion": {"scan_error": False, "strm_ok": True},
        "seasons": [{"season_number": 1, "episodes": [
            {"episode_number": i, "existing": False} for i in range(1, 6)]}],
    })
    sub = {"id": 1, "name": "日更剧", "category": "日番", "media_type": "tv",
           "enabled": 1, "archived": 0, "season": 0, "tmdb_id": 610,
           "season_map": ""}
    rep = rc.build_report(subs=[sub], now=now)
    assert len(rep["days"]) == 3
    assert rep["summary"]["week"] == 5
    assert rep["summary"]["today"] == 1
    assert rep["summary"]["missing"] == 0


def test_strm_ok_false_disables_hibernate_and_is_recorded(monkeypatch):
    now = _ts("2026-03-10 00:00:00")
    wake = _ts("2026-03-12 00:00:00") + 12 * 3600
    sub = _sched_sub(now - 3600, last_status="uptodate")
    row = {"sid": 1, "fp": rc._sub_fp(sub), "episode_count": 2, "scan_error": False,
           "error": "", "missing_total": 0, "strm_ok": False,
           "sched": [{"sn": 1, "ep": 1, "air_ts": int(wake)}]}
    _put_report(now, {"1": row})
    assert rc.sched_override(sub, now) is None
    _put_report(now, {"1": dict(row, strm_ok=True)})
    due, why = rc.sched_override(sub, now)
    assert due is False and why == "停更休眠"

    detail = {"id": 620, "media_type": "tv", "title": "无 strm 剧", "poster": "",
              "seasons": [{"season_number": 1, "air_date": "2026-03-01",
                           "episode_count": 2}]}
    eps = _daily_eps("2026-03-01", 2)
    monkeypatch.setattr(tmdb, "details", lambda title, media_type="tv", tmdb_id=0: detail)
    monkeypatch.setattr(tmdb, "season_episodes", lambda tv_id, sn: list(eps))
    monkeypatch.setattr(rc.substat, "describe", lambda sub: {
        "completion": {"scan_error": False, "strm_ok": False},
        "seasons": [{"season_number": 1, "episodes": [
            {"episode_number": 1, "existing": True},
            {"episode_number": 2, "existing": True}]}],
    })
    sub2 = {"id": 2, "name": "无 strm 剧", "category": "日番", "media_type": "tv",
            "enabled": 1, "archived": 0, "season": 0, "tmdb_id": 620,
            "season_map": ""}
    rep = rc.build_report(subs=[sub2], now=now)
    assert rep["subs"]["2"]["strm_ok"] is False


def test_api_routes_get_settings_refresh(monkeypatch):
    r = _call("/api/calendar", "GET")
    assert r.code == 200 and r.obj["ok"] is True
    assert r.obj["settings"]["air_delay_hours"] == 12
    assert r.obj["report"] is None

    r = _call("/api/calendar/settings", "POST", {"air_poll_minutes": 45, "enabled": False})
    assert r.code == 200 and r.obj["settings"]["air_poll_minutes"] == 45
    assert r.obj["settings"]["enabled"] is False

    r = _call("/api/calendar/settings", "POST", {"calendar_days": 99})
    assert r.code == 400 and "calendar_days" in r.obj["error"]

    monkeypatch.setattr(rc, "start_refresh_job", lambda source="manual": 42)
    monkeypatch.setattr(rc, "refresh_running", lambda: (True, 42))
    r = _call("/api/calendar/refresh", "POST", {})
    assert r.code == 200 and r.obj["running"] is True and r.obj["job"] == 42
