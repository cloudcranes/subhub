"""v2.48.0 上下季自动续订回归测试（不触网）。"""
import time

import pytest

from api import season_renew as sr_api
from services import notify
from services import release_calendar as rc
from services import season_renew as sr
from services import tmdb
from services import transfer


def _ts(s):
    return time.mktime(time.strptime(s, "%Y-%m-%d %H:%M:%S"))


def _season(n, air_date="2025-01-01", count=12, **kw):
    d = {"season_number": n, "air_date": air_date, "episode_count": count}
    d.update(kw)
    return d


def _detail(status="Returning Series", seasons=None, title="甲剧", tid=111):
    return {
        "id": tid,
        "media_type": "tv",
        "title": title,
        "status": status,
        "seasons": seasons if seasons is not None else [_season(1)],
    }


def _sub(**kw):
    s = {
        "id": 1,
        "name": "甲剧",
        "keyword": "甲剧 关键词",
        "category": "日番",
        "media_type": "tv",
        "enabled": 1,
        "archived": 0,
        "season": 1,
        "interval_hours": 4,
        "rename_regex": "x",
        "rename_repl": "y",
        "ep_template": "t",
        "cron": "0 3 * * *",
        "quality": "1080p",
        "max_episodes_per_run": 2,
        "tmdb_id": 111,
        "filter_expr": "f",
        "episode_offset": 1,
        "season_map": "",
    }
    s.update(kw)
    return s


def _insert_sub(db, **kw):
    p = {
        "name": "甲剧", "keyword": "甲剧 关键词", "category": "日番",
        "media_type": "tv", "interval_hours": 4, "rename_regex": "x",
        "rename_repl": "y", "ep_template": "t", "cron": "0 3 * * *",
        "quality": "1080p", "max_episodes_per_run": 2, "season": 1,
        "archived": 0, "tmdb_id": 111, "filter_expr": "f",
        "episode_offset": 1, "season_map": "",
    }
    p.update(kw)
    enabled = p.pop("enabled", None)
    sid = db.add_pan_sub(**p)
    if enabled is not None:
        db.update_pan_sub(sid, enabled=int(enabled))
    return db.get_pan_sub(sid)


@pytest.fixture(autouse=True)
def _isolated_renew(tmp_path, monkeypatch):
    monkeypatch.setattr(sr, "SETTINGS_FILE", str(tmp_path / "renew_settings.json"))
    sr._SET_MEM.update({"path": None, "mtime": None, "data": None})
    yield
    sr._SET_MEM.update({"path": None, "mtime": None, "data": None})


class _H:
    def __init__(self):
        self.code = None
        self.obj = None

    def _json(self, code, obj):
        self.code = code
        self.obj = obj


def _call(path, method="GET", body=None):
    h = _H()
    sr_api.handle(h, path, method, {}, body or {})
    return h


def test_settings_defaults_validation_api_and_persistence():
    st = sr.get_settings()
    assert st == {"enabled": True, "auto_create_next": True,
                  "prevent_early_archive": True}

    st, err = sr.save_settings({"enabled": True, "auto_create_next": False,
                                "prevent_early_archive": False})
    assert err == ""
    assert st["auto_create_next"] is False and st["prevent_early_archive"] is False
    assert sr.get_settings()["auto_create_next"] is False

    _, err = sr.save_settings({"bogus": 1})
    assert err and "bogus" in err
    _, err = sr.save_settings("bad")
    assert err
    # 失败的保存不改动已存设置
    assert sr.get_settings()["prevent_early_archive"] is False

    h = _call("/api/season_renew/settings", "GET")
    assert h.code == 200 and h.obj["ok"] is True
    assert h.obj["settings"]["auto_create_next"] is False

    h = _call("/api/season_renew/settings", "POST", {"enabled": False})
    assert h.code == 200 and h.obj["settings"]["enabled"] is False
    assert sr.get_settings()["enabled"] is False

    h = _call("/api/season_renew/settings", "POST", {"bogus": 1})
    assert h.code == 400 and h.obj["ok"] is False

    # 未知路径不处理
    h = _call("/api/season_renew/nope", "GET")
    assert h.code is None
    assert notify.TASK_TYPES.count("renew") == 1


def test_all_seasons_holds_while_ongoing_or_future_and_archives_when_ended():
    now = _ts("2026-03-10 12:00:00")
    sub = _sub(season=0)
    comp = {"complete": True, "future": 0, "extra": 0}

    d_future = _detail("Returning Series", [_season(1), _season(2, "2026-04-01", 0)])
    r = sr.before_archive(sub, comp, detail=d_future, now=now)
    assert r["allow_archive"] is False and r["reason"] == "future_season"
    assert r["pending_seasons"] == [2]

    d_ongoing = _detail("In Production", [_season(1)])
    r = sr.before_archive(sub, comp, detail=d_ongoing, now=now)
    assert r["allow_archive"] is False and r["reason"] == "ongoing"
    assert r["ongoing"] is True

    d_ended = _detail("Ended", [_season(1)])
    r = sr.before_archive(sub, comp, detail=d_ended, now=now)
    assert r["allow_archive"] is True and r["reason"] == "ended"

    d_unknown = _detail("", [_season(1)])
    r = sr.before_archive(sub, comp, detail=d_unknown, now=now)
    assert r["allow_archive"] is False and r["reason"] == "unknown_status"
    sr.save_settings({"enabled": True})

    d_canceled = _detail("Canceled", [_season(1)])
    r = sr.before_archive(sub, comp, detail=d_canceled, now=now)
    assert r["allow_archive"] is True and r["reason"] == "ended"

    # 关闭防止提前归档后，即使连载中也正常归档
    sr.save_settings({"prevent_early_archive": False})
    r = sr.before_archive(sub, comp, detail=d_ongoing, now=now)
    assert r["allow_archive"] is True


def test_locked_season_creates_next_and_copies_config(fresh_db, monkeypatch):
    db = fresh_db
    src = _insert_sub(db, season=1, tmdb_id=111, season_map="1:12,2:12")
    detail = _detail("Returning Series", [_season(1)])
    sent = []
    monkeypatch.setattr(notify, "send_task", lambda *a, **k: sent.append((a, k)))
    monkeypatch.setattr(tmdb, "poster_url", lambda *a, **k: "poster-url")

    # season_map 补充的 S2 也是有效下一季（即便 TMDB 只有 S1）
    r = sr.before_archive(src, {"complete": True, "future": 0, "extra": 0},
                          detail=detail, now=_ts("2026-03-10 12:00:00"))
    assert r["allow_archive"] is True
    assert r["reason"] == "next_created" and r["created"] is True
    assert r["next_season"] == 2 and r["next_sid"] > 0

    rows = db.list_pan_subs()
    assert len(rows) == 2
    nxt = next(x for x in rows if x["id"] == r["next_sid"])
    assert nxt["season"] == 2 and nxt["archived"] == 0 and nxt["enabled"] == 1
    assert nxt["name"] == src["name"] and nxt["keyword"] == src["keyword"]
    assert nxt["category"] == "日番" and nxt["media_type"] == "tv"
    assert int(nxt["interval_hours"]) == 4
    assert nxt["rename_regex"] == "x" and nxt["rename_repl"] == "y"
    assert nxt["ep_template"] == "t" and nxt["cron"] == "0 3 * * *"
    assert nxt["quality"] == "1080p" and int(nxt["max_episodes_per_run"]) == 2
    assert int(nxt["tmdb_id"]) == 111 and nxt["filter_expr"] == "f"
    assert int(nxt["episode_offset"]) == 0 and nxt["season_map"] == "1:12,2:12"
    assert not nxt.get("last_run")  # S2 有集数/已可运行，保持首次运行优先
    assert [a[0] for a, _k in sent if a and a[0] == "renew"] == ["renew"]
    notifs = db.list_notifs(kind="pan_renew")
    assert len(notifs) == 1 and "已自动续订" in notifs[0]["text"]

    # 再次调用：已存在同季订阅，不重复创建，且允许归档
    r2 = sr.before_archive(src, {"complete": True, "future": 0, "extra": 0},
                           detail=detail, now=_ts("2026-03-10 12:00:00"))
    assert r2["allow_archive"] is True
    assert r2["reason"] == "next_exists" and r2["created"] is False
    assert r2["next_sid"] == nxt["id"]
    assert len(db.list_pan_subs()) == 2


def test_future_season_creation_defers_first_run_and_uses_tmdb_id_from_detail(
        fresh_db, monkeypatch):
    db = fresh_db
    src = _insert_sub(db, season=1, tmdb_id=0, season_map="")
    detail = _detail("Returning Series", [
        _season(1), _season(2, "2026-04-01", 0, _season_total=12, _unaired=12),
    ], tid=555)
    monkeypatch.setattr(notify, "send_task", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(tmdb, "poster_url", lambda *a, **k: "")

    r = sr.before_archive(src, {"complete": True, "future": 0, "extra": 0},
                          detail=detail, now=_ts("2026-03-10 12:00:00"))
    assert r["allow_archive"] is True and r["created"] is True
    nxt = next(x for x in db.list_pan_subs() if x["id"] == r["next_sid"])
    assert int(nxt["tmdb_id"]) == 555
    assert nxt["last_run"]  # 下一季尚未开播：先记为刚运行，避免立即空跑
    assert nxt["next_retry"] == "2026-04-01 00:00:00"


def test_existing_next_or_active_all_seasons_dedupes(fresh_db, monkeypatch):
    db = fresh_db
    src = _insert_sub(db, season=1, tmdb_id=111)
    detail = _detail("Returning Series", [_season(1), _season(2, "2026-04-01", 0)])
    comp = {"complete": True, "future": 0, "extra": 0}
    now = _ts("2026-03-10 12:00:00")
    monkeypatch.setattr(notify, "send_task", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(tmdb, "poster_url", lambda *a, **k: "")

    existing = _insert_sub(db, season=2, tmdb_id=111, enabled=0, archived=1)
    r = sr.before_archive(src, comp, detail=detail, now=now)
    assert r["allow_archive"] is True and r["reason"] == "next_exists"
    assert r["created"] is False and r["next_sid"] == existing["id"]
    assert len(db.list_pan_subs()) == 2
    db.del_pan_sub(existing["id"])

    # 停用/归档的全部季订阅不算覆盖，应创建 S2
    all_off = _insert_sub(db, season=0, tmdb_id=111, enabled=0, archived=1)
    r = sr.before_archive(src, comp, detail=detail, now=now)
    assert r["created"] is True and r["next_status"] == "created"
    s2 = next(x for x in db.list_pan_subs()
              if x["season"] == 2 and x["id"] != existing["id"])
    assert s2["id"] == r["next_sid"]
    assert len(db.list_pan_subs()) == 3

    # 启用中的全部季订阅覆盖下一季
    db.update_pan_sub(all_off["id"], enabled=1, archived=0)
    db.del_pan_sub(s2["id"])
    r = sr.before_archive(src, comp, detail=detail, now=now)
    assert r["allow_archive"] is True and r["reason"] == "all_seasons_covers"
    assert r["created"] is False and r["next_sid"] == all_off["id"]
    assert len(db.list_pan_subs()) == 2


def test_show_match_requires_same_tmdb_id_when_both_known_and_fallback_names():
    assert sr._show_matches({"tmdb_id": 111, "name": "甲"}, {"tmdb_id": 222, "name": "甲"}) is False
    assert sr._show_matches({"tmdb_id": 111, "name": "甲"}, {"tmdb_id": 111, "name": "乙"}) is True
    assert sr._show_matches({"tmdb_id": 0, "name": "甲剧（2024）"},
                            {"tmdb_id": 0, "name": "甲剧", "keyword": ""}) is True
    assert sr._show_matches({"tmdb_id": 0, "name": "甲剧"},
                            {"tmdb_id": 0, "name": "别名", "keyword": ""},
                            detail={"title": "别名"}) is True


def test_placeholder_season_skipped_and_ongoing_hold(fresh_db, monkeypatch):
    db = fresh_db
    src = _insert_sub(db, season=1, tmdb_id=111)
    monkeypatch.setattr(notify, "send_task", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(tmdb, "poster_url", lambda *a, **k: "")
    comp = {"complete": True, "future": 0, "extra": 0}
    now = _ts("2026-03-10 12:00:00")
    # TMDB 空占位季：无日期且 0 集（含 _cap_unaired 裁成 0 集的单集占位）
    placeholder = _detail("Ended", [_season(1), _season(2, "", 0)])
    r = sr.before_archive(src, comp, detail=placeholder, now=now)
    assert r["allow_archive"] is True and r["reason"] == "ended"
    assert r["next_season"] == 0 and len(db.list_pan_subs()) == 1
    placeholder2 = _detail("Ended", [
        _season(1), _season(2, "", 0, _season_total=1, _unaired=1)])
    r = sr.before_archive(src, comp, detail=placeholder2, now=now)
    assert r["allow_archive"] is True and r["next_season"] == 0
    assert len(db.list_pan_subs()) == 1

    # 无后续季但仍在连载：暂缓归档
    r = sr.before_archive(src, comp, detail=_detail("Returning Series", [_season(1)]), now=now)
    assert r["allow_archive"] is False and r["reason"] == "ongoing"
    assert len(db.list_pan_subs()) == 1


def test_auto_create_off_and_create_failure_respect_prevent_flag(fresh_db, monkeypatch):
    db = fresh_db
    src = _insert_sub(db, season=1, tmdb_id=111)
    detail = _detail("Ended", [_season(1), _season(2, "2026-04-01", 0)])
    comp = {"complete": True, "future": 0, "extra": 0}
    now = _ts("2026-03-10 12:00:00")
    monkeypatch.setattr(notify, "send_task", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(tmdb, "poster_url", lambda *a, **k: "")

    sr.save_settings({"auto_create_next": False, "prevent_early_archive": True})
    r = sr.before_archive(src, comp, detail=detail, now=now)
    assert r["allow_archive"] is False and r["reason"] == "next_season_uncovered"
    assert r["next_status"] == "uncovered" and len(db.list_pan_subs()) == 1

    sr.save_settings({"auto_create_next": False, "prevent_early_archive": False})
    r = sr.before_archive(src, comp, detail=detail, now=now)
    assert r["allow_archive"] is True and r["reason"] == "next_season_uncovered"

    # 关闭自动创建但已有下一季订阅：正常交接归档
    existing_s2 = _insert_sub(db, season=2, tmdb_id=111, enabled=0, archived=1)
    sr.save_settings({"auto_create_next": False, "prevent_early_archive": True})
    r = sr.before_archive(src, comp, detail=detail, now=now)
    assert r["allow_archive"] is True and r["reason"] == "next_exists"
    db.del_pan_sub(existing_s2["id"])

    # 自动创建失败：开启防提前归档则暂缓，否则仍归档
    sr.save_settings({"auto_create_next": True, "prevent_early_archive": True})
    orig_once = sr.db.add_pan_sub_once
    monkeypatch.setattr(sr.db, "add_pan_sub_once",
                        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("boom")))
    r = sr.before_archive(src, comp, detail=detail, now=now)
    assert r["allow_archive"] is False and r["reason"] == "renew_failed"
    assert "boom" in r["error"]
    sr.save_settings({"prevent_early_archive": False})
    r = sr.before_archive(src, comp, detail=detail, now=now)
    assert r["allow_archive"] is True and r["reason"] == "renew_failed"
    monkeypatch.setattr(sr.db, "add_pan_sub_once", orig_once)

    # 关闭自动创建时查询已有订阅失败也不吞错，按防提前归档策略处理
    sr.save_settings({"auto_create_next": False, "prevent_early_archive": True})
    monkeypatch.setattr(sr.db, "list_pan_subs",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db down")))
    r = sr.before_archive(src, comp, detail=detail, now=now)
    assert r["allow_archive"] is False and r["reason"] == "renew_failed"
    assert "db down" in r["error"]
    sr.save_settings({"prevent_early_archive": False})
    r = sr.before_archive(src, comp, detail=detail, now=now)
    assert r["allow_archive"] is True and r["reason"] == "renew_failed"


def test_disabled_movie_no_detail_and_incomplete_completion(monkeypatch):
    now = _ts("2026-03-10 12:00:00")
    sub = _sub()
    detail = _detail("Returning Series", [_season(1), _season(2, "2026-04-01", 0)])

    sr.save_settings({"enabled": False})
    r = sr.before_archive(sub, {"complete": True, "future": 0, "extra": 0},
                          detail=detail, now=now)
    assert r["allow_archive"] is True and r["reason"] == "disabled"

    sr.save_settings({"enabled": True})
    r = sr.before_archive(_sub(media_type="movie"), None, detail=detail, now=now)
    assert r["allow_archive"] is True and r["reason"] == "movie"

    r = sr.before_archive(sub, {"complete": False, "future": 1, "extra": 0},
                          detail=detail, now=now)
    assert r["allow_archive"] is False and r["reason"] == "not_complete"

    monkeypatch.setattr(sr.tmdb, "details", lambda *a, **k: {})
    # TMDB 未配置：无法判断后续季，保持原有归档行为
    assert sr._tmdb_configured() is False
    r = sr.before_archive(sub, {"complete": True, "future": 0, "extra": 0},
                          detail={}, now=now)
    assert r["allow_archive"] is True and r["reason"] == "no_detail"
    # TMDB 已配置但无详情：开启防提前归档时暂缓
    monkeypatch.setattr(sr, "_tmdb_configured", lambda: True)
    r = sr.before_archive(sub, {"complete": True, "future": 0, "extra": 0},
                          detail={}, now=now)
    assert r["allow_archive"] is False and r["reason"] == "no_detail"
    sr.save_settings({"prevent_early_archive": False})
    r = sr.before_archive(sub, {"complete": True, "future": 0, "extra": 0},
                          detail={}, now=now)
    assert r["allow_archive"] is True and r["reason"] == "no_detail"


def test_dataless_announced_next_season_is_detected_and_quieted(fresh_db, monkeypatch):
    db = fresh_db
    src = _insert_sub(db, season=1, tmdb_id=111)
    detail = _detail("Returning Series", [
        _season(1),
        _season(2, "", 0, _season_total=12, _unaired=12),
    ])
    monkeypatch.setattr(notify, "send_task", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(tmdb, "poster_url", lambda *a, **k: "")
    r = sr.before_archive(src, {"complete": True, "future": 0, "extra": 0},
                          detail=detail, now=_ts("2026-03-10 12:00:00"))
    assert r["allow_archive"] is True and r["reason"] == "next_created"
    assert r["next_season"] == 2
    nxt = next(x for x in db.list_pan_subs() if x["id"] == r["next_sid"])
    assert nxt["last_run"] and nxt["next_retry"] == "2026-03-11 00:00:00"


def test_next_payload_season_map_and_offset_policy(fresh_db, monkeypatch):
    db = fresh_db
    src = _insert_sub(db, season=1, tmdb_id=111, season_map="1:12",
                      episode_offset=5)
    detail = _detail("Ended", [_season(1), _season(2, "2026-04-01", 0)])
    monkeypatch.setattr(notify, "send_task", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(tmdb, "poster_url", lambda *a, **k: "")
    r = sr.before_archive(src, {"complete": True, "future": 0, "extra": 0},
                          detail=detail, now=_ts("2026-03-10 12:00:00"))
    assert r["created"] is True
    nxt = next(x for x in db.list_pan_subs() if x["id"] == r["next_sid"])
    # 只修正旧季的 season_map 与季内 offset 不盲目复制到下一季
    assert nxt["season_map"] == "" and int(nxt["episode_offset"]) == 0


def test_concurrent_before_archive_creates_only_one_next(fresh_db, monkeypatch):
    import threading
    db = fresh_db
    src = _insert_sub(db, season=1, tmdb_id=111)
    detail = _detail("Returning Series", [_season(1), _season(2, "2026-04-01", 0)])
    monkeypatch.setattr(notify, "send_task", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(tmdb, "poster_url", lambda *a, **k: "")
    barrier = threading.Barrier(2)
    results = []

    def _worker():
        barrier.wait()
        results.append(sr.before_archive(
            src, {"complete": True, "future": 0, "extra": 0},
            detail=detail, now=_ts("2026-03-10 12:00:00")))

    ts = [threading.Thread(target=_worker) for _ in range(2)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert len(results) == 2
    assert all(x["allow_archive"] for x in results)
    assert sum(1 for x in results if x["created"]) == 1
    assert len(db.list_pan_subs()) == 2


def test_effective_seasons_public_alias_and_current_pending_hold():
    sub = _sub(season=2, season_map="2:12,3:12")
    detail = _detail("Ended", [_season(1), _season(2)])
    eff, sm = rc.effective_seasons(sub, detail)
    assert sm == {2: 12, 3: 12}
    assert [int(s["season_number"]) for s in eff] == [1, 2, 3]

    # season_map 覆盖集数后清理 TMDB 裁剪残留的 _unaired，避免卡住防提前归档
    eff2, sm2 = rc.effective_seasons(
        {"season_map": "1:12"},
        _detail("Ended", [_season(1, _unaired=12)]))
    assert sm2 == {1: 12} and eff2[0]["_unaired"] == 0

    # 锁定季本身仍有未播内容（异常数据）：开启防提前归档时暂缓
    detail_cur = _detail("Ended", [_season(1), _season(2, "2026-04-01", 0)])
    sr.save_settings({"auto_create_next": False})
    r = sr.before_archive(_sub(season=2), {"complete": True, "future": 0, "extra": 0},
                          detail=detail_cur, now=_ts("2026-03-10 12:00:00"))
    assert r["allow_archive"] is False and r["reason"] == "current_season_future"


def test_transfer_auto_archive_holds_and_renews(fresh_db, monkeypatch):
    db = fresh_db
    src = _insert_sub(db, season=1, tmdb_id=111)
    comp = {"complete": True, "future": 0, "extra": 0,
            "existing": 12, "expected": 12}
    monkeypatch.setattr(transfer._substat, "describe",
                        lambda sub, force=False: {"completion": dict(comp)})
    monkeypatch.setattr(tmdb, "poster_url", lambda *a, **k: "poster")
    sent = []
    monkeypatch.setattr(notify, "send_task",
                        lambda status, *a, **k: sent.append((status, a, k)))

    # 连载中且无下一季：暂缓归档（并写入下次重试时间以降低空跑频率）
    monkeypatch.setattr(tmdb, "details",
                        lambda title, media_type="tv", tmdb_id=0:
                        _detail("Returning Series", [_season(1)]))
    transfer._auto_archive(src["id"], now=_ts("2026-03-10 12:00:00"))
    row = db.get_pan_sub(src["id"])
    assert int(row["enabled"]) == 1 and int(row["archived"]) == 0
    assert row["next_retry"]
    assert not any(s == "archive" for s, _a, _k in sent)

    # 出现下一季：自动创建 S2 并归档 S1
    monkeypatch.setattr(tmdb, "details",
                        lambda title, media_type="tv", tmdb_id=0:
                        _detail("Returning Series", [
                            _season(1), _season(2, "2026-04-01", 0)]))
    transfer._auto_archive(src["id"], now=_ts("2026-03-10 12:00:00"))
    row = db.get_pan_sub(src["id"])
    assert int(row["enabled"]) == 0 and int(row["archived"]) == 1
    rows = db.list_pan_subs()
    s2 = [x for x in rows if x["id"] != src["id"]]
    assert len(s2) == 1 and s2[0]["season"] == 2 and int(s2[0]["enabled"]) == 1
    statuses = [s for s, _a, _k in sent]
    assert "archive" in statuses and "renew" in statuses
    arc_detail = next(a[1] for s, a, _k in sent if s == "archive")
    assert "已自动创建第 2 季订阅" in arc_detail


def test_transfer_auto_archive_renew_error_policy(fresh_db, monkeypatch):
    db = fresh_db
    src = _insert_sub(db, season=1, tmdb_id=111)
    comp = {"complete": True, "future": 0, "extra": 0,
            "existing": 12, "expected": 12}
    monkeypatch.setattr(transfer._substat, "describe",
                        lambda sub, force=False: {"completion": dict(comp)})
    monkeypatch.setattr(tmdb, "poster_url", lambda *a, **k: "")
    monkeypatch.setattr(notify, "send_task", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(sr, "before_archive",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("hook down")))
    # 防提前归档开启：钩子异常保守暂缓，避免误归档
    transfer._auto_archive(src["id"], now=_ts("2026-03-10 12:00:00"))
    row = db.get_pan_sub(src["id"])
    assert int(row["enabled"]) == 1 and int(row["archived"]) == 0
    assert row["next_retry"]
    # 关闭防提前归档：保持原归档行为
    sr.save_settings({"prevent_early_archive": False})
    transfer._auto_archive(src["id"], now=_ts("2026-03-10 12:00:00"))
    row = db.get_pan_sub(src["id"])
    assert int(row["enabled"]) == 0 and int(row["archived"]) == 1
