"""磁力台账冷却释放回归测试（不触网）。

submitted 记录的关联 job 落到非成功终态（取消/失败/孤儿等）时，本次提交
不会再落库，magnet_seen 必须立即放行；cancelled 台账状态直接放行；
其余状态（fail/skipped/infra/moved/ok）的冷却与既有行为保持不变。
"""
from core import config, db
from services import sub_magnet


def _sub(**kw):
    base = {"id": 5, "name": "葬送的芙莉莲", "keyword": "葬送的芙莉莲",
            "category": "日番", "media_type": "tv", "season": 1,
            "max_episodes_per_run": 0}
    base.update(kw)
    return base


def _item(title, ih):
    return {"title": title, "magnet": "magnet:?xt=urn:btih:" + ih, "info_hash": ih,
            "size_bytes": 1_000_000, "size_text": "1MB", "seeders": 10,
            "source": "jiaofu", "category": "教父"}


def _patch_search(monkeypatch, items):
    monkeypatch.setitem(config.ENV, "MAGNET_SEARCH_ENABLED", "1")
    monkeypatch.setattr(sub_magnet.qbt_local, "enabled", lambda: True)
    monkeypatch.setattr(sub_magnet.episodes, "resolve_show_dir",
                        lambda category, name: (None, name))
    monkeypatch.setattr(sub_magnet.episodes, "existing_episodes", lambda c, n: set())
    monkeypatch.setattr(sub_magnet.magnet_search, "search",
                        lambda q, limit=50, season=0: {"ok": True, "items": items,
                                                       "errors": []})


def test_cancelled_ledger_released_immediately(fresh_db):
    h = "1" * 40
    fresh_db.magnet_mark(5, h, "剧 S01E01", "cancelled", 1, 1, job_id=0)
    seen, st = fresh_db.magnet_seen(5, h, ttl_hours=24)
    assert seen is False and st == "cancelled"


def test_stopped_ledger_released_immediately(fresh_db):
    h = "2" * 40
    fresh_db.magnet_mark(5, h, "剧 S01E01", "stopped", 1, 1, job_id=0)
    seen, st = fresh_db.magnet_seen(5, h, ttl_hours=24)
    assert seen is False and st == "stopped"


def test_submitted_with_dead_job_released(fresh_db):
    for i, status in enumerate(("skipped", "fail", "stopped", "orphaned",
                                "interrupted", "cancelled", "timeout", "skip", "error")):
        h = "%040x" % (0x100 + i)
        jid = fresh_db.add_job("magnet", "t", "queued", "订阅磁力补集", sid=5)
        fresh_db.update_job(jid, status, "dead")
        fresh_db.magnet_mark(5, h, "剧", "submitted", 1, 1, job_id=jid)
        seen, st = fresh_db.magnet_seen(5, h, ttl_hours=24)
        assert seen is False, status
        assert st == "submitted"


def test_submitted_with_active_or_done_job_still_seen(fresh_db):
    for i, status in enumerate(("queued", "running", "pending", "done")):
        h = "%040x" % (0x200 + i)
        jid = fresh_db.add_job("magnet", "t", "queued", "订阅磁力补集", sid=5)
        if status != "queued":
            fresh_db.update_job(jid, status, "x")
        fresh_db.magnet_mark(5, h, "剧", "submitted", 1, 1, job_id=jid)
        seen, _ = fresh_db.magnet_seen(5, h, ttl_hours=24)
        assert seen is True, status


def test_submitted_missing_job_or_zero_job_keeps_cooldown(fresh_db):
    h1 = "3" * 40
    fresh_db.magnet_mark(5, h1, "剧", "submitted", 1, 1, job_id=999999)
    assert fresh_db.magnet_seen(5, h1, ttl_hours=24) == (True, "submitted")

    h2 = "4" * 40
    fresh_db.magnet_mark(5, h2, "剧", "submitted", 1, 1)
    assert fresh_db.magnet_seen(5, h2, ttl_hours=24) == (True, "submitted")


def test_non_submitted_status_cooldowns_preserved(fresh_db):
    for i, status in enumerate(("fail", "skipped", "infra")):
        h = "%040x" % (0x300 + i)
        jid = fresh_db.add_job("magnet", "t", "queued", "订阅磁力补集", sid=5)
        fresh_db.update_job(jid, "fail", "dead")
        fresh_db.magnet_mark(5, h, "剧", status, 1, 1, job_id=jid)
        seen, st = fresh_db.magnet_seen(5, h, ttl_hours=24, infra_ttl_hours=1)
        assert seen is True, status
        assert st == status


def test_submitted_orphaned_xunlei_keeps_cooldown_qbt_releases(fresh_db):
    h = "6" * 40
    jid = fresh_db.add_job("magnet", "t", "queued", "订阅磁力补集", sid=5)
    fresh_db.update_job(jid, "orphaned", "远端可能仍在运行")
    fresh_db.set_job_remote(jid, remote_id="xunlei:123456789")
    fresh_db.magnet_mark(5, h, "剧", "submitted", 1, 1, job_id=jid)
    assert fresh_db.magnet_seen(5, h, ttl_hours=24) == (True, "submitted")

    h2 = "7" * 40
    jid2 = fresh_db.add_job("magnet", "t", "queued", "订阅磁力补集", sid=5)
    fresh_db.update_job(jid2, "orphaned", "远端可能仍在运行")
    fresh_db.set_job_remote(jid2, remote_id="qbt:" + h2)
    fresh_db.magnet_mark(5, h2, "剧", "submitted", 1, 1, job_id=jid2)
    assert fresh_db.magnet_seen(5, h2, ttl_hours=24) == (False, "submitted")


def test_legacy_ledger_without_job_id_column_degrades(fresh_db):
    h = "8" * 40
    with fresh_db.connx() as c:
        c.execute("DROP TABLE magnet_ledger")
        c.execute(
            "CREATE TABLE magnet_ledger (id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "ts TEXT NOT NULL, sid INTEGER DEFAULT 0, info_hash TEXT NOT NULL, "
            "title TEXT DEFAULT '', status TEXT DEFAULT 'submitted', "
            "season INTEGER DEFAULT 0, episode INTEGER DEFAULT 0, "
            "UNIQUE(sid, info_hash))")
        c.execute("INSERT INTO magnet_ledger(ts,sid,info_hash,title,status) "
                  "VALUES(?,?,?,?,?)", (fresh_db.now(), 5, h, "剧", "submitted"))
    assert fresh_db.magnet_seen(5, h, ttl_hours=24) == (True, "submitted")


def test_apply_for_sub_stopped_marks_cancelled_ledger(fresh_db, monkeypatch):
    h = "5" * 40
    _patch_search(monkeypatch, [_item("葬送的芙莉莲 S01E01 1080p.mkv", h)])
    monkeypatch.setattr(sub_magnet.magnet_download, "run_job",
                        lambda *a, **k: {"ok": False, "stopped": True,
                                         "msg": "已停止"})
    r = sub_magnet.apply_for_sub(_sub())
    assert r["stopped"] is True and r["ok"] is False
    assert fresh_db.magnet_seen(5, h, ttl_hours=24) == (False, "cancelled")
    kid = fresh_db.magnet_stats(5)["recent"][0]["job_id"]
    j = fresh_db.get_job(kid)
    assert j["status"] == "skipped" and j["message"] == "已取消"
