"""task-10 ①：api/subs.py handle() 路由表回归。

验证：把 592 行 if-elif 机械提取为有序 _ROUTES 后，各路由仍按
(method, path) 命中并返回与原实现一致的 (code, body) 形状；
未知路径 / method 不匹配仍返回 False（交由 app.py 顶层 404）。

外部依赖（网络/重计算）在用例内 monkeypatch；DB 走 conftest 的临时库。
"""
import time

import pytest


class _H:
    def __init__(self):
        self.code = None
        self.obj = None

    def _json(self, code, obj):
        self.code = code
        self.obj = obj


def _fake_subs(n=3):
    return [{"id": 1000 + i, "name": "订阅%d" % i, "keyword": "k", "category": "日番",
             "quality": "1080p", "media_type": "tv", "season": 1, "tmdb_id": 0,
             "enabled": 1, "archived": 0, "last_status": "idle"}
            for i in range(n)]


@pytest.fixture()
def env(fresh_db, monkeypatch):
    from api import subs as subsapi
    # 默认把"外部重计算/网络"全部打桩，避免任何真实请求。
    monkeypatch.setattr(subsapi.transfer, "get_progress", lambda *a, **k: {"cur": 1})
    monkeypatch.setattr(subsapi.tmdb, "poster_url", lambda *a, **k: "http://p/x.jpg")
    monkeypatch.setattr(subsapi.tmdb, "guess_category", lambda *a, **k: "日番")
    monkeypatch.setattr(subsapi.tmdb, "discover", lambda *a, **k: {"results": [], "page": 1, "total_pages": 0})
    return subsapi


def _call(env, path, method, q=None, body=None):
    h = _H()
    ret = env.handle(h, path, method, q or {}, body or {})
    return ret, h


# ── 1. 未知路径 / method 不匹配：一律 False（顶层 404 兜底）──────────────
def test_unknown_path_returns_false(env):
    ret, _h = _call(env, "/api/pan/does-not-exist", "GET")
    assert ret is False


def test_method_mismatch_returns_false(env):
    # /api/pan/progress 只允许 GET；用 POST 应无路由命中
    ret, _h = _call(env, "/api/pan/progress", "POST")
    assert ret is False


# ── 2. GET /api/pan/progress（带/不带 id）──────────────────────────────
def test_progress(env):
    ret, h = _call(env, "/api/pan/progress", "GET")
    assert ret is True and h.code == 200
    assert "progress" in h.obj and "now" in h.obj
    ret, h = _call(env, "/api/pan/progress", "GET", q={"id": ["1000"]})
    assert ret is True and h.code == 200


# ── 3. 通知中心：GET /api/notifications + POST /api/notifications/read ──
def test_notifications(env, monkeypatch):
    monkeypatch.setattr(env, "_notif_read_set", lambda: set())
    monkeypatch.setattr(env, "_derived_notifs", lambda *a, **k: [])
    monkeypatch.setattr(env.db, "list_notifs", lambda *a, **k: [])
    monkeypatch.setattr(env.db, "notif_unread", lambda: 0)
    monkeypatch.setattr(env.db, "now", lambda: "2026-01-01T00:00:00")
    ret, h = _call(env, "/api/notifications", "GET", q={"limit": ["10"]})
    assert ret is True and h.code == 200
    assert h.obj["items"] == [] and h.obj["count"] == 0


def test_notif_read_derived(env, monkeypatch):
    monkeypatch.setattr(env, "_mark_derived_read", lambda key: None)
    ret, h = _call(env, "/api/notifications/read", "POST", body={"id": "j7"})
    assert ret is True and h.code == 200
    assert h.obj == {"ok": True, "id": "j7"}


# ── 4. posters / summary / list ────────────────────────────────────────
def test_posters(env, monkeypatch):
    monkeypatch.setattr(env.db, "list_pan_subs", lambda *a, **k: _fake_subs(2))
    ret, h = _call(env, "/api/pan/subscriptions/posters", "GET")
    assert ret is True and h.code == 200
    assert len(h.obj["posters"]) == 2


def test_summary(env, monkeypatch):
    monkeypatch.setattr(env.db, "list_pan_subs", lambda *a, **k: _fake_subs(2))
    monkeypatch.setattr(env.db, "list_jobs", lambda *a, **k: [])
    monkeypatch.setattr(env.db, "now", lambda: "t")
    ret, h = _call(env, "/api/pan/subscriptions/summary", "GET")
    assert ret is True and h.code == 200
    assert h.obj["total"] == 2 and h.obj["enabled"] == 2


def test_sub_list(env, monkeypatch):
    monkeypatch.setattr(env.db, "list_pan_subs", lambda *a, **k: _fake_subs(1))
    ret, h = _call(env, "/api/pan/subscriptions", "GET")
    assert ret is True and h.code == 200
    assert isinstance(h.obj, list) and h.obj[0]["id"] == 1000


# ── 5. 订阅 CRUD ───────────────────────────────────────────────────────
def test_create_disabled(env, monkeypatch):
    # v2.57.0：订阅统一由 MoviePilot 管理，创建接口 403 且不写库。
    called = []
    monkeypatch.setattr(env.db, "add_pan_sub", lambda *a, **k: called.append(1) or 42)
    ret, h = _call(env, "/api/pan/subscriptions", "POST",
                   body={"name": "n", "keyword": "k"})
    assert ret is True and h.code == 403 and h.obj["ok"] is False
    assert "MoviePilot" in h.obj["error"]
    assert called == []


def test_create_filter_expr_still_disabled(env):
    ret, h = _call(env, "/api/pan/subscriptions", "POST",
                   body={"name": "n", "keyword": "k", "filter_expr": "x &&"})
    assert ret is True and h.code == 403 and "MoviePilot" in h.obj["error"]


def test_update_filter_expr_400(env, monkeypatch):
    monkeypatch.setattr(env.rulesets, "validate", lambda e: (False, "bad"))
    ret, h = _call(env, "/api/pan/subscriptions/1000", "PUT",
                   body={"filter_expr": "x &&"})
    assert ret is True and h.code == 400


def test_update_mp_managed_fields_403(env):
    for field, val in (("name", "x"), ("enabled", 1), ("archived", 1),
                       ("tmdb_id", 1), ("season", 2), ("media_type", "movie")):
        ret, h = _call(env, "/api/pan/subscriptions/1000", "POST", body={field: val})
        assert ret is True and h.code == 403 and h.obj["ok"] is False
        assert "MoviePilot" in h.obj["error"]


def test_update_local_transfer_fields_ok(env, monkeypatch):
    seen = {}
    monkeypatch.setattr(env.db, "get_pan_sub", lambda sid: {"id": sid, "media_type": "tv"})
    monkeypatch.setattr(env.db, "update_pan_sub", lambda sid, **kw: seen.update({"sid": sid, **kw}))
    ret, h = _call(env, "/api/pan/subscriptions/1000", "POST",
                   body={"keyword": "kw2", "category": "日番", "interval_hours": 6})
    assert ret is True and h.code == 200 and h.obj["ok"] is True
    assert seen == {"sid": 1000, "keyword": "kw2", "category": "日番", "interval_hours": 6}


def test_delete_disabled(env, monkeypatch):
    called = []
    monkeypatch.setattr(env.db, "del_pan_sub", lambda sid: called.append(sid))
    ret, h = _call(env, "/api/pan/subscriptions/123", "DELETE")
    assert ret is True and h.code == 403 and h.obj["ok"] is False
    assert "MoviePilot" in h.obj["error"] and called == []


# ── 6. 运行 / 预演 ─────────────────────────────────────────────────────
def test_run_started(env, monkeypatch):
    # A-07/D-02：单订阅 run 改为预建 job + 投递，返回 job_id。
    monkeypatch.setattr(env.db, "get_pan_sub", lambda sid: {"id": sid, "name": "n"})
    monkeypatch.setattr(env.transfer, "claim_active", lambda sid: True)
    monkeypatch.setattr(env, "_reserve_slots", lambda n: 1)
    monkeypatch.setattr(env.db, "add_job", lambda *a, **k: 42)
    monkeypatch.setattr(env, "_submit_prepared", lambda fn, sid: True)
    ret, h = _call(env, "/api/pan/subscriptions/1000/run", "POST")
    assert ret is True and h.code == 200
    assert h.obj["ok"] is True and h.obj["started"] is True
    assert h.obj["job"] == 42 and h.obj["job_id"] == 42


def test_run_dup(env, monkeypatch):
    monkeypatch.setattr(env.db, "get_pan_sub", lambda sid: {"id": sid, "name": "n"})
    monkeypatch.setattr(env.transfer, "claim_active", lambda sid: False)
    ret, h = _call(env, "/api/pan/subscriptions/1000/run", "POST")
    assert ret is True and h.code == 200
    assert h.obj["ok"] is False and h.obj["running"] is True


def test_plan(env, monkeypatch):
    monkeypatch.setattr(env.db, "get_pan_sub", lambda sid: {"id": sid, "name": "n"})
    monkeypatch.setattr(env.transfer, "_plan", lambda *a, **k: {"ok": True, "missing_count": 1})
    monkeypatch.setattr(env.substat, "describe", lambda *a, **k: {"completion": {}})
    ret, h = _call(env, "/api/pan/subscriptions/1000/plan", "GET")
    assert ret is True and h.code == 200
    assert h.obj["ok"] is True


def test_plan_notfound(env, monkeypatch):
    monkeypatch.setattr(env.db, "get_pan_sub", lambda sid: None)
    ret, h = _call(env, "/api/pan/subscriptions/999/plan", "GET")
    assert ret is True and h.code == 404


# ── 7. transfer / 预览 / 分享 ─────────────────────────────────────────
def test_transfer(env, monkeypatch):
    monkeypatch.setattr(env, "_submit_run", lambda *a, **k: True)
    ret, h = _call(env, "/api/pan/transfer", "POST", body={"shareCode": "abc"})
    assert ret is True and h.code == 200 and h.obj["ok"] is True


def test_ep_preview(env, monkeypatch):
    monkeypatch.setattr(env.normalize, "_normalize_episodes",
                        lambda sub, p, apply=False: ({"desc": 1}, []))
    ret, h = _call(env, "/api/pan/ep_preview", "GET", q={"path": ["/x"]})
    assert ret is True and h.code == 200 and "desc" in h.obj


def test_guess_category(env):
    ret, h = _call(env, "/api/pan/guess_category", "GET", q={"name": ["某番"]})
    assert ret is True and h.code == 200 and h.obj["category"] == "日番"


def test_guess_category_forwards_media(env, monkeypatch):
    seen = {}

    def fake(name, media_type="", tmdb_id=0):
        seen.update({"name": name, "media_type": media_type, "tmdb_id": tmdb_id})
        return "动画电影"

    monkeypatch.setattr(env.tmdb, "guess_category", fake)
    ret, h = _call(env, "/api/pan/guess_category", "GET",
                   q={"name": ["某电影"], "media_type": ["movie"], "tmdb_id": ["42"]})
    assert ret is True and h.code == 200 and h.obj["category"] == "动画电影"
    assert seen == {"name": "某电影", "media_type": "movie", "tmdb_id": 42}


def test_share_parse(env, monkeypatch):
    monkeypatch.setattr(env.pan, "parse_share",
                        lambda u, p: {"shareCode": "abc", "receiveCode": ""})
    ret, h = _call(env, "/api/pan/share/parse", "POST",
                   body={"url": "https://x"})
    assert ret is True and h.code == 200 and h.obj["ok"] is True


def test_share_list(env, monkeypatch):
    monkeypatch.setattr(env.pan123, "preview_share",
                        lambda sc, rc, depth=3: {"success": True, "tree": []})
    ret, h = _call(env, "/api/pan/share/list", "GET", q={"shareCode": ["abc"]})
    assert ret is True and h.code == 200


# ── 8. 批量端点 ───────────────────────────────────────────────────────
def test_batch_plan_and_status(env, monkeypatch):
    monkeypatch.setattr(env.db, "list_pan_subs", lambda *a, **k: _fake_subs(2))
    monkeypatch.setattr(env.transfer, "_plan",
                        lambda *a, **k: {"ok": True, "missing_count": 0,
                                         "no_reuse": False, "no_episode": False, "msg": "x"})
    ret, h = _call(env, "/api/pan/subscriptions/batch/plan", "POST",
                   body={"ids": [1000, 1001]})
    assert ret is True and h.code == 200
    assert h.obj["status"] == "running" and h.obj["job"]
    job = h.obj["job"]
    t0 = time.time()
    while time.time() - t0 < 8:
        ret, h2 = _call(env, "/api/pan/subscriptions/batch/plan/status", "GET",
                        q={"job": [job]})
        assert ret is True and h2.code == 200
        if h2.obj["status"] == "done":
            break
        time.sleep(0.02)
    assert h2.obj["status"] == "done" and h2.obj["done"] == 2


def test_batch_plan_status_404(env):
    ret, h = _call(env, "/api/pan/subscriptions/batch/plan/status", "GET",
                   q={"job": ["nope"]})
    assert ret is True and h.code == 404 and h.obj["error"] == "job not found"


def test_batch_plan_cancel_404(env):
    ret, h = _call(env, "/api/pan/subscriptions/batch/plan/cancel", "POST",
                   body={"job": "nope"})
    assert ret is True and h.code == 404


def test_batch_run(env, monkeypatch):
    monkeypatch.setattr(env.db, "list_pan_subs", lambda *a, **k: _fake_subs(2))
    monkeypatch.setattr(env, "_submit_pan", lambda sid, ap: True)
    ret, h = _call(env, "/api/pan/subscriptions/batch/run", "POST")
    assert ret is True and h.code == 200
    assert h.obj["ok"] is True and sorted(h.obj["started"]) == [1000, 1001]


def test_batch_enable_disabled(env, monkeypatch):
    called = []
    monkeypatch.setattr(env.db, "set_pan_subs_enabled", lambda ids, on: called.append((ids, on)))
    ret, h = _call(env, "/api/pan/subscriptions/batch/enable", "POST",
                   body={"ids": [1000, 1001], "enabled": 0})
    assert ret is True and h.code == 403 and h.obj["ok"] is False
    assert "MoviePilot" in h.obj["error"] and called == []


def test_batch_delete_disabled(env, monkeypatch):
    called = []
    monkeypatch.setattr(env.db, "delete_pan_subs", lambda ids: called.append(ids))
    ret, h = _call(env, "/api/pan/subscriptions/batch/delete", "POST",
                   body={"ids": [1000, 1001, 1002]})
    assert ret is True and h.code == 403 and h.obj["ok"] is False
    assert "MoviePilot" in h.obj["error"] and called == []


# ── 9. 停止 ───────────────────────────────────────────────────────────
def test_sub_stop_no_task(env, monkeypatch):
    monkeypatch.setattr(env.transfer, "request_cancel", lambda sid: True)
    monkeypatch.setattr(env.db, "get_pan_sub", lambda sid: {"id": sid, "run_started_at": None})
    monkeypatch.setattr(env.db, "add_job", lambda *a, **k: None)
    monkeypatch.setattr(env, "_is_pending", lambda sid: False)
    ret, h = _call(env, "/api/pan/subscriptions/stop", "POST", body={"id": 5})
    assert ret is True and h.code == 200
    assert h.obj["running"] is False and h.obj["queued"] is False


def test_sub_stop_alias_path(env, monkeypatch):
    # 元组精确匹配：/cancel 与 /stop 同一处理器
    monkeypatch.setattr(env.transfer, "request_cancel", lambda sid: True)
    monkeypatch.setattr(env.db, "get_pan_sub", lambda sid: {"id": sid, "run_started_at": None})
    monkeypatch.setattr(env.db, "add_job", lambda *a, **k: None)
    monkeypatch.setattr(env, "_is_pending", lambda sid: False)
    ret, h = _call(env, "/api/pan/subscriptions/cancel", "POST", body={"id": 6})
    assert ret is True and h.code == 200


def test_transfer_stop(env, monkeypatch):
    monkeypatch.setattr(env.db, "list_jobs",
                        lambda *a, **k: [{"id": 1, "kind": "pan_transfer", "status": "running"}])
    monkeypatch.setattr(env.transfer, "request_cancel_job", lambda j: None)
    ret, h = _call(env, "/api/pan/transfer/stop", "POST")
    assert ret is True and h.code == 200 and h.obj["stopped"] == [1]


# ── 10. 导出 / 导入 ───────────────────────────────────────────────────
def test_export(env, monkeypatch):
    monkeypatch.setattr(env.db, "list_pan_subs", lambda *a, **k: _fake_subs(2))
    ret, h = _call(env, "/api/pan/subscriptions/export", "GET")
    assert ret is True and h.code == 200
    assert h.obj["count"] == 2 and "filter_expr" in h.obj["items"][0]


def test_import_disabled(env):
    ret, h = _call(env, "/api/pan/subscriptions/import", "POST",
                   body={"items": [{"name": "imp1", "keyword": "kw1",
                                    "category": "日番", "filter_expr": "4K"}]})
    assert ret is True and h.code == 403 and h.obj["ok"] is False
    assert "MoviePilot" in h.obj["error"]


def test_import_empty_disabled(env):
    ret, h = _call(env, "/api/pan/subscriptions/import", "POST", body={"items": []})
    assert ret is True and h.code == 403 and h.obj["ok"] is False


# ── 11. detail / cron preview / discover ──────────────────────────────
def test_sub_detail_computing(env, monkeypatch):
    monkeypatch.setattr(env.db, "get_pan_sub", lambda sid: {"id": sid, "name": "n"})
    monkeypatch.setattr(env, "_detail_future", lambda sid, sub: None)
    monkeypatch.setattr(env.db, "list_jobs_by_sid", lambda sid, n: [])
    ret, h = _call(env, "/api/pan/subscriptions/1000/detail", "GET")
    assert ret is True and h.code == 200
    assert h.obj["ok"] is True and h.obj["computing"] is True


def test_cron_preview(env, monkeypatch):
    monkeypatch.setattr(env.schedule, "cron_valid", lambda e: True)
    monkeypatch.setattr(env.schedule, "next_runs", lambda e, c: ["t1", "t2"])
    ret, h = _call(env, "/api/cron/preview", "GET", q={"cron": ["*/5 * * * *"]})
    assert ret is True and h.code == 200
    assert h.obj["valid"] is True and len(h.obj["runs"]) == 2


def test_discover(env):
    ret, h = _call(env, "/api/discover", "GET", q={"kind": ["trending"]})
    assert ret is True and h.code == 200
    assert "results" in h.obj


# ── 12. 路由表结构与规模 ───────────────────────────────────────────────
def test_routes_table_shape(env):
    assert isinstance(env._ROUTES, list)
    assert len(env._ROUTES) >= 20
    for methods, matcher, fn in env._ROUTES:
        assert isinstance(methods, (str, tuple))
        assert callable(fn)
        assert isinstance(matcher, (str, tuple)) or hasattr(matcher, "fullmatch")
    # 覆盖率：至少 15 条不同 path 字面量/正则
    assert len({m if isinstance(m, str) else repr(m) for _me, m, _f in env._ROUTES}) >= 15
