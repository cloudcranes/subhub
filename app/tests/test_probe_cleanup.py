# -*- coding: utf-8 -*-
"""check_123 探针目录必须自动回收；sweep_probe_folders 清理遗留探针目录。"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest
from services import downloader
from integrations import pan123, quark


HEX32 = "5275ff83f02d7f000000000000000000"


def _fake_share(monkeypatch, reuse=False, upload_raises=False):
    monkeypatch.setattr(quark, "parse_share", lambda u, p="": {"shareId": "s1", "pwd": ""})
    monkeypatch.setattr(quark, "preview_share", lambda sid, pw: {
        "success": True, "stoken": "st",
        "tree": [{"fid": "f1", "name": "a.mp4", "size": 10, "isDir": False}]})
    monkeypatch.setattr(quark, "get_file_links", lambda sid, st, vids: {"f1": {"md5": HEX32, "size": 10}})
    calls = {"trash": [], "ensure": 0}

    def _ensure(parent, name):
        calls["ensure"] += 1
        assert name == "_subhub_probe"
        return "777"

    def _upload(probe, name, size, md5):
        if upload_raises:
            raise RuntimeError("boom")
        return {"Reuse": bool(reuse), "Info": {"FileId": "888", "Size": size,
                                               "S3KeyFlag": "s3", "Etag": md5},
                "FileId": "888"}

    def _trash(item):
        calls["trash"].append(item)
        return True

    monkeypatch.setattr(pan123, "ensure_folder", _ensure)
    monkeypatch.setattr(pan123, "upload_request", _upload)
    monkeypatch.setattr(pan123, "trash_item", _trash)
    return calls


def _folder_trashes(calls):
    return [c for c in calls["trash"] if int(c.get("Type") or 0) == 1]


def test_probe_folder_trashed_when_miss(monkeypatch):
    calls = _fake_share(monkeypatch, reuse=False)
    r = downloader.check_123("https://pan.quark.cn/s/x")
    assert r["ok"] and r["need_download"] == 1
    assert r["probe_folder"] == ""
    assert calls["ensure"] == 1
    ft = _folder_trashes(calls)
    assert len(ft) == 1 and str(ft[0]["FileId"]) == "777"


def test_probe_folder_trashed_when_reuse(monkeypatch):
    calls = _fake_share(monkeypatch, reuse=True)
    r = downloader.check_123("https://pan.quark.cn/s/x")
    assert r["reuse"] == 1
    assert len(_folder_trashes(calls)) == 1


def test_probe_folder_trashed_on_upload_exception(monkeypatch):
    calls = _fake_share(monkeypatch, upload_raises=True)
    r = downloader.check_123("https://pan.quark.cn/s/x")
    assert r["ok"] is True and r["need_download"] == 1
    # 即便 upload_request 抛异常，finally 仍必须回收探针目录
    assert len(_folder_trashes(calls)) == 1


def test_probe_cleanup_survives_trash_error(monkeypatch):
    _fake_share(monkeypatch, reuse=False)

    def _boom(item):
        raise RuntimeError("trash down")

    monkeypatch.setattr(pan123, "trash_item", _boom)
    r = downloader.check_123("https://pan.quark.cn/s/x")
    assert r["ok"] is True  # 清理失败不应让预检整体失败


def test_sweep_probe_folders(monkeypatch):
    root = [
        {"FileName": "_subhub_probe", "FileId": "1", "Type": 1},
        {"FileName": "EMBY", "FileId": "9", "Type": 1},
        {"FileName": "正常文件.mp4", "FileId": "5", "Type": 0},
    ]
    emby = [
        {"FileName": "电影", "FileId": "91", "Type": 1},
    ]
    cat = [
        {"FileName": "_qprobe_1700000000", "FileId": "911", "Type": 1},
        {"FileName": "猎魂人 (2025)", "FileId": "912", "Type": 1},
    ]

    def _list(pid):
        return {"0": root, "9": emby, "91": cat}.get(str(pid), [])

    trashed = []
    monkeypatch.setattr(pan123, "_list_dir", _list)
    monkeypatch.setattr(pan123, "trash_item", lambda it: trashed.append(it.get("FileName")) or True)

    n = downloader.sweep_probe_folders()
    assert n == 2
    assert set(trashed) == {"_subhub_probe", "_qprobe_1700000000"}
    assert "猎魂人 (2025)" not in trashed
