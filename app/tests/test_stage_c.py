"""阶段 C：/api/metrics 扩展 + 仪表盘观测。

覆盖点：
  1. item_stats 增加 today（今日入库）字段；
  2. job_stage_counts 按 stage 分组（含空串历史桶）；
  3. review_count 统计 review=1 的 job；
  4. dashboard._items_stats 融合进程内计数与库内总量/今日；
  5. dashboard._jobs_stage / _review_count 容错返回；
  6. /api/metrics 端点包含 items/jobs_stage/review/btnull 段。
"""


def test_item_stats_has_today(fresh_db):
    db = fresh_db
    db.record_item("h1", "剧 - S01E01.mkv", season=1, episode=1)
    st = db.item_stats()
    assert st["total"] == 1 and st["today"] == 1


def test_job_stage_counts(fresh_db):
    db = fresh_db
    a = db.add_job("pan_run", "x", "running", "go")
    b = db.add_job("pan_run", "y", "running", "go")
    db.update_job(a, "done", "ok")
    db.update_job(b, "fail", "bad")
    db.set_job_stage(a, "organizing")  # 显式覆盖为 organizing
    cnt = db.job_stage_counts()
    assert cnt.get("organizing") == 1
    assert cnt.get("failed") == 1


def test_review_count(fresh_db):
    db = fresh_db
    j = db.add_job("pan_run", "x", "running", "go")
    assert db.review_count() == 0
    db.flag_review(j, "命名不确定")
    assert db.review_count() == 1


def test_items_stats_merges_counters(fresh_db):
    db = fresh_db
    from api import dashboard
    db.record_item("h1", "剧 - S01E02.mkv", sid=3, season=1, episode=2)
    snap = {"counters": {"item_recorded": 5, "item_refreshed": 2, "manual_review": 1}}
    it = dashboard._items_stats(snap)
    assert it["recorded"] == 5 and it["refreshed"] == 2 and it["manual_review"] == 1
    assert it["total"] == 1 and it["today"] == 1 and it["subs"] == 1


def test_jobs_stage_and_review_helpers(fresh_db):
    db = fresh_db
    from api import dashboard
    assert isinstance(dashboard._jobs_stage(), dict)
    assert dashboard._review_count() == 0


def test_metrics_endpoint_shape(fresh_db):
    from api import dashboard
    captured = {}

    class H:
        def _json(self, code, payload):
            captured["code"] = code
            captured["payload"] = payload
            return True

    assert dashboard.handle(H(), "/api/metrics", "GET", {}, None) is True
    assert captured["code"] == 200
    p = captured["payload"]
    for key in ("items", "jobs_stage", "review", "btnull"):
        assert key in p, "missing " + key
    assert set(("recorded", "refreshed", "manual_review", "total", "today", "subs")) <= set(p["items"])
    assert "count" in p["review"]
