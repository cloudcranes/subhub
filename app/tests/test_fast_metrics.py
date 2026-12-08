"""秒传命中统计（fast_* 计数器 + /api/metrics fast 段）单元测试，纯本地无网络。"""
import api.dashboard as dashboard
from core import metrics


def test_fast_stats_pure():
    """_fast_stats 纯函数：reuse/download 计算与空 snap 兜底。"""
    snap = {"counters": {"fast_checks": 3, "fast_reuse": 10, "fast_miss": 40}}
    s = dashboard._fast_stats(snap)
    assert s["reuse"] == 10
    assert s["miss"] == 40
    assert s["checks"] == 3
    assert s["reuse_rate"] == 20.0
    # 空 snap 不抛异常，全 0
    e = dashboard._fast_stats(None)
    assert e == {"checks": 0, "reuse": 0, "miss": 0, "reuse_rate": 0.0}


def test_check_123_counts(monkeypatch):
    """check_123 结束后 fast_checks/fast_reuse/fast_miss 各 +1。"""
    import services.downloader as downloader
    from integrations import quark, pan123

    tree = [
        {"fid": "f1", "name": "a.mp4", "size": 100, "isDir": False},
        {"fid": "f2", "name": "b.mkv", "size": 100, "isDir": False},
    ]

    monkeypatch.setattr(quark, "parse_share", lambda url, pwd="": {"shareId": "sid1", "pwd": ""})
    monkeypatch.setattr(quark, "preview_share",
                        lambda sid, pwd="": {"success": True, "stoken": "x", "tree": tree})
    monkeypatch.setattr(quark, "get_file_links",
                        lambda sid, st, vids: {
                            "f1": {"md5": "a" * 32, "size": 100},
                            "f2": {"md5": "b" * 32, "size": 100},
                        })
    monkeypatch.setattr(pan123, "ensure_folder", lambda pid, name: "probe1")
    calls = {"n": 0}

    def fake_upload(parent_id, name, size, etag):
        calls["n"] += 1
        if calls["n"] == 1:
            return {"Reuse": True, "Info": {"FileId": "111", "Size": 100, "Etag": ".."}}
        return {"Reuse": False}

    monkeypatch.setattr(pan123, "upload_request", fake_upload)
    monkeypatch.setattr(pan123, "trash_item", lambda item: None)

    before = metrics.snapshot()["counters"]
    res = downloader.check_123("https://pan.quark.cn/s/abc")
    after = metrics.snapshot()["counters"]

    assert res["ok"] is True
    assert res["reuse"] == 1
    assert res["need_download"] == 1
    assert after.get("fast_checks", 0) - before.get("fast_checks", 0) == 1
    assert after.get("fast_reuse", 0) - before.get("fast_reuse", 0) == 1
    assert after.get("fast_miss", 0) - before.get("fast_miss", 0) == 1


def test_fast_stats_exists_and_keys():
    """api.dashboard._fast_stats 存在且返回四个键。"""
    assert hasattr(dashboard, "_fast_stats")
    s = dashboard._fast_stats({"counters": {}})
    assert set(s.keys()) == {"checks", "reuse", "miss", "reuse_rate"}
