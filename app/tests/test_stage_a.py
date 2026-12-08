"""阶段 A：transferred_item 幂等台账 + job.stage 编排阶段 + manual_review 标记。

覆盖点：
  1. 台账唯一键（share_hash + 规范名）幂等，重复落账只刷新不新增；
  2. 同一规范名来自不同分享视为两条记录（跨分享可追溯）；
  3. 缺 share_hash / 缺 name 不落账（避免脏键）；
  4. job.stage 由 status 自动映射，organizing 可显式覆盖；
  5. flag_review 进入人工复核队列（review=1 + stage=manual_review）；
  6. _share_hash 对同分享稳定、对转存码变化敏感。
"""


def _stage(db, jid):
    with db.connx() as c:
        r = c.execute("SELECT stage, review FROM job WHERE id=?", (jid,)).fetchone()
    return dict(r) if r else {}


def test_record_item_idempotent(fresh_db):
    db = fresh_db
    assert db.record_item("h1", "剧 - S01E01.mkv", source="123", sid=7,
                          raw_name="raw01.mkv", season=1, episode=1,
                          category="日番", cd2_path="/x/剧 - S01E01.mkv", file_id="f1") is True
    # 同一分享同一规范名：只刷新，不新增
    assert db.record_item("h1", "剧 - S01E01.mkv", cd2_path="/x/剧 - S01E01.mkv") is False
    st = db.item_stats()
    assert st["total"] == 1 and st["subs"] == 1
    it = db.item_get("h1", "剧 - S01E01.mkv")
    assert it["episode"] == 1 and it["file_id"] == "f1" and it["category"] == "日番"


def test_record_item_same_name_other_share(fresh_db):
    db = fresh_db
    db.record_item("h1", "剧 - S01E01.mkv")
    db.record_item("h2", "剧 - S01E01.mkv")
    assert db.item_stats()["total"] == 2
    assert len(db.list_items(limit=10)) == 2


def test_record_item_rejects_incomplete_keys(fresh_db):
    db = fresh_db
    assert db.record_item("", "x.mkv") is False
    assert db.record_item("h", "") is False
    assert db.item_stats()["total"] == 0


def test_stage_derivation(fresh_db):
    db = fresh_db
    jid = db.add_job("pan_run", "t", "running", "go")
    assert _stage(db, jid)["stage"] == "running"  # D-14：stage 默认跟随 status
    db.set_job_stage(jid, "organizing")
    assert _stage(db, jid)["stage"] == "organizing"
    db.update_job(jid, "done", "ok")
    assert _stage(db, jid)["stage"] == "done"
    jid2 = db.add_job("pan_run", "t2", "running", "go")
    db.update_job(jid2, "fail", "boom")
    assert _stage(db, jid2)["stage"] == "failed"
    jid3 = db.add_job("pan_run", "t3", "running", "go")
    db.update_job(jid3, "timeout", "slow")
    assert _stage(db, jid3)["stage"] == "failed"


def test_flag_review_queue(fresh_db):
    db = fresh_db
    jid = db.add_job("pan_run", "x", "running", "go")
    assert db.review_jobs() == []
    db.flag_review(jid, "待人工复核：x.mkv", {"raw_name": "x.mkv"})
    rows = db.review_jobs()
    assert len(rows) == 1
    assert int(rows[0]["review"]) == 1 and rows[0]["stage"] == "manual_review"
    assert "待人工复核" in rows[0]["message"]
    # manual_review 作为 status 时同样自动置 review
    jid2 = db.add_job("pan_run", "y", "running", "go")
    db.update_job(jid2, "manual_review", "need eyes")
    assert int(_stage(db, jid2)["review"]) == 1
    assert len(db.review_jobs()) == 2


def test_share_hash_stability():
    from services import transfer
    a = {"via": "123", "shareCode": "abc", "receiveCode": "1"}
    assert transfer._share_hash(a) == transfer._share_hash(dict(a))
    assert transfer._share_hash(a) != transfer._share_hash(
        {"via": "123", "shareCode": "abc", "receiveCode": "2"})
    assert transfer._share_hash({}) == ""
    assert transfer._share_hash({"shareCode": "abc"}) != ""


def test_cur_job_reads_attached_id():
    from services import transfer
    # 线程上下文在同进程的其它用例里可能残留，先显式清空
    transfer._CUR.tok = ""
    transfer._CUR.jid = 0
    transfer._set_cur_sid(11)
    assert transfer._cur_job() == 0 and transfer._cur_sid() == 11
    transfer._set_cur_jobid(99)
    assert transfer._cur_job() == 99 and transfer._cur_sid() == 11  # tok 未被覆盖
    transfer._CUR.jid = 0
