"""task-11 小尾巴收口：侧栏心跳/复核status/job_id关联/连接复用/sync池 验证。

覆盖：
- resolve_review 后 job.status='done' 且 review=0、stage='done'
- record_item 带 job_id 写入可读回；合并更新时 job_id=0 不清空原 job_id
- _find_review_item 传 job_id 时优先按 job_id 命中
- connx 同线程复用同一连接(is)；嵌套 connx 外层统一提交；异常回滚
- _SYNC_PLAN_POOL 存在且 _max_workers>=2
"""
import pytest


# ── 1. resolve_review 收口 job.status ────────────────────────────────
def test_resolve_review_sets_job_done(fresh_db):
    """有台账行时：修正写回 transferred_item，job 收口为 done/review=0。"""
    db = fresh_db
    jid = db.add_job("pan_run", "tg", "manual_review", "待复核",
                     detail={"raw_name": "X.mp4", "path": "/p"}, sid=0, stage="manual_review")
    db.flag_review(jid, "待人工复核", {"raw_name": "X.mp4", "path": "/p"})
    db.record_item("h1", "X.mp4", raw_name="X.mp4", job_id=int(jid))
    with db.connx() as c:
        before = dict(c.execute("SELECT review FROM job WHERE id=?", (int(jid),)).fetchone())
    assert int(before["review"]) == 1

    res = db.resolve_review(jid, season=2, episode=3)
    assert res and res.get("ok") is True, res
    assert int(res.get("updated") or 0) == 1, res

    with db.connx() as c:
        jr = dict(c.execute("SELECT status, review, stage FROM job WHERE id=?", (int(jid),)).fetchone())
        it = dict(c.execute("SELECT season, episode FROM transferred_item WHERE job_id=?",
                            (int(jid),)).fetchone())
    assert jr["status"] == "done", jr
    assert int(jr["review"]) == 0, jr
    assert jr["stage"] == "done", jr
    assert int(it["season"]) == 2 and int(it["episode"]) == 3, it


def test_resolve_review_keeps_review_open_without_ledger_row(fresh_db):
    """提交了修正但找不到台账行：ok=False + 保留 review=1，禁止静默丢用户修正。"""
    db = fresh_db
    jid = db.add_job("pan_run", "tg", "manual_review", "待复核",
                     detail={"raw_name": "X.mp4", "path": "/p"}, sid=0, stage="manual_review")
    db.flag_review(jid, "待人工复核", {"raw_name": "X.mp4", "path": "/p"})

    res = db.resolve_review(jid, season=2, episode=3)
    assert res and res.get("ok") is False, res
    assert res.get("code") == "no_ledger_item", res
    assert int(res.get("updated") or 0) == 0, res

    with db.connx() as c:
        jr = dict(c.execute("SELECT status, review, stage FROM job WHERE id=?", (int(jid),)).fetchone())
    assert int(jr["review"]) == 1, jr
    assert jr["status"] != "done", jr
    assert jr["stage"] != "done", jr


def test_resolve_review_dismiss_without_fix_closes_review(fresh_db):
    """未提交任何修正（纯关闭）：无台账行也照常解除复核并收口 done。"""
    db = fresh_db
    jid = db.add_job("pan_run", "tg", "manual_review", "待复核",
                     detail={"raw_name": "X.mp4", "path": "/p"}, sid=0, stage="manual_review")
    db.flag_review(jid, "待人工复核", {"raw_name": "X.mp4", "path": "/p"})

    res = db.resolve_review(jid)
    assert res and res.get("ok") is True, res

    with db.connx() as c:
        jr = dict(c.execute("SELECT status, review, stage FROM job WHERE id=?", (int(jid),)).fetchone())
    assert jr["status"] == "done", jr
    assert int(jr["review"]) == 0, jr
    assert jr["stage"] == "done", jr


# ── 2. record_item job_id 写入 / 合并不清空 ──────────────────────────
def test_record_item_job_id(fresh_db):
    db = fresh_db
    db.record_item("hashA", "nameA", job_id=42)
    with db.connx() as c:
        r = dict(c.execute("SELECT job_id FROM transferred_item WHERE share_hash=? AND name=?",
                           ("hashA", "nameA")).fetchone())
    assert int(r["job_id"]) == 42, r

    # 再次落账（合并更新）但 job_id=0 → 保留原 42，不清空
    db.record_item("hashA", "nameA", cd2_path="/new", job_id=0)
    with db.connx() as c:
        r2 = dict(c.execute("SELECT job_id, cd2_path FROM transferred_item WHERE share_hash=? AND name=?",
                            ("hashA", "nameA")).fetchone())
    assert int(r2["job_id"]) == 42, r2
    assert r2["cd2_path"] == "/new", r2


# ── 3. _find_review_item 优先按 job_id 命中 ─────────────────────────
def test_find_review_item_by_job_id(fresh_db):
    db = fresh_db
    # item1：job_id=7，raw_name 相同；item2：job_id=0、id 更大（默认按 raw_name 会先命中它）
    db.record_item("hA", "nA", raw_name="rawA", job_id=7)
    db.record_item("hB", "nB", raw_name="rawA", job_id=0)
    with db.connx() as c:
        it = db._find_review_item(c, 0, "rawA", "", job_id=7)
    assert it is not None
    assert it["name"] == "nA", it   # 按 job_id 命中，而非后插入的 nB
    assert int(it["job_id"]) == 7, it


# ── 4. connx 连接复用 / 嵌套提交 / 异常回滚 ─────────────────────────
def test_connx_reuse_and_nested(fresh_db):
    db = fresh_db
    # 同线程两次 connx 返回同一连接对象
    with db.connx() as c1:
        pass
    with db.connx() as c2:
        pass
    assert c1 is c2

    # 建一个干净表（独立事务先提交）
    with db.connx() as c:
        c.execute("CREATE TABLE IF NOT EXISTS _t (x INTEGER)")

    # 嵌套：外层包内层，内层不单独提交；外层提交后数据持久
    with db.connx() as outer:
        outer.execute("INSERT INTO _t VALUES (1)")
        with db.connx() as inner:
            assert inner is outer
            inner.execute("INSERT INTO _t VALUES (2)")
    conn = db.conn()
    try:
        rows = [r[0] for r in conn.execute("SELECT x FROM _t ORDER BY x")]
    finally:
        conn.close()
    assert rows == [1, 2], rows

    # 异常回滚：外层抛异常，内外层写入都不落库
    with pytest.raises(RuntimeError):
        with db.connx() as outer2:
            outer2.execute("INSERT INTO _t VALUES (3)")
            with db.connx() as inner2:
                inner2.execute("INSERT INTO _t VALUES (4)")
            raise RuntimeError("boom")
    conn = db.conn()
    try:
        rows2 = [r[0] for r in conn.execute("SELECT x FROM _t ORDER BY x")]
    finally:
        conn.close()
    assert rows2 == [1, 2], rows2  # 3/4 已被回滚


# ── 5. _SYNC_PLAN_POOL 并发>=2 且已注册 ─────────────────────────────
def test_sync_plan_pool_registered(fresh_db):
    from api import subs as subsapi
    pool = getattr(subsapi, "_SYNC_PLAN_POOL", None)
    assert pool is not None
    assert pool._max_workers >= 2, pool._max_workers
    # 已纳入 _shutdown_pools 的关闭集合（_shutdown_pools 内联元组包含其名）
    import inspect
    src = inspect.getsource(subsapi._shutdown_pools)
    assert "_SYNC_PLAN_POOL" in src, src


if __name__ == "__main__":
    # 直跑时显式使用临时库，避免绕过 conftest 写真实 subhub.db
    import os as _os
    import tempfile as _tf
    _d = _tf.mkdtemp(prefix="subhub-dirrun-")
    _os.environ.setdefault("SUBHUB_ENV", _os.path.join(_d, ".env"))
    _os.environ.setdefault("SUBHUB_DB", _os.path.join(_d, "subhub.db"))
    pytest.main([__file__, "-q"])
