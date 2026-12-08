"""P2-4 复核：db 层 list_review_items / resolve_review 关联与写回。"""


def _seed(fresh_db):
    db = fresh_db
    sid = db.add_pan_sub("复核剧", "复核", "日番")
    db.record_item("shareA", "剧名.S01E01.2160p.mkv", source="123", sid=sid,
                   raw_name="原始分享名", season=1, episode=1, category="tv",
                   cd2_path="/media/tv/复核剧/原始文件.mkv")
    jid = db.add_job("pan_transfer", "原始分享名", "partial", "集号解析失败", sid=sid)
    db.flag_review(jid, "待人工复核：原始分享名 未生成规范名（集号解析失败）",
                   {"raw_name": "原始分享名", "category": "tv", "path": "/media/tv/复核剧/原始文件.mkv"})
    return db, sid, jid


def test_list_review_items_links_item(fresh_db):
    db, sid, jid = _seed(fresh_db)
    items = db.list_review_items(100)
    assert len(items) == 1
    it = items[0]
    assert int(it["job_id"]) == int(jid)
    assert it["raw_name"] == "原始分享名"
    assert it["item_id"] > 0
    assert it["name"] == "剧名.S01E01.2160p.mkv"
    assert int(it["season"]) == 1 and int(it["episode"]) == 1
    assert it["cd2_path"] == "/media/tv/复核剧/原始文件.mkv"


def test_resolve_review_writes_back_and_clears(fresh_db):
    db, sid, jid = _seed(fresh_db)
    assert db.review_count() == 1
    res = db.resolve_review(jid, season=2, episode=5,
                            name="复核剧 S02E05 2160p.mkv",
                            path="/media/tv/复核剧/复核剧 S02E05 2160p.mkv")
    assert res and res["ok"] and int(res["job_id"]) == int(jid)
    assert db.review_count() == 0
    with db.connx() as c:
        row = dict(c.execute("SELECT * FROM transferred_item WHERE share_hash='shareA'").fetchone())
    assert int(row["season"]) == 2 and int(row["episode"]) == 5
    assert row["name"] == "复核剧 S02E05 2160p.mkv"
    assert row["cd2_path"] == "/media/tv/复核剧/复核剧 S02E05 2160p.mkv"


def test_resolve_review_missing_job(fresh_db):
    db = fresh_db
    assert db.resolve_review(999999) is None


def test_review_name_conflict_keeps_episode(fresh_db):
    """重名撞 UNIQUE(share_hash,name) 时仍写回集号，不整事务回滚。"""
    db = fresh_db
    sid = db.add_pan_sub("冲突剧", "冲突", "日番")
    db.record_item("shareB", "占位名A.mkv", sid=sid, raw_name="原始A", season=1, episode=1, category="tv")
    db.record_item("shareB", "占位名B.mkv", sid=sid, raw_name="原始B", season=1, episode=1, category="tv")
    jid = db.add_job("pan_transfer", "原始B", "partial", "x", sid=sid)
    db.flag_review(jid, "待人工复核", {"raw_name": "原始B", "category": "tv", "path": ""})
    res = db.resolve_review(jid, season=3, episode=7, name="占位名A.mkv")
    assert res and res["ok"]
    assert db.review_count() == 0
    with db.connx() as c:
        row = dict(c.execute("SELECT * FROM transferred_item WHERE raw_name='原始B'").fetchone())
    assert int(row["season"]) == 3 and int(row["episode"]) == 7
    assert row["name"] == "占位名B.mkv"  # 名称冲突，保留原值


class _H:
    def __init__(self):
        self.code = None
        self.obj = None

    def _json(self, code, obj):
        self.code = code
        self.obj = obj


def test_api_review_list(fresh_db):
    from api import review as reviewapi
    db, sid, jid = _seed(fresh_db)
    h = _H()
    assert reviewapi.handle(h, "/api/review/list", "GET", {}, {}) is True
    assert h.code == 200 and h.obj["ok"] is True
    assert h.obj["count"] == 1 and int(h.obj["items"][0]["job_id"]) == int(jid)


def test_api_review_resolve_missing_job_id(fresh_db):
    from api import review as reviewapi
    h = _H()
    assert reviewapi.handle(h, "/api/review/resolve", "POST", {}, {}) is True
    assert h.code == 400


def test_api_review_resolve_ok_and_404(fresh_db):
    from api import review as reviewapi
    db, sid, jid = _seed(fresh_db)
    h = _H()
    assert reviewapi.handle(h, "/api/review/resolve", "POST", {},
                            {"job_id": jid, "season": 2, "episode": 3}) is True
    assert h.code == 200 and h.obj["ok"] is True
    h2 = _H()
    assert reviewapi.handle(h2, "/api/review/resolve", "POST", {}, {"job_id": 999999}) is True
    assert h2.code == 404


def test_api_review_unrouted(fresh_db):
    from api import review as reviewapi
    h = _H()
    assert reviewapi.handle(h, "/api/other", "GET", {}, {}) is False
