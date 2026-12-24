"""仪表盘聚合 API（纯网盘订阅统计，不依赖 CloudDrive2）。"""

import time
import json

from core import db, log, state
from core.state import AUTO_STATE


def _fill_completion(s):
    """只读 substat 的进程内缓存（同 key + TTL 内命中才返回），**不同步调用 describe**，
    避免 dashboard 冷缓存阻塞（2.21.92 实测 57s）；未命中返回 {}，由 _meta_warm_loop 后台预热。

    A-29：通过 substat 公开的 completion_key / get_cached_completion 取缓存，
    不再直接访问私有 _CACHE / _TTL 结构。
    """
    c = s.get("completion")
    if isinstance(c, dict):
        return c
    try:
        from services import substat as _substat
        return _substat.get_cached_completion(_substat.completion_key(s))
    except Exception as e:
        # A-39：完成度缓存读取失败会让该订阅退化为空 completion（影响告警统计），记录后可观测。
        log.err("dashboard.fill_completion", e, extra="sid=%s" % (s.get("id") if isinstance(s, dict) else None))
        return {}


def _needs_attention(s):
    """逐条模拟 static/js/pages/subs.js 的 subStatus()，返回是否属于「需处理」（warn/err）。
    与前端 updateSubChips 口径一致：attention = subStatus()[1] ∈ {warn, err}。"""
    def _i(v):
        try:
            return int(float(v))
        except Exception:
            return 0

    st = str(s.get("last_status") or "").strip()
    if st == "no_reuse":
        st = "noreuse"
    if st == "no_episode":
        st = "noepisode"
    c = s.get("completion") or {}
    # 1) 停用订阅不计入「需处理」：与前端 updateSubChips 只遍历 SUBS(enabled=1) 一致。
    if _i(s.get("enabled")) == 0:
        return False
    # 2) 运行/停止中/已停止不计（run/idle）。
    if st in ("running", "stopping", "stopped"):
        return False
    # 3) 已中断 = err。
    if st == "interrupted":
        return True
    # 4) 有 expected：complete 且 extra>0 → warn；未 complete 一律 warn（异常态或「缺 N 集」）。
    if c and _i(c.get("expected")) > 0:
        if c.get("complete"):
            return _i(c.get("extra")) > 0
        return True
    # 5) 无 expected：按 last_status 的 err/warn 集合判断。
    if s.get("computing") is True:
        return False
    if st in ("fail", "error", "timeout", "noreuse", "noepisode", "nosource", "skip"):
        return True
    if c.get("pending_air"):
        return False
    if _i(s.get("fail_count")) > 0:
        return True
    return False


def _stats():
    subs = db.list_pan_subs()
    # 与订阅页「需处理」chip 口径对齐：subs.js updateSubChips 只统计未归档的启用订阅，
    # 这里 broken/todo/pending/status_counts 均基于 active（archived!=1）；subs_count 保留全量。
    active = [s for s in subs if int(s.get("archived") or 0) != 1]
    jobs = [j for j in db.list_jobs(200) if j.get("kind") != "reap_apply"]
    today = time.strftime("%Y-%m-%d")
    enabled = sum(1 for s in subs if int(s.get("enabled") or 0) == 1)
    # M-25：broken 仅统计真正异常态（fail/error/timeout/interrupted）；
    # nosource 属 12h 自动重试的正常过渡态，单列（subs_nosource），不拉低健康度。
    broken = sum(1 for s in active
                 if str(s.get("last_status") or "") in ("fail", "error", "timeout", "interrupted"))
    # P1-12：订阅页「需处理」统一口径（对齐 static/js/pages/subs.js subStatus 的 err/warn 状态集合）。
    #   warn 态：noreuse（无 123 哈希）/ noepisode（未识别集号）/ nosource、skip（无源）/ partial（缺集未补齐）
    #   err  态：fail / error / timeout / interrupted
    # subs_broken 保持「仅真实异常态」不变；subs_todo 为前端订阅页「需处理」可直接展示的计数。
    _TODO_STATUSES = ("noreuse", "noepisode", "nosource", "skip", "partial",
                      "fail", "error", "timeout", "interrupted")
    # subs_todo 逐条模拟 subStatus：err/warn 集合 + 「expected>0 且未 complete（缺 N 集）」等，
    # 确保与订阅页「需处理」chip 完全一致（last_status=ok 但缺集也应计入）。
    todo = 0
    for s in active:
        _s = dict(s)
        _s["completion"] = _fill_completion(s)
        if _needs_attention(_s):
            todo += 1
    running = sum(1 for j in jobs if j.get("status") == "running")
    # 今日统计不能受 list_jobs(200) 截断；用轻量查询覆盖当天全部任务。
    try:
        _today_start = time.mktime(time.strptime(today, "%Y-%m-%d"))
        _today_jobs = db.list_jobs_light(5000, since=_today_start)
    except Exception:
        _today_jobs = jobs
    done_today = sum(1 for j in _today_jobs
                     if j.get("status") in ("done", "ok") and str(j.get("ts") or "").startswith(today))
    fail_today = sum(1 for j in _today_jobs
                     if j.get("status") in ("fail", "error", "timeout")
                     and str(j.get("ts") or "").startswith(today))
    status_counts = {}
    for s in active:
        k = str(s.get("last_status") or "idle")
        status_counts[k] = status_counts.get(k, 0) + 1
    today_moved = 0
    day_moved, day_fail = {}, {}
    for j in jobs:
        ts = str(j.get("ts") or "")
        d10 = ts[:10]
        if not d10:
            continue
        dd = j.get("detail")
        if isinstance(dd, str):
            try:
                dd = json.loads(dd)
            except Exception:
                dd = None
        if j.get("kind") == "pan_run" and isinstance(dd, dict):
            try:
                mv = int(dd.get("moved_count") or 0)
            except Exception:
                mv = 0
            if mv:
                day_moved[d10] = day_moved.get(d10, 0) + mv
                if d10 == today:
                    today_moved += mv
        if j.get("status") in ("fail", "error", "timeout"):
            day_fail[d10] = day_fail.get(d10, 0) + 1
    try:
        from datetime import date as _date, timedelta as _td
        trend = []
        _today = _date.today()
        for _i in range(6, -1, -1):
            _dd = _today - _td(days=_i)
            _k = _dd.isoformat()
            trend.append({"date": _k, "label": _dd.strftime("%m-%d"),
                          "moved": day_moved.get(_k, 0), "fail": day_fail.get(_k, 0)})
    except Exception:
        trend = []
    healthy = enabled - broken
    health = int(round(100.0 * healthy / enabled)) if enabled else 100
    return {
        "subs_count": len(subs),
        "subs_enabled": enabled,
        "subs_paused": len(subs) - enabled,
        "subs_broken": broken,
        "subs_running": running,
        "subs_partial": status_counts.get("partial", 0),
        "subs_nosource": status_counts.get("nosource", 0),
        "subs_interrupted": status_counts.get("interrupted", 0),
        "subs_pending": status_counts.get("partial", 0) + status_counts.get("nosource", 0),
        "subs_todo": todo,
        "subs_todo_statuses": list(_TODO_STATUSES),
        "status_counts": status_counts,
        "today_moved": today_moved,
        "health": health,
        "done_today": done_today,
        "fail_today": fail_today,
        "jobs_total": len(jobs),
        "job_running": running,
        "job_fail": sum(1 for j in jobs if j.get("status") in ("fail", "error", "timeout")),
        "job_done": sum(1 for j in jobs if j.get("status") in ("done", "ok")),
        "job_skip": sum(1 for j in jobs if j.get("status") in ("skip", "nosource")),
        "trend": trend,
        "recent_jobs": jobs[:8],
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }


def handle(h, path, method, q, body):
    if path == "/api/dashboard" and method == "GET":
        st = _stats()
        h._json(200, {
            "overview": {
                "subs_count": st["subs_count"],
                "subs_running": st["subs_running"],
                "sites_count": 0,
                "plugins_total": 0,
                "plugins_enabled": 0,
                "sites": [],
                "pan_subs": st["subs_count"],
                "recent_jobs": st.get("recent_jobs") or [],
            },
            "stats": st,
            "auto": bool(AUTO_STATE["auto"]),
        })
        return True
    if path == "/api/metrics/prometheus" and method == "GET":
        from core import metrics as _mx
        h._html(200, _mx.prometheus(), "text/plain; version=0.0.4; charset=utf-8")
        return True
    if path == "/api/metrics" and method == "GET":
        from core import metrics as _mx
        snap = _mx.snapshot()
        sc = _mx.timer_stats("scan_ms") or {}
        calls = snap["counters"].get("pan123_calls", 0)
        rl = snap["counters"].get("pan123_rate_limit", 0)
        creq = snap["counters"].get("cancel_requests", 0)
        chit = snap["counters"].get("cancel_hits", 0)
        h._json(200, {
            "uptime": snap["uptime"],
            "scan": {"count": sc.get("count", 0), "avg_ms": sc.get("avg_ms"),
                     "max_ms": sc.get("max_ms"), "last_ms": sc.get("last_ms")},
            "pan123": {"calls": calls, "rate_limit": rl,
                       "pct": (round(rl * 100.0 / calls, 1) if calls else 0)},
            "cancel": {"requests": creq, "hits": chit,
                       "rate": (round(chit * 100.0 / creq, 1) if creq else 0)},
            # 阶段 B：BTNull 第三源（影子/提权）观测
            "btnull": _btn_stats(),
            # 阶段 A：文件级台账观测（本次启动以来的增量 + 库内总量 + 今日入库）
            "items": _items_stats(snap),
            # 阶段 A：编排阶段分布（queued/running/organizing/done/failed/manual_review）
            "jobs_stage": _jobs_stage(),
            # 阶段 A：待人工复核队列
            "review": {"count": _review_count()},
            # P0-1：候选匹配影子观测（annotate/pass/fail + 影子标记）
            "match": _match_stats(snap),
            # P0-2：候选规则过滤影子观测（pass/fail/expr_error + 影子标记）
            "rule": _rule_stats(snap),
            "fast": _fast_stats(snap),
            # 可观测性：上次落库的进程内指标快照（重启后仍可查看上次启动累计）
            "persisted": _mx.last_persisted(),
        })
        return True
    return False


def _btn_stats():
    try:
        from integrations import btnull
        return btnull.stats()
    except Exception as e:
        # A-39：BTNull 统计读取失败降级为关闭态；记录以便发现集成异常（统计读路径）。
        log.err("dashboard.btn_stats", e)
        return {"enabled": False, "shadow": True}


def _items_stats(snap):
    """台账观测：本次启动以来的增量计数 + 库内总量/今日入库/覆盖订阅数。"""
    st = {}
    try:
        st = db.item_stats() or {}
    except Exception as e:
        # A-39：台账统计读取失败会显示为 0，属关键统计写路径，记录后可观测。
        log.err("dashboard.items_stats", e)
        st = {}
    return {
        "recorded": snap["counters"].get("item_recorded", 0),
        "refreshed": snap["counters"].get("item_refreshed", 0),
        "manual_review": snap["counters"].get("manual_review", 0),
        "total": int(st.get("total") or 0),
        "today": int(st.get("today") or 0),
        "subs": int(st.get("subs") or 0),
        "last_ts": st.get("last_ts") or "",
    }


def _jobs_stage():
    try:
        return db.job_stage_counts()
    except Exception as e:
        # A-39：任务阶段统计读取失败降级空表，记录后可观测（统计读路径）。
        log.err("dashboard.jobs_stage", e)
        return {}


def _review_count():
    try:
        return int(db.review_count() or 0)
    except Exception as e:
        # A-39：待复核计数读取失败降级为 0，记录后可观测（统计读路径）。
        log.err("dashboard.review_count", e)
        return 0


def _match_stats(snap):
    """P0-1：候选匹配影子观测汇总（进程内计数 + 影子开关）。"""
    shadow = True
    try:
        from core import config
        v = str(config.g("PAN_MATCH_SHADOW", "1")).strip().lower()
        shadow = v not in ("0", "false", "no", "off", "")
    except Exception:
        shadow = True
    c = snap.get("counters", {}) if isinstance(snap, dict) else {}
    return {
        "annotate": int(c.get("match_annotate", 0) or 0),
        "pass": int(c.get("match_pass", 0) or 0),
        "fail": int(c.get("match_fail", 0) or 0),
        "shadow": bool(shadow),
    }


def _rule_stats(snap):
    """P0-2：候选规则过滤影子观测汇总（进程内计数 + 影子开关）。"""
    try:
        shadow = True
        try:
            from core import config
            v = str(config.g("PAN_RULE_SHADOW", "1")).strip().lower()
            shadow = v not in ("0", "false", "no", "off", "")
        except Exception:
            shadow = True
        c = snap.get("counters", {}) if isinstance(snap, dict) else {}
        return {
            "pass": int(c.get("rule_pass", 0) or 0),
            "fail": int(c.get("rule_fail", 0) or 0),
            "expr_error": int(c.get("rule_expr_error", 0) or 0),
            "shadow": bool(shadow),
        }
    except Exception:
        return {"pass": 0, "fail": 0, "expr_error": 0, "shadow": True}


def _fast_stats(snap):
    """秒传命中统计（进程内计数）：checks=检测次数, reuse=可秒传, miss=需下载, reuse_rate=命中率%。"""
    try:
        c = (snap or {}).get("counters") or {}
        checks = int(c.get("fast_checks", 0) or 0)
        reuse = int(c.get("fast_reuse", 0) or 0)
        miss = int(c.get("fast_miss", 0) or 0)
        tot = reuse + miss
        return {"checks": checks, "reuse": reuse, "miss": miss,
                "reuse_rate": round(reuse * 100.0 / tot, 1) if tot else 0.0}
    except Exception:
        return {"checks": 0, "reuse": 0, "miss": 0, "reuse_rate": 0.0}
