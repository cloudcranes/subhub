from api import subs as subsapi


class _H:
    def __init__(self):
        self.code = None
        self.obj = None

    def _json(self, code, obj):
        self.code = code
        self.obj = obj


def test_create_disabled_403(fresh_db):
    for body in ({}, {"name": "T", "keyword": "K", "cron": "bad cron"},
                 {"name": "T", "keyword": "K", "category": "日番"}):
        h = _H()
        subsapi.handle(h, "/api/pan/subscriptions", "POST", {}, body)
        assert h.code == 403 and h.obj["ok"] is False
        assert "MoviePilot" in h.obj["error"]
    assert fresh_db.list_pan_subs() == []


def test_update_episode_offset(fresh_db):
    sid = fresh_db.add_pan_sub("黑色五叶草", "黑色五叶草", "日番", "tv", 3,
                               season=2, episode_offset=-170)
    row = fresh_db.get_pan_sub(sid)
    assert row["episode_offset"] == -170
    h2 = _H()
    subsapi.handle(h2, "/api/pan/subscriptions/%d" % sid, "POST", {},
                   {"episode_offset": 3})
    assert h2.code == 200
    assert fresh_db.get_pan_sub(sid)["episode_offset"] == 3
    h3 = _H()
    subsapi.handle(h3, "/api/pan/subscriptions/%d" % sid, "POST", {},
                   {"episode_offset": "abc"})
    assert h3.code == 400
