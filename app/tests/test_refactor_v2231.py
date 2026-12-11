"""A-31 公共层收敛 + A-39 关键写路径异常收敛 的回归测试（v2.23.1 Phase10）。"""
import pytest

from core import log as corelog
from services import common


# ── A-31 公共函数 ────────────────────────────────────────────────────────────
def test_common_num_parse_clamp_default(monkeypatch):
    monkeypatch.setattr(common.config, "g", lambda k, d=None: {"A": "12", "B": "abc", "C": "999"}.get(k, d))
    assert common.num("A", 1) == 12.0
    assert common.num("B", 7) == 7.0          # 解析失败回落 default
    assert common.num("C", 1, lo=0, hi=100) == 100.0  # hi 夹取
    assert common.num("C", 1, lo=0, hi=1000) == 999.0


def test_common_on(monkeypatch):
    monkeypatch.setattr(common.config, "g", lambda k, d=None: {"X": "1", "Y": "0", "Z": " true "}.get(k, d))
    assert common.on("X") is True
    assert common.on("Y") is False
    assert common.on("Z") is False            # 仅严格 "1" 为真（与旧实现一致）
    assert common.on("missing", "1") is True


def test_common_safe_name_styles():
    assert common.safe_name('a/b:c*?"<>|', default="d", style="underscore") == "a_b_c______"
    assert common.safe_name("a/b\n c", default="d", maxlen=180, style="space") == "a b  c"
    assert common.safe_name("", default="qbt_download", maxlen=None) == "qbt_download"
    long = "x" * 300
    assert common.safe_name(long, maxlen=180, style="space") == "x" * 180
    assert common.safe_name(long, maxlen=None, style="space") == long


def test_common_update_and_fail_job(monkeypatch):
    calls = []
    monkeypatch.setattr(common.db, "update_job", lambda jid, st, msg, det=None: calls.append((jid, st, msg)))
    assert common.update_job(5, "hello", {"a": 1}) is True
    assert calls[-1][:2] == (5, "running")
    assert common.update_job(0, "skip") is True       # job_id 为空直接跳过
    # fail_job 不含 fallback 键（cd2 旧行为）
    r = common.fail_job(6, "boom")
    assert r["ok"] is False and "fallback" not in r and r["error"] == "boom"
    # fail_job 含 fallback（qbt 旧行为）
    r2 = common.fail_job(7, "boom", fallback=False)
    assert r2["fallback"] is False
    assert calls[-1][:2] == (7, "fail")


def test_job_result_contract():
    assert set(common.JOB_RESULT_KEYS) == {"ok", "stopped", "error", "msg", "detail", "fallback"}
    r = common.job_result(ok=True, msg="done")
    assert r == {"ok": True, "msg": "done"}
    assert set(r).issubset(set(common.JOB_RESULT_KEYS))
    r2 = common.job_result(ok=False, error="x", stopped=True, detail={"k": 1}, fallback=False)
    assert r2["stopped"] is True and r2["fallback"] is False and r2["detail"] == {"k": 1}


def test_backend_wrappers_delegate_to_common(monkeypatch):
    """各后端保留同名薄封装，应等价转发到 common（保障行为不变 + 测试桩可用）。"""
    from services import qbt_vps, magnet_download, cd2_offline, xunlei_local
    from integrations import btnull

    monkeypatch.setattr(common, "num", lambda key, default, lo=None, hi=None, getter=None: ("NUM", key, default, lo, hi))
    assert qbt_vps._num("K", 3) == ("NUM", "K", 3, None, None)
    assert magnet_download._num("K", 4) == ("NUM", "K", 4, None, None)
    assert btnull._num("K", 5, lo=1, hi=9) == ("NUM", "K", 5, 1, 9)

    monkeypatch.setattr(common, "on", lambda key, default="1": ("ON", key, default))
    assert magnet_download._on("Q") == ("ON", "Q", "1")

    monkeypatch.setattr(common, "safe_name", lambda n, **kw: ("SAFE", n, kw))
    assert qbt_vps._safe_name("n") == ("SAFE", "n", {"default": "qbt_download", "maxlen": None, "style": "underscore"})
    assert xunlei_local._safe_name("n") == ("SAFE", "n", {"default": "xunlei_download", "maxlen": 180, "style": "space"})

    monkeypatch.setattr(common, "update_job", lambda jid, msg, detail=None, **kw: ("UPD", jid, kw))
    assert cd2_offline._update(1, "m") == ("UPD", 1, {})
    assert qbt_vps._update(1, "m") == ("UPD", 1, {"coerce_int": True})

    monkeypatch.setattr(common, "fail_job", lambda jid, msg, detail=None, **kw: ("FAIL", jid, kw))
    assert cd2_offline._fail(1, "m") == ("FAIL", 1, {})
    assert qbt_vps._fail(1, "m", fallback=False) == ("FAIL", 1, {"fallback": False, "coerce_int": True})


# ── A-39 关键写路径异常收敛 ──────────────────────────────────────────────────
def _capture_err(monkeypatch):
    seen = []
    monkeypatch.setattr(corelog, "err", lambda tag, exc=None, extra="": seen.append(tag))
    return seen


def test_a39_overview_backfill_logs_and_returns(monkeypatch):
    from api import overview
    seen = _capture_err(monkeypatch)

    def _boom():
        raise RuntimeError("db down")
    monkeypatch.setattr(overview.db, "list_pan_subs", _boom)
    resolved, unresolved = overview._backfill_titles()
    assert resolved == [] and unresolved == []
    assert "overview.backfill.list_subs" in seen


def test_a39_tasks_collect_jobs_logs(monkeypatch):
    from api import tasks
    seen = _capture_err(monkeypatch)

    def _boom(**kw):
        raise RuntimeError("list fail")
    monkeypatch.setattr(tasks.db, "list_jobs", _boom)
    rows = tasks._collect_jobs()
    assert rows == []
    assert "tasks.collect_jobs" in seen


def test_a39_dashboard_items_stats_logs(monkeypatch):
    from api import dashboard
    seen = _capture_err(monkeypatch)

    def _boom():
        raise RuntimeError("item stats fail")
    monkeypatch.setattr(dashboard.db, "item_stats", _boom)
    out = dashboard._items_stats({"counters": {}})
    assert out["total"] == 0
    assert "dashboard.items_stats" in seen
