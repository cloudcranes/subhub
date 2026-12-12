# -*- coding: utf-8 -*-
"""v2.23.1 P1 正确性回归测试。

覆盖评审报告 A-03 / A-04 / A-10 / A-12：
- A-03 「限定季」在 worker 子线程内不再丢失（season 显式贯穿 _worker→_transfer→_apply_best）。
- A-04 并发任务共享 spool 时的文件认领跨任务互斥，files_since 不再把他人文件算作自己。
- A-10 续传时服务器忽略 Range（200 全量）不再误判 size-mismatch / 不重下；大小不符时清理分片。
- A-12 reorganize_show 部分失败 / 无可整理文件时不再返回 ok=True。
（D-10：123 原生离线已停用不恢复，原 A-11 用例随 services/pan123_offline.py 一并删除。）
"""
import http.server
import json
import os
import threading
import time

import pytest


# ───────────────────────── A-03 ─────────────────────────
def test_transfer_threads_season_and_job_to_apply_best(monkeypatch):
    from services import transfer

    cap = {}

    def fake_apply(sub, season=None, job_id=None):
        cap["season"] = season
        cap["job_id"] = job_id
        return {"ok": True}

    monkeypatch.setattr(transfer, "_apply_best", fake_apply)
    monkeypatch.setattr(transfer, "is_cancelled", lambda *a, **k: False)
    res = transfer._transfer({"id": 7, "season": 2, "name": "X", "category": "国漫"},
                             True, season=2, job_id=99)
    assert res == {"ok": True}
    assert cap["season"] == 2 and cap["job_id"] == 99


def test_season_ctx_filters_in_worker_thread(monkeypatch):
    from services import transfer, episodes

    monkeypatch.setattr(episodes, "existing_episodes", lambda *a, **k: set())
    trees = [{"shareCode": "s", "receiveCode": "r", "tree": [
        {"name": "Show.S01E01.mkv", "rel": "Show.S01E01.mkv", "isDir": False, "size": 1},
        {"name": "Show.S02E01.mkv", "rel": "Show.S02E01.mkv", "isDir": False, "size": 1},
        {"name": "Show.S02E02.mkv", "rel": "Show.S02E02.mkv", "isDir": False, "size": 1},
    ]}]
    box = {}

    def run():
        episodes.set_plan_season(0)       # 模拟主线程默认季（旧实现即止于此，子线程丢失）
        transfer._enter_season_ctx(2)     # 模拟 worker 线程内显式设置限定季
        box["season"] = episodes.plan_season()
        box["pz"] = episodes.plan_puzzle(trees, "国漫", "Show")

    t = threading.Thread(target=run)
    t.start()
    t.join()
    assert box["season"] == 2
    assert set(box["pz"]["covered"]) == {"S02E01", "S02E02"}
    assert "S01E01" not in box["pz"]["covered"]


# ───────────────────────── A-04 ─────────────────────────
def _mkfile(path, data=b"x"):
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)
    return path


def test_xunlei_claim_cross_task_exclusive(tmp_path, monkeypatch, fresh_db):
    from services import xunlei_local as xl

    # R5C-07：认领会按 claim 里的 job 状态回收无主文件，因此这里必须用真实的
    # running job 行（旧测试传裸 id 1/2，在共享库里可能命中已结束的历史 job）。
    j1 = fresh_db.add_job("xunlei_local", "a.mkv", "running", "测试")
    j2 = fresh_db.add_job("xunlei_local", "b.mkv", "running", "测试")
    monkeypatch.setattr(xl, "_spool", lambda: str(tmp_path))
    f1 = _mkfile(str(tmp_path / "a.mkv"))
    f2 = _mkfile(str(tmp_path / "b.mkv"))

    g1 = xl._claim_files([f1, f2], j1, str(tmp_path))
    assert set(g1) == {f1, f2}, "任务1应认领全部文件"

    # 第二个任务不能抢到已被任务1认领的同一批文件
    g2 = xl._claim_files([f1, f2], j2, str(tmp_path))
    assert g2 == [], "任务2不应认领任务1的文件"

    # files_since 对任务2应过滤掉任务1已认领的文件，避免串台
    assert xl.files_since(str(tmp_path), 0, jid=j2) == [], "files_since 不应吐出他人认领的文件"

    # 释放任务1后，任务2可正常认领
    xl._release_claims(j1)
    g3 = xl._claim_files([f1], j2, str(tmp_path))
    assert g3 == [f1], "释放后任务2应能认领"
    xl._release_claims(j2)


# ───────────────────────── A-10 ─────────────────────────
class _RangeHandler(http.server.BaseHTTPRequestHandler):
    payload = b""
    support_range = False

    def log_message(self, *a):
        pass

    def do_GET(self):
        data = self.payload
        rng = self.headers.get("Range")
        if self.support_range and rng and rng.startswith("bytes="):
            try:
                spec = rng.split("=", 1)[1]
                s, e = spec.split("-", 1)
                start = int(s) if s else 0
                end = int(e) if e else len(data) - 1
            except Exception:
                start, end = 0, len(data) - 1
            chunk = data[start:end + 1]
            self.send_response(206)
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, len(data)))
            self.send_header("Content-Length", str(len(chunk)))
            self.end_headers()
            self.wfile.write(chunk)
        else:
            # 故意忽略 Range，返回 200 全量（模拟不支持断点的直链）
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)


def _serve(payload, support_range):
    H = type("H", (_RangeHandler,), {"payload": payload, "support_range": support_range})
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, "http://127.0.0.1:%d/file.bin" % srv.server_address[1]


def _patch_dl(monkeypatch):
    import requests
    from services import downloader as dl
    store = {}
    monkeypatch.setattr(dl, "_set", lambda tid, **kv: store.update(kv))
    # R4-C-04：收尾写 done 走条件写（仅 downloading 生效）。桩里把状态一并推进到目标值，
    # 与真实 SQL 条件写「命中即生效」等价。
    monkeypatch.setattr(dl, "_set_if_downloading",
                        lambda tid, **kv: (store.update(kv), 1)[1])
    monkeypatch.setattr(dl, "_one", lambda tid: {"status": store.get("status") or "downloading"})
    monkeypatch.setattr(dl, "_dl_touch", lambda tid: None)
    monkeypatch.setattr(dl, "_get_session", lambda: requests.Session())
    monkeypatch.setattr(dl, "speed_limit_bps", lambda: 0)
    monkeypatch.setattr(dl.db, "current_owner", lambda: "t")
    return dl, store


def _seed_resume(path, payload, url):
    """预置 4 字节 .part + 匹配的 .partmeta，模拟上次续传中断。"""
    part = path + ".part"
    with open(part, "wb") as f:
        f.write(payload[:4])
    meta = path + ".partmeta"
    with open(meta, "w", encoding="utf-8") as f:
        json.dump({"total": len(payload), "conn": 1,
                   "layout": [[0, len(payload) - 1]], "url": url,
                   "ts": time.time(), "v": 1}, f)


def test_download_resume_server_ignores_range_200(tmp_path, monkeypatch):
    """A-10：续传 + 服务器忽略 Range 返回 200 → 应整份重写并成功，而非 size-mismatch。"""
    dl, store = _patch_dl(monkeypatch)
    payload = b"ABCDEFGHIJ"
    srv, url = _serve(payload, support_range=False)
    try:
        path = str(tmp_path / "f.bin")
        _seed_resume(path, payload, url)
        r = dl._download_file("t1", url, path, len(payload))
        assert r == "done", store
        with open(path, "rb") as f:
            assert f.read() == payload
    finally:
        srv.shutdown()


def test_download_resume_server_honors_range_206(tmp_path, monkeypatch):
    """A-10 对照：服务器支持 Range（206）时，续传应正确追加拼接出完整文件。"""
    dl, store = _patch_dl(monkeypatch)
    payload = b"ABCDEFGHIJ"
    srv, url = _serve(payload, support_range=True)
    try:
        path = str(tmp_path / "g.bin")
        _seed_resume(path, payload, url)
        r = dl._download_file("t2", url, path, len(payload))
        assert r == "done", store
        with open(path, "rb") as f:
            assert f.read() == payload
    finally:
        srv.shutdown()


# ───────────────────────── A-12 ─────────────────────────
def _ep_item(fid, ep):
    return {"FileName": "测试剧.S01E%02d.mkv" % ep, "FileId": fid, "Size": 100, "Type": 0}


def _patch_norm(monkeypatch, plans, move_ok=None):
    from services import normalize as nz
    move_ok = move_ok or {}
    monkeypatch.setattr(nz.pan123, "ensure_folder_path", lambda a, b: "catid")
    monkeypatch.setattr(nz.pan123, "ensure_folder", lambda a, b: "s1")
    monkeypatch.setattr(nz.pan123, "move_files",
                        lambda ids, dest: move_ok.get(str(ids[0]), True))
    monkeypatch.setattr(nz.pan123, "rename", lambda a, b: True)
    monkeypatch.setattr(nz.pan123, "trash_item", lambda it: True)
    cat_items = [{"Type": 1, "FileName": "测试剧 (2021)", "FileId": "newid"}]
    monkeypatch.setattr(nz, "_pan_items", lambda fid: cat_items if fid == "catid" else [])
    monkeypatch.setattr(nz, "_pan_collect", lambda did, dname: list(plans))
    monkeypatch.setattr(nz, "_pan_find_dir", lambda fid, name: None)
    return nz


def test_reorganize_show_all_success(monkeypatch):
    plans = [(_ep_item("f1", 1), "测试剧 (2021)", 0, "newid"),
             (_ep_item("f2", 2), "测试剧 (2021)", 0, "newid")]
    nz = _patch_norm(monkeypatch, plans, {})
    res = nz.reorganize_show("国漫", "测试剧 (2021)")
    assert res["ok"] is True, res


def test_reorganize_show_partial_failure_not_ok(monkeypatch):
    """A-12：有文件整理失败时 ok 必须为 False（旧实现恒 True）。"""
    plans = [(_ep_item("f1", 1), "测试剧 (2021)", 0, "newid"),
             (_ep_item("f2", 2), "测试剧 (2021)", 0, "newid")]
    nz = _patch_norm(monkeypatch, plans, {"f1": False})
    res = nz.reorganize_show("国漫", "测试剧 (2021)")
    assert res["ok"] is False, res
    assert any(d.get("ok") is False for d in res["details"])


def test_reorganize_show_no_files_not_ok(monkeypatch):
    """A-12：无可整理文件时 ok=False 且提示明确。"""
    nz = _patch_norm(monkeypatch, [])
    res = nz.reorganize_show("国漫", "测试剧 (2021)")
    assert res["ok"] is False, res
    assert "无可整理文件" in res["msg"]
