from api import subs as subsapi


class _H:
    def __init__(self):
        self.code = None
        self.obj = None

    def _json(self, code, obj):
        self.code = code
        self.obj = obj


def test_create_missing_fields_400(fresh_db):
    h = _H()
    subsapi.handle(h, "/api/pan/subscriptions", "POST", {}, {})
    assert h.code == 400


def test_create_bad_cron_400(fresh_db):
    h = _H()
    subsapi.handle(h, "/api/pan/subscriptions", "POST", {},
                   {"name": "T", "keyword": "K", "cron": "bad cron"})
    assert h.code == 400


def test_create_ok(fresh_db):
    h = _H()
    subsapi.handle(h, "/api/pan/subscriptions", "POST", {},
                   {"name": "T", "keyword": "K", "category": "日番"})
    assert h.code == 200
    assert h.obj and h.obj.get("id")


def test_create_and_update_episode_offset(fresh_db):
    h = _H()
    subsapi.handle(h, "/api/pan/subscriptions", "POST", {},
                   {"name": "黑色五叶草", "keyword": "黑色五叶草", "category": "日番",
                    "season": 2, "episode_offset": -170})
    assert h.code == 200
    sid = int(h.obj["id"])
    row = fresh_db.get_pan_sub(sid)
    assert row["episode_offset"] == -170
    h2 = _H()
    subsapi.handle(h2, "/api/pan/subscriptions/%d" % sid, "POST", {},
                   {"episode_offset": 3})
    assert h2.code == 200
    assert fresh_db.get_pan_sub(sid)["episode_offset"] == 3
    h3 = _H()
    subsapi.handle(h3, "/api/pan/subscriptions", "POST", {},
                   {"name": "X", "keyword": "X", "category": "日番",
                    "episode_offset": "abc"})
    assert h3.code == 400
