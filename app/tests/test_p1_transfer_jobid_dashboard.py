# P1-09 转存接口回传 job_id + P1-12 dashboard「需处理」统一口径
# 只读/可注入依赖：DB 用 fresh_db 临时库，外部依赖全部 monkeypatch，不触网络/真实转存。


class _H:
    def __init__(self):
        self.code = None
        self.obj = None

    def _json(self, code, obj):
        self.code = code
        self.obj = obj


# ---------------- P1-09：/api/pan/transfer 返回 job_id ----------------

def test_transfer_share_returns_job_id(fresh_db, monkeypatch):
    from api import subs as subsapi
    db = fresh_db
    captured = {}

    def fake_submit(fn, *a, **k):
        captured["fn"] = fn
        captured["k"] = dict(k)
        return True

    monkeypatch.setattr(subsapi, "_submit_run", fake_submit)
    h = _H()
    subsapi.handle(h, "/api/pan/transfer", "POST", {},
                   {"shareCode": "SC", "name": "剧名", "apply": True})
    assert h.code == 200
    jid = h.obj.get("job_id")
    assert isinstance(jid, int) and jid > 0
    assert h.obj.get("job") == jid                       # 兼容旧 job 字段
    assert h.obj.get("started") is True
    row = db.get_job(jid)
    assert row and row["status"] == "queued"             # 预建行存在且未跑
    assert captured["k"].get("job_id") == jid            # 透传给 transfer 运行函数
    assert captured["k"].get("sid", None) is None


def test_transfer_selective_returns_job_id(fresh_db, monkeypatch):
    from api import subs as subsapi
    db = fresh_db
    captured = {}

    def fake_submit(fn, *a, **k):
        captured["k"] = dict(k)
        return True

    monkeypatch.setattr(subsapi, "_submit_run", fake_submit)
    h = _H()
    subsapi.handle(h, "/api/pan/transfer", "POST", {},
                   {"shareCode": "SC", "name": "剧名", "picks": ["01.mkv"], "apply": True})
    assert h.code == 200 and h.obj.get("selective") is True and h.obj.get("count") == 1
    jid = h.obj.get("job_id")
    assert isinstance(jid, int) and jid > 0
    assert captured["k"].get("job_id") == jid
    assert db.get_job(jid)["status"] == "queued"


def test_transfer_queue_full_marks_job_failed(fresh_db, monkeypatch):
    from api import subs as subsapi
    db = fresh_db
    monkeypatch.setattr(subsapi, "_submit_run", lambda fn, *a, **k: False)
    h = _H()
    subsapi.handle(h, "/api/pan/transfer", "POST", {},
                   {"shareCode": "SC", "name": "剧名", "apply": True})
    assert h.code == 429
    jid = h.obj.get("job_id")
    assert isinstance(jid, int) and jid > 0
    row = db.get_job(jid)
    assert row and row["status"] == "fail"               # 预建行回写 fail，不留永久 queued


def test_run_share_transfer_reuses_precreated_job(fresh_db, monkeypatch):
    from services import transfer as T
    db = fresh_db
    jid = db.add_job("pan_transfer", "tgt", "queued", "排队中")
    n0 = len(db.list_jobs(500))                          # 仅预建这一行
    monkeypatch.setattr(T, "_transfer_share", lambda *a, **k: {"ok": True, "msg": "ok"})
    monkeypatch.setattr(T, "_set_cur_job", lambda *a, **k: None)
    monkeypatch.setattr(T, "is_cancelled", lambda *a, **k: False)
    monkeypatch.setattr(T, "clear_cancel_job", lambda *a, **k: None)
    T._run_share_transfer("sc", "rc", "cat", "tgt", True, job_id=jid)
    assert len(db.list_jobs(500)) == n0                  # 未新建 job 行
    assert db.get_job(jid)["status"] == "done"


def test_run_selective_transfer_reuses_precreated_job(fresh_db, monkeypatch):
    from services import transfer as T
    db = fresh_db
    jid = db.add_job("pan_transfer", "tgt", "queued", "排队中")
    n0 = len(db.list_jobs(500))
    monkeypatch.setattr(T, "_selective_transfer", lambda *a, **k: {"ok": True, "msg": "ok"})
    monkeypatch.setattr(T, "_set_cur_job", lambda *a, **k: None)
    monkeypatch.setattr(T, "is_cancelled", lambda *a, **k: False)
    monkeypatch.setattr(T, "clear_cancel_job", lambda *a, **k: None)
    T._run_selective_transfer("sc", "rc", "cat", "tgt", ["01.mkv"], True, job_id=jid)
    assert len(db.list_jobs(500)) == n0
    assert db.get_job(jid)["status"] == "done"


# ---------------- P1-12：dashboard subs_todo / subs_broken 口径 ----------------

def _mk_sub(db, status):
    sid = db.add_pan_sub(name="s_" + status, keyword="k_" + status, category="动画电影")
    db.set_pan_sched(sid, last_status=status)
    return sid


def test_dashboard_subs_todo_and_broken_counts(monkeypatch):
    from api import dashboard as dashapi
    # 每条带 completion；缺集（expected>0 && !complete）应计入，完整/未开播不计。
    def row(i, status, comp=None, enabled=1):
        return {"id": i, "name": "s%d" % i, "category": "动画电影", "enabled": enabled,
                "archived": 0, "last_status": status, "completion": comp or {}}
    inc = {"expected": 12, "complete": False, "missing": 2, "extra": 0}
    full = {"expected": 12, "complete": True, "missing": 0, "extra": 0}
    rows = [
        row(1, "fail", inc), row(2, "error", inc), row(3, "timeout", inc),
        row(4, "interrupted", inc), row(5, "noreuse", inc), row(6, "noepisode", inc),
        row(7, "nosource", inc), row(8, "partial", inc),
        row(9, "done", full), row(10, "idle", {}),
    ]
    monkeypatch.setattr(dashapi.db, "list_pan_subs", lambda: rows)
    monkeypatch.setattr(dashapi.db, "list_jobs", lambda n=200: [])
    monkeypatch.setattr(dashapi, "_fill_completion", lambda s: s.get("completion") or {})
    st = dashapi._stats()
    # subs_broken 仅真实异常态：fail/error/timeout/interrupted
    assert st["subs_broken"] == 4
    # subs_todo = 需处理集合：fail/error/timeout/interrupted/noreuse/noepisode/nosource/partial = 8
    assert st["subs_todo"] == 8
    todo = set(st["subs_todo_statuses"])
    assert {"fail", "error", "timeout", "interrupted",
            "noreuse", "noepisode", "nosource", "partial"} <= todo
    # done/idle 不计入 todo
    assert "done" not in todo and "idle" not in todo


def test_dashboard_endpoint_exposes_subs_todo(fresh_db, monkeypatch):
    from api import dashboard as dashapi
    db = fresh_db
    monkeypatch.setattr(dashapi, "_fill_completion", lambda s: {})
    _mk_sub(db, "fail")
    _mk_sub(db, "nosource")
    _mk_sub(db, "done")
    h = _H()
    dashapi.handle(h, "/api/dashboard", "GET", {}, None)
    assert h.code == 200
    stats = h.obj["stats"]
    assert stats["subs_broken"] == 1          # 仅 fail
    assert stats["subs_todo"] == 2            # fail + nosource
    assert "subs_todo_statuses" in stats


def test_dashboard_excludes_archived_from_todo_broken_pending(monkeypatch):
    # 订阅页「需处理」chip 只统计未归档启用订阅；dashboard 的 broken/todo/pending/status_counts 必须对齐，
    # archived=1 的行不得进入计数；subs_count 仍保留全量。
    from api import dashboard as dashapi
    inc = {"expected": 12, "complete": False, "missing": 2, "extra": 0}
    full = {"expected": 12, "complete": True, "missing": 0, "extra": 0}
    rows = [
        # active（未归档）
        {"id": 1, "name": "fail", "enabled": 1, "archived": 0, "last_status": "fail", "completion": inc},
        {"id": 2, "name": "nosource", "enabled": 1, "archived": 0, "last_status": "nosource", "completion": inc},
        {"id": 3, "name": "partial", "enabled": 1, "archived": 0, "last_status": "partial", "completion": inc},
        {"id": 4, "name": "done", "enabled": 1, "archived": 0, "last_status": "done", "completion": full},
        # archived 旧订阅（本应被排除，否则会虚增）
        {"id": 5, "name": "af", "enabled": 1, "archived": 1, "last_status": "fail", "completion": inc},
        {"id": 6, "name": "ae", "enabled": 1, "archived": 1, "last_status": "error", "completion": inc},
        {"id": 7, "name": "an", "enabled": 1, "archived": 1, "last_status": "nosource", "completion": inc},
        {"id": 8, "name": "ap", "enabled": 1, "archived": 1, "last_status": "partial", "completion": inc},
        {"id": 9, "name": "ar", "enabled": 1, "archived": 1, "last_status": "noreuse", "completion": inc},
    ]
    monkeypatch.setattr(dashapi.db, "list_pan_subs", lambda: rows)
    monkeypatch.setattr(dashapi.db, "list_jobs", lambda n=200: [])
    monkeypatch.setattr(dashapi, "_fill_completion", lambda s: s.get("completion") or {})
    st = dashapi._stats()
    assert st["subs_count"] == 9              # 全量 4 active + 5 archived
    assert st["subs_broken"] == 1             # 仅 active 的 fail（archived 的 fail/error 不计）
    assert st["subs_todo"] == 3               # active fail + nosource + partial（archived 全排除）
    assert st["subs_pending"] == 2            # active partial + nosource
    sc = st["status_counts"]                  # 基于 active
    assert sc.get("partial") == 1 and sc.get("nosource") == 1 and sc.get("fail") == 1
    assert sc.get("done") == 1
    assert "error" not in sc and "noreuse" not in sc   # archived-only 状态不应出现


def test_subs_todo_counts_completion_missing_even_status_ok(monkeypatch):
    # 关键口径：last_status=ok/uptodate 但 completion.expected>0 && !complete（缺 N 集）也应计入「需处理」；
    # 以及停用订阅仅在 complete&&extra>0 时计入；running/stopped 不计；archived 不计。
    from api import dashboard as dashapi
    rows = [
        {"id": 1, "name": "a", "category": "动画电影", "enabled": 1, "archived": 0,
         "last_status": "ok", "completion": {"expected": 12, "complete": False, "missing": 3, "extra": 0}},   # 缺 3 集 → 计入
        {"id": 2, "name": "b", "enabled": 1, "archived": 0,
         "last_status": "uptodate", "completion": {"expected": 12, "complete": True, "missing": 0, "extra": 0}},  # 完整 → 不计
        {"id": 3, "name": "c", "enabled": 1, "archived": 0,
         "last_status": "ok", "completion": {"expected": 12, "complete": True, "missing": 0, "extra": 2}},   # 库内多 2 集 → warn 计入
        {"id": 4, "name": "d", "enabled": 0, "archived": 0,
         "last_status": "stopped", "completion": {"expected": 12, "complete": False, "missing": 5}},        # 停用+未完成 → 不计
        {"id": 5, "name": "e", "enabled": 0, "archived": 0,
         "last_status": "done", "completion": {"expected": 12, "complete": True, "extra": 1}},               # 停用（即使完成多集）→ 与前端一致不计
        {"id": 6, "name": "f", "enabled": 1, "archived": 0,
         "last_status": "running", "completion": {"expected": 12, "complete": False, "missing": 5}},        # 运行中 → 不计
        {"id": 7, "name": "g", "enabled": 1, "archived": 1,
         "last_status": "fail", "completion": {"expected": 12, "complete": False, "missing": 5}},            # 已归档 → 排除
    ]
    monkeypatch.setattr(dashapi.db, "list_pan_subs", lambda: rows)
    monkeypatch.setattr(dashapi.db, "list_jobs", lambda n=200: [])
    monkeypatch.setattr(dashapi, "_fill_completion", lambda s: s.get("completion") or {})
    st = dashapi._stats()
    assert st["subs_count"] == 7               # 全量
    # 停用订阅一律不计（含 complete+extra>0），与前端 updateSubChips 只遍历 enabled 订阅一致：
    assert not dashapi._needs_attention({"enabled": 0, "completion": {"complete": True, "extra": 3}})
    assert not dashapi._needs_attention({"enabled": 0, "completion": {"complete": False, "expected": 12, "missing": 5}})
    assert st["subs_todo"] == 2                # id1(缺集) + id3(多集)；id5 停用不计、id4 停用不计、id6 运行中不计
    assert st["subs_broken"] == 0              # active 无 fail/error/timeout/interrupted（id7 archived 排除）


def test_fill_completion_is_cache_only_no_describe(monkeypatch):
    # P1-12 收尾：_fill_completion 只读 substat._CACHE（同 key + TTL 内），绝不调用 describe，
    # 避免 dashboard 冷缓存阻塞（2.21.92 曾实测 57s）。
    import time as _t
    from api import dashboard as dashapi
    from services import substat

    called = {"n": 0}

    def _boom(*a, **k):
        called["n"] += 1
        return {"completion": {"expected": 1, "complete": False, "missing": 1}}

    monkeypatch.setattr(substat, "describe", _boom)

    # 1) 未命中缓存：返回 {} 且不调用 describe
    s = {"id": 987654, "name": "ColdShowNeverCached", "category": "动画电影", "media_type": "tv", "season": 1}
    assert dashapi._fill_completion(s) == {}
    assert called["n"] == 0

    # 2) TTL 内命中：直接返回缓存 completion，仍不调用 describe
    ck = (987654, "ColdShowNeverCached", "动画电影", "tv", 1)
    substat._CACHE[ck] = ({"completion": {"expected": 5, "complete": False, "missing": 2}}, _t.time())
    got = dashapi._fill_completion(s)
    assert got.get("expected") == 5 and got.get("missing") == 2
    assert called["n"] == 0

    # 3) 过期缓存：视为未命中 → {}
    substat._CACHE[ck] = ({"completion": {"expected": 5}}, _t.time() - 99999)
    assert dashapi._fill_completion(s) == {}
    assert called["n"] == 0
