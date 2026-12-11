"""task-42 P2 修复回归：A-10 connx SAVEPOINT / A-11 _PLAN_BUSY 加锁 /
A-12 _run_pan jid 初始化 / A-14 通知游标分页 / A-08 旧直转链 strm_ok。

纯本地：DB 走 conftest 临时库；网络/重计算 monkeypatch。
"""
import time

import pytest


class _H:
    def __init__(self):
        self.code = None
        self.obj = None

    def _json(self, code, obj):
        self.code = code
        self.obj = obj


def _ins_notif(db, ts, text, kind="pan_run", target="", level="ok"):
    with db.connx() as c:
        c.execute("INSERT INTO notif(ts,level,text,kind,target,read) VALUES(?,?,?,?,?,0)",
                  (ts, level, text, kind, target))


# ── A-10：connx SAVEPOINT 嵌套事务 ──────────────────────────────────────────
def test_a10_nested_inner_rollback_outer_commit(fresh_db):
    db = fresh_db
    with db.connx() as c:
        c.execute("INSERT INTO notif(ts,level,text,kind,target,read) VALUES('t','ok','OUTER','','',0)")
        with pytest.raises(RuntimeError):
            with db.connx() as c2:
                c2.execute("INSERT INTO notif(ts,level,text,kind,target,read) VALUES('t','ok','INNER','','',0)")
                raise RuntimeError("boom")
        # 内层已回滚到存档点，外层应仍可继续
        c.execute("INSERT INTO notif(ts,level,text,kind,target,read) VALUES('t','ok','OUTER2','','',0)")
    texts = [r["text"] for r in db.list_notifs(100)]
    assert "OUTER" in texts and "OUTER2" in texts
    assert "INNER" not in texts  # 内层异常只回滚自身


def test_a10_depth0_commit_and_batch_helpers_no_explicit_begin(fresh_db):
    db = fresh_db
    sid = int(db.add_pan_sub("TxA", "TxA", "tv"))
    # 这些函数已移除内部显式 BEGIN/commit，依赖 connx 的 depth0 自动提交
    assert db.set_pan_subs_enabled([sid], 0) == 1
    assert db.get_pan_sub(sid)["enabled"] == 0
    assert db.set_pan_subs_enabled([sid], 1) == 1
    assert db.get_pan_sub(sid)["enabled"] == 1
    rows = db.add_pan_run_jobs([(sid, "TxA")])
    assert rows and rows[0][1]
    jid = rows[0][1]
    assert db.delete_jobs([jid]) == 1
    assert db.delete_pan_subs([sid]) == 1
    assert db.get_pan_sub(sid) is None


# ── A-11：_PLAN_BUSY check-add 加锁，同 key 只跑一个后台计算 ───────────────────
def test_a11_plan_bg_single_flight(fresh_db, monkeypatch):
    from services import transfer
    calls = {"n": 0}

    def _fake_compute(sub, apply=False):
        calls["n"] += 1
        time.sleep(0.15)
        return {"ok": True}

    monkeypatch.setattr(transfer, "_plan_compute", _fake_compute)
    monkeypatch.setattr(transfer, "_plan_store", lambda key, res: None)
    key = "TEST-A11-UNIQUE-KEY"
    sub = {"id": 1, "name": "并发", "keyword": "并发"}
    # 并发触发同一 key 两次：只应启动一个后台计算
    transfer._plan_bg(sub, key)
    transfer._plan_bg(sub, key)
    time.sleep(0.4)
    assert calls["n"] == 1
    assert key not in transfer._PLAN_BUSY


# ── A-12：_run_pan 在 try 前初始化 jid，add_job 抛异常不掩盖原始错误 ─────────
def test_a12_add_job_failure_no_nameerror(fresh_db, monkeypatch):
    from services import transfer
    db = fresh_db
    sid = int(db.add_pan_sub("AddFail", "AddFail", "tv"))
    # 隔离：清理进程内孤儿/租约/锁映射（sid 在各用例 fresh_db 复用，避免跨用例残留）
    for _m in ('_ORPHAN', '_LEASE_KEEP', '_RUN_LOCKS'):
        _d = getattr(transfer, _m, None)
        if hasattr(_d, 'pop'):
            _d.pop(sid, None)
    monkeypatch.setattr(transfer, "run_max_seconds", lambda: 5)

    def _boom(*a, **k):
        raise RuntimeError("addjob boom")

    monkeypatch.setattr(transfer.db, "add_job", _boom)
    called = {"n": 0}

    def _ft(sub, apply):
        called["n"] += 1
        return {"ok": True, "moved": ["S01E01"]}

    monkeypatch.setattr(transfer, "_transfer", _ft)
    # 不应因 jid 未定义而抛 NameError
    transfer._run_pan(sid, True)
    assert called["n"] == 1
    assert db.get_pan_sub(sid)["last_status"] in ("ok", "uptodate", "partial")


def test_a12_add_job_fail_and_transfer_error_preserves_original(fresh_db, monkeypatch):
    from services import transfer
    db = fresh_db
    sid = int(db.add_pan_sub("AddFail2", "AddFail2", "tv"))
    # 隔离：清理进程内孤儿/租约/锁映射（sid 在各用例 fresh_db 复用，避免跨用例残留）
    for _m in ('_ORPHAN', '_LEASE_KEEP', '_RUN_LOCKS'):
        _d = getattr(transfer, _m, None)
        if hasattr(_d, 'pop'):
            _d.pop(sid, None)
    monkeypatch.setattr(transfer, "run_max_seconds", lambda: 5)

    def _boom(*a, **k):
        raise RuntimeError("addjob boom")

    monkeypatch.setattr(transfer.db, "add_job", _boom)

    def _ft(sub, apply):
        raise ValueError("ORIGINAL transfer error")

    monkeypatch.setattr(transfer, "_transfer", _ft)
    transfer._run_pan(sid, True)
    row = db.get_pan_sub(sid)
    # 原始转存异常应体现为 error 状态，而不是被 add_job 的 NameError/异常掩盖
    assert row["last_status"] == "error"


# ── A-14：通知派生项与持久化项统一 (ts,id) 游标分页 ───────────────────────────
def _mk_notifs(db, n):
    base = time.time()
    for i in range(n):
        ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(base - i))
        _ins_notif(db, ts, "N%02d" % i, kind="pan_archive", target="t%d" % i)


def test_a14_cursor_pagination_no_dup_count_consistent(fresh_db):
    from api import subs as subsapi
    db = fresh_db
    _mk_notifs(db, 25)
    h = _H()
    subsapi.handle(h, "/api/notifications", "GET", {"limit": ["10"]}, {})
    assert h.code == 200
    page1 = h.obj["items"]
    assert len(page1) == 10 and h.obj["count"] == len(page1)
    # 降序
    assert all(page1[i]["ts"] >= page1[i + 1]["ts"] for i in range(len(page1) - 1))
    seen = {str(x["id"]) for x in page1}
    last = page1[-1]
    # 用游标取下一页，不得与第一页重叠
    q2 = {"limit": ["10"], "before_ts": [str(last["ts"])], "before_id": [str(int(last["id"]))]}
    h2 = _H()
    subsapi.handle(h2, "/api/notifications", "GET", q2, {})
    page2 = h2.obj["items"]
    assert h2.obj["count"] == len(page2) == 10
    assert not ({str(x["id"]) for x in page2} & seen)
    assert all(str(x["ts"]) <= str(last["ts"]) for x in page2)


def test_a14_derived_merged_single_page(fresh_db):
    from api import subs as subsapi
    db = fresh_db
    # 两条持久化通知 + 一条近 24h 的失败 job（派生项）
    now_epoch = time.time()
    ts_old = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now_epoch - 60))
    ts_new = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now_epoch - 10))
    _ins_notif(db, ts_old, "PERSIST-OLD", kind="pan_archive", target="a")
    _ins_notif(db, ts_new, "PERSIST-NEW", kind="pan_archive", target="b")
    db.add_job("pan_run", "DerivedX", "fail", "派生失败项")  # ts=now，派生项
    h = _H()
    subsapi.handle(h, "/api/notifications", "GET", {"limit": ["100"]}, {})
    items = h.obj["items"]
    assert h.obj["count"] == len(items)
    texts = [str(x.get("text")) for x in items]
    assert any("PERSIST-NEW" in t for t in texts)
    assert any("派生失败项" in t or "DerivedX" in t for t in texts)
    # 派生项不重复：同一 job 只出现一次
    derived = [x for x in items if x.get("derived")]
    assert len(derived) == len({str(x.get("id")) for x in derived})
