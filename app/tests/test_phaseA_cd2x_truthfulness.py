"""Phase A（D3-01 / D3-02 / D3-09 / tree 上限）回归测试。

覆盖四条「假成功」链路：
1. cd2x.upload_tasks 必须翻页读全上传队列，取不全要标记 truncated；
2. cd2x.wait_copy 在队列截断时不得宣告完成；
3. cd2x.clean_root 在队列截断时必须整轮跳过，不能误删仍在中转的暂存槽；
4. cd2x.upload_local 必须校验 written / CloseFile / 落盘回查；
5. fast123.save_123_share 在预览被截断时必须中止，而不是拿子集去转存。
"""
import os

import pytest

from services import cd2x, fast123


def _task(name, dest="/迅雷云盘/_subhub_xl/1700000000000_ab", size=100, transfered=50,
          status="Transferring"):
    return {"name": name, "destPath": dest, "size": size,
            "transfered": transfered, "status": status}


# ---------------- upload_tasks：翻页 ----------------

def test_upload_tasks_pages_until_total(monkeypatch):
    pages = {
        1: {"status": "0", "totalCount": 3,
            "uploadFiles": [_task("a"), _task("b")]},
        2: {"status": "0", "totalCount": 3,
            "uploadFiles": [_task("c")]},
    }
    calls = []

    def fake(page=1, per=50, get_all=True, **kw):
        calls.append(page)
        return pages[page]

    monkeypatch.setattr(cd2x.cd2, "get_upload_list", fake)
    tasks, truncated = cd2x.upload_tasks(per=2, max_pages=10)
    assert [t["name"] for t in tasks] == ["a", "b", "c"]
    assert truncated is False
    assert calls == [1, 2]


def test_upload_tasks_marks_truncated_on_max_pages(monkeypatch):
    def fake(page=1, per=50, get_all=True, **kw):
        # totalCount 远大于能取到的量，且每页都满
        return {"status": "0", "totalCount": 999,
                "uploadFiles": [_task("t%d" % page)]}

    monkeypatch.setattr(cd2x.cd2, "get_upload_list", fake)
    tasks, truncated = cd2x.upload_tasks(per=1, max_pages=3)
    assert truncated is True
    assert len(tasks) == 3


def test_upload_tasks_marks_truncated_on_status_error(monkeypatch):
    monkeypatch.setattr(cd2x.cd2, "get_upload_list",
                        lambda **kw: {"status": "16", "errmsg": "Invalid auth token"})
    tasks, truncated = cd2x.upload_tasks(per=10, max_pages=5)
    assert tasks == []
    assert truncated is True


def test_upload_tasks_filters_by_dest_prefix(monkeypatch):
    rows = [_task("keep", dest="/迅雷云盘/_subhub_xl/1/a"),
            _task("drop", dest="/123云盘/EMBY/x.mkv")]
    monkeypatch.setattr(cd2x.cd2, "get_upload_list",
                        lambda **kw: {"status": "0", "totalCount": 2, "uploadFiles": rows})
    tasks, truncated = cd2x.upload_tasks(per=50, path_prefix="/迅雷云盘/_subhub_xl/")
    assert [t["name"] for t in tasks] == ["keep"]
    assert truncated is False


# ---------------- wait_copy：截断不得判完成 ----------------

def test_wait_copy_refuses_completion_when_queue_truncated(monkeypatch):
    monkeypatch.setattr(cd2x.cd2, "list_dir",
                        lambda p, force=False: {"files": [{"name": "E01.mkv", "isDirectory": False}]})
    # 队列永远翻不完（totalCount 远大于取到的量，且每次都满页）。
    monkeypatch.setattr(cd2x.cd2, "get_upload_list",
                        lambda **kw: {"status": "0", "totalCount": 9999,
                                      "uploadFiles": [_task("x")]})
    # 假时钟：每次调用前进 2 秒，timeout=1 → 只有第一轮会被执行，
    # 那一轮的 done_ok 必须为 False，否则说明截断标志没生效。
    _t = [0.0]

    def fake_time():
        _t[0] += 2.0
        return _t[0]

    monkeypatch.setattr(cd2x.time, "time", fake_time)
    monkeypatch.setattr(cd2x.time, "sleep", lambda s: None)
    r = cd2x.wait_copy("/123云盘/t", expect_names=["E01.mkv"], timeout=1)
    # 首轮就超时（时钟跳过 deadline），last 还没写入 → 关键断言是"没判完成"
    assert r["ok"] is False
    assert r["msg"] == "CD2 复制超时"
    assert r["last"] is None


def test_wait_copy_records_queue_truncated_in_last(monkeypatch):
    """文件一直没出现时循环会写 last，此时必须带上 queue_truncated=True。"""
    monkeypatch.setattr(cd2x.cd2, "list_dir", lambda p, force=False: {"files": []})
    monkeypatch.setattr(cd2x.cd2, "get_upload_list",
                        lambda **kw: {"status": "0", "totalCount": 9999,
                                      "uploadFiles": [_task("x")]})
    _t = [0.0]

    def fake_time():
        _t[0] += 0.5
        return _t[0]

    monkeypatch.setattr(cd2x.time, "time", fake_time)
    monkeypatch.setattr(cd2x.time, "sleep", lambda s: None)
    r = cd2x.wait_copy("/123云盘/t", expect_names=["E01.mkv"], timeout=5)
    assert r["ok"] is False
    assert r["last"]["queue_truncated"] is True


def test_wait_copy_ok_when_queue_complete(monkeypatch):
    monkeypatch.setattr(cd2x.cd2, "list_dir",
                        lambda p, force=False: {"files": [{"name": "E01.mkv", "isDirectory": False}]})
    monkeypatch.setattr(cd2x.cd2, "get_upload_list",
                        lambda **kw: {"status": "0", "totalCount": 0, "uploadFiles": []})
    r = cd2x.wait_copy("/123云盘/t", expect_names=["E01.mkv"], timeout=5)
    assert r["ok"] is True
    assert r["queue_truncated"] is False


# ---------------- clean_root：截断时整轮跳过 ----------------

def test_clean_root_skips_round_when_queue_truncated(monkeypatch):
    purged = []
    monkeypatch.setattr(cd2x, "ensure_root", lambda: cd2x.XL_ROOT)
    monkeypatch.setattr(cd2x, "upload_tasks", lambda **kw: ([], True))
    monkeypatch.setattr(cd2x, "_entries",
                        lambda p: [{"name": "1000_aa", "isDirectory": True,
                                    "fullPath": cd2x.XL_ROOT + "/1000_aa"}])
    monkeypatch.setattr(cd2x, "purge_temp", lambda p: purged.append(p))
    cd2x.clean_root()
    assert purged == []


def test_clean_root_purges_expired_when_queue_complete(monkeypatch):
    purged = []
    monkeypatch.setattr(cd2x, "ensure_root", lambda: cd2x.XL_ROOT)
    monkeypatch.setattr(cd2x, "upload_tasks", lambda **kw: ([], False))
    monkeypatch.setattr(cd2x, "_entries",
                        lambda p: [{"name": "1000_aa", "isDirectory": True,
                                    "fullPath": cd2x.XL_ROOT + "/1000_aa"}])
    monkeypatch.setattr(cd2x, "purge_temp", lambda p: purged.append(p))
    cd2x.clean_root()
    assert purged == [cd2x.XL_ROOT + "/1000_aa"]


# ---------------- upload_local：三条真校验 ----------------

def _stub_upload(monkeypatch, tmp_path, *, written=None, close=None, files_after=None):
    src = tmp_path / "a.bin"
    src.write_bytes(b"x" * 10)
    monkeypatch.setattr(cd2x, "ensure_cd2_path", lambda p: p)
    monkeypatch.setattr(cd2x.cd2, "create_file",
                        lambda d, n: {"status": "0", "handle": "h1"})
    monkeypatch.setattr(cd2x.cd2, "close_file", lambda h: close or {"status": "0", "success": True})
    monkeypatch.setattr(
        cd2x.cd2, "write_file",
        lambda h, pos, buf: {"status": "0", "written": len(buf) if written is None else written})
    monkeypatch.setattr(
        cd2x.cd2, "list_dir",
        lambda p, force=False: {"files": files_after if files_after is not None
                                else [{"name": "a.bin", "size": 10, "isDirectory": False}]})
    return str(src)


def test_upload_local_ok(monkeypatch, tmp_path):
    src = _stub_upload(monkeypatch, tmp_path)
    r = cd2x.upload_local(src, "/123云盘/EMBY/t")
    assert r["ok"] is True
    assert r["size"] == 10


def test_upload_local_short_write_fails(monkeypatch, tmp_path):
    src = _stub_upload(monkeypatch, tmp_path, written=3)
    r = cd2x.upload_local(src, "/123云盘/EMBY/t")
    assert r["ok"] is False
    assert "短写" in r["error"]


def test_upload_local_close_file_failure(monkeypatch, tmp_path):
    src = _stub_upload(monkeypatch, tmp_path, close={"status": "0", "success": False})
    r = cd2x.upload_local(src, "/123云盘/EMBY/t")
    assert r["ok"] is False
    assert "CloseFile" in r["error"]


def test_upload_local_missing_on_readback(monkeypatch, tmp_path):
    src = _stub_upload(monkeypatch, tmp_path, files_after=[])
    r = cd2x.upload_local(src, "/123云盘/EMBY/t")
    assert r["ok"] is False
    assert "回查" in r["error"]


def test_upload_local_size_mismatch(monkeypatch, tmp_path):
    src = _stub_upload(monkeypatch, tmp_path,
                       files_after=[{"name": "a.bin", "size": 4, "isDirectory": False}])
    r = cd2x.upload_local(src, "/123云盘/EMBY/t")
    assert r["ok"] is False
    assert "大小不一致" in r["error"]


# ---------------- tree 节点上限 ----------------

def test_tree_marks_truncated_and_returns_empty(monkeypatch):
    monkeypatch.setattr(
        cd2x.cd2, "list_dir",
        lambda p, force=False: {"files": [{"name": "f%d.mkv" % i, "size": 1, "isDirectory": False}
                                          for i in range(50)]})
    assert cd2x.tree("/x", max_nodes=10) == []
    assert cd2x.last_tree_truncated() is True


def test_tree_not_truncated_for_small_dir(monkeypatch):
    monkeypatch.setattr(
        cd2x.cd2, "list_dir",
        lambda p, force=False: {"files": [{"name": "f%d.mkv" % i, "size": 1, "isDirectory": False}
                                          for i in range(3)]})
    assert len(cd2x.tree("/x", max_nodes=10)) == 3
    assert cd2x.last_tree_truncated() is False


# ---------------- save_123_share：预览截断即中止 ----------------

def test_save_123_share_aborts_when_preview_truncated(monkeypatch):
    called = []
    monkeypatch.setattr(fast123, "preview_123", lambda *a, **kw: {
        "ok": True, "share_key": "k", "share_name": "n", "top_name": "t",
        "total": 2, "truncated": True,
        "files": [{"name": "E01.mkv", "rel": "E01.mkv", "size": 1}]})
    monkeypatch.setattr(fast123.pan123, "save_share",
                        lambda *a, **kw: called.append(a) or (True, 1, ""))
    r = fast123.save_123_share("k")
    assert r["ok"] is False
    assert r["status"] == "truncated"
    assert r["truncated"] is True
    assert r["saved_count"] == 0
    assert "截断" in r["error"]
    assert called == []


def test_save_123_share_works_without_truncated_key(monkeypatch):
    """老桩（不含 truncated 键）必须继续正常走转存。"""
    monkeypatch.setattr(fast123, "preview_123", lambda *a, **kw: {
        "ok": True, "share_key": "k", "share_name": "n", "top_name": "t",
        "total": 1,
        "files": [{"name": "E01.mkv", "rel": "E01.mkv", "size": 1}]})
    monkeypatch.setattr(fast123.pan123, "ensure_folder_path", lambda *a, **kw: 1)
    monkeypatch.setattr(fast123.pan123, "save_share", lambda *a, **kw: (True, 2, ""))
    monkeypatch.setattr(fast123, "_rename_saved", lambda *a, **kw: [])
    r = fast123.save_123_share("k")
    assert r["ok"] is True
    assert r["saved_count"] == 1


# ---------------- D3-09：share_list / preview_share 截断透出 ----------------

def test_share_list_marks_truncation_at_max_pages(monkeypatch):
    from integrations import pan123

    def fake_req(url, auth=False, **kw):
        return {"code": 0, "data": {"InfoList": [{"FileName": "f", "FileId": 1, "Type": 0}],
                                    "Next": "2"}}

    monkeypatch.setattr(pan123, "_req", fake_req)
    out = pan123.share_list("k", "", "0", max_pages=3)
    assert len(out) == 3
    assert pan123.last_share_list_truncated() is True


def test_share_list_not_truncated_when_next_is_minus_one(monkeypatch):
    from integrations import pan123
    monkeypatch.setattr(pan123, "_req", lambda url, auth=False, **kw: {
        "code": 0, "data": {"InfoList": [{"FileName": "f", "FileId": 1, "Type": 0}],
                            "Next": "-1"}})
    assert len(pan123.share_list("k", "", "0")) == 1
    assert pan123.last_share_list_truncated() is False


def test_preview_share_propagates_root_truncation(monkeypatch):
    """根目录被翻页截断时，整份预览必须标 truncated（不能只算子目录）。"""
    from integrations import pan123
    monkeypatch.setattr(pan123, "share_info", lambda k: {})
    monkeypatch.setattr(pan123, "share_list",
                        lambda k, p="", pid="0", max_pages=20: (
                            setattr(pan123._LAST_SHARE_TRUNC, "v", True) or
                            [{"FileName": "E01.mkv", "FileId": 1, "Type": 0, "Size": 10}]))
    r = pan123.preview_share("k")
    assert r["success"] is True
    assert r["truncated"] is True


def test_preview_share_clean_when_no_truncation(monkeypatch):
    from integrations import pan123
    monkeypatch.setattr(pan123, "share_info", lambda k: {})
    monkeypatch.setattr(pan123, "share_list",
                        lambda k, p="", pid="0", max_pages=20: (
                            setattr(pan123._LAST_SHARE_TRUNC, "v", False) or
                            [{"FileName": "E01.mkv", "FileId": 1, "Type": 0, "Size": 10}]))
    r = pan123.preview_share("k")
    assert r["success"] is True
    assert r["truncated"] is False


# ---------------- D3-P2：cd2x 失败不得静默变成「空/超时」 ----------------

def test_entries_returns_none_on_list_failure(monkeypatch):
    monkeypatch.setattr(cd2x.cd2, "list_dir",
                        lambda p, force=False: {"status": "16", "files": [], "errmsg": "Invalid auth token"})
    assert cd2x._entries("/x") is None


def test_entries_returns_none_on_exception(monkeypatch):
    def boom(p, force=False):
        raise RuntimeError("network down")

    monkeypatch.setattr(cd2x.cd2, "list_dir", boom)
    assert cd2x._entries("/x") is None


def test_entries_returns_list_on_success(monkeypatch):
    monkeypatch.setattr(cd2x.cd2, "list_dir",
                        lambda p, force=False: {"status": "0",
                                                "files": [{"name": "a", "isDirectory": False}]})
    assert [x["name"] for x in cd2x._entries("/x")] == ["a"]


def test_new_slot_raises_when_create_folder_fails(monkeypatch):
    monkeypatch.setattr(cd2x, "ensure_root", lambda: cd2x.XL_ROOT)
    monkeypatch.setattr(cd2x.cd2, "create_folder",
                        lambda parent, name: {"status": "16", "success": False,
                                              "errmsg": "Invalid auth token"})
    with pytest.raises(RuntimeError) as ei:
        cd2x.new_slot()
    assert "暂存槽" in str(ei.value)


def test_stage_reports_cd2_outage_instead_of_timeout(monkeypatch):
    monkeypatch.setattr(cd2x, "new_slot", lambda: cd2x.XL_ROOT + "/1000_aa")
    monkeypatch.setattr(cd2x, "_entries", lambda p: None)
    r = cd2x.stage("https://pan.xunlei.com/s/x")
    assert r["ok"] is False
    assert "CD2" in r["msg"]


def test_clean_root_skips_when_root_listing_fails(monkeypatch, capsys):
    monkeypatch.setattr(cd2x, "ensure_root", lambda: cd2x.XL_ROOT)
    monkeypatch.setattr(cd2x, "upload_tasks", lambda **kw: ([], False))
    monkeypatch.setattr(cd2x, "_entries", lambda p: None)
    purged = []
    monkeypatch.setattr(cd2x, "purge_temp", lambda p: purged.append(p))
    cd2x.clean_root()
    assert purged == []
    assert "列举暂存根目录失败" in capsys.readouterr().out
