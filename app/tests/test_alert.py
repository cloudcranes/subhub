"""core/alert.py 与四个告警钩子的回归测试。

覆盖：冷却去重 / 无渠道留痕 / 总开关 / key 独立 / reset / key 上限 /
阈值读取，以及 backup 循环、空间守卫、cd2x 列举失败、订阅连续失败四个钩子。
"""
import pytest

from core import alert
from core import config
from services import notify


@pytest.fixture(autouse=True)
def _clean_alert():
    alert.reset()
    yield
    alert.reset()


@pytest.fixture
def sent(monkeypatch):
    """把 notify 换成记录器，返回已发送列表。"""
    box = []

    def _configured():
        return True

    def _send(text, title="", on_done=None):
        box.append((title, text))
        # R5A-03：alert 现在把冷却记账挂在真正投递完成的回调上；这里同步回调模拟送达。
        if on_done is not None:
            on_done({"ok": True, "sent": 1, "errors": []})
        return {"ok": True, "queued": True}

    monkeypatch.setattr(notify, "configured", _configured)
    monkeypatch.setattr(notify, "send", _send)
    return box


def test_fire_sends_once_within_cooldown(sent):
    assert alert.fire("k1", "标题", "正文") is True
    assert alert.fire("k1", "标题", "正文2") is False
    assert len(sent) == 1
    assert sent[0][0] == "标题"


def test_fire_zero_cooldown_sends_every_time(sent):
    assert alert.fire("k1", "t", "a", cooldown=0) is True
    assert alert.fire("k1", "t", "b", cooldown=0) is True
    assert len(sent) == 2


def test_distinct_keys_are_independent(sent):
    assert alert.fire("a", "t", "x") is True
    assert alert.fire("b", "t", "y") is True
    assert len(sent) == 2


def test_reset_allows_immediate_refire(sent):
    alert.fire("k1", "t", "x")
    alert.reset("k1")
    assert alert.fire("k1", "t", "x") is True
    assert len(sent) == 2


def test_no_channel_does_not_silently_drop(monkeypatch):
    """未配置渠道时必须留 warn 日志，否则「告警发不出去」无人知晓。"""
    warns = []
    monkeypatch.setattr(notify, "configured", lambda: False)
    monkeypatch.setattr(alert.log, "warn", lambda tag, e=None, msg=None: warns.append((tag, msg)))
    assert alert.fire("k1", "标题", "正文") is False
    assert any(t == "alert.no_channel" for t, _ in warns)


def test_disabled_by_config(monkeypatch, sent):
    monkeypatch.setitem(config.ENV, "ALERT_ENABLED", "0")
    assert alert.fire("k1", "t", "x") is False
    assert sent == []


def test_fire_never_raises(monkeypatch):
    def _boom(*a, **k):
        raise RuntimeError("notify 炸了")

    monkeypatch.setattr(notify, "configured", _boom)
    assert alert.fire("k1", "t", "x") is False


def test_key_table_is_bounded(sent):
    for i in range(alert._MAX_KEYS + 120):
        alert.fire("k%d" % i, "t", "x", cooldown=0)
    assert len(alert._LAST) <= alert._MAX_KEYS


def test_sub_fail_threshold_default_and_override(monkeypatch):
    assert alert.sub_fail_threshold() == 3
    monkeypatch.setitem(config.ENV, "ALERT_SUB_FAILS", "5")
    assert alert.sub_fail_threshold() == 5
    monkeypatch.setitem(config.ENV, "ALERT_SUB_FAILS", "abc")
    assert alert.sub_fail_threshold() == 3


# ── 钩子 1：备份失败 ────────────────────────────────────────────────

def test_backup_failure_fires_alert(monkeypatch):
    import app as appmod

    fired = []
    monkeypatch.setattr(alert, "fire", lambda key, title, text, cooldown=None: fired.append(key) or True)
    monkeypatch.setattr(appmod.db, "backup", lambda dest=None: {
        "ok": False, "path": "/tmp/x.db", "error": "disk full", "integrity": "bad"})

    calls = {"n": 0}

    def _sleep(_sec):
        calls["n"] += 1
        if calls["n"] >= 2:      # 首次 600s 延迟 + 一轮循环后跳出
            raise KeyboardInterrupt

    monkeypatch.setattr(appmod.time, "sleep", _sleep)
    with pytest.raises(KeyboardInterrupt):
        appmod._db_backup_loop()
    assert "db.backup" in fired


def test_backup_success_does_not_fire(monkeypatch):
    import app as appmod

    fired = []
    monkeypatch.setattr(alert, "fire", lambda *a, **k: fired.append(a) or True)
    monkeypatch.setattr(appmod.db, "backup", lambda dest=None: {
        "ok": True, "path": "/tmp/x.db", "bytes": 1, "integrity": "ok"})
    monkeypatch.setattr(appmod.db, "prune_backups", lambda keep=7: 0)
    monkeypatch.setattr(appmod.db, "prune_history", lambda **k: {"jobs": 0, "notifs": 0})

    calls = {"n": 0}

    def _sleep(_sec):
        calls["n"] += 1
        if calls["n"] >= 2:
            raise KeyboardInterrupt

    monkeypatch.setattr(appmod.time, "sleep", _sleep)
    with pytest.raises(KeyboardInterrupt):
        appmod._db_backup_loop()
    assert fired == []


# ── 钩子 2：123 空间不足 ─────────────────────────────────────────────

def test_check_space_insufficient_fires_alert(monkeypatch):
    from services import guards

    fired = []
    monkeypatch.setattr(alert, "fire", lambda key, title, text, cooldown=None: fired.append((key, text)) or True)
    monkeypatch.setattr(guards.cd2, "get_space_info",
                        lambda p: {"status": "0", "free": 1 * 1024 ** 3})
    ok, msg = guards.check_space(50 * 1024 ** 3)
    assert ok is False and "空间不足" in msg
    assert fired and fired[0][0] == "space.123"


def test_check_space_ok_does_not_fire(monkeypatch):
    from services import guards

    fired = []
    monkeypatch.setattr(alert, "fire", lambda *a, **k: fired.append(a) or True)
    monkeypatch.setattr(guards.cd2, "get_space_info",
                        lambda p: {"status": "0", "free": 500 * 1024 ** 3})
    ok, _msg = guards.check_space(1 * 1024 ** 3)
    assert ok is True
    assert fired == []


# ── 钩子 3：CD2 列举失败 ─────────────────────────────────────────────

def test_cd2x_entries_failure_fires_alert(monkeypatch):
    from services import cd2x

    fired = []
    monkeypatch.setattr(alert, "fire", lambda key, title, text, cooldown=None: fired.append(key) or True)

    def _boom(path, force=False):
        raise RuntimeError("CD2 down")

    monkeypatch.setattr(cd2x.cd2, "list_dir", _boom)
    assert cd2x._entries("/x") is None
    assert "cd2.outage" in fired


def test_cd2x_entries_bad_status_fires_alert(monkeypatch):
    from services import cd2x

    fired = []
    monkeypatch.setattr(alert, "fire", lambda key, title, text, cooldown=None: fired.append(key) or True)
    monkeypatch.setattr(cd2x.cd2, "list_dir", lambda path, force=False: {"status": "16", "errmsg": "no mount"})
    assert cd2x._entries("/x") is None
    assert "cd2.outage" in fired


def test_cd2x_entries_success_does_not_fire(monkeypatch):
    from services import cd2x

    fired = []
    monkeypatch.setattr(alert, "fire", lambda *a, **k: fired.append(a) or True)
    monkeypatch.setattr(cd2x.cd2, "list_dir",
                        lambda path, force=False: {"status": "0", "files": [{"name": "a"}]})
    assert cd2x._entries("/x") == [{"name": "a"}]
    assert fired == []


# ── 钩子 4：订阅连续失败升级 ─────────────────────────────────────────

def test_alert_sub_fail_below_threshold_silent(monkeypatch):
    from services import transfer

    fired = []
    monkeypatch.setattr(alert, "fire", lambda *a, **k: fired.append(a) or True)
    transfer._alert_sub_fail({"id": 7, "name": "剧A"}, 2, "err")
    assert fired == []


def test_alert_sub_fail_at_threshold_fires(monkeypatch):
    from services import transfer

    fired = []
    monkeypatch.setattr(alert, "fire", lambda key, title, text, cooldown=None: fired.append(key) or True)
    transfer._alert_sub_fail({"id": 7, "name": "剧A"}, 3, "err")
    assert fired == ["sub.fail.7"]


def test_alert_sub_fail_key_is_per_subscription(monkeypatch):
    from services import transfer

    fired = []
    monkeypatch.setattr(alert, "fire", lambda key, title, text, cooldown=None: fired.append(key) or True)
    transfer._alert_sub_fail({"id": 7, "name": "剧A"}, 4, "e")
    transfer._alert_sub_fail({"id": 8, "name": "剧B"}, 4, "e")
    assert fired == ["sub.fail.7", "sub.fail.8"]


def test_a16_prune_keeps_recent_cooldown_keys(monkeypatch):
    """A-16：_prune 优先淘汰冷却期已过的 key，不误删仍在冷却中的 key。"""
    import time as _t
    monkeypatch.setattr(alert, "_MAX_KEYS", 3)
    now = _t.time()
    alert._LAST.clear()
    # 3 个仍在冷却期（最近）+ 1 个已过期（很旧），总数 4 > _MAX_KEYS(3)
    alert._LAST.update({"a": now - 1, "b": now - 2, "c": now - 3, "old": now - 9999})
    alert._prune(now, 3600)
    # old 被淘汰，仍在冷却的 a/b/c 全部保留
    assert "old" not in alert._LAST
    assert {"a", "b", "c"} <= set(alert._LAST)


def test_a15_alert_sub_fail_distinct_key_when_no_id_name(monkeypatch):
    """A-15：id 与 name 都缺时，用 keyword/category 兜底，避免所有订阅共用 sub.fail.?。"""
    from services import transfer
    fired = []
    monkeypatch.setattr(alert, "fire", lambda key, title, text, cooldown=None: fired.append(key) or True)
    transfer._alert_sub_fail({"keyword": "三体", "category": "tv"}, 4, "e")
    transfer._alert_sub_fail({"keyword": "狂飙", "category": "tv"}, 4, "e")
    assert fired == ["sub.fail.三体", "sub.fail.狂飙"]


def test_a12_worker_started_reset_after_exit(monkeypatch):
    """A-12：worker 因意外异常退出后 _NOTIFY_STARTED 复位，队列可重建。"""
    import services.notify as N
    # 构造一个立即抛异常的 wait，模拟循环崩溃
    class _BoomCV:
        def __enter__(self): raise RuntimeError("boom")
        def __exit__(self, *a): return False
    monkeypatch.setattr(N, "_NOTIFY_STARTED", [False])
    monkeypatch.setattr(N, "_NOTIFY_CV", _BoomCV())
    try:
        N._notify_worker()
    except Exception:
        pass
    # finally 必须复位
    assert N._NOTIFY_STARTED[0] is False
