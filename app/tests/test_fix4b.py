"""阶段二（P2）回归测试（M-06/M-07/M-13/M-14/M-21）。

全部纯本地、无网络：monkeypatch 掉外部 IO，只验证新增的配额/锁/指标/缓存/有界逻辑。
"""
import threading

import pytest

from core import metrics, quota


def test_m06_quota_acquire_release_and_overflow_safe():
    """全局配额：acquire 占用、release 归还；多余 release 不抛（BoundedSemaphore 溢出防护）。"""
    before = quota.available()
    assert quota.acquire() is True
    assert quota.available() == before - 1
    quota.release()
    assert quota.available() == before
    # 已满时再次 release 不得抛异常（内部吞掉 ValueError）
    quota.release()
    quota.release()
    assert quota.available() == before


def test_m06_quota_exhausted_timeout_returns_false():
    """槽位耗尽时 acquire(timeout=..) 返回 False，而不是永久阻塞。"""
    held = []
    while len(held) < 64 and quota.acquire(timeout=0):
        held.append(1)
    assert held, "至少应能拿到一个槽"
    assert quota.acquire(timeout=0.02) is False
    for _ in held:
        quota.release()


def test_m07_sub_lock_atomic_same_object():
    """并发首建同一订阅锁：必须返回同一个 Lock 实例（原子 get-or-create）。"""
    from services import transfer

    sid = -987654
    results = []
    barrier = threading.Barrier(24)

    def worker():
        barrier.wait()
        results.append(transfer._sub_lock(sid))

    ts = [threading.Thread(target=worker) for _ in range(24)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()

    assert len({id(x) for x in results}) == 1, "并发首建同一订阅锁产生了多个实例"
    assert transfer._sub_lock(sid) is results[0]
    assert transfer._sub_lock(sid + 1) is not results[0], "不同订阅应拿到不同锁"


def test_m13_scan_hit_not_polluting_scan_count(monkeypatch):
    """缓存命中记 scan_hit，不增加 scan_count；未命中才计 scan_count。"""
    from services import substat

    def fake_describe(sub, existing_labels=None, force=False):
        substat._DESC_HIT.hit = bool(sub.get("_hit"))
        return {"ok": 1}

    monkeypatch.setattr(substat, "_describe", fake_describe)

    base_hit = metrics.get("scan_hit")
    base_cnt = metrics.get("scan_count")

    substat.describe({"_hit": True})
    assert metrics.get("scan_hit") == base_hit + 1
    assert metrics.get("scan_count") == base_cnt

    substat.describe({"_hit": False})
    assert metrics.get("scan_count") == base_cnt + 1
    assert metrics.get("scan_hit") == base_hit + 1


def test_m14_diff_seen_is_bounded_lru():
    """episodes._DIFF_SEEN 已替换为有界 LRUDict；LRU 超限淘汰最旧。"""
    from services import episodes
    from core.cache import LRUDict

    assert isinstance(episodes._DIFF_SEEN, LRUDict)

    d = LRUDict(8)
    for i in range(100):
        d[i] = i
    assert len(d) == 8
    assert d.get(99) == 99          # 最新保留
    assert d.get(0) is None         # 最旧已淘汰


def test_m21_discover_cache_and_invalid_kind(monkeypatch):
    """discover：同 (kind,page) 命中短 TTL 缓存；不同 page 重新拉取；非法 kind 抛 ValueError。"""
    from services import tmdb

    monkeypatch.setattr(tmdb, "_key", lambda: "unit-key")
    calls = {"n": 0}

    def fake_get(path, params):
        calls["n"] += 1
        return {"results": [{"id": 1, "name": "Show X"}],
                "page": params.get("page") or 1, "total_pages": 3}

    monkeypatch.setattr(tmdb, "_get", fake_get)
    tmdb._DISCOVER.clear()

    r1 = tmdb.discover("trending", 1)
    r2 = tmdb.discover("trending", 1)
    assert calls["n"] == 1, "相同 kind+page 应命中缓存，仅请求一次"
    assert r1["results"][0]["title"] == "Show X"
    assert r2 is r1

    tmdb.discover("trending", 2)
    assert calls["n"] == 2, "不同 page 必须重新请求"

    with pytest.raises(ValueError):
        tmdb.discover("bogus", 1)
