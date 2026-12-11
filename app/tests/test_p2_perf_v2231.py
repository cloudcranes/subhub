"""v2.23.1 Phase8 性能/健壮性回归测试（A-25/27/28/29/30）。

覆盖：
  A-25 scheduler.refresh_workers 调小并发时旧池 shutdown(wait=False, cancel_futures=True)，
       调用方立即返回、排队任务被取消而非与新池叠加超发；输出 running 前后数。
  A-27 downloader 取消清理多连接 .part0..N 与 .partmeta，不误删无关文件。
  A-28 xunlei_trash stats() 键唯一；_auto_tick 在 AUTO 关闭时先判开关、不触 stats()；UA 取版本常量。
  A-29 substat 公开 completion_key/get_cached_completion；dashboard _fill_completion 委托且不触 describe；
       dashboard _stats 一次聚合包含 recent_jobs。
  A-30 /api/sub/backfill 真实回填（有 TMDB 命中写回、无命中记 unresolved），路由返回 counts。
"""
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import api.dashboard as dash
import api.overview as ov
import services.substat as substat
import services.scheduler as scheduler
import services.downloader as downloader
import services.xunlei_trash as xunlei


class _FakeH:
    def __init__(self):
        self.code = None
        self.payload = None

    def _json(self, code, obj):
        self.code = code
        self.payload = obj


# ---------------- A-25 scheduler.refresh_workers ----------------

class _FakeExec:
    def __init__(self, raise_type_error=False):
        self.calls = []
        self.raise_type_error = raise_type_error

    def shutdown(self, **kw):
        self.calls.append(kw)
        if self.raise_type_error and "cancel_futures" in kw:
            raise TypeError("shutdown() got an unexpected keyword argument 'cancel_futures'")


def test_refresh_workers_cancels_queued_tasks(monkeypatch):
    orig_exec, orig_max = scheduler._EXEC, scheduler._MAX
    fake_old = _FakeExec()
    scheduler._EXEC = fake_old
    scheduler._MAX = 4
    scheduler._RUNNING.clear()
    scheduler._RUNNING.update({101, 102})
    try:
        monkeypatch.setattr(scheduler.config, "g", lambda k, d="": "2")
        scheduler.refresh_workers()
        assert scheduler._MAX == 2
        # A-25：非阻塞关闭，避免 /api/settings 保存被长任务阻塞
        assert fake_old.calls == [{"wait": False, "cancel_futures": True}]
    finally:
        try:
            scheduler._EXEC.shutdown(wait=True, cancel_futures=True)
        except Exception:
            pass
        scheduler._EXEC, scheduler._MAX = orig_exec, orig_max
        scheduler._RUNNING.clear()


def test_refresh_workers_falls_back_on_typeerror(monkeypatch):
    orig_exec, orig_max = scheduler._EXEC, scheduler._MAX
    fake_old = _FakeExec(raise_type_error=True)
    scheduler._EXEC = fake_old
    scheduler._MAX = 4
    try:
        monkeypatch.setattr(scheduler.config, "g", lambda k, d="": "1")
        scheduler.refresh_workers()
        assert scheduler._MAX == 1
        # 第一次带 cancel_futures 触发 TypeError，第二次退化为 wait=False（仍非阻塞）
        assert fake_old.calls[0] == {"wait": False, "cancel_futures": True}
        assert fake_old.calls[-1] == {"wait": False}
    finally:
        try:
            scheduler._EXEC.shutdown(wait=True, cancel_futures=True)
        except Exception:
            pass
        scheduler._EXEC, scheduler._MAX = orig_exec, orig_max
        scheduler._RUNNING.clear()


def test_refresh_workers_returns_fast_and_cancels_queued(monkeypatch):
    # A-25：刷新必须立即返回，不等待运行中的长任务；同时取消尚未启动的排队任务。
    orig_exec, orig_max = scheduler._EXEC, scheduler._MAX
    gate = threading.Event()
    started = threading.Event()
    old = ThreadPoolExecutor(max_workers=1)

    def _long():
        started.set()
        gate.wait(3.0)  # 占住唯一 worker，模拟长任务

    try:
        f_run = old.submit(_long)
        assert started.wait(2.0), "长任务未启动"
        f_queued = old.submit(lambda: None)  # worker 被占用，此任务只能排队
        assert not f_queued.done()
        scheduler._EXEC = old
        scheduler._MAX = 4
        scheduler._RUNNING.clear()
        scheduler._RUNNING.update({201, 202})
        monkeypatch.setattr(scheduler.config, "g", lambda k, d="": "1")
        t0 = time.time()
        scheduler.refresh_workers()
        elapsed = time.time() - t0
        # 关键：即便长任务仍在跑（gate 未放行），refresh 也在毫秒级返回
        assert elapsed < 0.5, "refresh_workers 阻塞了调用方（%.3fs）" % elapsed
        assert scheduler._MAX == 1
        assert f_queued.cancelled(), "排队任务未被取消，可能与新池叠加超发"
    finally:
        gate.set()
        try:
            old.shutdown(wait=True)
        except Exception:
            pass
        try:
            scheduler._EXEC.shutdown(wait=True, cancel_futures=True)
        except Exception:
            pass
        scheduler._EXEC, scheduler._MAX = orig_exec, orig_max
        scheduler._RUNNING.clear()


# ---------------- A-27 downloader 多连接取消 ----------------

def test_cleanup_part_files_removes_all_shards(tmp_path):
    base = str(tmp_path / "movie.mkv")
    shards = [base + ".part", base + ".part0", base + ".part1", base + ".partmeta"]
    for p in shards:
        with open(p, "wb") as f:
            f.write(b"x")
    keep = base + ".other"
    with open(keep, "wb") as f:
        f.write(b"y")
    downloader._cleanup_part_files(base)
    for p in shards:
        assert not os.path.exists(p), p
    assert os.path.exists(keep)


def test_control_cancel_removes_multipart(tmp_path, monkeypatch):
    base = str(tmp_path / "ep.mkv")
    for p in (base + ".part", base + ".part0", base + ".part1", base + ".partmeta"):
        with open(p, "wb") as f:
            f.write(b"x")
    monkeypatch.setattr(downloader, "_one", lambda tid: {"save_path": base, "status": "downloading"})
    monkeypatch.setattr(downloader, "_set", lambda *a, **k: None)
    r = downloader.control(1, "cancel")
    assert r == {"ok": True}
    assert not any(os.path.exists(base + s) for s in (".part", ".part0", ".part1", ".partmeta"))


# ---------------- A-28 xunlei_trash ----------------

def test_xunlei_stats_keys_unique(monkeypatch):
    monkeypatch.setattr(xunlei, "_token", lambda: "tok")
    monkeypatch.setattr(xunlei, "_local_about", lambda: {"limit": 100, "usage": 1, "usage_in_trash": 2048})
    monkeypatch.setattr(xunlei, "_local_trash_count", lambda: 3)
    monkeypatch.setattr(xunlei, "_device_id", lambda: "dev")
    monkeypatch.setattr(xunlei, "_load_state", lambda: {})
    monkeypatch.setattr(xunlei, "_cfg", lambda k, d="": d)
    monkeypatch.setattr(xunlei, "_cfg_int", lambda k, d, lo, hi: d)
    st = xunlei.stats()
    keys = list(st.keys())
    assert len(keys) == len(set(keys))
    assert st["trash_bytes"] == 2048


def test_xunlei_auto_tick_skips_stats_when_off(monkeypatch):
    called = {"stats": 0}

    def _boom():
        called["stats"] += 1
        raise AssertionError("stats() 不应在 AUTO 关闭时被调用")

    monkeypatch.setattr(xunlei, "_cfg", lambda k, d="": "0")
    monkeypatch.setattr(xunlei, "stats", _boom)
    xunlei._auto_tick()  # 不应抛错
    assert called["stats"] == 0


def test_xunlei_ua_from_version_constant():
    assert xunlei._UA == "SubHub/" + xunlei._APP_VERSION
    assert xunlei._APP_VERSION and xunlei._APP_VERSION[0].isdigit()


# ---------------- A-29 substat / dashboard ----------------

def test_get_cached_completion_ttl(monkeypatch):
    sub = {"id": 9001, "name": "T", "category": "c", "media_type": "tv", "season": 2}
    k = substat.completion_key(sub)
    try:
        substat._CACHE[k] = ({"completion": {"ok": 1}}, time.time())
        assert substat.get_cached_completion(k) == {"ok": 1}
        substat._CACHE[k] = ({"completion": {"ok": 1}}, time.time() - (substat._TTL + 5))
        assert substat.get_cached_completion(k) == {}
    finally:
        substat._CACHE.pop(k, None)


def test_fill_completion_delegates_without_describe(monkeypatch):
    sub = {"id": 9002, "name": "U", "category": "c", "media_type": "movie", "season": 0}
    k = substat.completion_key(sub)
    try:
        substat._CACHE[k] = ({"completion": {"total": 8}}, time.time())
        monkeypatch.setattr(substat, "describe", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("不应调用 describe")))
        assert dash._fill_completion(sub) == {"total": 8}
    finally:
        substat._CACHE.pop(k, None)


def test_stats_aggregates_recent_jobs_single_pass(monkeypatch):
    jobs = [{"id": i, "kind": "pan_run", "status": "done", "ts": "2026-01-01 00:00:00", "detail": None}
            for i in range(12)]
    seen_n = []

    def _list_jobs(n=200):
        seen_n.append(n)
        return list(jobs)

    monkeypatch.setattr(dash.db, "list_pan_subs", lambda: [])
    monkeypatch.setattr(dash.db, "list_jobs", _list_jobs)
    st = dash._stats()
    assert len(st["recent_jobs"]) == 8
    assert 60 not in seen_n  # _stats 内部一次拉 200 条即可，不再单独 list_jobs(60)

    h = _FakeH()
    ok = dash.handle(h, "/api/dashboard", "GET", {}, {})
    assert ok is True
    assert len(h.payload["overview"]["recent_jobs"]) == 8
    assert 60 not in seen_n  # handle 复用 _stats 的 recent_jobs，不再额外查询


# ---------------- A-30 backfill ----------------

def test_backfill_title_resolves_and_writes(monkeypatch):
    subs = [
        {"id": 1, "name": "Show A", "media_type": "tv", "tmdb_id": 0, "keyword": ""},
        {"id": 2, "name": "Movie B", "media_type": "movie", "tmdb_id": 0, "keyword": ""},
        {"id": 3, "name": "Already", "media_type": "tv", "tmdb_id": 4242, "keyword": ""},
        {"id": 4, "name": "", "media_type": "tv", "tmdb_id": 0, "keyword": ""},
    ]
    monkeypatch.setattr(ov.db, "list_pan_subs", lambda *a, **k: subs)
    updated = {}

    def _upd(sid, **fields):
        updated[sid] = fields

    monkeypatch.setattr(ov.db, "update_pan_sub", _upd)
    monkeypatch.setattr(ov.db, "add_job", lambda *a, **k: None)

    def _search(title, limit=12):
        if title == "Show A":
            return [{"id": 111, "media_type": "tv", "title": "Show A"}]
        if title == "Movie B":
            return [{"id": 222, "media_type": "movie", "title": "Movie B"}]
        return []

    import services.tmdb as tmdb
    monkeypatch.setattr(tmdb, "search_candidates", _search)

    resolved, unresolved = ov._backfill_titles()
    assert {r["id"] for r in resolved} == {1, 2}
    assert updated[1] == {"tmdb_id": 111}
    assert updated[2] == {"tmdb_id": 222}
    assert 3 not in updated          # 已有 tmdb_id 跳过
    assert {u["id"] for u in unresolved} == {4}  # 空名 unresolved


def test_backfill_route_returns_counts(monkeypatch):
    monkeypatch.setattr(ov, "_backfill_titles", lambda: ([{"id": 1}], [{"id": 2}, {"id": 3}]))
    monkeypatch.setattr(ov.db, "add_job", lambda *a, **k: None)
    h = _FakeH()
    # D4-P2-12：回填写库，语义改为只接受 POST。
    ok = ov.handle(h, "/api/sub/backfill", "POST", {}, {})
    assert ok is True
    assert h.payload["ok"] is True
    assert h.payload["counts"] == {"resolved": 1, "unresolved": 2}


def test_backfill_get_rejected_no_side_effect(monkeypatch):
    # D4-P2-12：GET 不得触发写库回填，应返回 405。
    called = []
    monkeypatch.setattr(ov, "_backfill_titles", lambda: called.append(1) or ([], []))
    h = _FakeH()
    ok = ov.handle(h, "/api/sub/backfill", "GET", {}, {})
    assert ok is True
    assert called == []
    assert h.payload.get("ok") is False
