"""v2.25.2：TMDB 失败不缓存 + 3 次重试 + 设置页 TMDB 字段。

背景：出站 HTTPS 间歇 ``SSL_ERROR_SYSCALL``，旧实现把失败的空结果缓存 12h，
一次抖动会毒化后续查询（live ``/api/tmdb/search?q=银魂`` 返回 0 的根因）。

约定：``_get`` 成功返回 dict，失败返回 ``None``；调用方据此区分「查询失败」与
「查询成功但无结果」，失败一律不写缓存。
"""
import pytest

import api.settings as settingsapi
from core import config
from services import tmdb


class _H:
    """最小 handler 桩，只实现 settings api 需要的 _json。"""

    def __init__(self):
        self.code = None
        self.obj = None
        # _LOCAL_ONLY_KEYS（含 TMDB_API_BASE）变更需回环 TCP 直连：按本机来源模拟
        self.client_address = ("127.0.0.1", 12345)

    def _json(self, code, obj):
        self.code = code
        self.obj = obj


class _Resp:
    def __init__(self, code=200, payload=None, bad_json=False):
        self.status_code = code
        self._payload = payload
        self._bad = bad_json

    def json(self):
        if self._bad:
            raise ValueError("Expecting value: line 1 column 1 (char 0)")
        return self._payload


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    """隔离 .env（所有写入落 tmp_path）并清空进程内缓存。"""
    monkeypatch.setenv("SUBHUB_ENV", str(tmp_path / ".env"))
    monkeypatch.setitem(config.ENV, "TMDB_API_KEY", "unit-test-key")
    for cache in (tmdb._SEARCH, tmdb._DETAIL, tmdb._POSTER, tmdb._AIR, tmdb._DISCOVER):
        cache.clear()
    yield


# ────────────────────────── 海报缓存 ──────────────────────────
def test_poster_url_caches_success(monkeypatch):
    """同一订阅重复取海报只打一次 TMDB，并落缓存。"""
    calls = []
    posted = []

    def fake_get(url, params=None, timeout=None):
        calls.append(url)
        return {"id": 42, "poster_path": "/p.jpg"}

    monkeypatch.setattr(tmdb, "_get", fake_get)
    monkeypatch.setattr(tmdb, "_disk_fresh", lambda ck, now: None)
    monkeypatch.setattr(tmdb, "_disk_put", lambda ck, out: posted.append((ck, out)))
    u1 = tmdb.poster_url("缓存测试剧", "tv", 42)
    u2 = tmdb.poster_url("缓存测试剧", "tv", 42)
    assert u1 == u2 == tmdb._IMG + "/p.jpg"
    assert len(calls) == 1
    assert posted and posted[0][1] == u1


def test_poster_url_reuses_details_cache(monkeypatch):
    """details() 已取过海报时，海报接口不再发请求。"""
    calls = []
    monkeypatch.setattr(tmdb, "_get", lambda *a, **k: calls.append(1) or {})
    monkeypatch.setattr(tmdb, "_disk_fresh", lambda ck, now: None)
    tmdb._DETAIL[("tv", "详情缓存剧", 0, tmdb._SCHEMA)] = (
        {"poster": "https://image.tmdb.org/t/p/w500/x.jpg"}, tmdb.time.time())
    assert tmdb.poster_url("详情缓存剧", "tv") == \
        "https://image.tmdb.org/t/p/w500/x.jpg"
    assert calls == []


def test_poster_url_does_not_cache_failure(monkeypatch):
    """TMDB 失败不写 12h 海报缓存，下次仍会重试。"""
    calls = []
    monkeypatch.setattr(tmdb, "_get", lambda *a, **k: calls.append(1) or None)
    monkeypatch.setattr(tmdb, "_disk_fresh", lambda ck, now: None)

    def _no_cache(ck, out):
        raise AssertionError("失败结果不应落缓存")

    monkeypatch.setattr(tmdb, "_disk_put", _no_cache)
    assert tmdb.poster_url("失败测试剧", "tv", 42) == ""
    assert tmdb.poster_url("失败测试剧", "tv", 42) == ""
    assert len(calls) == 2


# ────────────────────────── _get 重试语义 ──────────────────────────
def test_get_retries_then_succeeds(monkeypatch):
    """首次抛 SSL 类异常，第二次 200 → 返回 dict（不再把失败当空结果）。"""
    calls = []

    def fake_get(url, params=None, timeout=None):
        calls.append(timeout)
        if len(calls) == 1:
            raise OSError("SSL_ERROR_SYSCALL")
        return _Resp(200, {"results": [{"id": 1}]})

    monkeypatch.setattr(tmdb.requests, "get", fake_get)
    monkeypatch.setattr(tmdb.time, "sleep", lambda s: None)

    assert tmdb._get("/search/tv", {"query": "银魂"}) == {"results": [{"id": 1}]}
    assert len(calls) == 2
    assert calls[0] == 8, "timeout 应放宽到 8s"


def test_get_returns_none_after_all_failures(monkeypatch):
    """3 次全失败 / 非 200 / JSON 解析失败 → None（不是 {}）。"""
    calls = []

    def boom(*a, **k):
        calls.append(1)
        raise OSError("SSL_ERROR_SYSCALL")

    monkeypatch.setattr(tmdb.requests, "get", boom)
    monkeypatch.setattr(tmdb.time, "sleep", lambda s: None)
    assert tmdb._get("/search/tv", {}) is None
    assert len(calls) == 3, "应尝试 3 次"

    monkeypatch.setattr(tmdb.requests, "get", lambda *a, **k: _Resp(500, {}))
    assert tmdb._get("/search/tv", {}) is None

    monkeypatch.setattr(tmdb.requests, "get", lambda *a, **k: _Resp(200, None, bad_json=True))
    assert tmdb._get("/search/tv", {}) is None


# ────────────────────────── 失败不写缓存 ──────────────────────────
def test_search_candidates_does_not_cache_failure(monkeypatch):
    monkeypatch.setattr(tmdb, "_get", lambda path, params: None)
    assert tmdb.search_candidates("银魂") == []
    assert ("multi", "银魂") not in tmdb._SEARCH, "失败不得写 _SEARCH"

    # 紧接着的成功调用必须能拿到结果（旧实现会被 12h 空缓存挡住）
    monkeypatch.setattr(tmdb, "_get", lambda path, params: {"results": [
        {"id": 42, "media_type": "tv", "name": "银魂", "first_air_date": "2006-04-04"}]})
    rows = tmdb.search_candidates("银魂")
    assert rows and rows[0]["id"] == 42
    assert ("multi", "银魂") in tmdb._SEARCH


def test_search_item_does_not_cache_failure(monkeypatch):
    monkeypatch.setattr(tmdb, "_get", lambda path, params: None)
    assert tmdb._search_item("银魂") is None
    assert ("tv", "银魂") not in tmdb._SEARCH, "失败不得写 _SEARCH"


def test_details_failure_returns_empty_without_caching(monkeypatch):
    monkeypatch.setattr(tmdb, "_disk_fresh", lambda ck, now: None)
    monkeypatch.setattr(tmdb, "_disk_entry", lambda ck: None)
    monkeypatch.setattr(tmdb, "_disk_val", lambda entry: None)
    ck = ("tv", "银魂", 0, tmdb._SCHEMA)

    # 1) 搜索阶段失败：返回 {}，不写 _DETAIL
    monkeypatch.setattr(tmdb, "_search_item", lambda *a, **k: None)
    assert tmdb.details("银魂") == {}
    assert ck not in tmdb._DETAIL

    # 2) 详情阶段失败：同样返回 {}，不写 _DETAIL
    monkeypatch.setattr(tmdb, "_search_item", lambda *a, **k: {"id": 999, "name": "银魂"})
    monkeypatch.setattr(tmdb, "_get", lambda path, params: None)
    assert tmdb.details("银魂") == {}
    assert ck not in tmdb._DETAIL


def test_discover_failure_not_cached(monkeypatch):
    monkeypatch.setattr(tmdb, "_get", lambda path, params: None)
    out = tmdb.discover("trending", 1, "all")
    assert out["results"] == []
    assert out["total_pages"] == 0
    assert out.get("error") == "tmdb unavailable"
    assert ("trending", "all", 1) not in tmdb._DISCOVER, "失败不得写 _DISCOVER"


def test_aired_count_failure_not_cached(monkeypatch):
    monkeypatch.setattr(tmdb, "_get", lambda path, params: None)
    ck = (999, 1, "2026-12-04")
    assert tmdb._aired_count(999, 1, "2026-12-04") is None
    assert ck not in tmdb._AIR, "失败不得写 _AIR"


# ────────────────────────── 设置页 TMDB 字段 ──────────────────────────
def test_tmdb_defaults_declared():
    assert config._DEFAULTS["TMDB_API_KEY"] == ""
    assert config._DEFAULTS["TMDB_API_BASE"] == "https://api.themoviedb.org/3"
    assert settingsapi._ENV_CHECKS.get("TMDB_API_BASE") is settingsapi._chk_http_url


def test_settings_rejects_bad_tmdb_base(monkeypatch, tmp_path):
    monkeypatch.setenv("SUBHUB_ENV", str(tmp_path / ".env"))
    h = _H()
    settingsapi.handle(h, "/api/settings", "POST", {}, {"TMDB_API_BASE": "api.themoviedb.org/3"})
    assert h.obj["ok"] is False
    assert "http://" in h.obj["error"]


def test_settings_saves_http_base_and_masks_key(monkeypatch, tmp_path, fresh_db):
    monkeypatch.setenv("SUBHUB_ENV", str(tmp_path / ".env"))
    for val in ("http://api.themoviedb.org/3", "https://api.themoviedb.org/3"):
        h = _H()
        settingsapi.handle(h, "/api/settings", "POST", {}, {"TMDB_API_BASE": val})
        assert h.obj["ok"] is True, h.obj
        assert val in (tmp_path / ".env").read_text(encoding="utf-8")

    h = _H()
    settingsapi.handle(h, "/api/settings", "POST", {}, {"TMDB_API_KEY": "abcdef123456"})
    assert h.obj["ok"] is True, h.obj

    g = _H()
    settingsapi.handle(g, "/api/settings", "GET", {}, None)
    assert g.obj["TMDB_API_KEY"] == "***", "GET 必须掩码 API Key"
    assert g.obj["TMDB_API_BASE"] == "https://api.themoviedb.org/3"


def test_fp210_aired_count_uses_max_episode_number(monkeypatch):
    """F-P2-10 + R4-A P1-5 合并口径：**真空洞**（E06 在 TMDB 里整集缺失）时，
    _aired_count 返回已播集的 max(episode_number)=12，而非计数 11（否则 E12 被误判多集）。"""
    today = "2026-12-04"
    eps = []
    for n in list(range(1, 6)) + list(range(7, 13)):
        eps.append({"episode_number": n, "air_date": "2020-01-01"})
    # E06 整集缺失（TMDB 没有这条），不是未播占位
    monkeypatch.setattr(tmdb, "_AIR", {})
    monkeypatch.setattr(tmdb, "_get", lambda path, params: {"episodes": eps})
    val = tmdb._aired_count(4242, 1, today)
    assert val == 12


def test_r4a_p15_aired_count_stops_at_unaired_placeholder(monkeypatch):
    """R4-A P1-5：空洞处是**未排期占位集**（有 episode_number、无 air_date）时，
    上界必须收缩到该占位集之前 —— 否则订阅补全会去下载未播的 E06-E09。

    这与 F-P2-10「真空洞取 max 集号」并不冲突：真空洞（TMDB 无此集）取 max，
    占位集（TMDB 有此集但未播）截断。
    """
    today = "2026-12-04"
    eps = [{"episode_number": n, "air_date": "2020-01-01"} for n in range(1, 6)]
    eps += [{"episode_number": n, "air_date": ""} for n in range(6, 10)]   # 未排期占位
    eps.append({"episode_number": 10, "air_date": "2020-01-10"})
    monkeypatch.setattr(tmdb, "_AIR", {})
    monkeypatch.setattr(tmdb, "_get", lambda path, params: {"episodes": eps})
    val = tmdb._aired_count(4243, 1, today)
    assert val == 5


def test_fp210_cap_unaired_no_extra_on_gap(monkeypatch):
    """F-P2-10：空洞季 episode_count 应裁到 12（非 11），避免 E12 被判多集。"""
    today = "2026-12-04"
    eps = [{"episode_number": n, "air_date": "2020-01-01"}
           for n in list(range(1, 6)) + list(range(7, 13))]
    monkeypatch.setattr(tmdb, "_AIR", {})
    monkeypatch.setattr(tmdb, "_get", lambda path, params: {"episodes": eps})
    seasons = [{"season_number": 1, "episode_count": 20}]
    out = tmdb._cap_unaired(seasons, 4242, today, status="Returning Series")
    assert out[0]["episode_count"] == 12
