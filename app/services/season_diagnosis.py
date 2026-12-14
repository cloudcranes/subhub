"""季结构诊断（v2.44.0）。

只读比对 TMDB 季集数、订阅 `season_map`/库内 123 目录，发现：
- TMDB 合并单季但库内按多季存放；
- 库内缺季；
- 库内集号高于 TMDB（集数漂移）或低于 TMDB（缺集）；
- 库内非连续/绝对集号习惯。

诊断不会直接修改订阅；`season_map` 建议由前端核对后调用 apply 接口写入。
"""
from services import episode_numbering, substat, tmdb


def _counts_from_detail(detail):
    out = {}
    for row in (detail or {}).get("seasons") or []:
        if not isinstance(row, dict):
            continue
        try:
            sn = int(row.get("season_number") or 0)
            cnt = int(row.get("episode_count") or 0)
        except Exception:
            continue
        if sn > 0 and cnt > 0:
            out[sn] = cnt
    return out


def _lib_summary(eps):
    """返回 (每季最大集号, 每季是否从 1 连续, 原始季集映射)。"""
    raw = {}
    for pair in eps or ():
        try:
            sn, ep = int(pair[0]), int(pair[1])
        except Exception:
            continue
        if sn <= 0 or ep <= 0:
            continue
        raw.setdefault(sn, set()).add(ep)
    counts, contiguous = {}, {}
    for sn, nums in raw.items():
        mx = max(nums)
        counts[sn] = mx
        contiguous[sn] = sorted(nums) == list(range(1, mx + 1))
    return counts, contiguous, raw


def _map_text(counts):
    return ",".join("%d:%d" % (s, counts[s]) for s in sorted(counts))


def _norm_map(counts):
    try:
        return episode_numbering.normalize_season_map(_map_text(counts))
    except Exception:
        return ""


def _severity_rank(level):
    return {"error": 0, "warn": 1, "info": 2}.get(level, 3)


def diagnose_sub(sub, raw_counts=None, base_counts=None, lib_eps=None,
                 detail=None, scan_error=""):
    """对单个订阅做纯计算诊断；lib_eps=None 表示目录扫描失败。"""
    sub = sub or {}
    raw_counts = {int(k): int(v) for k, v in (raw_counts or {}).items()
                  if int(k) > 0 and int(v or 0) > 0}
    base_counts = {int(k): int(v) for k, v in (base_counts or {}).items()
                   if int(k) > 0 and int(v or 0) > 0}
    if not base_counts:
        base_counts = dict(raw_counts)
    try:
        target = int(sub.get("season") or 0)
    except Exception:
        target = 0
    sid = int(sub.get("id") or 0)
    name = str(sub.get("name") or sub.get("keyword") or "")
    media_type = str(sub.get("media_type") or "tv")
    lib_counts, lib_contig, _raw_lib = _lib_summary(lib_eps or ())
    scan_failed = lib_eps is None
    issues = []
    suggestion = {}
    reason = []
    confidence = ""

    def add(code, level, title, text, season=0):
        issues.append({"code": code, "level": level, "title": title,
                       "detail": text, "season": int(season or 0)})

    if media_type == "movie":
        add("movie", "info", "电影无需季结构诊断", "该订阅为电影。")
    elif scan_failed:
        add("scan_error", "error", "库内目录扫描失败",
            scan_error or "123 目录读取失败，未做任何季结构判断。")
    elif not raw_counts and not lib_counts:
        add("empty", "warn", "未取得 TMDB 或库内季集数据",
            "无法比对；请检查 TMDB 匹配与库内目录。")
    else:
        merged = len(raw_counts) == 1 and len(lib_counts) >= 2
        if not raw_counts:
            add("no_tmdb", "warn", "缺少 TMDB 季集数据",
                "只能看到库内结构，暂不生成 season_map 建议。")
        elif merged:
            raw_total = sum(raw_counts.values())
            lib_total = sum(lib_counts.values())
            if not all(lib_contig.values()):
                add("merged_tmdb", "warn", "TMDB 合并单季，库内多季",
                    "库内季集号不连续，无法安全反推各季集数。")
            else:
                suggestion = dict(lib_counts)
                confidence = "high" if raw_total == lib_total else "medium"
                add("merged_tmdb", "warn" if raw_total != lib_total else "info",
                    "TMDB 合并单季，库内按多季存放",
                    "TMDB 合计 %d 集，库内 %s；建议用库内季结构覆盖。"
                    % (raw_total, _map_text(lib_counts)))
                reason.append("TMDB 仅登记 %d 季合计 %d 集，库内为 %s，建议 season_map %s"
                              % (len(raw_counts), raw_total, "、".join(
                                  "S%02d %d 集" % (s, c) for s, c in sorted(lib_counts.items())),
                                 _map_text(lib_counts)))
                if raw_total != lib_total:
                    reason.append("库内合计 %d 集与 TMDB 不一致，应用前请核对" % lib_total)
        else:
            # 正常多季：只在库内集号连续且高于 TMDB 时建议覆盖；低于 TMDB 视为缺集，不抬升。
            for sn in sorted(set(base_counts) | set(lib_counts)):
                expected = int(base_counts.get(sn) or 0)
                got = int(lib_counts.get(sn) or 0)
                if expected > 0 and not got:
                    if target <= 0 or sn == target:
                        add("missing_season", "warn", "库内缺季",
                            "S%02d TMDB 应有 %d 集，库内未发现该季文件。" % (sn, expected), sn)
                    continue
                if got > expected > 0:
                    if lib_contig.get(sn):
                        add("count_above", "warn", "库内集数高于 TMDB",
                            "S%02d TMDB %d 集，库内最大集号 %d。" % (sn, expected, got), sn)
                        suggestion[sn] = got
                        reason.append("S%02d 库内 %d 集高于 TMDB %d 集" % (sn, got, expected))
                        confidence = confidence or "medium"
                    else:
                        add("absolute_numbering", "warn", "库内集号不连续或疑似绝对编号",
                            "S%02d 库内集号非 1 起连续（最大 %d），建议用集号纠偏/偏移处理，"
                            "不自动生成 season_map。" % (sn, got), sn)
                elif 0 < got < expected and (target <= 0 or sn == target):
                    add("count_below", "info", "库内集数低于 TMDB",
                        "S%02d TMDB %d 集，库内最大集号 %d；可能是缺集，暂不生成 season_map。"
                        % (sn, expected, got), sn)
                elif expected <= 0 and got > 0:
                    if lib_contig.get(sn):
                        add("extra_season", "info", "库内存在 TMDB 未登记的季",
                            "S%02d 库内最大集号 %d，已加入季图建议。" % (sn, got), sn)
                        suggestion[sn] = got
                        reason.append("S%02d 为库内新增季，%d 集" % (sn, got))
                        confidence = confidence or "medium"
                    else:
                        add("extra_season", "info", "库内存在 TMDB 未登记的季",
                            "S%02d 库内集号非连续（最大 %d），不自动生成建议。"
                            % (sn, got), sn)

    if suggestion:
        # 保留现有/ TMDB 的其它季，只覆盖有库内连续证据的季。
        merged_suggestion = dict(suggestion)
        if not (len(raw_counts) == 1 and len(lib_counts) >= 2):
            merged_suggestion = dict(base_counts)
            merged_suggestion.update(suggestion)
        suggestion = merged_suggestion
        if _norm_map(suggestion) == _norm_map(base_counts):
            suggestion = {}

    season_rows = []
    all_sn = sorted(set(raw_counts) | set(base_counts) | set(lib_counts))
    merged = len(raw_counts) == 1 and len(lib_counts) >= 2
    for sn in all_sn:
        expected = int(base_counts.get(sn) or 0)
        got = int(lib_counts.get(sn) or 0)
        raw = int(raw_counts.get(sn) or 0)
        if merged:
            status = "merged"
        elif expected and got:
            status = "match" if got == expected else ("above" if got > expected else "below")
        elif expected:
            status = "missing"
        elif got:
            status = "extra"
        else:
            status = "unknown"
        season_rows.append({
            "season": sn,
            "tmdb_count": raw,
            "expected": expected,
            "library_count": got,
            "library_contiguous": bool(lib_contig.get(sn)),
            "status": status,
        })
    issues.sort(key=lambda x: (_severity_rank(x.get("level")), x.get("season") or 0,
                               x.get("code") or ""))
    suggested_text = _map_text(suggestion) if suggestion else ""
    already = bool(suggestion and _norm_map(suggestion) == _norm_map(base_counts))
    needs = any(x.get("level") in ("warn", "error") for x in issues) or bool(suggestion)
    return {
        "subscription_id": sid,
        "name": name,
        "category": str(sub.get("category") or ""),
        "media_type": media_type,
        "season": target,
        "tmdb_id": int(sub.get("tmdb_id") or 0),
        "has_tmdb": bool(raw_counts),
        "scan_error": bool(scan_failed),
        "library_episodes": sum(len(v) for v in _raw_lib.values()),
        "raw_counts": {str(k): v for k, v in sorted(raw_counts.items())},
        "base_counts": {str(k): v for k, v in sorted(base_counts.items())},
        "library_counts": {str(k): v for k, v in sorted(lib_counts.items())},
        "tmdb_total": sum(raw_counts.values()),
        "base_total": sum(base_counts.values()),
        "library_total": sum(lib_counts.values()),
        "season_rows": season_rows,
        "issues": issues,
        "suggested_season_map": suggested_text,
        "suggested_counts": {str(k): v for k, v in sorted(suggestion.items())},
        "suggestion_reason": "；".join(reason),
        "suggestion_confidence": confidence,
        "already": already,
        "needs_attention": bool(needs and not already),
        "ok": not needs or already,
    }


def diagnose(sub):
    """读取 TMDB 与 123 库内目录后诊断一个订阅（只读）。"""
    sub = sub or {}
    title = str(sub.get("name") or sub.get("keyword") or "").strip()
    media_type = str(sub.get("media_type") or "tv")
    tid = int(sub.get("tmdb_id") or 0)
    detail, scan_error = {}, ""
    try:
        detail = tmdb.details(title, media_type, tid) or {}
    except Exception as e:
        scan_error = "TMDB 读取失败：%s" % e
    raw = _counts_from_detail(detail)
    if not raw and media_type != "movie":
        try:
            raw = episode_numbering.tmdb_counts(sub)
        except Exception:
            raw = {}
    base = episode_numbering.effective_season_map(sub) or raw
    if (detail or {}).get("media_type") == "movie":
        sub = dict(sub)
        sub["media_type"] = "movie"
    try:
        lib = substat._existing_set(sub, detail, 0)
    except Exception as e:
        lib = None
        scan_error = "库内目录扫描失败：%s" % e
    return diagnose_sub(sub, raw_counts=raw, base_counts=base, lib_eps=lib,
                        detail=detail, scan_error=scan_error)
