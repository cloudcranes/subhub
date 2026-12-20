# -*- coding: utf-8 -*-
"""task-41：A-15 / A-19 / A-20 / A-22-lite 单测。"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class _H:
    def __init__(self, addr=("127.0.0.1", 1)):
        self.client_address = addr
        self.code = None
        self.obj = None

    def _json(self, code, obj):
        self.code = code
        self.obj = obj
        return True


# ───────────────────────── A-15 订阅数值/分类校验 ─────────────────────────
def test_create_disabled_ignores_bad_interval_403(fresh_db):
    from api import subs
    h = _H()
    subs.handle(h, "/api/pan/subscriptions", "POST", {},
                {"name": "n", "keyword": "k", "interval_hours": "abc"})
    assert h.code == 403 and "MoviePilot" in h.obj["error"]
    assert fresh_db.list_pan_subs() == []


def test_create_disabled_ignores_out_of_range_interval_403(fresh_db):
    from api import subs
    h = _H()
    subs.handle(h, "/api/pan/subscriptions", "POST", {},
                {"name": "n", "keyword": "k", "interval_hours": 999999})
    assert h.code == 403 and "MoviePilot" in h.obj["error"]
    assert fresh_db.list_pan_subs() == []


def test_create_disabled_archived_field_403(fresh_db):
    from api import subs
    h = _H()
    subs.handle(h, "/api/pan/subscriptions", "POST", {},
                {"name": "n", "keyword": "k", "archived": 2})
    assert h.code == 403 and "MoviePilot" in h.obj["error"]
    assert fresh_db.list_pan_subs() == []


def test_create_disabled_bad_category_403(fresh_db):
    from api import subs
    h = _H()
    subs.handle(h, "/api/pan/subscriptions", "POST", {},
                {"name": "n", "keyword": "k", "category": "不存在的分类"})
    assert h.code == 403 and "MoviePilot" in h.obj["error"]
    assert fresh_db.list_pan_subs() == []


def test_create_disabled_even_with_valid_payload_403(fresh_db):
    from api import subs
    h = _H()
    subs.handle(h, "/api/pan/subscriptions", "POST", {},
                {"name": "n", "keyword": "k", "category": "电影/华语电影",
                 "interval_hours": "6", "max_episodes_per_run": "3"})
    assert h.code == 403 and "MoviePilot" in h.obj["error"]
    assert fresh_db.list_pan_subs() == []


def test_update_bad_interval_400(fresh_db):
    from api import subs
    sid = fresh_db.add_pan_sub("n", "k", "日番")
    h = _H()
    subs.handle(h, "/api/pan/subscriptions/%d" % sid, "PUT", {},
                {"interval_hours": "not-int"})
    assert h.code == 400 and "interval_hours" in h.obj["error"]


def test_update_bad_category_400(fresh_db):
    from api import subs
    sid = fresh_db.add_pan_sub("n", "k", "日番")
    h = _H()
    subs.handle(h, "/api/pan/subscriptions/%d" % sid, "PUT", {},
                {"category": "瞎写"})
    assert h.code == 400 and "分类" in h.obj["error"]


def test_update_valid_local_numeric_ok(fresh_db):
    from api import subs
    sid = fresh_db.add_pan_sub("n", "k", "日番")
    h = _H()
    subs.handle(h, "/api/pan/subscriptions/%d" % sid, "PUT", {},
                {"interval_hours": "6", "max_episodes_per_run": "4",
                 "episode_offset": "1", "season_map": "1=2"})
    assert h.code == 200
    row = [x for x in fresh_db.list_pan_subs() if x["id"] == sid][0]
    assert int(row["interval_hours"]) == 6 and int(row["max_episodes_per_run"]) == 4
    assert int(row["episode_offset"]) == 1 and row["season_map"] == '{"1":2}'


def test_update_mp_managed_fields_rejected_403(fresh_db):
    from api import subs
    sid = fresh_db.add_pan_sub("n", "k", "日番")
    h = _H()
    subs.handle(h, "/api/pan/subscriptions/%d" % sid, "PUT", {},
                {"season": "2", "tmdb_id": "12345"})
    assert h.code == 403 and "MoviePilot" in h.obj["error"]
    row = [x for x in fresh_db.list_pan_subs() if x["id"] == sid][0]
    assert int(row["season"]) == 0 and int(row["tmdb_id"]) == 0


# ───────────────────────── A-19 fast123 截断标记 ─────────────────────────
def test_save_manifest_truncation_counts(monkeypatch):
    from services import fast123
    monkeypatch.setattr(fast123.pan123, "ensure_folder_path", lambda base, d: base)
    monkeypatch.setattr(fast123.pan123, "upload_request",
                        lambda pid, name, size, md5: {"Reuse": True, "Info": {"FileId": "9"}})
    files = [{"name": "a.mkv", "rel": "a.mkv", "size": 10, "md5": "0" * 32},
             {"name": "b.mkv", "rel": "b.mkv", "size": 20, "md5": "1" * 32}]
    r = fast123.save_manifest(files, max_files=1)
    assert r["total_count"] == 2
    assert r["total"] == 2
    assert r["processed_count"] == 1
    assert r["truncated"] is True
    assert r["ok"] is False and r["status"] == "truncated"


def test_save_123_share_total_count(monkeypatch):
    from services import fast123
    monkeypatch.setattr(fast123, "preview_123", lambda *a, **k: {
        "ok": True, "share_key": "k", "files": [
            {"name": "e1.mkv", "rel": "e1.mkv"}, {"name": "e2.mkv", "rel": "e2.mkv"}],
        "top_name": "top"})
    monkeypatch.setattr(fast123.pan123, "ensure_folder_path", lambda base, d: base)
    monkeypatch.setattr(fast123.pan123, "save_share",
                        lambda key, pwd, f, pid: (True, "id-" + f["name"], ""))
    r = fast123.save_123_share("http://x", max_files=1, rename=False)
    assert r["total_count"] == 2
    assert r["processed_count"] == 1
    assert r["truncated"] is True


# ───────────────────────── A-20 cd2x slot/cleanup ─────────────────────────
def test_new_slot_random_suffix(monkeypatch):
    from services import cd2x
    monkeypatch.setattr(cd2x, "ensure_root", lambda: cd2x.XL_ROOT)
    created = []
    # D3-P2：new_slot 现在校验 create_folder 的返回，桩要给出成功结果。
    monkeypatch.setattr(cd2x.cd2, "create_folder",
                        lambda parent, name: created.append(name) or {"status": "0", "success": True})
    s1 = cd2x.new_slot()
    s2 = cd2x.new_slot()
    assert s1.startswith(cd2x.XL_ROOT + "/") and "_" in s1.rsplit("/", 1)[-1]
    assert s1 != s2  # 随机后缀避免撞名


def test_cleanup_requires_path_and_uses_permanent_for_xunlei(monkeypatch):
    from services import cd2x
    called = []
    monkeypatch.setattr(cd2x.cd2, "delete_path", lambda p: called.append(("trash", p)) or {"status": "0", "success": True})
    monkeypatch.setattr(cd2x.cd2, "delete_permanent", lambda p: called.append(("permanent", p)) or {"status": "0", "success": True})
    r = cd2x.cleanup(None)
    assert r["ok"] is False and called == []
    r2 = cd2x.cleanup("/迅雷云盘/_subhub_xl/123_ab")
    assert r2["ok"] is True and called == [("permanent", "/迅雷云盘/_subhub_xl/123_ab")]
    r3 = cd2x.cleanup("/123云盘/_preview_1")
    assert r3["ok"] is True and called[-1] == ("trash", "/123云盘/_preview_1")


def test_clean_root_only_expired_inactive(monkeypatch):
    from services import cd2x
    monkeypatch.setattr(cd2x, "ensure_root", lambda: cd2x.XL_ROOT)
    # now = 1e9 秒；TTL 24h → cutoff = (1e9-86400)*1000 ms
    monkeypatch.setattr(cd2x.time, "time", lambda: 1_000_000_000)
    names = ["900000000000",          # 旧且无活动 → 删
             "900000000001_oldlive",  # 旧但有活动上传 → 保留
             "999999999000_fresh"]    # 未过期 → 保留
    monkeypatch.setattr(cd2x.cd2, "list_dir", lambda path, force=True: {
        "files": [{"name": n, "isDirectory": True, "fullPath": cd2x.XL_ROOT + "/" + n}
                  for n in names]})
    # D3-02：clean_root 现在按 totalCount 翻页读全上传队列；这里显式给 totalCount=1，
    # 表示「队列只有这一条、已经取全」，否则会被判为截断而整轮跳过。
    monkeypatch.setattr(cd2x.cd2, "get_upload_list", lambda **k: {
        "status": "0", "totalCount": 1,
        "uploadFiles": [{"status": "Uploading", "transfered": 1, "size": 100,
                         "destPath": cd2x.XL_ROOT + "/900000000001_oldlive"}]})
    deleted = []
    monkeypatch.setattr(cd2x.cd2, "delete_permanent", lambda p: deleted.append(p) or {"status": "0", "success": True})
    cd2x.clean_root()
    assert cd2x.XL_ROOT + "/900000000000" in deleted
    assert cd2x.XL_ROOT + "/900000000001_oldlive" not in deleted
    assert cd2x.XL_ROOT + "/999999999000_fresh" not in deleted


# ───────────────────────── A-22-lite 日志闭环 ─────────────────────────
def test_log_levels_no_raise_and_write(monkeypatch, tmp_path):
    from core import log
    p = str(tmp_path / "app.log")
    monkeypatch.setenv("SUBHUB_LOG", p)
    # P0-3 起默认级别由 debug 收紧为 info（生产不再往盘上刷 debug）。模块级 _LEVEL
    # 在 import 期固化，只改环境变量不生效，这里直接 setup_logging 调级别。
    log.setup_logging(level="debug")
    log.info("t.info", "hello")
    log.warn("t.warn", ValueError("bad"), "x=1")
    log.debug("t.debug", "dbg")
    log.err("t.err", RuntimeError("boom"))
    body = open(p, encoding="utf-8").read()
    assert "[info]" in body and "[warn]" in body and "[debug]" in body and "[err]" in body


def test_dispatch_500_writes_log_err(monkeypatch):
    import app as appmod
    errs, infos = [], []
    monkeypatch.setattr(appmod.log, "err", lambda tag, exc=None, extra="": errs.append((tag, str(exc))))
    monkeypatch.setattr(appmod.log, "info", lambda tag, extra="": infos.append((tag, extra)))
    monkeypatch.setattr(appmod.log, "warn", lambda *a, **k: None)

    class _Grp:
        def handle(self, h, path, method, q, body):
            raise RuntimeError("boom-500")

    monkeypatch.setattr(appmod, "_API_GROUPS", (_Grp(),))
    monkeypatch.setattr(appmod, "_token_value", lambda: "")
    monkeypatch.setattr(appmod, "_auth_required", lambda: False)
    monkeypatch.setattr(appmod, "_is_mgmt_path", lambda p: False)
    monkeypatch.setattr(appmod, "_access_log", lambda *a, **k: None)

    captured = {}
    monkeypatch.setattr(appmod.H, "_json", lambda self, code, obj: captured.update(code=code, obj=obj))

    h = object.__new__(appmod.H)
    h.path = "/api/boom"
    h.headers = {}
    h.client_address = ("127.0.0.1", 1)
    h._status = None
    h._dispatch("GET")
    assert captured.get("code") == 500
    assert any(t == "http.500" for t, _ in errs)


def test_access_log_calls_info(monkeypatch):
    import app as appmod
    infos = []
    monkeypatch.setattr(appmod.log, "info", lambda tag, extra="": infos.append((tag, extra)))
    appmod._access_log("rid", "GET", "/x", 200, 5.0)
    assert infos and infos[0][0] == "access"
