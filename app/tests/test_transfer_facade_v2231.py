"""A-32 Phase A：transfer 预演缓存层 facade 拆分回归。

验证 services/transfer_plan.py 迁出的 8 个函数仍以 transfer 为唯一 facade：
- transfer 上的旧名字就是 transfer_plan 里的同一对象；
- 测试 monkeypatch transfer._plan_compute / transfer._PLAN_CACHE 后，调用 transfer._plan*
  必须走到被 patch 的 facade 对象（不能是 transfer_plan 里的独立副本）。
"""

import pytest


_PLAN_NAMES = (
    "_plan_key", "_plan_ttl", "_plan_disk_load", "_plan_disk_bound",
    "_plan_cache_get", "_plan_store", "_plan_bg", "_plan",
)


def test_facade_reexports_same_objects():
    from services import transfer, transfer_plan
    for name in _PLAN_NAMES:
        assert hasattr(transfer, name), "transfer 缺少 facade 名字 %s" % name
        assert getattr(transfer, name) is getattr(transfer_plan, name), \
            "%s 不是同一对象（facade 未复用 transfer_plan 实现）" % name


def test_transfer_plan_has_no_independent_state():
    from services import transfer, transfer_plan
    # 可变全局必须留在 transfer，transfer_plan 不得复制独立缓存/锁/池。
    for attr in ("_PLAN_CACHE", "_PLAN_DISK", "_PLAN_FILE", "_PLAN_LK",
                 "_PLAN_POOL", "_PLAN_BUSY", "_PLAN_KEY_REV"):
        assert not hasattr(transfer_plan, attr), "transfer_plan 不应有独立全局 %s" % attr
        assert hasattr(transfer, attr), "transfer 应保留全局 %s" % attr


def test_plan_uses_facade_plan_compute(monkeypatch):
    from services import transfer
    calls = []

    def _sentinel(sub, apply=False):
        calls.append((sub.get("id"), apply))
        return {"ok": True, "sentinel": True}

    monkeypatch.setattr(transfer, "_plan_compute", _sentinel)
    monkeypatch.setattr(transfer, "_plan_store", lambda k, r: None)

    sub = {"id": 4242, "name": "facade", "category": "日番", "season": 0}
    r = transfer._plan(sub, apply=False, blocking=True, fresh=True)
    assert r == {"ok": True, "sentinel": True}
    assert calls == [(4242, False)], "transfer._plan 未调用 facade 上的 _plan_compute"


def test_plan_cache_get_uses_facade_cache(monkeypatch):
    from services import transfer

    class _FakeCache:
        def __init__(self):
            self.keys = []

        def get(self, key):
            self.keys.append(key)
            return (123.0, {"ok": True, "from": "facade-cache"})

    fake = _FakeCache()
    monkeypatch.setattr(transfer, "_PLAN_CACHE", fake)
    ent = transfer._plan_cache_get("k-facade")
    assert ent == (123.0, {"ok": True, "from": "facade-cache"})
    assert fake.keys == ["k-facade"], "transfer._plan_cache_get 未读 facade 的 _PLAN_CACHE"


def test_plan_bg_uses_facade_compute_and_store(monkeypatch):
    import threading
    import time
    from services import transfer

    ev = threading.Event()
    calls = []

    def _compute(sub, apply=False):
        calls.append(1)
        ev.wait(2.0)
        return {"ok": True, "msg": "x"}

    stored = []
    from concurrent.futures import ThreadPoolExecutor

    # 用独立线程池：整库跑测试时别的用例会把共享的 _PLAN_POOL（默认 2 worker）
    # 排满真实网络任务，FIFO 排队能超过任何固定等待窗口 → 与本用例要验证的
    # "后台计算走 facade 并回写缓存"无关，属测试环境互相干扰。
    _pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="planbg-test")
    monkeypatch.setattr(transfer, "_plan_pool", lambda: _pool)
    monkeypatch.setattr(transfer, "_plan_compute", _compute)
    monkeypatch.setattr(transfer, "_plan_store", lambda k, r: stored.append((k, r)))
    monkeypatch.setattr(transfer, "_plan_cache_get", lambda k: None)
    with transfer._PLAN_BUSY_LK:
        transfer._PLAN_BUSY.clear()

    try:
        transfer._plan_bg({"id": 7, "name": "bg"}, "bg-facade")
        # 放宽等待：整库跑测试时其它用例的后台磁力搜索会占住 _PLAN_POOL 的
        # worker（真实网络请求可达 4s+），2 秒窗口会偶发假失败。
        _t0 = time.time()
        while not calls and time.time() - _t0 < 15.0:
            time.sleep(0.01)
        assert calls == [1]
    finally:
        ev.set()
        _pool.shutdown(wait=False)
        _t0 = time.time()
        while time.time() - _t0 < 2.0:
            with transfer._PLAN_BUSY_LK:
                if "bg-facade" not in transfer._PLAN_BUSY:
                    break
            time.sleep(0.02)
