"""v2.31.36 CD2 鉴权失效 fail-loud 回归。

线上事故：CD2 token 轮换后 `/api/cd2/system` 返回 status=16 "Invalid auth token"，
但 `list_dir` 丢弃 errmsg、回退判定只认 "No valid auth"，于是：
  - 空间守卫 fail-open（等于没有空间检查）；
  - 临时目录 TTL 清理静默不干活；
  - 选择性转存把「列目录失败」当成「目录为空」→ 重复建目录、重名检查失效。
本文件锁定修复后的契约：失败必须带原因返回，绝不静默降级成空集。
"""
import sys

from core import db
from integrations import cd2, pan
from services import guards, naming, transfer


def test_auth_failed_recognizes_invalid_token():
    assert cd2._auth_failed("16", "Invalid auth token") is True
    assert cd2._auth_failed("16", None) is True
    assert cd2._auth_failed("0", "No valid auth token") is True
    assert cd2._auth_failed("0", "unauthorized") is True
    # 业务错误不能被当成鉴权失败（否则会白白重试并掩盖真实原因）
    assert cd2._auth_failed("3", "file not found") is False
    assert cd2._auth_failed("13", "Missing request message.") is False


def test_list_dir_propagates_errmsg(monkeypatch):
    monkeypatch.setattr(cd2, "grpc_web",
                        lambda *a, **k: {"status": "16", "data": [], "raw_frames": 0,
                                         "errmsg": "Invalid auth token"})
    r = cd2.list_dir("/123云盘", force=True)
    assert r["status"] == "16"
    assert r["files"] == []
    assert r["errmsg"] == "Invalid auth token"


def test_cd2_list_dirs2_surfaces_error(monkeypatch):
    monkeypatch.setattr(cd2, "list_dir",
                        lambda *a, **k: {"status": "16", "files": [], "errmsg": "Invalid auth token"})
    dirs, err = naming._cd2_list_dirs2("/123云盘/EMBY/tv")
    assert dirs == []
    assert "16" in err and "Invalid auth token" in err

    monkeypatch.setattr(cd2, "list_dir",
                        lambda *a, **k: {"status": "0", "files": [], "errmsg": None})
    dirs, err = naming._cd2_list_dirs2("/123云盘/EMBY/tv")
    assert dirs == [] and err == ""


def test_move_picks_fails_loud_when_cd2_broken(monkeypatch):
    monkeypatch.setattr(guards, "check_space", lambda need: (True, ""))
    monkeypatch.setattr(transfer, "_cd2_list_dirs2",
                        lambda catpath, retries=0: ([], "status=16 Invalid auth token"))
    r = transfer._move_picks_from_tmp("/123云盘/_preview_1", "日番", "葬送的芙莉莲 (2023)",
                                      ["a.mkv"], apply=True)
    assert r["ok"] is False
    assert r["stage"] == "cd2"
    assert r["cd2_error"] is True
    assert "Invalid auth token" in r["msg"]


def test_move_picks_fails_loud_when_target_listing_fails(monkeypatch):
    monkeypatch.setattr(guards, "check_space", lambda need: (True, ""))
    monkeypatch.setattr(transfer, "_cd2_list_dirs2",
                        lambda catpath, retries=0: ([{"name": "葬送的芙莉莲 (2023)",
                                                      "path": "/123云盘/EMBY/日番/葬送的芙莉莲 (2023)"}], ""))
    monkeypatch.setattr(pan.cd2, "list_dir",
                        lambda *a, **k: {"status": "16", "files": [], "errmsg": "Invalid auth token"})
    r = transfer._move_picks_from_tmp("/123云盘/_preview_1", "日番", "葬送的芙莉莲 (2023)",
                                      ["a.mkv"], apply=True)
    assert r["ok"] is False and r["stage"] == "cd2"
    assert "status=16" in r["msg"]


def test_ttl_cleanup_skips_when_cd2_broken(monkeypatch):
    deleted = []
    monkeypatch.setattr(guards.cd2, "list_dir",
                        lambda *a, **k: {"status": "16", "files": [], "errmsg": "Invalid auth token"})
    monkeypatch.setattr(guards.cd2, "delete_path", lambda p: deleted.append(p))
    assert guards.ttl_cleanup(120) == []
    assert deleted == []


def test_ttl_cleanup_keeps_unknown_age_dirs(monkeypatch):
    files = [
        {"name": "_preview_abc", "isDirectory": True},        # 认不出时间戳 → 不能当过期删
        {"name": "_preview_1700000000", "isDirectory": True},  # 很久以前 → 删
        {"name": "正常目录", "isDirectory": True},
    ]
    deleted = []
    monkeypatch.setattr(guards.cd2, "list_dir",
                        lambda *a, **k: {"status": "0", "files": files, "errmsg": None})
    monkeypatch.setattr(guards.cd2, "delete_path", lambda p: deleted.append(p))
    guards.ttl_cleanup(120)
    assert deleted == ["/123云盘/_preview_1700000000"]


def test_ttl_cleanup_includes_qprobe(monkeypatch):
    files = [{"name": "_qprobe_1700000000", "isDirectory": True}]
    deleted = []
    monkeypatch.setattr(guards.cd2, "list_dir",
                        lambda *a, **k: {"status": "0", "files": files, "errmsg": None})
    monkeypatch.setattr(guards.cd2, "delete_path", lambda p: deleted.append(p))
    guards.ttl_cleanup(120)
    assert deleted == ["/123云盘/_qprobe_1700000000"]
