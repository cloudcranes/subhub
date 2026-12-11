def test_pan_sub_crud(fresh_db):
    db = fresh_db
    sid = db.add_pan_sub("名", "关键", "日番")
    s = db.get_pan_sub(sid)
    assert s["name"] == "名" and int(s["id"]) == sid
    db.update_pan_sub(sid, enabled=0)
    assert db.get_pan_sub(sid)["enabled"] == 0


def test_job_sid_lookup(fresh_db):
    db = fresh_db
    sid = db.add_pan_sub("a", "b", "日番")
    jid = db.add_job("pan_run", "a", "done", "ok", sid=sid)
    jobs = db.list_jobs_by_sid(sid)
    assert any(int(j["id"]) == int(jid) for j in jobs)


def test_notifications(fresh_db):
    db = fresh_db
    assert db.notif_unread() == 0
    db.add_notif("ok", "hello")
    assert db.notif_unread() == 1
    db.mark_notifs_read()
    assert db.notif_unread() == 0


def test_cleanup_orphan_runs(fresh_db):
    db = fresh_db
    sid = db.add_pan_sub("a", "b", "日番")
    with db.connx() as c:
        c.execute("UPDATE pan_sub SET run_started_at=1, run_owner=?, last_status='running' WHERE id=?",
                  ("pid:999999:0", sid))
    db.cleanup_orphan_runs()
    s = db.get_pan_sub(sid)
    assert not s["run_started_at"]
    assert s["last_status"] == "interrupted"
