from core import metrics


def test_counter_and_timer():
    metrics.inc("t_x")
    metrics.inc("t_x", 2)
    assert metrics.get("t_x") == 3
    metrics.observe("t_ms", 10)
    metrics.observe("t_ms", 30)
    t = metrics.timer_stats("t_ms")
    assert t["count"] == 2
    assert t["max_ms"] == 30
    assert t["avg_ms"] == 20
    assert set(metrics.snapshot().keys()) == {"counters", "timers", "uptime"}
