# -*- coding: utf-8 -*-
"""v2.57.0 MoviePilot 订阅同步回归（不触网）。"""
import json

import pytest
import requests

from api import mp_sync as mp_api
from core import config
from services import mp_sync as mp


class _Resp:
    def __init__(self, status_code=200, payload=None, json_err=False):
        self.status_code = status_code
        self._payload = payload
        self._json_err = json_err

    def json(self):
        if self._json_err:
            raise ValueError("not json")
        return self._payload


class _H:
    def __init__(self):
        self.code = None
        self.obj = None

    def _json(self, code, obj):
        self.code = code
        self.obj = obj


TOKEN = "tok-test-123"


@pytest.fixture(autouse=True)
def _mp_env(monkeypatch, fresh_db):
    monkeypatch.setitem(config.ENV, "MOVIEPILOT_URL", "http://mp.local:3000")
    monkeypatch.setitem(config.ENV, "MOVIEPILOT_API_TOKEN", TOKEN)
    monkeypatch.setitem(config.ENV, "MOVIEPILOT_SYNC_INTERVAL", "300")
    monkeypatch.setattr(mp.tmdb, "guess_category", lambda name, mt="", tid=0: "日番")
    mp.reset_runtime_state()
    yield
    mp.reset_runtime_state()


def _install_mp(monkeypatch, items, media_reply=None):
    calls = []

    def fake_get(url, params=None, timeout=None):
        calls.append({"url": url, "params": dict(params or {}), "timeout": timeout})
        if url.endswith("/api/v1/subscribe/"):
            return _Resp(200, items)
        if "/api/v1/media/" in url:
            if media_reply is not None:
                return _Resp(200, media_reply)
            return _Resp(200, {"success": True, "data": {}})
        return _Resp(404, {"success": False, "message": "not found"})

    monkeypatch.setattr(mp.requests, "get", fake_get)
    return calls


def _item(mid, name, group="电视剧", season=1, source="themoviedb", media_id="100",
          state="R", year="2025", keyword=""):
    return {"id": mid, "name": name, "year": year, "type": group, "season": season,
            "media_source": source, "media_id": media_id, "state": state,
            "keyword": keyword}


def test_sync_creates_matches_preserves_local_config(fresh_db, monkeypatch):
    legacy_id = fresh_db.add_pan_sub(
        "甲剧 (2025)", "自定关键词", "国产剧", "tv", 7,
        rename_regex="^x", rename_repl="y", ep_template="{show}-{episode}",
        cron="0 4 * * *", quality="1080p", max_episodes_per_run=5,
        season=1, tmdb_id=100, filter_expr="4K")
    items = [
        _item(11, "甲剧", season=1, media_id="100", state="R", keyword="mp关键词"),
        _item(12, "新电影", group="电影", season=None, media_id="200", state="S",
              year="2024", keyword="新电影"),
        _item(13, "非TMDB剧 第二季", season=2, source="douban", media_id="730",
              state="P", year="", keyword=""),
    ]
    calls = _install_mp(monkeypatch, items, media_reply={"success": True, "tmdb_id": 300})
    r = mp.sync_now(trigger="test")
    assert r["ok"] is True
    assert r["fetched"] == 3 and r["created"] == 2 and r["updated"] == 1
    assert r["archived"] == 0

    # 请求走 /api/v1/subscribe/，认证仅通过 query apikey
    sub_calls = [c for c in calls if c["url"].endswith("/api/v1/subscribe/")]
    assert len(sub_calls) == 1
    assert sub_calls[0]["params"]["apikey"] == TOKEN
    assert TOKEN not in sub_calls[0]["url"]
    media_calls = [c for c in calls if "/api/v1/media/730" in c["url"]]
    assert len(media_calls) == 1 and media_calls[0]["params"]["media_source"] == "douban"

    old = fresh_db.get_pan_sub(legacy_id)
    assert old["mp_id"] == 11 and old["mp_state"] == "R"
    assert old["name"] == "甲剧" and old["media_type"] == "tv" and old["season"] == 1
    assert old["tmdb_id"] == 100 and old["mp_source"] == "themoviedb"
    assert old["mp_media_id"] == "100" and old["mp_synced_at"]
    # 既有网盘转存配置全部保留
    assert old["keyword"] == "自定关键词" and old["category"] == "国产剧"
    assert old["interval_hours"] == 7 and old["rename_regex"] == "^x"
    assert old["rename_repl"] == "y" and old["ep_template"] == "{show}-{episode}"
    assert old["cron"] == "0 4 * * *" and old["quality"] == "1080p"
    assert old["max_episodes_per_run"] == 5 and old["filter_expr"] == "4K"
    assert int(old["enabled"]) == 1 and int(old["archived"]) == 0

    rows = {x["mp_id"]: x for x in fresh_db.list_pan_subs()}
    movie = rows[12]
    assert movie["media_type"] == "movie" and int(movie["season"]) == 0
    assert int(movie["enabled"]) == 0 and int(movie["archived"]) == 0  # S → 暂停
    assert movie["keyword"] == "新电影" and movie["category"] == "日番"
    ntmdb = rows[13]
    assert ntmdb["tmdb_id"] == 300 and ntmdb["mp_source"] == "douban"
    assert ntmdb["keyword"] == "非TMDB剧"  # 去掉季标记
    assert ntmdb["category"] == "日番" and int(ntmdb["enabled"]) == 1

    st = mp.get_status()
    assert st["configured"] is True and st["last_ok"] is True
    assert st["last_count"] == 3 and st["url"] == "http://mp.local:3000"
    assert TOKEN not in json.dumps(st, ensure_ascii=False)


def test_sync_state_suspend_remove_archive_readd(fresh_db, monkeypatch):
    _install_mp(monkeypatch, [_item(21, "状态剧", media_id="500"), _item(22, "第二部", media_id="501")])
    assert mp.sync_now()["ok"] is True
    rows = {x["mp_id"]: x for x in fresh_db.list_pan_subs()}
    sid1, sid2 = rows[21]["id"], rows[22]["id"]
    assert int(rows[21]["enabled"]) == 1 and int(rows[22]["enabled"]) == 1

    # S → 暂停（不归档）
    _install_mp(monkeypatch, [_item(21, "状态剧", media_id="500", state="S"),
                              _item(22, "第二部", media_id="501")])
    r = mp.sync_now()
    assert r["ok"] is True and r["updated"] == 2 and r["archived"] == 0
    row = fresh_db.get_pan_sub(sid1)
    assert int(row["enabled"]) == 0 and int(row["archived"]) == 0 and row["mp_state"] == "S"

    # MP 移除 id=22 → 本地归档但保留行
    _install_mp(monkeypatch, [_item(21, "状态剧", media_id="500", state="R")])
    r = mp.sync_now()
    assert r["ok"] is True and r["archived"] == 1 and r["updated"] == 2
    r2 = mp.sync_now()
    assert r2["archived"] == 0
    row2 = fresh_db.get_pan_sub(sid2)
    assert int(row2["enabled"]) == 0 and int(row2["archived"]) == 1
    assert row2["mp_state"] == "removed" and row2["mp_id"] == 22
    row1 = fresh_db.get_pan_sub(sid1)
    assert int(row1["enabled"]) == 1 and row1["mp_state"] == "R"
    assert row1["id"] == sid1

    # MP 再次出现 id=22 → 解除归档恢复启用，仍复用原本地 ID
    _install_mp(monkeypatch, [_item(21, "状态剧", media_id="500"),
                              _item(22, "第二部", media_id="501", state="R")])
    r = mp.sync_now()
    assert r["ok"] is True and r["created"] == 0
    row2b = fresh_db.get_pan_sub(sid2)
    assert row2b["id"] == sid2 and int(row2b["archived"]) == 0 and int(row2b["enabled"]) == 1
    assert row2b["mp_state"] == "R"


def test_legacy_rows_not_in_mp_are_archived(fresh_db, monkeypatch):
    active = fresh_db.add_pan_sub("旧启用", "旧启用", "日番", "tv", 3)
    archived = fresh_db.add_pan_sub("旧归档", "旧归档", "日番", "tv", 3, archived=1)
    fresh_db.update_pan_sub(archived, enabled=0)
    _install_mp(monkeypatch, [])
    r = mp.sync_now()
    assert r["ok"] is True and r["archived"] == 1 and r["updated"] == 1
    a = fresh_db.get_pan_sub(active)
    assert int(a["enabled"]) == 0 and int(a["archived"]) == 1 and a["mp_state"] == "removed"
    b = fresh_db.get_pan_sub(archived)
    assert int(b["archived"]) == 1 and b["mp_state"] == ""  # 已归档遗留行不反复写
    r2 = mp.sync_now()
    assert r2["updated"] == 0 and r2["archived"] == 0


def test_sync_failure_never_changes_pan_subs_and_sanitizes(fresh_db, monkeypatch):
    sid = fresh_db.add_pan_sub("本地剧", "本地剧", "日番", "tv", 3)
    before = fresh_db.get_pan_sub(sid)

    def boom(url, params=None, timeout=None):
        raise requests.ConnectionError(
            "failed http://mp.local:3000/api/v1/subscribe/?apikey=" + TOKEN)

    monkeypatch.setattr(mp.requests, "get", boom)
    r = mp.sync_now()
    assert r["ok"] is False
    assert TOKEN not in r["error"] and "http://" not in r["error"]
    after = fresh_db.get_pan_sub(sid)
    assert after == before
    st = mp.get_status()
    assert st["last_ok"] is False and TOKEN not in st["last_error"]

    # 列表条目校验失败（缺 id）也必须在写库前整体失败
    monkeypatch.setattr(mp.requests, "get",
                        lambda *a, **k: _Resp(200, [{"id": 1, "name": "ok"}, {"name": "坏条目"}]))
    r = mp.sync_now()
    assert r["ok"] is False and "id/name" in r["error"]
    assert fresh_db.get_pan_sub(sid) == before
    assert [x["id"] for x in fresh_db.list_pan_subs()] == [sid]

    # HTTP 错误与业务失败消息脱敏
    monkeypatch.setattr(mp.requests, "get", lambda *a, **k: _Resp(401, {"message": "bad"}))
    r = mp.sync_now()
    assert r["ok"] is False and "HTTP 401" in r["error"]

    monkeypatch.setattr(mp.requests, "get", lambda *a, **k: _Resp(200, {
        "success": False, "message": "denied " + TOKEN + " at http://mp.local:3000/x"}))
    r = mp.sync_now()
    assert r["ok"] is False and TOKEN not in r["error"] and "http://" not in r["error"]


def test_non_tmdb_resolution_media_then_search_and_cache(fresh_db, monkeypatch):
    # 1) media 详情直接给出 tmdb_id
    _install_mp(monkeypatch, [], media_reply={"data": {"tmdb_id": 456}})
    item = {"mp_id": 1, "name": "某剧", "year": "2025", "raw_type": "电视剧",
            "media_type": "tv", "season": 1, "media_source": "douban",
            "media_id": "730", "state": "R", "keyword": ""}
    assert mp._resolve_tmdb(item) == 456

    # 2) media 详情无 id → TMDB 搜索，按片名+类型+年份选可靠候选
    _install_mp(monkeypatch, [], media_reply={"data": {"id": "no_tmdb"}})
    rows = [
        {"id": 1, "media_type": "movie", "title": "同名电影", "year": "2025"},
        {"id": 2, "media_type": "tv", "title": "同名电影", "year": "1999"},
        {"id": 3, "media_type": "tv", "title": "同名电影", "year": "2025"},
    ]
    search_calls = []
    monkeypatch.setattr(mp.tmdb, "search_candidates",
                        lambda title, limit=8: search_calls.append(title) or rows)
    item2 = dict(item, mp_id=2, media_id="731", name="同名电影 (2025)", year="2025")
    assert mp._resolve_tmdb(item2) == 3
    assert search_calls == ["同名电影"]
    # 缓存命中不再请求
    assert mp._resolve_tmdb(item2) == 3
    assert search_calls == ["同名电影"]

    # 3) 完全无法解析 → 0，并缓存未命中 1 小时
    monkeypatch.setattr(mp.tmdb, "search_candidates", lambda *a, **k: [])
    item3 = dict(item, mp_id=3, media_id="732", name="查不到")
    assert mp._resolve_tmdb(item3) == 0


def test_matching_season_zero_one_conflict_and_no_steal(fresh_db, monkeypatch):
    # 本地 season=0（历史默认）应匹配 MP season=1
    s0 = fresh_db.add_pan_sub("剧A", "kwA", "日番", "tv", 5, season=0, tmdb_id=111)
    # 名称带季标记的本地行匹配同名同季
    s2 = fresh_db.add_pan_sub("剧B 第2季", "kwB", "日番", "tv", 6, season=2, tmdb_id=222)
    # 同名但 TMDB 冲突的旧行不应被误用
    conflict = fresh_db.add_pan_sub("剧C", "kwC", "日番", "tv", 8, season=1, tmdb_id=999)
    # 重复旧行：同一个 MP 只能占一行，另一行应归档
    dup = fresh_db.add_pan_sub("剧D", "kwD", "日番", "tv", 3, season=1, tmdb_id=444)
    keep = fresh_db.add_pan_sub("剧D", "kwD", "日番", "tv", 4, season=1, tmdb_id=444)
    fresh_db.update_pan_sub(keep, enabled=1)
    items = [
        _item(31, "剧A", season=1, media_id="111"),
        _item(32, "剧B", season=2, media_id="222"),
        _item(33, "剧C", season=1, media_id=333),
        _item(34, "剧D", season=1, media_id="444"),
    ]
    _install_mp(monkeypatch, items)
    r = mp.sync_now()
    assert r["ok"] is True and r["created"] == 1  # 剧C 新建
    assert fresh_db.get_pan_sub(s0)["mp_id"] == 31 and fresh_db.get_pan_sub(s0)["interval_hours"] == 5
    assert fresh_db.get_pan_sub(s2)["mp_id"] == 32 and fresh_db.get_pan_sub(s2)["interval_hours"] == 6
    rowc = fresh_db.get_pan_sub(conflict)
    assert rowc["mp_id"] == 0 and int(rowc["archived"]) == 1  # 旧冲突行归档
    new_c = [x for x in fresh_db.list_pan_subs() if x["mp_id"] == 33]
    assert len(new_c) == 1 and new_c[0]["tmdb_id"] == 333
    # 重复旧行只保留一条活跃
    rows = fresh_db.list_pan_subs()
    d_rows = [x for x in rows if "剧D" in x["name"]]
    assert len(d_rows) == 2
    assert sum(1 for x in d_rows if int(x["mp_id"]) == 34) == 1
    assert sum(1 for x in d_rows if int(x["archived"]) == 1) == 1


def test_api_status_and_sync_endpoints(monkeypatch):
    h = _H()
    monkeypatch.setitem(config.ENV, "MOVIEPILOT_URL", "")
    monkeypatch.setitem(config.ENV, "MOVIEPILOT_API_TOKEN", "")
    assert mp_api.handle(h, "/api/mp/status", "GET", {}, {}) is True
    assert h.code == 200 and h.obj["ok"] is True and h.obj["configured"] is False

    h = _H()
    assert mp_api.handle(h, "/api/mp/sync", "POST", {}, {}) is True
    assert h.code == 400 and h.obj["ok"] is False

    monkeypatch.setitem(config.ENV, "MOVIEPILOT_URL", "http://mp.local:3000")
    monkeypatch.setitem(config.ENV, "MOVIEPILOT_API_TOKEN", TOKEN)
    h = _H()
    monkeypatch.setattr(mp_api.mp_sync, "sync_now",
                        lambda trigger="manual", wait=60: {"ok": True, "fetched": 2,
                                                           "created": 1, "updated": 1,
                                                           "archived": 0, "skipped": 0})
    assert mp_api.handle(h, "/api/mp/sync", "POST", {}, {}) is True
    assert h.code == 200 and h.obj["ok"] is True and h.obj["created"] == 1

    h = _H()
    assert mp_api.handle(h, "/api/pan/subscriptions/sync", "POST", {}, {}) is True
    assert h.code == 200

    monkeypatch.setattr(mp_api.mp_sync, "sync_now",
                        lambda trigger="manual", wait=60: {"ok": False, "busy": True,
                                                           "error": "同步进行中"})
    h = _H()
    mp_api.handle(h, "/api/mp/sync", "POST", {}, {})
    assert h.code == 409

    monkeypatch.setattr(mp_api.mp_sync, "sync_now",
                        lambda trigger="manual", wait=60: {"ok": False, "error": "连接失败"})
    h = _H()
    mp_api.handle(h, "/api/mp/sync", "POST", {}, {})
    assert h.code == 502 and "连接失败" in h.obj["error"]


def test_scheduler_maybe_run_throttle(fresh_db, monkeypatch):
    ran = []

    def fake_locked(trigger="manual", now_ts=None):
        ran.append((trigger, now_ts))
        return {"ok": True, "fetched": 0, "created": 0, "updated": 0, "archived": 0}

    monkeypatch.setattr(mp, "_run_locked", fake_locked)
    assert mp.maybe_run_scheduled(now=1000) is True
    assert mp.maybe_run_scheduled(now=1100) is False
    assert mp.maybe_run_scheduled(now=1301) is True
    assert len(ran) == 2 and all(t == "scheduler" for t, _ in ran)

    mp.reset_runtime_state()
    monkeypatch.setitem(config.ENV, "MOVIEPILOT_SYNC_INTERVAL", "0")
    assert mp.maybe_run_scheduled(now=5000) is False
    monkeypatch.setitem(config.ENV, "MOVIEPILOT_SYNC_INTERVAL", "300")
    monkeypatch.setitem(config.ENV, "MOVIEPILOT_API_TOKEN", "")
    assert mp.maybe_run_scheduled(now=5000) is False


def test_settings_config_validation_and_masking(monkeypatch):
    from api import settings as st
    assert "MOVIEPILOT_URL" in config._DEFAULTS
    assert "MOVIEPILOT_API_TOKEN" in config._DEFAULTS
    assert config._DEFAULTS["MOVIEPILOT_SYNC_INTERVAL"] == "300"
    assert st._chk_http_url_opt("MOVIEPILOT_URL", "") is None
    assert st._chk_http_url_opt("MOVIEPILOT_URL", "http://192.168.1.170:3000") is None
    assert st._chk_http_url_opt("MOVIEPILOT_URL", "ftp://x") is not None
    assert st._chk_mp_token("MOVIEPILOT_API_TOKEN", "") is None
    assert st._chk_mp_token("MOVIEPILOT_API_TOKEN", "abc123") is None
    assert st._chk_mp_token("MOVIEPILOT_API_TOKEN", "has space") is not None
    assert "MOVIEPILOT_URL" in st._LOCAL_ONLY_KEYS
    assert st._ENV_RANGES["MOVIEPILOT_SYNC_INTERVAL"] == (0, 86400)
    assert st._num_ok("0", 0, 86400) and st._num_ok("86400", 0, 86400)
    assert not st._num_ok("86401", 0, 86400)

    monkeypatch.setitem(config.ENV, "MOVIEPILOT_URL", "http://mp.local:3000")
    monkeypatch.setitem(config.ENV, "MOVIEPILOT_API_TOKEN", TOKEN)
    monkeypatch.setitem(config.ENV, "MOVIEPILOT_SYNC_INTERVAL", "300")
    h = _H()
    h.client_address = ("127.0.0.1", 5000)
    assert st.handle(h, "/api/settings", "GET", {}, {}) is True
    assert h.obj["MOVIEPILOT_URL"] == "http://mp.local:3000"
    assert h.obj["MOVIEPILOT_API_TOKEN"] == "***"
    assert TOKEN not in json.dumps(h.obj, ensure_ascii=False)


def test_static_subscription_generation_sources_removed():
    import os
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    def rd(*p):
        return open(os.path.join(root, *p), encoding="utf-8").read()
    subs = rd("api", "subs.py")
    for gone in ("db.add_pan_sub(", "db.del_pan_sub(", "db.delete_pan_subs(",
                 "db.set_pan_subs_enabled("):
        assert gone not in subs, gone
    assert "db.add_pan_sub_once" not in rd("services", "season_renew.py")
    assert "mp_sync.maybe_run_scheduled" in rd("services", "scheduler.py")
