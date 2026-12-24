"""v2.26.0 P0+P1：123 云盘重命名优化回归测试。

覆盖 R1 命名格式/模板/正则、R2 订阅模板下传与失败可见、R3 手动改名触发 strm +
文件路径回退、R4 fast123 重命名失败计数、R5 订阅校验与新预览接口。
全部为纯本地测试：不触网、不写真实 .env、不碰真实 123 目录。
"""

import pytest

from core import db
from services import normalize, transfer, fast123
from api import subs as subsapi
from api import cloud as cloudapi


class _H:
    """最小 handler 桩：记录 _json 的 (code, obj)。"""

    def __init__(self):
        self.code = None
        self.obj = None
        self.n = 0

    def _json(self, code, obj):
        self.code = code
        self.obj = obj
        self.n += 1


def _call(fn, path, method="GET", q=None, body=None, mg=None):
    """直调 handler（带 mg）。"""
    h = _H()
    fn(h, path, method, q or {}, body or {}, mg)
    return h


def _call_api(path, method="GET", q=None, body=None):
    """走公开路由表 handle()。"""
    h = _H()
    subsapi.handle(h, path, method, q or {}, body or {})
    return h


# ── R1 _std_name ────────────────────────────────────────────────────────────
def test_std_name_default_format():
    assert normalize._std_name("银魂 (2006)", 1, 2, "万事屋", "2160p", "mkv") == \
        "银魂 (2006) - S01E02 - 万事屋 [2160p].mkv"


def test_std_name_without_title():
    assert normalize._std_name("银魂 (2006)", 1, 2, "", "1080p", "mkv") == \
        "银魂 (2006) - S01E02 [1080p].mkv"


def test_std_name_template_and_auto_prefix():
    # 模板含 {show}：原样使用
    assert normalize._std_name("银魂 (2006)", 1, 2, "万事屋", "2160p", "mkv",
                               template="{show} {year} S{season:02d}E{episode:02d} {title}.{ext}") == \
        "银魂 (2006) 2006 S01E02 万事屋.mkv"
    # 模板不含 {show}：自动前缀剧名；不含 {ext}：自动补扩展名
    assert normalize._std_name("银魂 (2006)", 1, 2, "万事屋", "", "",
                               template="S{season:02d}E{episode:02d} {title}") == \
        "银魂 (2006) - S01E02 万事屋.mp4"


def test_std_name_year_not_duplicated_and_bad_template_falls_back():
    # show 已带年份 + year 参数：不出现两个年份
    out = normalize._std_name("银魂 (2006)", 1, 1, "t", "", "mkv", year="2006")
    assert out.count("2006") == 1
    # 非法模板回退默认格式，不抛
    assert normalize._std_name("银魂 (2006)", 1, 1, "t", "", "mkv", template="{bogus}") == \
        "银魂 (2006) - S01E01 - t.mkv"


def test_std_name_sanitizes_path_chars():
    out = normalize._std_name("a/b\x00c", 1, 1, "t/x", "", "mkv")
    assert "/" not in out and "\x00" not in out


# ── R1 reorganize_show：正则 / 预览只读 / 0 文件 ───────────────────────────
def test_reorganize_invalid_regex_returns_error():
    r = normalize.reorganize_show("剧集", "银魂", rename_regex="([")
    assert r["ok"] is False
    assert "rename_regex" in r["msg"]
    assert r["plans"] == []


def _fake_pan(monkeypatch, files, show_name="银魂 (2024)"):
    """把 123 目录层打桩：分类目录下有一个剧目录，内含 files 个视频。"""
    calls = {"ensure": [], "rename": [], "move": [], "trash": []}
    show_item = {"FileId": "SHOW1", "FileName": show_name, "Type": 1}

    monkeypatch.setattr(normalize.config, "g", lambda k, d=None: "EMBY1" if k == "EMBY_CID" else d)
    monkeypatch.setattr(normalize.pan123, "ensure_folder_path",
                        lambda pid, rel: calls["ensure"].append((pid, rel)) or "CAT1")
    monkeypatch.setattr(normalize, "_pan_items",
                        lambda pid: [{"FileId": "CAT1", "FileName": "剧集", "Type": 1}]
                        if pid == "EMBY1" else [show_item])
    monkeypatch.setattr(normalize, "_pan_find_dir", lambda pid, name: show_item)
    monkeypatch.setattr(normalize, "_pan_collect", lambda did, dname: [
        ({"FileId": "F%d" % i, "FileName": nm, "Size": 1024}, dname, 2, "S%d" % i)
        for i, nm in enumerate(files)
    ])
    monkeypatch.setattr(normalize.pan123, "rename",
                        lambda fid, nm: calls["rename"].append((fid, nm)) or True)
    monkeypatch.setattr(normalize.pan123, "move_files",
                        lambda ids, pid: calls["move"].append((ids, pid)) or True)
    monkeypatch.setattr(normalize.pan123, "trash_item",
                        lambda it: calls["trash"].append(it) or True)
    return calls


def test_reorganize_preview_is_read_only(monkeypatch):
    calls = _fake_pan(monkeypatch, ["银魂 S01E01.mkv"])
    r = normalize.reorganize_show("剧集", "银魂", apply=False,
                                  template="{show} - S{season:02d}E{episode:02d}.{ext}")
    assert r["ok"] is True and len(r["plans"]) == 1
    assert r["plans"][0]["new"] == "银魂 (2024) - S01E01.mkv"
    # 只读：不建目录、不改名、不移动、不删除
    assert calls["ensure"] == [] and calls["rename"] == []
    assert calls["move"] == [] and calls["trash"] == []


def test_reorganize_preview_zero_files_is_not_ok(monkeypatch):
    calls = _fake_pan(monkeypatch, [])
    r = normalize.reorganize_show("剧集", "银魂", apply=False)
    assert r["ok"] is False and r["msg"] == "无可整理文件" and r["plans"] == []
    assert calls["ensure"] == [] and calls["rename"] == []


def test_reorganize_preview_keeps_season_zero(monkeypatch):
    """S00 是合法季号，不能被 `season or 1` 吞成 Season 1。"""
    _fake_pan(monkeypatch, ["云深不知梦 特别篇：逐冥之役 S00E04 2160p.mp4"],
              show_name="云深不知梦 特别篇：逐冥之役 (2026)")
    from core import categories as _categories
    monkeypatch.setattr(_categories, "rel", lambda c: "")
    r = normalize.reorganize_show("国漫", "云深不知梦 特别篇：逐冥之役 (2026)", apply=False,
                                  template="{show} - S{season:02d}E{episode:02d} [{quality}].{ext}")
    assert r["ok"] is True and len(r["plans"]) == 1
    assert r["plans"][0]["season"] == 0
    assert "S00E04" in r["plans"][0]["new"]


def test_reorganize_regex_rewrites_before_parsing(monkeypatch):
    _fake_pan(monkeypatch, ["[GROUP] 银魂 - 03 [1080p].mkv"])
    r = normalize.reorganize_show("剧集", "银魂", apply=False,
                                  rename_regex=r"^\[GROUP\]\s*", rename_repl="")
    assert r["ok"] is True
    # 集号仍能解析出 E03，标题不再带压制组前缀
    assert "S01E03" in r["plans"][0]["new"]
    assert "GROUP" not in r["plans"][0]["new"]


# ── R2 订阅模板下传 + 整理失败可见 ────────────────────────────────────────
def test_post_save_reorganize_surfaces_failure(monkeypatch):
    seen = {}

    def _boom(cat, name, year=None, apply=True, template=None,
              rename_regex=None, rename_repl=None, recorder=None):
        seen.update({"cat": cat, "name": name, "template": template,
                     "regex": rename_regex, "repl": rename_repl, "recorder": recorder})
        return {"ok": False, "msg": "磁盘满了"}

    monkeypatch.setattr(normalize, "reorganize_show", _boom)
    errs = []
    monkeypatch.setattr(transfer.log, "err", lambda *a, **k: errs.append(a))
    failed, rzo = transfer._post_save_reorganize(
        "剧集", "银魂", ["银魂"], {"ep_template": "{show}.{ext}", "rename_regex": "x",
                                   "rename_repl": "y"}, ["F1"])
    assert failed == ["磁盘满了"] and rzo["ok"] is False
    assert seen["template"] == "{show}.{ext}" and seen["regex"] == "x" and seen["repl"] == "y"
    assert errs, "整理失败必须落 log.err"


def test_post_save_reorganize_no_failure_when_nothing_moved(monkeypatch):
    monkeypatch.setattr(normalize, "reorganize_show",
                        lambda *a, **k: {"ok": False, "msg": "无可整理文件"})
    failed, _ = transfer._post_save_reorganize("剧集", "银魂", [], {}, [])
    assert failed == []


def test_apply_best_tree_carries_sub():
    # 结构断言：_apply_best 构造 123 tree 时把 sub 一并下传（否则订阅模板丢失）
    import inspect
    assert '"sub": sub' in inspect.getsource(transfer._apply_best)


# ── R3 手动重命名：文件路径回退 + best-effort strm ─────────────────────────
def test_resolve_any_falls_back_to_file(monkeypatch):
    monkeypatch.setattr(cloudapi, "_root_id", lambda: "ROOT")
    tree = {
        "ROOT": [{"FileId": "C1", "FileName": "剧集", "Type": 1}],
        "C1": [{"FileId": "S1", "FileName": "银魂", "Type": 1}],
        "S1": [{"FileId": "F1", "FileName": "a.mkv", "Type": 2}],
    }
    monkeypatch.setattr(cloudapi, "_children", lambda fid: tree.get(fid, []))
    pid, item, is_dir = cloudapi._resolve_any("/123云盘/EMBY/剧集/银魂/a.mkv")
    assert pid == "S1" and item["FileId"] == "F1" and is_dir is False
    # 目录仍可解析
    pid2, item2, is_dir2 = cloudapi._resolve_any("/123云盘/EMBY/剧集/银魂")
    assert item2["FileId"] == "S1" and is_dir2 is True


def test_cloud_rename_file_triggers_strm(monkeypatch):
    jobs, trig = [], []
    monkeypatch.setattr(cloudapi.cd2, "rename_file", lambda p, n: {"status": "1", "success": False})
    monkeypatch.setattr(cloudapi, "_resolve_any",
                        lambda p: ("S1", {"FileId": "F1", "FileName": "a.mkv", "Type": 2}, False))
    monkeypatch.setattr(cloudapi.pan123, "rename", lambda fid, n: fid == "F1")
    monkeypatch.setattr(cloudapi, "_trigger_strm_best_effort",
                        lambda p, n: trig.append((p, n)) or "triggered")
    monkeypatch.setattr(cloudapi.db, "add_job",
                        lambda *a, **k: jobs.append((a, k)))
    monkeypatch.setattr(cloudapi.db, "add_notif", lambda *a, **k: None)
    h = _H()
    cloudapi.handle(h, "/api/cloud/rename", "POST", {},
                    {"path": "/123云盘/EMBY/剧集/银魂/a.mkv", "new_name": "银魂 S01E01.mkv"})
    assert h.code == 200 and h.obj["success"] is True and h.obj["via"] == "pan123"
    assert h.obj["strm"] == "triggered"
    assert trig == [("/123云盘/EMBY/剧集/银魂/a.mkv", "银魂 S01E01.mkv")]
    assert jobs and jobs[0][1].get("detail") == {"strm": "triggered"}


def test_strm_target_only_renames_show_dir():
    assert cloudapi._strm_target("/123云盘/EMBY/剧集/银魂", "银魂 (2006)") == ("剧集", "银魂 (2006)")
    # 重命名的是文件/季目录：剧名不变
    assert cloudapi._strm_target("/123云盘/EMBY/剧集/银魂/Season 1/a.mkv", "b.mkv") == ("剧集", "银魂")


# ── R4 fast123 重命名失败计数 ─────────────────────────────────────────────
def test_rename_saved_counts_false_and_exception(monkeypatch):
    monkeypatch.setattr(fast123.pan123, "rename",
                        lambda fid, nm: False if fid == "F1" else (_ for _ in ()).throw(RuntimeError("boom")))
    saved = [{"fileId": "F1", "name": "银魂 E01.mkv"}, {"fileId": "F2", "name": "银魂 E02.mkv"}]
    failed = fast123._rename_saved(saved, "EMBY/剧集/银魂", 1)
    assert len(failed) == 2
    assert failed[0]["error"] == "重命名失败" and failed[1]["error"] == "boom"


def test_rename_saved_success_marks_renamed(monkeypatch):
    monkeypatch.setattr(fast123.pan123, "rename", lambda fid, nm: True)
    saved = [{"fileId": "F1", "name": "银魂 E03.mkv"}]
    assert fast123._rename_saved(saved, "EMBY/剧集/银魂", 2) == []
    assert saved[0]["renamed"] == "银魂 S02E03.mkv"


# ── R5 订阅校验 + 预览接口 ────────────────────────────────────────────────
def test_sub_create_rejects_bad_template():
    # v2.57.0：创建入口已停用，非法模板不再经由创建接口返回 400。
    h = _call_api("/api/pan/subscriptions", "POST", {},
              {"name": "银魂", "keyword": "银魂", "ep_template": "{nope}"})
    assert h.code == 403 and "MoviePilot" in h.obj["error"]


def test_sub_create_rejects_bad_regex():
    h = _call_api("/api/pan/subscriptions", "POST", {},
              {"name": "银魂", "keyword": "银魂", "rename_regex": "([a-"})
    assert h.code == 403 and "MoviePilot" in h.obj["error"]


def test_sub_update_rejects_bad_template(fresh_db):
    sid = fresh_db.add_pan_sub("银魂", "银魂", "剧集")
    h = _call_api("/api/pan/subscriptions/%d" % sid, "POST", {},
              {"ep_template": "{nope}"})
    assert h.code == 400 and "ep_template" in h.obj["error"]


def test_sub_update_rejects_bad_regex(fresh_db):
    sid = fresh_db.add_pan_sub("银魂", "银魂", "剧集")
    h = _call_api("/api/pan/subscriptions/%d" % sid, "POST", {},
              {"rename_regex": "(["})
    assert h.code == 400 and "rename_regex" in h.obj["error"]


def test_rename_preview_ok_and_404(monkeypatch, fresh_db):
    sid = fresh_db.add_pan_sub("银魂", "银魂", "剧集", ep_template="{show}.{ext}")
    monkeypatch.setattr(normalize, "reorganize_show", lambda *a, **k: {
        "ok": True, "msg": "预演：1 个文件待整理",
        "plans": [{"old": "a.mkv", "new": "银魂 (2006).mkv", "season": 1}]})
    h = _call_api("/api/pan/subscriptions/%d/rename_preview" % sid, "GET")
    assert h.code == 200 and h.obj["ok"] is True and len(h.obj["plans"]) == 1
    h2 = _call_api("/api/pan/subscriptions/999999/rename_preview", "GET")
    assert h2.code == 404 and h2.obj["ok"] is False


def test_rename_preview_500_on_exception(monkeypatch, fresh_db):
    sid = fresh_db.add_pan_sub("银魂", "银魂", "剧集")

    def _boom(*a, **k):
        raise RuntimeError("pan down")

    monkeypatch.setattr(normalize, "reorganize_show", _boom)
    monkeypatch.setattr(subsapi.log, "err", lambda *a, **k: None)
    h = _call_api("/api/pan/subscriptions/%d/rename_preview" % sid, "GET")
    assert h.code == 500 and "pan down" in h.obj["error"]


# ── P1b：查询参数覆盖未保存的模板/正则 ─────────────────────────────────────
def _cap_reorganize(monkeypatch, calls):
    def _fake(cat, name, year=None, apply=True, template=None,
              rename_regex=None, rename_repl=None, sub=None):
        calls.append({"cat": cat, "name": name, "apply": apply,
                      "template": template, "rename_regex": rename_regex,
                      "rename_repl": rename_repl, "sub": sub})
        return {"ok": True, "msg": "预演：0 个文件待整理", "plans": []}

    monkeypatch.setattr(normalize, "reorganize_show", _fake)


def test_rename_preview_query_template_overrides_db(monkeypatch, fresh_db):
    sid = fresh_db.add_pan_sub("银魂", "银魂", "剧集", ep_template="{show} 旧.{ext}")
    calls = []
    _cap_reorganize(monkeypatch, calls)
    h = _call_api("/api/pan/subscriptions/%d/rename_preview" % sid, "GET",
                  {"ep_template": ["{show}.{ext}"]})
    assert h.code == 200
    assert calls and calls[0]["template"] == "{show}.{ext}"
    assert calls[0]["apply"] is False


def test_rename_preview_empty_query_clears_rule(monkeypatch, fresh_db):
    sid = fresh_db.add_pan_sub("银魂", "银魂", "剧集", ep_template="{show} 旧.{ext}",
                               rename_regex="^\\[G\\]", rename_repl="")
    calls = []
    _cap_reorganize(monkeypatch, calls)
    h = _call_api("/api/pan/subscriptions/%d/rename_preview" % sid, "GET",
                  {"ep_template": [""], "rename_regex": [""]})
    assert h.code == 200
    assert calls[0]["template"] is None and calls[0]["rename_regex"] is None


def test_rename_preview_bad_query_regex_400_without_call(monkeypatch, fresh_db):
    sid = fresh_db.add_pan_sub("银魂", "银魂", "剧集")
    calls = []
    _cap_reorganize(monkeypatch, calls)
    # "([" 即 URL 编码 %28%5B 解码后的非法正则
    h = _call_api("/api/pan/subscriptions/%d/rename_preview" % sid, "GET",
                  {"rename_regex": ["(["]})
    assert h.code == 400 and "rename_regex" in h.obj["error"]
    assert calls == [], "非法覆盖值不得调用 reorganize"


def _cloud_rename(monkeypatch, path, new_name, cd2_ok=True, strm_ret="triggered"):
    jobs = []
    monkeypatch.setattr(cloudapi.cd2, "rename_file",
                        lambda p, n: {"status": "0" if cd2_ok else "1", "success": cd2_ok})
    monkeypatch.setattr(cloudapi, "_trigger_strm_best_effort", lambda p, n: strm_ret)
    monkeypatch.setattr(cloudapi.db, "add_job", lambda *a, **k: jobs.append((a, k)))
    monkeypatch.setattr(cloudapi.db, "add_notif", lambda *a, **k: None)
    h = _H()
    cloudapi.handle(h, "/api/cloud/rename", "POST", {}, {"path": path, "new_name": new_name})
    return h, jobs


def test_cloud_rename_cd2_ok_but_strm_failed(monkeypatch):
    h, jobs = _cloud_rename(monkeypatch, "/123云盘/EMBY/剧集/银魂/a.mkv", "b.mkv",
                            cd2_ok=True, strm_ret="failed")
    assert h.code == 200 and h.obj["success"] is True and h.obj["via"] == "cd2"
    assert h.obj["strm"] == "failed"
    assert jobs[0][1].get("detail") == {"strm": "failed"}


def test_cloud_rename_no_strm_target_skipped(monkeypatch):
    # 根目录（只有分类段）没有 strm 目标 → skipped，且不写 job detail
    h, jobs = _cloud_rename(monkeypatch, "/123云盘/EMBY/剧集", "新剧集", cd2_ok=True, strm_ret="")
    assert h.code == 200 and h.obj["success"] is True
    assert h.obj["strm"] == "skipped"
    assert jobs[0][1].get("detail") is None


def test_cloud_rename_db_job_failure_does_not_fail_response(monkeypatch):
    """审计写失败（DB 锁）不得把已成功的重命名改写成失败响应。"""
    errs = []
    monkeypatch.setattr(cloudapi.cd2, "rename_file",
                        lambda p, n: {"status": "0", "success": True})
    monkeypatch.setattr(cloudapi, "_trigger_strm_best_effort", lambda p, n: "triggered")
    monkeypatch.setattr(cloudapi.db, "add_job",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db locked")))
    monkeypatch.setattr(cloudapi.db, "add_notif", lambda *a, **k: None)
    monkeypatch.setattr(cloudapi.log, "err", lambda *a, **k: errs.append(a))
    h = _H()
    cloudapi.handle(h, "/api/cloud/rename", "POST", {},
                    {"path": "/123云盘/EMBY/剧集/银魂/a.mkv", "new_name": "b.mkv"})
    assert h.n == 1, "只允许响应一次"
    assert h.code == 200 and h.obj["success"] is True
    assert h.obj["strm"] == "triggered"
    assert errs, "审计写失败必须落 log.err"
