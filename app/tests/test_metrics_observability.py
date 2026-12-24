"""方向 4 可观测性：指标持久化、Prometheus 文本导出、日志上下文。

覆盖：
- metrics.persist()/last_persisted() 写入 service_meta（metrics.persist），异常不抛。
- metrics.prometheus() 文本格式（0.0.4）：uptime / counter / timer / persisted / db gauge 与标签转义。
- /api/metrics 增加 persisted 字段；/api/metrics/prometheus 纯文本端点。
- scheduler.persist_metrics_tick 每 5 个 tick 落库一次，异常记日志不抛。
- core.log.bind()/clear()/restore() 线程级上下文自动附加 sid/job_id 且不重复。
"""
import io
import json
import threading

from core import metrics


def test_metrics_persist_and_last_persisted(fresh_db):
    db = fresh_db
    assert metrics.last_persisted() is None
    metrics.inc("obs_persist_c", 3)
    metrics.observe("obs_persist_t", 12.5)
    assert metrics.persist() is True
    lp = metrics.last_persisted()
    assert isinstance(lp, dict)
    assert lp["counters"].get("obs_persist_c", 0) >= 3
    assert "obs_persist_t" in lp["timers"]
    assert isinstance(lp["persisted_ts"], int) and lp["persisted_ts"] > 0
    assert "persisted_at" in lp
    raw = db.get_meta("metrics.persist", "")
    assert json.loads(raw)["counters"]["obs_persist_c"] >= 3
    # 损坏数据返回 None，不抛
    db.set_meta("metrics.persist", "{bad json")
    assert metrics.last_persisted() is None


def test_metrics_persist_swallows_db_error(monkeypatch):
    from core import db
    monkeypatch.setattr(db, "set_meta", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    assert metrics.persist() is False


def test_metrics_prometheus_text(fresh_db):
    fresh_db.add_job("pan_run", "obs", "done", "ok")
    metrics.inc("obs_prom_c", 2)
    metrics.observe("obs_prom_t", 10)
    metrics.observe("obs_prom_t", 30)
    assert metrics.persist() is True
    txt = metrics.prometheus()
    assert txt.endswith("\n")
    assert "# TYPE subhub_uptime_seconds gauge" in txt
    assert 'subhub_counter{name="obs_prom_c"} ' in txt
    assert 'subhub_timer_count{name="obs_prom_t"} 2' in txt
    assert 'subhub_timer_ms{name="obs_prom_t",stat="avg"} 20.000' in txt
    assert 'subhub_timer_ms{name="obs_prom_t",stat="max"} 30.000' in txt
    assert "subhub_metrics_persisted_timestamp_seconds " in txt
    assert 'subhub_persisted_counter{name="obs_prom_c"}' in txt
    assert 'subhub_jobs_stage{stage="done"} 1' in txt
    assert "subhub_review_pending 0" in txt
    assert "subhub_subs_total 0" in txt
    assert "subhub_subs_enabled 0" in txt
    # 标签值转义：反斜杠、双引号、换行
    assert metrics._prom_label('a"b\\c\nd') == 'a\\"b\\\\c\\nd'


def test_metrics_endpoints_persisted_and_prometheus(fresh_db):
    from api import dashboard
    captured = {}

    class H:
        def _json(self, code, payload):
            captured["json"] = (code, payload)
            return True

        def _html(self, code, html, ctype="text/html; charset=utf-8"):
            captured["html"] = (code, html, ctype)
            return True

    assert dashboard.handle(H(), "/api/metrics", "GET", {}, None) is True
    code, payload = captured["json"]
    assert code == 200
    assert "persisted" in payload and payload["persisted"] is None

    assert metrics.persist() is True
    assert dashboard.handle(H(), "/api/metrics", "GET", {}, None) is True
    code, payload = captured["json"]
    assert code == 200
    assert isinstance(payload["persisted"], dict)
    assert "counters" in payload["persisted"]

    assert dashboard.handle(H(), "/api/metrics/prometheus", "GET", {}, None) is True
    code, body, ctype = captured["html"]
    assert code == 200
    assert ctype.startswith("text/plain; version=0.0.4")
    assert "subhub_uptime_seconds" in body
    assert "subhub_metrics_persisted_timestamp_seconds" in body


def test_scheduler_persist_metrics_tick(fresh_db, monkeypatch):
    from services import scheduler
    assert scheduler.persist_metrics_tick(0) is False
    assert scheduler.persist_metrics_tick(2) is False
    assert scheduler.persist_metrics_tick(1) is True
    assert metrics.last_persisted() is not None
    assert scheduler.persist_metrics_tick(6) is True

    logs = []
    monkeypatch.setattr(scheduler, "_log", lambda msg: logs.append(msg))
    monkeypatch.setattr(metrics, "persist", lambda: (_ for _ in ()).throw(RuntimeError("disk full")))
    assert scheduler.persist_metrics_tick(11) is False
    assert logs and "metrics persist error" in logs[-1]


def test_log_context_bind_append_and_restore(monkeypatch):
    from core import log
    lines = []
    monkeypatch.setattr(log, "_write_locked", lambda line: lines.append(line))
    monkeypatch.setattr(log, "_LEVEL", "debug")
    monkeypatch.setattr("sys.stderr", io.StringIO())
    log.clear()
    try:
        log.bind(sid=7, job_id=42)
        assert log.current_context() == {"sid": 7, "job_id": 42}
        log.info("obs.tag", "extra")
        assert "extra job_id=42 sid=7" in lines[-1]
        # extra 已含同名字段时不重复追加
        log.info("obs.tag2", "sid=7 custom=1")
        assert lines[-1].count("sid=7") == 1
        assert "job_id=42" in lines[-1]
        # 0/None/"" 移除字段
        log.bind(job_id=0, sid=None, other="")
        assert log.current_context() == {}
        log.info("obs.tag3")
        assert "sid=" not in lines[-1] and "job_id=" not in lines[-1]
        # restore 还原先前上下文
        prev = log.current_context()
        log.bind(sid=9)
        log.restore(prev)
        assert log.current_context() == {}
        # 线程隔离：其它线程看不到本线程上下文
        log.bind(sid=11)
        res = {}

        def _worker():
            res["ctx"] = log.current_context()
            log.bind(job_id=5)
            res["after"] = log.current_context()

        t = threading.Thread(target=_worker)
        t.start()
        t.join()
        assert res["ctx"] == {}
        assert res["after"] == {"job_id": 5}
        assert log.current_context() == {"sid": 11}
    finally:
        log.clear()
