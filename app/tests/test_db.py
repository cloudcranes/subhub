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


def test_list_jobs_light_omits_detail(fresh_db):
    """light=True 只取轻量列（不含 detail），字段语义与默认查询一致。"""
    db = fresh_db
    jid = db.add_job("subs_batch_plan", "t", "done", "ok", detail={"snapshot": "x" * 5000})
    full = [j for j in db.list_jobs(10) if int(j["id"]) == int(jid)]
    assert full and full[0].get("detail")
    light = [j for j in db.list_jobs(10, light=True) if int(j["id"]) == int(jid)]
    assert light and "detail" not in light[0]
    assert light[0]["status"] == "done" and light[0]["message"] == "ok"


def test_init_numbered_migrations_skip_applied(fresh_db, monkeypatch):
    """init() 只跑 user_version 之后的编号迁移；版本内不重复执行，版本落后时补齐并推进。"""
    db = fresh_db
    with db.connx() as c:
        uv = int(c.execute("PRAGMA user_version").fetchone()[0])
    assert uv == db._SCHEMA_VERSION == len(db._MIGRATIONS)

    calls = []
    real = db._MIGRATIONS

    def _wrap(i, fn):
        def _step(c):
            calls.append(i)
            return fn(c)
        return _step

    monkeypatch.setattr(db, "_MIGRATIONS", tuple(_wrap(i, fn) for i, fn in enumerate(real)))
    db.init()
    assert calls == []

    with db.connx() as c:
        c.execute("PRAGMA user_version=1")
    db.init()
    assert calls == list(range(1, len(real)))
    with db.connx() as c:
        assert int(c.execute("PRAGMA user_version").fetchone()[0]) == db._SCHEMA_VERSION
