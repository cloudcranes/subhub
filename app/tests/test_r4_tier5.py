# -*- coding: utf-8 -*-
"""R4 第五梯队（前端 + 其余 P1）回归测试。

覆盖 audit-20261213：
- R4-E P1-1 tasks.js 轮询生命周期（跨抽屉串写 / 关闭抽屉不停轮询 / 无 in-flight 守卫）。
- R4-E P1-2 organize.js 审计轮询与整理轮询共用 ORG.timer 互相误杀。
- R4-E P1-3/P1-4 reap.js 扫描/预演结果不可达、只显示尾部 300 字。
- R4-E P1-5 subs.js 选择态对齐把归档区 id 剔掉。
- R4-E P1-6 /api/tasks 未过 _slim_job（任务页数 MB 响应）。
- R4-E P1-7 tasks.js 签名用 message.length，等长改写永不重绘。
- R4-A P1-4 dir 锁：LRU 淘汰持锁键导致并发保护失效；daemon 线程永久挂起时锁永不释放
  且 skip 文案无法定位。
- R4-A P1-5 tmdb max_ep 口径把「未排期占位集」重新算进应集数（与 F-P2-10 互斥）。
"""
import os
import sys
import threading

import pytest

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)


class _H(object):
    def __init__(self):
        self.code = None
        self.obj = None

    def _json(self, code, obj):
        self.code = code
        self.obj = obj
        return True


def _src(rel):
    with open(os.path.join(APP_DIR, rel), encoding="utf-8") as f:
        return f.read()


def _js_code(rel):
    """去掉块注释与整行注释后的 JS 源码。

    源码里的说明注释会提到被替换掉的旧写法（如 message.length / ORG.timer），
    断言「旧写法已不存在」时必须只看代码，不能被注释误伤。
    """
    import re as _re
    s = _src(rel)
    s = _re.sub(r"/\*.*?\*/", "", s, flags=_re.S)
    s = _re.sub(r"(?m)^\s*//.*$", "", s)
    return s


# ── R4-A P1-5：tmdb 应集数口径 ───────────────────────────────────────────
def _eps(*rows):
    """rows: (episode_number, air_date)"""
    return {"episodes": [{"episode_number": n, "air_date": ad} for n, ad in rows]}


@pytest.fixture
def tmdb_mod(monkeypatch):
    from services import tmdb
    monkeypatch.setattr(tmdb, "_TTL", 0)
    tmdb._AIR.clear()
    return tmdb


def test_aired_count_uses_max_number_for_real_hole(tmdb_mod, monkeypatch):
    """E06 整集缺失（TMDB 里没有这条）：上界取已播最大集号 12，E12 不被误判「多集」。"""
    monkeypatch.setattr(tmdb_mod, "_get",
                        lambda p, q: _eps((1, "2026-01-01"), (2, "2026-01-02"), (3, "2026-01-03"),
                                          (4, "2026-01-04"), (5, "2026-01-05"),
                                          (7, "2026-01-07"), (8, "2026-01-08"), (9, "2026-01-09"),
                                          (10, "2026-01-10"), (11, "2026-01-11"), (12, "2026-01-12")))
    assert tmdb_mod._aired_count(1, 1, "2026-06-01") == 12


def test_aired_count_stops_at_unaired_placeholder(tmdb_mod, monkeypatch):
    """E06-E09 是未排期占位集（无 air_date）：应集数必须收缩到 5，不能去下载未播集。"""
    monkeypatch.setattr(tmdb_mod, "_get",
                        lambda p, q: _eps((1, "2026-01-01"), (2, "2026-01-02"), (3, "2026-01-03"),
                                          (4, "2026-01-04"), (5, "2026-01-05"),
                                          (6, ""), (7, ""), (8, ""), (9, ""),
                                          (10, "2026-01-10")))
    assert tmdb_mod._aired_count(2, 1, "2026-06-01") == 5


def test_aired_count_future_air_date_not_counted(tmdb_mod, monkeypatch):
    """未来 air_date 的续集不计入（连播剧末 16 集排在未来）。"""
    monkeypatch.setattr(tmdb_mod, "_get",
                        lambda p, q: _eps((1, "2026-01-01"), (2, "2026-01-02"),
                                          (3, "2027-01-01"), (4, "2027-01-02")))
    assert tmdb_mod._aired_count(3, 1, "2026-06-01") == 2


def test_aired_count_falls_back_for_high_number_special(tmdb_mod, monkeypatch):
    """E01-E12 + E100 特番：空洞数远超阈值，退回「已播计数」，不把 E100 当上界。"""
    rows = [(n, "2026-01-%02d" % n) for n in range(1, 13)] + [(100, "2026-02-01")]
    monkeypatch.setattr(tmdb_mod, "_get", lambda p, q: _eps(*rows))
    assert tmdb_mod._aired_count(4, 1, "2026-06-01") == 13


def test_aired_count_all_placeholders_returns_zero(tmdb_mod, monkeypatch):
    """整季尚未开播：全部占位集 → 0，避免把占位集算成永久缺集。"""
    monkeypatch.setattr(tmdb_mod, "_get",
                        lambda p, q: _eps((1, ""), (2, ""), (3, "2027-01-01")))
    assert tmdb_mod._aired_count(5, 1, "2026-06-01") == 0


def test_aired_count_normal_season(tmdb_mod, monkeypatch):
    rows = [(n, "2026-01-%02d" % n) for n in range(1, 13)]
    monkeypatch.setattr(tmdb_mod, "_get", lambda p, q: _eps(*rows))
    assert tmdb_mod._aired_count(6, 1, "2026-06-01") == 12


def test_max_hole_configurable(monkeypatch):
    from services import tmdb
    from core import config
    monkeypatch.setitem(config.ENV, "SUBHUB_TMDB_MAX_HOLE", "0")
    assert tmdb._max_hole() == 0
    monkeypatch.setitem(config.ENV, "SUBHUB_TMDB_MAX_HOLE", "5")
    assert tmdb._max_hole() == 5


# ── R4-A P1-4：dir 锁表不淘汰持锁键 + 陈旧锁可观测 ───────────────────────
def test_lock_table_never_evicts_held_lock():
    from services import transfer as tf
    t = tf._LockTable(2)
    a, b, c = threading.Lock(), threading.Lock(), threading.Lock()
    t["a"] = a
    t["b"] = b
    assert a.acquire(blocking=False) is True          # a 正在被持有
    t["c"] = c                                        # 触发淘汰
    assert t.get("a") is a                            # 持锁键必须仍在表里
    assert t.get("c") is c
    a.release()


def test_lock_table_evicts_unheld_lock():
    from services import transfer as tf
    t = tf._LockTable(2)
    a, b, c = threading.Lock(), threading.Lock(), threading.Lock()
    t["a"] = a
    t["b"] = b
    t["c"] = c
    assert t.get("a") is None                         # 未持有的最久键被淘汰
    assert len(t) == 2


def test_sub_lock_returns_same_object_for_held_key():
    from services import transfer as tf
    key = "dir:测试|剧|"
    lk = tf._sub_lock(key)
    assert lk.acquire(blocking=False) is True
    try:
        assert tf._sub_lock(key) is lk
    finally:
        lk.release()
    tf._RUN_LOCKS.pop(key, None)


def test_lock_busy_note_reports_held_seconds(monkeypatch):
    from services import transfer as tf
    key = "dir:note|剧|"
    tf._lock_mark(key)
    try:
        note = tf._lock_busy_note(key)
        assert "已持有" in note and "疑似" not in note
    finally:
        tf._lock_unmark(key)


def test_lock_busy_note_flags_stale(monkeypatch):
    from services import transfer as tf
    key = "dir:stale|剧|"
    tf._lock_mark(key)
    monkeypatch.setattr(tf, "_lock_stale_seconds", lambda: 600)
    # 把持有起始时间往前拨 2 小时
    with tf._SUBLOCKS_GUARD:
        tf._LOCK_HELD_AT[key] -= 7200
    try:
        note = tf._lock_busy_note(key)
        assert "疑似后台线程挂起" in note and "重启应用可解除" in note
    finally:
        tf._lock_unmark(key)


def test_lock_busy_note_empty_when_unmarked():
    from services import transfer as tf
    assert tf._lock_busy_note("dir:never|marked|") == ""


def test_plan_invalidate_clears_memory_and_disk(monkeypatch, tmp_path):
    """F-P2-2：执行成功后预演缓存（内存 + 磁盘）必须失效。"""
    from services import transfer as tf
    monkeypatch.setattr(tf, "_PLAN_FILE", str(tmp_path / "plan_cache.json"))
    monkeypatch.setattr(tf, "_PLAN_CACHE", tf.LRUDict(10))
    monkeypatch.setattr(tf, "_PLAN_DISK", None)
    sub = {"id": 77, "name": "某剧", "category": "日番", "media_type": "tv", "season": 1}
    key = tf._plan_key(sub)
    tf._plan_store(key, {"ok": True, "msg": "可补 1 集"})
    assert tf._plan_cache_get(key) is not None
    tf._plan_invalidate(sub)
    assert tf._plan_cache_get(key) is None


def test_dir_lock_key_ignores_share_code():
    """R5C-09：同一分类+目标剧名，不同分享码必须落到同一把目标锁。"""
    from services import transfer as tf
    assert tf._dir_lock_key("国漫", "某剧", "share-a") == tf._dir_lock_key("国漫", "某剧", "share-b")


def test_share_transfer_skip_message_has_note(monkeypatch):
    """抢锁失败时 job 文案带持有时长（可定位「卡在哪个目标」）。"""
    from services import transfer as tf
    key = tf._dir_lock_key("国漫", "某剧", "abc")
    lk = tf._sub_lock(key)
    assert lk.acquire(blocking=False) is True
    tf._lock_mark(key)
    captured = {}
    monkeypatch.setattr(tf, "_final_job_status",
                        lambda jid, status, message, detail=None: captured.update(
                            {"jid": jid, "status": status, "message": message}))
    try:
        tf._run_share_transfer("abc", "rc", "国漫", "某剧", False, job_id=42)
    finally:
        tf._lock_unmark(key)
        lk.release()
    assert captured.get("jid") == 42
    assert captured.get("status") == "skip"
    assert "同一目标正在转存中" in captured.get("message", "")
    assert "已持有" in captured.get("message", "")


# ── R4-E P1-6：/api/tasks 也要瘦身 ───────────────────────────────────────
def test_api_tasks_slims_heavy_detail(monkeypatch):
    from api import tasks
    heavy = {"id": 7, "kind": "subs_batch_plan", "status": "running", "message": "批量预演",
             "detail": {"total": 500, "done": 12, "status": "running",
                        "results": {"%d" % i: {"name": "x" * 200} for i in range(300)}}}
    monkeypatch.setattr(tasks.db, "list_jobs", lambda **kw: [dict(heavy)])
    monkeypatch.setattr(tasks, "_collect_jobs", lambda *a, **kw: [])
    h = _H()
    assert tasks.handle(h, "/api/tasks", "GET", {}, {}) is True
    job = h.obj["jobs"][0]
    assert job["detail"]["truncated"] is True
    assert job["detail"]["total"] == 500 and job["detail"]["done"] == 12
    assert "results" not in job["detail"]
    assert "summary" in h.obj


def test_api_tasks_keeps_light_detail(monkeypatch):
    from api import tasks
    light = {"id": 8, "kind": "reap_apply", "status": "done", "message": "清理完成",
             "detail": {"moved_count": 3}}
    monkeypatch.setattr(tasks.db, "list_jobs", lambda **kw: [dict(light)])
    monkeypatch.setattr(tasks, "_collect_jobs", lambda *a, **kw: [])
    h = _H()
    tasks.handle(h, "/api/tasks", "GET", {}, {})
    assert h.obj["jobs"][0]["detail"] == {"moved_count": 3}


# ── 前端源码守卫（无 js 运行时，用源码断言锁住关键结构） ─────────────────
def test_tasks_js_poll_lifecycle():
    s = _js_code("static/js/pages/tasks.js")
    assert "_sigHash(j.message)" in s                             # P1-7 内容摘要签名
    assert "(j.message || '').length" not in s                    # 旧签名已下线
    assert "data-job-id" in s and "_jobDrawerMine" in s           # P1-1 归属标记
    assert "_inflight" in s                                       # in-flight 守卫
    assert "__jobPollHooked" in s                                 # closeDrawer 钩子
    assert "_jobStopPollIfMine(_myTimer)" in s                    # R5E-01 轮询只停自己这一代


def test_organize_js_separate_timers():
    s = _js_code("static/js/pages/organize.js")
    assert "ORG.timer" not in s                                   # P1-2 共享句柄已拆
    assert "ORG.auditTimer" in s and "ORG.applyTimer" in s
    assert "orgStopAuditPoll" in s and "orgStopApplyPoll" in s
    assert "ORG.applyGen" in s


def test_reap_js_reads_paged_result():
    # R5-G-04：断言必须落在去注释源码与真实调用点上——旧写法只看未去注释源码里
    # 是否出现函数名/接口字符串，函数定义或注释本身即可满足。
    s = _js_code("static/js/pages/reap.js")
    assert "_reapResultText(jid)" in s                            # P1-3/P1-4 真实调用
    assert "/api/reap/result" in s and "limit=2000" in s
    assert "reapAsync('/api/reap/scan'" in s
    assert "reapAsync('/api/reap/preview'" in s


def test_subs_js_selection_keeps_archived():
    s = _src("static/js/pages/subs.js")
    assert "SUBARCH.map(x => int(x.id))" in s                     # P1-5
