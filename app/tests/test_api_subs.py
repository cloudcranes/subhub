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
