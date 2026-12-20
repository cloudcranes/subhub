# -*- coding: utf-8 -*-
"""R5 修复点回归（F-P1-1 电影订阅）。"""
import os
import sys

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)


def _tree():
    return {"shareCode": "s1", "receiveCode": "", "via": "123",
            "tree": [
                {"rel": "007 无暇赴死 (2021)/007.无暇赴死.mkv", "isDir": False, "size": 100},
                {"rel": "007 无暇赴死 (2021)/Sample/sample.mkv", "isDir": False, "size": 900},
                {"rel": "007 无暇赴死 (2021)/007.无暇赴死.nfo", "isDir": False, "size": 1},
                {"rel": "007 无暇赴死 (2021)/花絮.mkv", "isDir": False, "size": 800},
            ],
            "items": {"007 无暇赴死 (2021)/007.无暇赴死.mkv": {"size": 100}}}


def test_movie_pick_skips_sample_and_extra():
    from services import transfer as tf
    assert tf._movie_pick(_tree()) == ["007 无暇赴死 (2021)/007.无暇赴死.mkv"]


def test_movie_apply_returns_unified_shape(monkeypatch):
    from services import transfer as tf
    seen = {}

    class _Dest:
        def save_group(self, t, picks, category, target_name):
            seen.update({"picks": picks, "category": category, "target": target_name})
            return {"ok": True, "moved": ["007.无暇赴死.mkv"], "skipped": []}

    monkeypatch.setattr(tf._clouds, "dest", lambda: _Dest())
    monkeypatch.setattr(tf, "is_cancelled", lambda *a, **k: False)
    sub = {"id": 7, "name": "007 无暇赴死", "category": "华语电影", "media_type": "movie"}
    r = tf._apply_movie(sub, [_tree()], "007 无暇赴死", [])
    assert seen == {"picks": ["007 无暇赴死 (2021)/007.无暇赴死.mkv"],
                    "category": "华语电影", "target": "007 无暇赴死"}
    assert r["ok"] is True and r["moved_count"] == 1
    assert r["missing_count"] == 0 and r["via"] == "123-movie"


def test_movie_apply_without_video_does_not_fall_back_to_magnet(monkeypatch):
    from services import transfer as tf
    monkeypatch.setattr(tf, "is_cancelled", lambda *a, **k: False)
    assert not hasattr(tf, "_magnet_apply")
    r = tf._apply_movie({"id": 8, "name": "某电影", "category": "华语电影", "media_type": "movie"},
                        [{"shareCode": "s", "tree": [], "items": {}}], "某电影", [])
    assert r["ok"] is False and r.get("no_episode") is True
    assert "磁力" not in str(r.get("msg") or "")


def test_movie_plan_payload_lists_one_pick():
    from services import transfer as tf
    p = tf._movie_plan_payload({"media_type": "movie"}, [_tree()], "007 无暇赴死", [], False)
    assert p["ok"] is True and p["missing_count"] == 1
    assert p["shares"][0]["picks"] == ["007 无暇赴死 (2021)/007.无暇赴死.mkv"]
    assert p["via"] == "123-movie"
