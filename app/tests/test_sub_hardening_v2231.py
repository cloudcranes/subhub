"""v2.31.28 订阅流程加固回归。

覆盖本次审计发现并修复的六类问题：
1. 磁力补集幂等台账（magnet_ledger）：TTL 窗口、ok 粘滞、plan 跳过、skipped 不计失败；
2. 创建期重复订阅去重（409 / allow_duplicate）与 /duplicates、/dedupe 端点；
3. 季号严格解析 `_season_or_none`：Season 0 不被 `or 1` 吞掉，Extras 继承父季；
4. `describe(force=True)` 跳过缓存读（_auto_archive 用当轮盘面判定）；
5. 批量导入 interval_hours 夹取；
6. cron 补跑窗口（tick 漂移跨过整分钟不再整点漏跑）。
"""
import json
import time

from api import subs as subsapi
from core import config, db
from services import episodes, normalize, schedule, sub_magnet, substat


class _H:
    def __init__(self):
        self.code = None
        self.obj = None

    def _json(self, code, obj):
        self.code = code
        self.obj = obj


def _sub(**kw):
    base = {"id": 5, "name": "葬送的芙莉莲", "keyword": "葬送的芙莉莲",
            "category": "日番", "media_type": "tv", "season": 1,
            "max_episodes_per_run": 0}
    base.update(kw)
    return base


def _item(title, ih, magnet="magnet:?xt=urn:btih:" + "a" * 40):
    return {"title": title, "magnet": magnet, "info_hash": ih,
            "size_bytes": 1_000_000, "size_text": "1MB", "seeders": 10,
            "source": "jiaofu", "category": "教父"}


def _patch_search(monkeypatch, items):
    monkeypatch.setitem(config.ENV, "MAGNET_SEARCH_ENABLED", "1")
    monkeypatch.setattr(sub_magnet.episodes, "resolve_show_dir",
                        lambda category, name: (None, name))
    monkeypatch.setattr(sub_magnet.episodes, "existing_episodes", lambda c, n: set())
    monkeypatch.setattr(sub_magnet.magnet_search, "search",
                        lambda q, limit=50, season=0: {"ok": True, "items": items,
                                                       "errors": []})


# ── 1. 磁力幂等台账 ────────────────────────────────────────────────────────
def test_magnet_ledger_ttl_and_ok_sticky(fresh_db):
    h = "a" * 40
    assert fresh_db.magnet_mark(1, h, "剧 S01E01", "submitted", 1, 1, job_id=9) is True
    seen, st = fresh_db.magnet_seen(1, h, ttl_hours=24)
    assert seen is True and st == "submitted"

    # ok 记录不会被后续 submitted 覆盖（成功粘滞）
    h2 = "b" * 40
    fresh_db.magnet_mark(1, h2, "剧 S01E02", "ok")
    fresh_db.magnet_mark(1, h2, "剧 S01E02", "submitted")
    assert fresh_db.magnet_seen(1, h2)[1] == "ok"

    # ttl<=0 表示关闭冷却（MAGNET_RETRY_H=0 的语义）：一律放行
    assert fresh_db.magnet_seen(1, h2, ttl_hours=0, ok_ttl_hours=0)[0] is False

    # 台账按订阅隔离：同 hash 在别的订阅上不算提交过
    assert fresh_db.magnet_seen(2, h)[0] is False
    # 未知 hash
    assert fresh_db.magnet_seen(1, "f" * 40)[0] is False


def test_magnet_ledger_expires(fresh_db):
    """窗口外的记录不再拦截（避免"曾经下过但库内没有"永久卡住）。"""
    h = "c" * 40
    fresh_db.magnet_mark(7, h, "剧", "fail")
    seen, _ = fresh_db.magnet_seen(7, h, ttl_hours=24)
    assert seen is True
    # 把记录时间改到 2 天前
    with fresh_db.connx() as c:
        c.execute("UPDATE magnet_ledger SET ts=? WHERE sid=? AND info_hash=?",
                  (time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - 48 * 3600)), 7, h))
    assert fresh_db.magnet_seen(7, h, ttl_hours=24)[0] is False


def test_plan_skips_ledgered_hash(fresh_db, monkeypatch):
    _patch_search(monkeypatch, [_item("葬送的芙莉莲 S01E01 1080p.mkv", "a" * 40)])
    fresh_db.magnet_mark(5, "a" * 40, "葬送的芙莉莲 S01E01", "submitted")
    p = sub_magnet.plan_for_sub(_sub(), apply=False)
    assert p and p.get("pending_ledger") is True
    assert p.get("ledger_skipped") == 1
    assert p.get("magnet") in ([], None)
    # 换一条订阅（id 不同）不受影响
    p2 = sub_magnet.plan_for_sub(_sub(id=6), apply=False)
    assert not p2.get("pending_ledger")
    assert len(p2.get("magnet") or []) == 1


def test_apply_for_sub_records_ledger_and_skipped_is_pending(fresh_db, monkeypatch):
    _patch_search(monkeypatch, [_item("葬送的芙莉莲 S01E01 1080p.mkv", "a" * 40)])
    monkeypatch.setattr(sub_magnet.magnet_download, "run_job",
                        lambda *a, **k: {"ok": False, "skipped": True,
                                         "error": "InfoHash aaa is already registered."})
    r = sub_magnet.apply_for_sub(_sub())
    assert r["ok"] is False
    assert r["pending_magnet"] is True
    assert r["skipped_count"] == 1
    assert r["errors"] == []
    assert fresh_db.magnet_seen(5, "a" * 40)[1] == "skipped"


def test_apply_for_sub_pending_when_plan_all_ledgered(fresh_db, monkeypatch):
    _patch_search(monkeypatch, [_item("葬送的芙莉莲 S01E01 1080p.mkv", "a" * 40)])
    fresh_db.magnet_mark(5, "a" * 40, "x", "ok")
    r = sub_magnet.apply_for_sub(_sub())
    assert r["pending_magnet"] is True and r["ok"] is False
    assert r["skipped_count"] == 1


# ── 2. 重复订阅 ───────────────────────────────────────────────────────────
def test_find_pan_sub_dups_by_name_and_tmdb(fresh_db):
    a = fresh_db.add_pan_sub("银魂", "银魂", "日番", "tv", 3)
    b = fresh_db.add_pan_sub("银魂", "银魂 第二季", "日番", "tv", 3)
    c = fresh_db.add_pan_sub("别的剧", "别的剧", "日番", "tv", 3, tmdb_id=123)
    d = fresh_db.add_pan_sub("第三部", "第三部", "国漫", "tv", 3)
    got = {x["id"] for x in fresh_db.find_pan_sub_dups(name="银魂", category="日番",
                                                      media_type="tv")}
    assert got == {a, b}
    assert [x["id"] for x in fresh_db.find_pan_sub_dups(name="不存在的名字", tmdb_id=123)] == [c]
    # exclude_id 让"更新自己"不误判
    assert fresh_db.find_pan_sub_dups(name="第三部", category="国漫", media_type="tv",
                                      exclude_id=d) == []
    # 不同分类同名不算重复
    assert fresh_db.find_pan_sub_dups(name="银魂", category="国漫", media_type="tv") == []


def test_create_rejects_duplicate_then_allows_with_flag(fresh_db):
    h = _H()
    subsapi.handle(h, "/api/pan/subscriptions", "POST", {},
                   {"name": "银魂", "keyword": "银魂", "category": "日番"})
    assert h.code == 200 and h.obj.get("id")
    first = h.obj["id"]

    h2 = _H()
    subsapi.handle(h2, "/api/pan/subscriptions", "POST", {},
                   {"name": "银魂", "keyword": "银魂", "category": "日番"})
    assert h2.code == 409
    assert h2.obj["existing_id"] == first
    assert "allow_duplicate" in (h2.obj.get("hint") or "")

    h3 = _H()
    subsapi.handle(h3, "/api/pan/subscriptions", "POST", {},
                   {"name": "银魂", "keyword": "银魂", "category": "日番",
                    "allow_duplicate": True})
    assert h3.code == 200 and h3.obj["id"] != first


def test_duplicates_and_dedupe_endpoints(fresh_db):
    keep = fresh_db.add_pan_sub("银魂", "银魂", "日番", "tv", 3)
    for _ in range(2):
        fresh_db.add_pan_sub("银魂", "银魂", "日番", "tv", 3)

    h = _H()
    subsapi.handle(h, "/api/pan/subscriptions/duplicates", "GET", {}, {})
    assert h.code == 200
    assert h.obj["total_groups"] == 1
    g = h.obj["groups"][0]
    assert g["count"] == 3 and g["active"] == 3
    assert g["keep_id"] == keep  # existing 全 0 时退化为 id 最小

    # dry-run 默认：不写库
    h2 = _H()
    subsapi.handle(h2, "/api/pan/subscriptions/dedupe", "POST", {}, {})
    assert h2.code == 200 and h2.obj["dry_run"] is True
    assert h2.obj["planned"] == 2 and h2.obj["archived"] == []
    assert len(fresh_db.list_pan_subs()) == 3

    # 非 dry-run 未确认 → 400
    h3 = _H()
    subsapi.handle(h3, "/api/pan/subscriptions/dedupe", "POST", {},
                   {"dry_run": False})
    assert h3.code == 400

    # 确认后归档多余条目
    h4 = _H()
    subsapi.handle(h4, "/api/pan/subscriptions/dedupe", "POST", {},
                   {"dry_run": False, "confirm": True})
    assert h4.code == 200 and len(h4.obj["archived"]) == 2
    subs = fresh_db.list_pan_subs()
    assert len([s for s in subs if not s["archived"]]) == 1
    assert [s["id"] for s in subs if not s["archived"]] == [keep]


def test_enable_clears_archived(fresh_db):
    sid = fresh_db.add_pan_sub("A", "A", "日番", "tv", 3, archived=1)
    fresh_db.set_pan_subs_enabled([sid], 0)
    assert fresh_db.get_pan_sub(sid)["enabled"] == 0
    assert fresh_db.get_pan_sub(sid)["archived"] == 1
    fresh_db.set_pan_subs_enabled([sid], 1)
    row = fresh_db.get_pan_sub(sid)
    assert row["enabled"] == 1 and row["archived"] == 0
    # 空 ids 仍是早退，不能变成"全表启用"
    assert fresh_db.set_pan_subs_enabled([], 1) == 0


# ── 3. 季号严格解析 ───────────────────────────────────────────────────────
def test_season_or_none_keeps_zero_and_returns_none():
    assert normalize._season_or_none("Season 0") == 0
    assert normalize._season_or_none("S00") == 0
    assert normalize._season_or_none("Season 1") == 1
    assert normalize._season_or_none("第2季") == 2
    assert normalize._season_or_none("第一季") == 1
    for s in ("Specials", "特别篇", "Extras", "OVA", "SPs", ""):
        assert normalize._season_or_none(s) is None
    # 与旧函数对照：旧函数把这些都兜底成 1
    assert normalize._parse_season("Extras") == 1


def _tree(monkeypatch, tree):
    monkeypatch.setattr(episodes.pan123, "_list_dir", lambda fid: tree.get(str(fid), []))


def test_scan_eps_keeps_season_zero(monkeypatch):
    _tree(monkeypatch, {
        "root": [{"FileId": "s0", "FileName": "Season 0", "Type": 1}],
        "s0": [{"FileId": "f1", "FileName": "剧 E01.mkv", "Type": 0}],
    })
    assert episodes._scan_eps("root") == {(0, 1)}


def test_scan_eps_extras_inherits_parent_season(monkeypatch):
    _tree(monkeypatch, {
        "root": [{"FileId": "s2", "FileName": "Season 2", "Type": 1}],
        "s2": [{"FileId": "ex", "FileName": "Extras", "Type": 1}],
        "ex": [{"FileId": "f1", "FileName": "剧 E05.mkv", "Type": 0}],
    })
    assert episodes._scan_eps("root") == {(2, 5)}


# ── 4. describe(force=True) ───────────────────────────────────────────────
def test_describe_force_bypasses_cache(monkeypatch):
    sub = _sub(id=99)
    key = substat.completion_key(sub)
    stale = {"completion": {"existing": 9, "expected": 9, "complete": True}}
    substat._CACHE[key] = (stale, time.time())
    monkeypatch.setattr(substat.tmdb, "details", lambda *a, **k: {})
    assert substat.describe(sub)["completion"]["existing"] == 9
    fresh = substat.describe(sub, force=True)["completion"]
    assert fresh["existing"] == 0 and fresh["complete"] is False
    substat._CACHE.pop(key, None)


# ── 5. 批量导入夹取 ───────────────────────────────────────────────────────
def test_import_clamps_interval_hours(fresh_db):
    h = _H()
    subsapi.handle(h, "/api/pan/subscriptions/import", "POST", {}, {"items": [
        {"name": "A", "keyword": "A", "category": "日番", "interval_hours": 0},
        {"name": "B", "keyword": "B", "category": "日番", "interval_hours": 999999},
        {"name": "C", "keyword": "C", "category": "日番", "interval_hours": 6},
    ]})
    assert h.code == 200 and h.obj["ok"] is True and h.obj["created"] == 3
    adj = {x["name"]: (x["from"], x["to"]) for x in h.obj["adjusted"]}
    assert adj == {"A": (0, 1), "B": (999999, 8760)}
    by = {s["name"]: s["interval_hours"] for s in fresh_db.list_pan_subs()}
    assert by == {"A": 1, "B": 8760, "C": 6}


# ── 6. cron 补跑 ─────────────────────────────────────────────────────────
def _ts(text):
    return time.mktime(time.strptime(text, "%Y-%m-%d %H:%M:%S"))


def test_cron_catchup_after_tick_drift():
    t = _ts("2026-12-06 04:00:00")
    sub = {"cron": "0 4 * * *", "last_run": "2026-12-05 04:00:00"}
    due, reason = schedule.is_due(sub, t + 180)   # tick 漂移到 04:03
    assert due is True and reason == "cron 命中"


def test_cron_no_duplicate_run_in_grace_window():
    t = _ts("2026-12-06 04:00:00")
    sub = {"cron": "0 4 * * *", "last_run": "2026-12-06 04:00:00"}
    assert schedule.is_due(sub, t + 30)[0] is False
    assert schedule.is_due(sub, t + 300)[0] is False
    # 超出补跑窗口后不再命中
    assert schedule.is_due(sub, t + 1200)[1] == "cron 未到点"


def test_cron_every_five_minutes_not_rerun_early():
    t = _ts("2026-12-06 04:00:00")
    sub = {"cron": "*/5 * * * *", "last_run": "2026-12-06 04:00:00"}
    assert schedule.is_due(sub, t + 180)[0] is False   # 04:03 还没到下一个 5 分点
    assert schedule.is_due(sub, t + 300)[0] is True    # 04:05 到点


# ── 7. 批量预演的范围与响应体 ──────────────────────────────────────────────
def test_batch_plan_defaults_to_active_subs_only(fresh_db):
    """未显式选 ids 时不应把归档/停用订阅也拉进预演。"""
    a = fresh_db.add_pan_sub("活跃剧", "活跃剧", "日番", "tv", 3)
    b = fresh_db.add_pan_sub("归档剧", "归档剧", "日番", "tv", 3, archived=1)
    c = fresh_db.add_pan_sub("停用剧", "停用剧", "日番", "tv", 3)
    fresh_db.set_pan_subs_enabled([c], 0)

    h = _H()
    subsapi.handle(h, "/api/pan/subscriptions/batch/plan", "POST", {},
                   {"sync": True})
    assert h.code == 200
    ids = {x["id"] for x in h.obj["results"]}
    assert a in ids and b not in ids and c not in ids


def test_batch_plan_caps_total(fresh_db, monkeypatch):
    monkeypatch.setitem(config.ENV, "SUBHUB_BATCH_PLAN_MAX", "2")
    for i in range(3):
        fresh_db.add_pan_sub("剧%d" % i, "剧%d" % i, "日番", "tv", 3)
    h = _H()
    subsapi.handle(h, "/api/pan/subscriptions/batch/plan", "POST", {},
                   {"sync": True})
    assert h.code == 400
    assert h.obj["max"] == 2 and h.obj["total"] == 3


def test_jobs_list_slims_heavy_detail(fresh_db):
    from api import tasks as tasksapi
    big = {"ts": 1, "total": 2, "order": [1, 2], "results": {"1": {"id": 1}},
           "cancel": False, "error": "", "status": "running",
           "subs": {str(i): {"id": i, "name": "x" * 200} for i in range(50)}}
    jid = fresh_db.add_job("subs_batch_plan", "批量预演", "running", "进行中", detail=big)
    fresh_db.add_job("pan_run", "普通", "done", "ok", detail={"a": 1})

    h = _H()
    tasksapi.handle(h, "/api/jobs", "GET", {"limit": ["10"]}, {})
    assert h.code == 200
    by = {int(j["id"]): j for j in h.obj}
    assert by[jid]["detail"]["truncated"] is True
    assert by[jid]["detail"]["done"] == 1
    assert "subs" not in by[jid]["detail"]
    # 普通任务不受影响
    plain = [j for j in h.obj if j["kind"] == "pan_run"][0]
    _pd = plain["detail"]
    assert json.loads(_pd) == {"a": 1} if isinstance(_pd, str) else _pd == {"a": 1}

    # 单条查询仍返回完整 detail（轮询依赖它）
    h2 = _H()
    tasksapi.handle(h2, "/api/jobs/%d" % jid, "GET", {}, {})
    assert h2.code == 200 and "subs" in h2.obj["result"]


def test_update_coerces_enabled_to_int(fresh_db):
    """enabled 必须落库为 0/1：字符串/布尔透传会让调度 `if not enabled` 误判。"""
    sid = fresh_db.add_pan_sub("开关剧", "开关剧", "日番", "tv", 3)
    h = _H()
    subsapi.handle(h, "/api/pan/subscriptions/%d" % sid, "POST", {}, {"enabled": "0"})
    assert h.code == 200
    assert int(fresh_db.get_pan_sub(sid)["enabled"]) == 0

    h = _H()
    subsapi.handle(h, "/api/pan/subscriptions/%d" % sid, "POST", {}, {"enabled": True})
    assert h.code == 200
    assert int(fresh_db.get_pan_sub(sid)["enabled"]) == 1

    h = _H()
    subsapi.handle(h, "/api/pan/subscriptions/%d" % sid, "POST", {}, {"enabled": 2})
    assert h.code == 400


# ── 7. VPS 环境故障（磁盘满/权限/网络）不计失败 ────────────────────────────
def test_infra_error_classification_and_cooldown(monkeypatch):
    from services import aria2_vps

    assert aria2_vps._infra_error("aria2 任务结束状态 error：Write disk cache flush failure")
    assert aria2_vps._infra_error("No space left on device: '/opt/aria2/downloads/job_1'")
    assert aria2_vps._infra_error("创建任务下载目录失败：/opt/aria2/downloads/job_1（[Errno 28] No space left on device）")
    assert aria2_vps._infra_error("Permission denied (publickey)")
    # 内容类失败不能误判为环境故障，否则订阅永远拿不到正确退避
    assert not aria2_vps._infra_error("InfoHash abc is already registered.")
    assert not aria2_vps._infra_error("整季包没有任何文件上传成功：xxx=种子内未找到该文件")

    aria2_vps.infra_clear()
    assert aria2_vps.infra_blocked()[0] is False
    left = aria2_vps._infra_trip()
    assert left > 0
    blocked, remain = aria2_vps.infra_blocked()
    assert blocked is True and 0 < remain <= left
    # 冷却期内 run_job 直接短路：不 SSH、不带 infra 之外的副作用
    monkeypatch.setattr(aria2_vps, "enabled", lambda: True)
    monkeypatch.setattr(aria2_vps, "require_config", lambda: None)
    r = aria2_vps.run_job(1, "magnet:?xt=urn:btih:" + "a" * 40, "magnet", "日番",
                          "测试", 2024, 1, 1, "1080p", ".mkv", "", "", 0)
    assert r["ok"] is False and r["infra"] is True and "冷却" in r["error"]
    aria2_vps.infra_clear()
    assert aria2_vps.infra_blocked()[0] is False


def test_magnet_ledger_infra_short_window(fresh_db):
    """infra 记录不能用 24h 冷却：磁盘清理完应能尽快重试。"""
    fresh_db.magnet_mark(7, "b" * 40, "x", "infra")
    seen, st = fresh_db.magnet_seen(7, "b" * 40)
    assert (seen, st) == (True, "infra")
    # 1 小时后过期（把记录时间改早 2 小时）
    import sqlite3
    with sqlite3.connect(fresh_db.DB_PATH if hasattr(fresh_db, "DB_PATH") else
                         __import__("os").environ["SUBHUB_DB"]) as c:
        c.execute("UPDATE magnet_ledger SET ts=? WHERE info_hash=?", ("2000-01-01 00:00:00", "b" * 40))
    assert fresh_db.magnet_seen(7, "b" * 40)[0] is False


def test_apply_for_sub_infra_does_not_count_as_error(fresh_db, monkeypatch):
    """环境故障：记 infra 台账、不进 errors、中断本批后续磁力。"""
    _patch_search(monkeypatch, [_item("葬送的芙莉莲 S01E01 1080p.mkv", "c" * 40),
                                _item("葬送的芙莉莲 S01E02 1080p.mkv", "d" * 40)])
    calls = []

    def _rj(*a, **k):
        calls.append(a)
        return {"ok": False, "infra": True,
                "error": "VPS 磁盘剩余 0.2GB，低于阈值 5.0GB：已跳过下载"}

    monkeypatch.setattr(sub_magnet.magnet_download, "run_job", _rj)
    r = sub_magnet.apply_for_sub(_sub())
    assert r["infra_error"] is True
    assert r["errors"] == []            # 不计内容失败
    assert r["pending_magnet"] is False
    assert "环境故障" in r["msg"]
    assert len(calls) == 1              # 同一环境后续磁力不再投递
    assert fresh_db.magnet_seen(5, "c" * 40)[1] == "infra"


def test_run_pan_infra_sets_status_without_bumping_fail_count(monkeypatch):
    """_run_pan 收到 infra 结果：last_status=infra、fail_count 归零、30 分钟短退避。"""
    from services import transfer

    sched = {}

    def _set(sid, **kw):
        sched.update(kw)

    sub = {"id": 5, "name": "葬送的芙莉莲", "category": "日番", "media_type": "tv",
           "fail_count": 7, "last_status": "fail", "enabled": 1}
    monkeypatch.setattr(transfer, "_sub_lock", lambda sid: __import__("threading").Lock())
    monkeypatch.setattr(transfer.db, "get_pan_sub", lambda sid: dict(sub))
    monkeypatch.setattr(transfer.db, "claim_pan_sub_run", lambda *a, **k: True)
    monkeypatch.setattr(transfer.db, "set_pan_sched", _set)
    monkeypatch.setattr(transfer.db, "add_job", lambda *a, **k: 1)
    monkeypatch.setattr(transfer.db, "update_job", lambda *a, **k: None)
    monkeypatch.setattr(transfer.db, "touch_pan_sub_run", lambda *a, **k: None)
    monkeypatch.setattr(transfer.db, "release_pan_sub_run", lambda *a, **k: None)
    monkeypatch.setattr(transfer.db, "current_owner", lambda: "test-owner")
    monkeypatch.setattr(transfer, "is_cancelled", lambda key=None: False)
    monkeypatch.setattr(transfer, "clear_cancel", lambda sid=None: None)
    monkeypatch.setattr(transfer, "set_progress", lambda *a, **k: None)
    monkeypatch.setattr(transfer, "_auto_archive", lambda sid: None)
    monkeypatch.setattr(transfer.notify, "send", lambda *a, **k: None)
    monkeypatch.setattr(transfer, "_transfer",
                        lambda *a, **k: {"ok": False, "infra_error": True,
                                         "infra_msg": "VPS 磁盘剩余 0.2GB",
                                         "msg": "磁力补集：环境故障"})
    transfer._run_pan(5, True, job_id=1)
    assert sched.get("last_status") == "infra"
    assert int(sched.get("fail_count") or 0) == 0
    assert sched.get("next_retry")


# ── 8. 拼图计划 picks/episodes 对齐（max_episodes_per_run 截断依赖） ─────────
def test_plan_puzzle_keeps_picks_aligned_with_episodes(monkeypatch):
    """旧实现只 sorted(set(episodes))，picks 仍是遍历序 → 截断/缺集上报全部错位。"""
    from services import episodes

    monkeypatch.setattr(episodes, "existing_episodes", lambda *a, **k: set())
    episodes.set_plan_season(0)
    # 遍历顺序故意与集号顺序相反
    tree = [
        {"name": "Show.S01E03.mkv", "rel": "Show.S01E03.mkv", "isDir": False, "size": 1},
        {"name": "Show.S01E01.mkv", "rel": "Show.S01E01.mkv", "isDir": False, "size": 1},
        {"name": "Show.S01E02.mkv", "rel": "Show.S01E02.mkv", "isDir": False, "size": 1},
    ]
    pz = episodes.plan_puzzle([{"shareCode": "s", "receiveCode": "r", "tree": tree}],
                              "国漫", "Show")
    g = pz["picks_by_share"][0]
    assert g["episodes"] == ["S01E01", "S01E02", "S01E03"]
    assert len(g["picks"]) == len(g["episodes"])
    for lab, rel in zip(g["episodes"], g["picks"]):
        pairs = episodes.eps_from_filename(rel)
        assert pairs and episodes._label(pairs[0]) == lab, (lab, rel)


# ── 9. share-info 上游故障必须记 source_error，而不是 no_source（12h 退避） ──
def test_ranking_collects_only_upstream_errors():
    from services import ranking

    ranking.clear_info_errors()
    ranking._info_fail(RuntimeError("HTTP Error 500: Internal Server Error"))
    ranking._info_fail(RuntimeError("timed out"))
    assert len(ranking.info_errors()) == 2
    ranking.clear_info_errors()
    # 候选本身失效（分享为空/提取码错误）不算上游异常，必须继续按 no_source 处理
    ranking._info_fail(RuntimeError("分享为空（0 文件）"))
    ranking._info_fail(RuntimeError("分享列表失败：提取码错误"))
    assert ranking.info_errors() == []


def test_plan_compute_marks_source_error_when_shareinfo_fails(monkeypatch):
    from services import transfer as T, ranking

    class _Dest:
        def candidates(self, sub):
            return [{"shareCode": "sc", "receiveCode": "", "title": "t"}]

    class _Cloud:
        def plan_payload(self, *a, **k):
            return None

    monkeypatch.setattr(T._clouds, "dest", lambda: _Dest())
    monkeypatch.setattr(T._clouds, "get", lambda name: _Cloud())
    monkeypatch.setattr(ranking, "rank_candidates", lambda *a, **k: ([], []))
    monkeypatch.setattr(ranking, "info_errors",
                        lambda: ["HTTP Error 500: Internal Server Error"])
    monkeypatch.setattr(ranking, "clear_info_errors", lambda: None)
    monkeypatch.setattr(T, "_magnet_plan", lambda sub: None)
    monkeypatch.setattr(T, "_source_advice", lambda kw: ("", {}))
    monkeypatch.setattr(T, "_xl_stage_trees", lambda *a, **k: ([], []))
    monkeypatch.setattr(T, "_quark_primary", lambda: False)
    res = T._plan_compute({"id": 1, "name": "X", "category": "国漫", "media_type": "tv"}, apply=False)
    assert res.get("source_error") is True
    assert res.get("no_source") is False


# ── 9. 匹配层：未知清晰度不否决 / season 0 覆盖度 ────────────────────────────
def test_match_unknown_pix_not_hard_fail():
    """旧实现 pix_ok=False → passed=False；开 STRICT+DROP 会把无分辨率标题的候选整批清空。"""
    from services import match

    cand = {"title": "遮天 全12集 中字"}          # 无分辨率字样
    sub = {"name": "遮天", "quality": "2160p"}
    r = match.score_candidate(cand, sub)
    assert r["match"]["pix_known"] is False
    assert r["match"]["pix_ok"] is False
    assert r["passed"] is True                    # 未知只降分，不否决
    # 已知且不足仍然否决
    r2 = match.score_candidate({"title": "遮天 1080p 中字"}, sub)
    assert r2["match"]["pix_known"] is True and r2["passed"] is False


# ── 10. 派生通知窗口被 list_jobs 的 500 上限静默截断 ─────────────────────────
def test_derived_notifs_covers_more_than_500_jobs(monkeypatch):
    """list_jobs() 把 limit 夹到 500 且 SELECT *（含 detail）；派生通知要覆盖 24h 全量。"""
    import api.subs as _T
    from core import db as _db

    rows = [{"id": i, "kind": "pan_run", "target": str(i), "status": "fail",
             "ts": _db.now(), "message": "boom %d" % i, "sid": 0} for i in range(1, 801)]
    monkeypatch.setattr(_T.db, "list_jobs_light", lambda *a, **k: rows)
    # 旧路径必须拿不到全量（证明问题存在）
    monkeypatch.setattr(_T.db, "list_jobs", lambda *a, **k: rows[:500])
    out = _T._derived_notifs(24)
    assert len(out) == 800
    assert not any("detail" in x for x in out)


def test_list_jobs_light_drops_detail_and_keeps_window(fresh_db):
    from core import db as _db

    for i in range(3):
        _db.add_job("pan_run", "t%d" % i, "fail", "m%d" % i,
                    detail={"big": "x" * 1000})
    rows = _db.list_jobs_light(2000)
    assert len(rows) == 3
    assert all("detail" not in r for r in rows)
    assert all(r["status"] == "fail" for r in rows)
    # statuses 过滤生效
    assert _db.list_jobs_light(2000, statuses=("done",)) == []
    assert len(_db.list_jobs_light(2000, statuses=("fail",))) == 3


# ── 11. 去重分组必须按季 + 不能只按 tmdb ────────────────────────────────────
def test_dup_groups_respects_season_and_missing_tmdb():
    """按季拆分的订阅不是重复；tmdb 一条有值一条为 0 的同剧同季必须判为重复。"""
    from api import subs as S

    rows = [
        # 银魂按季拆分：s3..s5 各一条 → 互不重复
        {"id": 201, "name": "银魂", "category": "日番", "media_type": "tv",
         "season": 3, "tmdb_id": 0, "enabled": 1, "archived": 0},
        {"id": 202, "name": "银魂", "category": "日番", "media_type": "tv",
         "season": 4, "tmdb_id": 0, "enabled": 1, "archived": 0},
        {"id": 203, "name": "银魂", "category": "日番", "media_type": "tv",
         "season": 5, "tmdb_id": 0, "enabled": 1, "archived": 0},
        # 仙逆同季：一条带 tmdb、一条 tmdb=0 → 必须成组
        {"id": 218, "name": "仙逆", "category": "国漫", "media_type": "tv",
         "season": 1, "tmdb_id": 12345, "enabled": 1, "archived": 0},
        {"id": 21, "name": "仙逆", "category": "国漫", "media_type": "tv",
         "season": 1, "tmdb_id": 0, "enabled": 0, "archived": 1},
    ]
    g = S._dup_groups(rows)
    keys = {"|".join(str(x) for x in k): [int(r["id"]) for r in v] for k, v in g.items()}
    assert len(g) == 1, keys
    only = list(g.values())[0]
    assert sorted(int(r["id"]) for r in only) == [21, 218]
    assert all("银魂" not in str(r.get("name")) for r in only)


def test_find_pan_sub_dups_season_scoped(fresh_db):
    from core import db as _db

    _db.add_pan_sub("银魂", "银魂", "日番", media_type="tv", season=3)
    _db.add_pan_sub("银魂", "银魂", "日番", media_type="tv", season=4)
    # 同季 → 命中
    assert len(_db.find_pan_sub_dups(name="银魂", category="日番",
                                     media_type="tv", season=3)) == 1
    # 不同季 → 不命中（否则新建第 5 季会被第 3 季那条 409 挡掉）
    assert _db.find_pan_sub_dups(name="银魂", category="日番",
                                 media_type="tv", season=5) == []
    # 不传 season → 旧口径，仍按剧名命中
    assert len(_db.find_pan_sub_dups(name="银魂", category="日番",
                                     media_type="tv")) == 2


def test_plan_store_caches_terminal_failures(monkeypatch):
    """终态失败（no_episode/no_reuse/source_error）也要进缓存，否则预览永远转圈。"""
    from services import transfer as T

    T._PLAN_CACHE.clear()
    monkeypatch.setattr(T, "_PLAN_DISK", {}, raising=False)

    key = "k|1|某剧|日番|tv|1|0"
    for res in ({"ok": False, "no_episode": True, "msg": "未识别到任何 SxxExx 集号"},
                {"ok": False, "no_reuse": True, "msg": "未转存：3 项无 123 哈希"},
                {"ok": False, "source_error": True, "msg": "上游源异常"},
                {"ok": True, "no_source": True, "msg": "123 无可用源"}):
        T._PLAN_CACHE.pop(key, None)
        T._plan_store(key, res)
        got = T._plan_cache_get(key)
        assert got and got[1]["msg"] == res["msg"]


def test_plan_store_skips_preparing(monkeypatch):
    from services import transfer as T

    T._PLAN_CACHE.clear()
    monkeypatch.setattr(T, "_PLAN_DISK", {}, raising=False)
    key = "k|2|某剧|日番|tv|1|0"
    T._plan_store(key, {"ok": True, "preparing": True})
    assert T._plan_cache_get(key) is None


def test_plan_bg_api_uses_separate_pool(monkeypatch):
    """交互式预演必须走独立线程池，不能被周期性 meta 预热堵住。"""
    from services import transfer as T

    T._PLAN_CACHE.clear()
    monkeypatch.setattr(T, "_PLAN_DISK", {}, raising=False)
    seen = []

    class _P:
        def __init__(self, tag):
            self.tag = tag

        def submit(self, fn):
            seen.append(self.tag)

    monkeypatch.setattr(T, "_plan_pool", lambda: _P("bg"))
    monkeypatch.setattr(T, "_plan_api_pool", lambda: _P("api"), raising=False)
    monkeypatch.setattr(T, "_plan_compute", lambda sub, apply=False: {"ok": True, "msg": "x"})
    T._PLAN_BUSY.clear()
    T._plan_bg({"id": 900, "name": "某剧"}, "k|900|某剧|日番|tv|1|0", api=True)
    T._plan_bg({"id": 901, "name": "某剧"}, "k|901|某剧|日番|tv|1|0")
    assert seen == ["api", "bg"]


def test_move_picks_skips_existing_episode_in_season_dir(monkeypatch):
    """库内同集已在 Season 子目录（标准名）时，再搬同名集应跳过，不产生重复集。"""
    from services import transfer as T
    from services import episodes as E
    from integrations import cd2
    from services import guards

    monkeypatch.setattr(T, "_cd2_list_dirs2",
                        lambda catpath, retries=0: ([{"name": "某剧 (2026)", "path": "/123云盘/EMBY/日番/某剧 (2026)"}], None))
    monkeypatch.setattr(cd2, "list_dir", lambda path, force=False: {"status": "0", "files": []})
    monkeypatch.setattr(guards, "check_space", lambda n: (True, ""))
    monkeypatch.setattr(guards, "cross_dir_dupes", lambda c, n, b: set())
    monkeypatch.setattr(E, "resolve_show_dir_multi", lambda cat, names: ("123", "某剧 (2026)"))
    monkeypatch.setattr(E, "_scan_eps_strict", lambda fid: {(1, 1)})
    from services import normalize as N
    monkeypatch.setattr(N, "reorganize_show", lambda *a, **k: {"ok": True, "msg": "ok"})
    monkeypatch.setattr(T._strm, "_strm_count_for", lambda c, n: 1)
    monkeypatch.setattr(T._strm, "trigger", lambda c, n: {"ok": True})
    monkeypatch.setattr(T, "_strm_spot_check", lambda *a, **k: {"ok": True})
    moved_calls = []
    monkeypatch.setattr(cd2, "move_file", lambda src, dst: moved_calls.append(src) or {"status": "0"})

    res = T._move_picks_from_tmp("/tmp/x", "日番", "某剧", ["某剧 E01 2160p.mkv"], True)
    assert res["moved_count"] == 0
    assert moved_calls == []
    assert any("该集已存在" in s for s in res["skipped"])


def test_list_dir_backs_off_longer_on_rate_limit(monkeypatch):
    """123 限流（请勿频繁操作）时重试间隔要明显长于普通失败，否则高峰期直接放弃。"""
    from integrations import pan123

    calls = {"n": 0}
    sleeps = []

    def fake_req(url, *a, **k):
        calls["n"] += 1
        if calls["n"] < 3:
            return {"code": 1234, "message": "请勿频繁操作，请稍后再试"}
        return {"code": 0, "data": {"InfoList": [{"FileId": 1, "Type": 0, "FileName": "a.mkv"}], "Total": 1}}

    monkeypatch.setattr(pan123, "_req", fake_req)
    monkeypatch.setattr(pan123.time, "sleep", lambda s: sleeps.append(s))
    out = pan123._list_dir("1", tries=3)
    assert len(out) == 1
    assert sleeps == [2.5, 10.0]


def test_is_rate_limit_matches_123_message():
    from integrations import pan123
    assert pan123._is_rate_limit("列目录失败：请勿频繁操作，请稍后再试") is True
    assert pan123._is_rate_limit("Too Many Requests") is True
    assert pan123._is_rate_limit("文件不存在") is False


def test_list_dir_backs_off_longer_on_rate_limit(monkeypatch):
    """123 限流（请勿频繁操作）要等得更久才重试，而不是 0.8s 就放弃。"""
    from integrations import pan123
    sleeps = []
    monkeypatch.setattr(pan123.time, "sleep", lambda s: sleeps.append(s))
    calls = {"n": 0}

    def _fake_req(url, *a, **k):
        calls["n"] += 1
        if calls["n"] < 3:
            return {"code": 1, "message": "请勿频繁操作，请稍后再试"}
        return {"code": 0, "data": {"Total": 1, "InfoList": [{"FileId": 1, "FileName": "a.mkv", "Type": 0}]}}

    monkeypatch.setattr(pan123, "_req", _fake_req)
    out = pan123._list_dir("123", tries=3)
    assert [x.get("FileName") for x in out] == ["a.mkv"]
    assert sleeps[:2] == [2.5, 10.0]


def test_list_dir_keeps_short_backoff_for_other_errors(monkeypatch):
    from integrations import pan123
    sleeps = []
    monkeypatch.setattr(pan123.time, "sleep", lambda s: sleeps.append(s))
    calls = {"n": 0}

    def _fake_req(url, *a, **k):
        calls["n"] += 1
        if calls["n"] < 2:
            return {"code": 1, "message": "server busy"}
        return {"code": 0, "data": {"Total": 0, "InfoList": []}}

    monkeypatch.setattr(pan123, "_req", _fake_req)
    pan123._list_dir("123", tries=2)
    assert sleeps == [0.8]


def test_existing_set_reports_scan_failure(monkeypatch):
    """两次扫描都失败时返回 None（上层按扫描失败处理），而不是空集。"""
    from services import substat, episodes
    monkeypatch.setattr(episodes, "resolve_show_dir_multi", lambda c, n: ("123", "某剧"))
    monkeypatch.setattr(episodes, "_scan_eps_strict", lambda fid: (_ for _ in ()).throw(RuntimeError("列目录失败：请勿频繁操作")))
    monkeypatch.setattr(episodes, "_scan_eps", lambda fid, *a, **k: set())
    monkeypatch.setattr(substat.time, "sleep", lambda s: None)
    assert substat._existing_set({"name": "某剧", "category": "日番"}, None, 12) is None


def test_apply_best_skips_when_scan_error(monkeypatch):
    """扫描失败时 _apply_best 直接按上游异常返回，不进入转存。"""
    from services import transfer as T
    monkeypatch.setattr(T._substat, "describe",
                        lambda sub, **k: {"completion": {"scan_error": True, "complete": False, "missing": 0}})
    called = {"n": 0}
    monkeypatch.setattr(T, "_candidates", lambda *a, **k: called.__setitem__("n", called["n"] + 1) or [])
    res = T._apply_best({"id": 1, "name": "某剧", "category": "日番", "media_type": "tv"}, season=1)
    assert res["ok"] is False and res["source_error"] is True
    assert called["n"] == 0
