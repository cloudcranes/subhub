"""上下季自动续订（v2.48.0）在 v2.57.0 已停用：回归验证不再生成订阅。"""
import os
import time

from api import season_renew as sr_api
from services import notify, season_renew as sr, tmdb, transfer


def _ts(s):
    return time.mktime(time.strptime(s, "%Y-%m-%d %H:%M:%S"))


def _sub(**kw):
    s = {"id": 1, "name": "甲剧", "keyword": "甲剧", "category": "日番",
         "media_type": "tv", "enabled": 1, "archived": 0, "season": 1,
         "interval_hours": 4, "tmdb_id": 111}
    s.update(kw)
    return s


class _H:
    def __init__(self):
        self.code = None
        self.obj = None

    def _json(self, code, obj):
        self.code = code
        self.obj = obj


def _call(path, method="GET", body=None):
    h = _H()
    sr_api.handle(h, path, method, {}, body or {})
    return h


def test_settings_disabled_and_api_rejects_changes():
    st = sr.get_settings()
    assert st == {"enabled": False, "auto_create_next": False,
                  "prevent_early_archive": False}
    st2, err = sr.save_settings({"enabled": True})
    assert err and "MoviePilot" in err
    assert st2 == st and sr.get_settings() == st

    h = _call("/api/season_renew/settings", "GET")
    assert h.code == 200 and h.obj["ok"] is True
    assert h.obj["settings"] == st

    h2 = _call("/api/season_renew/settings", "POST", {"enabled": True})
    assert h2.code == 403 and h2.obj["ok"] is False
    assert "MoviePilot" in h2.obj["error"]


def test_before_archive_allows_archive_without_tmdb_or_creation(monkeypatch, fresh_db):
    called = []
    monkeypatch.setattr(tmdb, "details", lambda *a, **k: called.append("details") or {})
    monkeypatch.setattr(fresh_db, "add_pan_sub_once",
                        lambda *a, **k: called.append("create") or (0, True, ""))
    r = sr.before_archive(_sub(), {"complete": True, "future": 0, "extra": 0},
                          detail=None, now=_ts("2026-03-10 12:00:00"))
    assert r["allow_archive"] is True and r["reason"] == "mp_managed"
    assert r["created"] is False and r["next_sid"] == 0
    assert called == []

    assert sr.before_archive(_sub(media_type="movie"))["reason"] == "movie"
    assert sr.before_archive(None)["reason"] == "missing"


def test_ensure_next_never_creates(monkeypatch, fresh_db):
    called = []
    monkeypatch.setattr(fresh_db, "add_pan_sub_once", lambda *a, **k: called.append(1))
    sid, created, status, err = sr._ensure_next(_sub(), {}, 2, None, "2026-03-10")
    assert sid == 0 and created is False and status == "disabled" and "MoviePilot" in err
    assert called == []


def test_season_renew_source_has_no_generation_path():
    p = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     "services", "season_renew.py")
    src = open(p, encoding="utf-8").read()
    assert "add_pan_sub" not in src
    assert "add_pan_sub_once" not in src
    assert "notify.send_task" not in src


def test_transfer_auto_archive_still_archives_without_renewal(fresh_db, monkeypatch):
    db = fresh_db
    sid = db.add_pan_sub("甲剧", "甲剧", "日番", "tv", 4, season=1, tmdb_id=111)
    comp = {"complete": True, "future": 0, "extra": 0,
            "existing": 12, "expected": 12}
    monkeypatch.setattr(transfer._substat, "describe",
                        lambda sub, force=False: {"completion": dict(comp)})
    monkeypatch.setattr(tmdb, "poster_url", lambda *a, **k: "")
    sent = []
    monkeypatch.setattr(notify, "send_task",
                        lambda status, *a, **k: sent.append((status, a, k)))

    transfer._auto_archive(sid, now=_ts("2026-03-10 12:00:00"))
    row = db.get_pan_sub(sid)
    assert int(row["enabled"]) == 0 and int(row["archived"]) == 1
    assert len(db.list_pan_subs()) == 1
    assert [s for s, _a, _k in sent] == ["archive"]
    detail = next(a[1] for s, a, _k in sent if s == "archive")
    assert "自动创建" not in detail
