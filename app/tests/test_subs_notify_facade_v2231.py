"""task-65（v2.25.0 A-32 Phase D）subs 通知/派生通知层 facade 拆分回归测试。

保证：7 个函数已迁到 api.subs_notify，但 api.subs 仍是唯一状态持有者；
对 subs._derived_notifs / subs._notif_read_set / subs._mark_derived_read /
subs.db.* 的 monkeypatch 必须继续生效。
"""
from core import config  # noqa: F401  (保持与其它 subs 测试一致的导入环境)


class _H:
    def __init__(self):
        self.code = None
        self.obj = None

    def _json(self, code, obj):
        self.code = code
        self.obj = obj


_NAMES = ("_notif_read_set", "_mark_derived_read", "_derived_notifs",
          "_h_notifications", "_h_notif_read", "_h_posters", "_h_summary")

_D = {"id": "j7", "ts": "2025-01-02 03:04:05", "level": "error", "text": "boom",
      "kind": "subs_run", "target": "1", "status": "fail", "derived": True, "job_id": 7}


def _patch_db(monkeypatch, subs, notifs=None, unread=0, jobs=None, subs_rows=None):
    monkeypatch.setattr(subs.db, "list_notifs", lambda *a, **k: list(notifs or []))
    monkeypatch.setattr(subs.db, "notif_unread", lambda *a, **k: unread)
    monkeypatch.setattr(subs.db, "now", lambda: "NOW")
    monkeypatch.setattr(subs.db, "list_jobs", lambda *a, **k: list(jobs or []))
    monkeypatch.setattr(subs.db, "list_jobs_light", lambda *a, **k: list(jobs or []))
    monkeypatch.setattr(subs.db, "list_pan_subs", lambda *a, **k: list(subs_rows or []))


def test_names_are_same_objects_and_state_stays_in_facade():
    from api import subs, subs_notify
    for n in _NAMES:
        assert getattr(subs, n) is getattr(subs_notify, n), n
    for n in ("_NOTIF_READ", "_NOTIF_READ_DDL", "_DERIVED_STATUS", "_DERIVED_WINDOW_H",
              "_POSTER_POOL", "db", "tmdb", "time"):
        assert not hasattr(subs_notify, n), "subs_notify 不应有独立 %s" % n


def test_h_notifications_uses_patched_derived_and_readset(monkeypatch):
    from api import subs
    _patch_db(monkeypatch, subs, notifs=[], unread=3)
    monkeypatch.setattr(subs, "_derived_notifs", lambda *a, **k: [dict(_D)])
    monkeypatch.setattr(subs, "_notif_read_set", lambda: {"j7"})
    h = _H()
    assert subs._h_notifications(h, "/x", "GET", {}, {}, None) is True
    assert h.code == 200
    assert [x["id"] for x in h.obj["items"]] == ["j7"]
    assert h.obj["items"][0]["read"] == 1
    assert h.obj["count"] == 1 and h.obj["unread"] == 3
    assert h.obj["now"] == "NOW"


def test_h_notifications_reads_patched_db_list_notifs(monkeypatch):
    from api import subs
    row = {"id": 11, "ts": "2025-01-03 00:00:00", "kind": "k", "target": "t",
           "level": "info", "text": "persisted"}
    _patch_db(monkeypatch, subs, notifs=[row], unread=1)
    monkeypatch.setattr(subs, "_derived_notifs", lambda *a, **k: [])
    monkeypatch.setattr(subs, "_notif_read_set", lambda: set())
    h = _H()
    assert subs._h_notifications(h, "/x", "GET", {}, {}, None) is True
    assert h.obj["items"][0]["id"] == 11
    assert h.obj["unread"] == 1


def test_h_notif_read_uses_patched_mark_derived(monkeypatch):
    from api import subs
    seen = {}
    monkeypatch.setattr(subs, "_mark_derived_read", lambda key: seen.setdefault("key", key))
    h = _H()
    assert subs._h_notif_read(h, "/x", "POST", {}, {"id": "j9"}, None) is True
    assert seen["key"] == "j9"
    assert h.code == 200 and h.obj["id"] == "j9"


def test_h_summary_reads_patched_db(monkeypatch):
    from api import subs
    rows = [{"id": 1, "enabled": 1, "archived": 0, "last_status": "running"},
            {"id": 2, "enabled": 0, "archived": 1, "last_status": "idle"}]
    _patch_db(monkeypatch, subs, subs_rows=rows,
              jobs=[{"status": "running"}, {"status": "error"}])
    h = _H()
    assert subs._h_summary(h, "/x", "GET", {}, {}, None) is True
    assert h.obj["total"] == 2 and h.obj["enabled"] == 1 and h.obj["disabled"] == 1
    assert h.obj["archived"] == 1 and h.obj["running"] == 1
    assert h.obj["jobs_running"] == 1 and h.obj["jobs_failed"] == 1
    assert h.obj["generated_at"] == "NOW"


def test_h_posters_reads_patched_db_and_pool(monkeypatch):
    from api import subs
    _patch_db(monkeypatch, subs, subs_rows=[{"id": 3, "name": "剧C", "enabled": 1,
                                             "archived": 0, "media_type": "tv"}])
    monkeypatch.setattr(subs.tmdb, "poster_url", lambda *a, **k: "http://p/x.jpg")
    h = _H()
    assert subs._h_posters(h, "/x", "GET", {}, {}, None) is True
    assert h.obj["posters"] == {"3": "http://p/x.jpg"}
