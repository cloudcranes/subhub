"""CD2 离线下载服务的最小单测（不访问真实 CD2）。"""
from services import cd2_offline


def test_default_name_prefers_first_dir_or_filename():
    assert cd2_offline._default_name(["Show/S01E01.mkv"], "Name") == "Name"
    assert cd2_offline._default_name(["Show/S01E01.mkv"]) == "Show"
    assert cd2_offline._default_name(["movie.mkv"]) == "movie"


def test_space_error_is_translated(monkeypatch):
    monkeypatch.setattr(cd2_offline.cd2x, "new_slot", lambda: "/slot")
    monkeypatch.setattr(cd2_offline.cd2x, "cleanup", lambda p: {"ok": True})
    monkeypatch.setattr(cd2_offline.cd2, "add_offline",
                        lambda url, slot: {"status": "13", "success": False,
                                           "errmsg": "api error: file_space_not_enough"})
    monkeypatch.setattr(cd2_offline.db, "update_job", lambda *a, **k: None)
    r = cd2_offline.run_job(7, "magnet:?xt=urn:btih:abc", "x", "动画电影")
    assert r["ok"] is False
    assert "空间不足" in r["error"]


def test_success_copies_offline_files(monkeypatch):
    monkeypatch.setattr(cd2_offline.cd2x, "new_slot", lambda: "/slot")
    monkeypatch.setattr(cd2_offline.cd2x, "cleanup", lambda p: {"ok": True})
    monkeypatch.setattr(cd2_offline.cd2, "add_offline",
                        lambda url, slot: {"status": "0", "success": True})
    monkeypatch.setattr(cd2_offline.cd2, "list_offline_by_path",
                        lambda p: {"status": "0", "offlineFiles": [{"status": 2}]})
    monkeypatch.setattr(cd2_offline.cd2x, "tree",
                        lambda p: [{"name": "movie.mkv", "rel": "movie.mkv",
                                    "fullPath": "/slot/movie.mkv", "size": 10, "isDir": False}])
    monkeypatch.setattr(cd2_offline.db, "update_job", lambda *a, **k: None)
    import services.transfer as transfer
    monkeypatch.setattr(transfer, "_copy_xl_group",
                        lambda t, picks, cat, name: {"ok": True, "moved": picks, "target": name})
    r = cd2_offline.run_job(8, "magnet:?xt=urn:btih:def", "", "动画电影")
    assert r["ok"] is True
    assert r["moved"] == ["movie.mkv"]
