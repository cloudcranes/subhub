# -*- coding: utf-8 -*-
"""完成态订阅降频回归。

已播集齐但仍有未播（future>0）或库内多集（extra>0）时，调度有效间隔抬到
SUB_DONE_INTERVAL_HOURS（默认 12h）；真完结仍按原周期跑一轮后自动归档。
只读 completion 缓存，缓存未命中不改变原周期。
"""
import time

import pytest

from services import schedule, scheduler


@pytest.fixture(autouse=True)
def _clear_done_memo():
    scheduler._DONE_MEMO.clear()
    yield
    scheduler._DONE_MEMO.clear()


def _ts(s):
    return time.mktime(time.strptime(s, "%Y-%m-%d %H:%M:%S"))


def test_is_due_interval_override():
    now = _ts("2026-12-12 12:00:00")
    sub = {"interval_hours": 3, "last_run": "2026-12-12 07:00:00"}
    assert schedule.is_due(sub, now)[0] is True
    assert schedule.is_due(sub, now, interval=12)[0] is False
    assert schedule.is_due(sub, now, interval=12)[1] == "未到期"
    assert schedule.is_due({"interval_hours": 3, "last_run": "2026-12-11 23:00:00"},
                           now, interval=12)[0] is True


def test_is_due_cron_ignores_interval_override():
    now = _ts("2026-12-12 04:05:30")
    sub = {"cron": "5 4 * * *", "last_run": "2026-12-11 04:05:00"}
    assert schedule.is_due(sub, now, interval=99)[0] is True


def _comp(monkeypatch, value):
    monkeypatch.setattr(scheduler.substat, "get_cached_completion", lambda key: value)


def test_effective_interval_airing_complete(monkeypatch):
    _comp(monkeypatch, {"complete": True, "future": 4, "extra": 0})
    assert scheduler._effective_interval({"id": 1, "name": "剧", "interval_hours": 3}) == 12
    # 用户自设更长周期时取较大值
    assert scheduler._effective_interval({"id": 1, "name": "剧", "interval_hours": 24}) == 24


def test_effective_interval_extra_complete(monkeypatch):
    _comp(monkeypatch, {"complete": True, "future": 0, "extra": 2})
    assert scheduler._effective_interval({"id": 1, "name": "剧", "interval_hours": 3}) == 12


def test_effective_interval_true_done_keeps_base(monkeypatch):
    _comp(monkeypatch, {"complete": True, "future": 0, "extra": 0})
    assert scheduler._effective_interval({"id": 1, "name": "剧", "interval_hours": 3}) == 3


def test_effective_interval_incomplete_or_miss(monkeypatch):
    _comp(monkeypatch, {"complete": False, "future": 5})
    assert scheduler._effective_interval({"id": 1, "name": "剧", "interval_hours": 3}) == 3
    _comp(monkeypatch, {})
    assert scheduler._effective_interval({"id": 1, "name": "剧", "interval_hours": 3}) == 3


def test_effective_interval_config_override(monkeypatch):
    _comp(monkeypatch, {"complete": True, "future": 2})
    monkeypatch.setattr(scheduler.config, "g",
                        lambda k, d=None: "6" if k == "SUB_DONE_INTERVAL_HOURS" else d)
    assert scheduler._effective_interval({"id": 1, "name": "剧", "interval_hours": 3}) == 6


def test_effective_interval_cache_error_keeps_base(monkeypatch):
    def _boom(key):
        raise RuntimeError("cache down")

    monkeypatch.setattr(scheduler.substat, "get_cached_completion", _boom)
    assert scheduler._effective_interval({"id": 1, "name": "剧", "interval_hours": 3}) == 3


def test_effective_interval_memo_survives_cache_expiry(monkeypatch):
    sub = {"id": 7, "name": "剧", "interval_hours": 3, "last_run": "2026-12-12 08:00:00"}
    _comp(monkeypatch, {"complete": True, "future": 3})
    assert scheduler._effective_interval(sub) == 12
    # completion 缓存过期后，同一 last_run 仍按 12h，避免降频时灵时不灵
    _comp(monkeypatch, {})
    assert scheduler._effective_interval(sub) == 12
    # 该订阅又跑了一轮：last_run 变化，重新判定（缓存未命中则回原周期）
    sub2 = dict(sub, last_run="2026-12-12 20:00:00")
    assert scheduler._effective_interval(sub2) == 3
