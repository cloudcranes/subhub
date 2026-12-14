"""订阅自愈与错集修复（v2.45.0）。

按订阅读取 TMDB / season_map / 123 库内文件，结合 `episode_numbering.Resolver`
（订阅偏移、人工纠偏记忆、season_map、TMDB 自动换算）与 `season_diagnosis`：

- 识别错集号（如库内 S02E181 应为 S02E11）、重复副本、越界/季不符集号、缺集；
- 生成只读修复计划：批量改名、回收同尺寸重复副本、补集、应用季图建议；
- 所有写操作必须显式 confirm；改名/回收复用 library_apply manifest 记录以便回滚；
- 定期检查只生成计划，不自动改库，由用户在「订阅自愈」页确认后执行。
"""
import json
import os
import re
import tempfile
import threading
import time
from collections import defaultdict

from core import db, log
from core.state import DATA_DIR, VIDEO_EXTS
from integrations import pan123
from services import episode_numbering, library_apply, normalize, season_diagnosis, tmdb

HEAL_FILE = os.path.join(DATA_DIR, "sub_heal.json")
STATE_FILE = os.path.join(DATA_DIR, "sub_heal_state.json")

_DEFAULT_STATE = {"enabled": False, "interval_hours": 12, "last_run": "", "last_job": 0}
_STATE_LOCK = threading.RLock()
_SCAN_JOB = {"jid": 0, "started": 0.0}
_SCAN_JOB_LK = threading.Lock()
_ALLOWED_ACTIONS = ("season_map", "dedup", "rename", "supplement")
_MAX_BATCH = 20


# ── 基础工具 ────────────────────────────────────────────────────────────────
def _atomic_json(path, obj):
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".",
                                   prefix=".subheal.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(obj, f, ensure_ascii=False, indent=2, sort_keys=True)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
            return True
        except Exception:
            try:
                os.unlink(tmp)
            except Exception:
                pass
            raise
    except Exception as e:
        log.err("sub_heal.write", e, path)
        return False


def _read_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, type(default)) else default
    except Exception:
        return default


def _now():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _int(v, default=0):
    try:
        return int(v)
    except Exception:
        return default


def _flag(v):
    if isinstance(v, bool):
        return v
    return str(v or "").strip().lower() in ("1", "true", "yes", "on")


def _season_label(sn, ep):
    return "S%02dE%02d" % (_int(sn), _int(ep))


# ── 报告与状态 ──────────────────────────────────────────────────────────────
def load_report():
    d = _read_json(HEAL_FILE, {})
    if isinstance(d, dict) and isinstance(d.get("items"), list):
        return d
    return {}


def save_report(d):
    if not isinstance(d, dict) or not isinstance(d.get("items"), list):
        return False
    d = dict(d)
    d.setdefault("ok", True)
    d.setdefault("version", 1)
    d["generated_at"] = d.get("generated_at") or _now()
    d.setdefault("summary", summarize(d["items"]))
    return _atomic_json(HEAL_FILE, d)


def load_state():
    st = _read_json(STATE_FILE, {})
    out = dict(_DEFAULT_STATE)
    if isinstance(st, dict):
        out["enabled"] = _flag(st.get("enabled"))
        iv = _int(st.get("interval_hours"), 12)
        out["interval_hours"] = max(1, min(720, iv if iv > 0 else 12))
        out["last_run"] = str(st.get("last_run") or "")
        out["last_job"] = _int(st.get("last_job"), 0)
    return out


def save_state(patch=None):
    with _STATE_LOCK:
        st = load_state()
        if isinstance(patch, dict):
            if "enabled" in patch:
                st["enabled"] = _flag(patch.get("enabled"))
            if "interval_hours" in patch:
                iv = _int(patch.get("interval_hours"), st.get("interval_hours") or 12)
                st["interval_hours"] = max(1, min(720, iv))
            if "last_run" in patch:
                st["last_run"] = str(patch.get("last_run") or "")
            if "last_job" in patch:
                st["last_job"] = _int(patch.get("last_job"), 0)
        _atomic_json(STATE_FILE, st)
        return st


# ── 扫描 123 库内文件 ───────────────────────────────────────────────────────
def _collect_files(p, folder_id, folder_name, depth=0, max_depth=2, errs=None):
    out = []
    try:
        items = p._list_dir(folder_id) or []
    except Exception as e:
        if errs is not None:
            errs.append(str(e))
        return out
    for it in items:
        if _int(it.get("Type"), 0) == 1:
            if depth < max_depth:
                out.extend(_collect_files(p, str(it.get("FileId") or ""),
                                          it.get("FileName") or "", depth + 1,
                                          max_depth, errs))
            continue
        name = it.get("FileName") or ""
        ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
        if ext not in VIDEO_EXTS:
            continue
        out.append({
            "file_id": str(it.get("FileId") or ""),
            "parent_id": str(folder_id),
            "dir_name": folder_name,
            "name": name,
            "size": _int(it.get("Size"), 0),
            "depth": depth,
        })
    return out


def scan_sub_files(sub, pan=None, resolve_fn=None):
    """只读扫描一个订阅在 123 的目录，返回 {folder_id,folder_name,files,scan_error}。"""
    p = pan or pan123
    cat = str((sub or {}).get("category") or "").strip()
    names = [(sub or {}).get("name"), (sub or {}).get("keyword")]
    try:
        if resolve_fn:
            folder_id, folder_name = resolve_fn(cat, names)
        else:
            from services import episodes
            folder_id, folder_name = episodes.resolve_show_dir_multi(cat, names)
    except Exception as e:
        return {"folder_id": "", "folder_name": "", "files": [],
                "scan_error": "库内目录解析失败：%s" % e}
    if not folder_id:
        return {"folder_id": "", "folder_name": "", "files": [], "scan_error": ""}
    errs = []
    files = _collect_files(p, str(folder_id), str(folder_name or ""), errs=errs)
    return {
        "folder_id": str(folder_id),
        "folder_name": str(folder_name or ""),
        "files": files,
        "scan_error": ("库内目录扫描失败：%s" % errs[0]) if errs else "",
    }


# ── 计划计算 ────────────────────────────────────────────────────────────────
def _parse_file(f):
    name = str(f.get("name") or "")
    dir_name = str(f.get("dir_name") or "")
    s_mark = normalize._season_or_none(name)
    if s_mark is None:
        s_mark = normalize._season_or_none(dir_name)
    season_known = s_mark is not None
    season = int(s_mark) if season_known else 1
    rng = normalize._parse_episode_range(name)
    ep = rng[0] if rng else normalize._parse_episode(name)
    ep_end = rng[1] if rng else None
    return season, (int(ep) if ep is not None else None), ep_end, season_known


def _show_for_folder(folder_name):
    raw = str(folder_name or "")
    base = re.sub(r"\s*[（(]\s*(?:19|20)\d{2}\s*[)）]\s*$", "", raw).strip() or raw
    year = normalize._year_of(raw) or None
    return (("%s (%s)" % (base, year)) if year else base), year


def _expected_pairs(sub, detail, counts, today=None):
    want = _int((sub or {}).get("season"), 0)
    air = {}
    for row in (detail or {}).get("seasons") or []:
        if not isinstance(row, dict):
            continue
        try:
            air[int(row.get("season_number") or 0)] = str(row.get("air_date") or "")[:10]
        except Exception:
            continue
    today = today or time.strftime("%Y-%m-%d")
    out = set()
    for sn, cnt in (counts or {}).items():
        sn, cnt = _int(sn), _int(cnt)
        if sn <= 0 or cnt <= 0:
            continue
        if want > 0 and sn != want:
            continue
        ad = air.get(sn, "")
        if ad and ad > today:
            continue
        out.update((sn, ep) for ep in range(1, cnt + 1))
    return out


def _action(sid, typ, label, **kw):
    a = {"id": "%s:%s" % (sid, typ), "type": typ, "label": label, "executable": True}
    a.update(kw)
    return a


def build_plan_from(sub, files, detail=None, folder_id="", folder_name="",
                    scan_error="", today=None):
    """纯计算：根据订阅、库内文件列表与 TMDB detail 生成自愈修复计划。"""
    sub = dict(sub or {})
    sid = _int(sub.get("id"), 0)
    name = str(sub.get("name") or sub.get("keyword") or "")
    cat = str(sub.get("category") or "")
    media_type = str(sub.get("media_type") or "tv")
    detail = detail or {}
    if str(detail.get("media_type") or "").lower() == "movie":
        media_type = "movie"
    if media_type == "movie":
        return {
            "subscription_id": sid, "name": name, "category": cat,
            "season": _int(sub.get("season"), 0), "media_type": "movie",
            "tmdb_id": _int(sub.get("tmdb_id"), 0),
            "folder_id": folder_id, "folder_name": folder_name,
            "scan_error": False, "issues": [], "actions": [],
            "counts": {"wrong_episode": 0, "duplicate_episode": 0, "out_of_range": 0,
                       "missing_episode": 0, "parallel_versions": 0, "unparsed_file": 0},
            "wrong_episodes": [], "duplicates": [], "parallel_versions": [],
            "out_of_range": [], "unparsed": [], "missing": [], "missing_episodes": [],
            "season_diagnosis": {}, "season_suggestion": None,
            "needs_attention": False, "ok": True,
        }
    raw_counts = season_diagnosis._counts_from_detail(detail)
    base_counts = episode_numbering.effective_season_map(sub) or raw_counts

    parsed, unparsed = [], []
    lib_raw = set()
    for f in files or []:
        season, ep, ep_end, known = _parse_file(f)
        if ep is None or ep <= 0:
            unparsed.append({"file_id": str(f.get("file_id") or ""),
                             "name": str(f.get("name") or ""),
                             "size": _int(f.get("size"), 0)})
            continue
        rec = dict(f)
        rec.update(raw_season=int(season), raw_episode=int(ep),
                   episode_end=ep_end, season_known=bool(known))
        parsed.append(rec)
        lib_raw.add((int(season), int(ep)))
        if ep_end:
            for ep2 in range(int(ep) + 1, int(ep_end) + 1):
                lib_raw.add((int(season), int(ep2)))

    diag = season_diagnosis.diagnose_sub(
        sub, raw_counts=raw_counts, base_counts=base_counts,
        lib_eps=None if scan_error else lib_raw, detail=detail, scan_error=scan_error)
    suggestion = None
    if diag.get("suggested_season_map") and not diag.get("already"):
        suggestion = {
            "season_map": diag.get("suggested_season_map"),
            "counts": diag.get("suggested_counts") or {},
            "reason": diag.get("suggestion_reason") or "",
            "confidence": diag.get("suggestion_confidence") or "",
        }

    sm_counts = episode_numbering.effective_season_map(sub)
    ex_seen = set()
    for rec in parsed:
        ps, pe = rec["raw_season"], rec["raw_episode"]
        if sm_counts and ps in sm_counts and pe > int(sm_counts[ps]):
            continue
        ex_seen.add((ps, pe))
    resolver = episode_numbering.Resolver(sub, counts=base_counts or {}, ex_pairs=ex_seen)

    effective, wrong, out_range = [], [], []
    for rec in parsed:
        rr = resolver.resolve(rec["raw_season"] if rec["season_known"] else None,
                              rec["raw_episode"], season_known=rec["season_known"])
        rec["resolved"] = rr
        rs, re_ = _int(rr.get("season"), 0), _int(rr.get("episode"), 0)
        reason = str(rr.get("reason") or "")
        if rr.get("skipped"):
            rec["skip_reason"] = reason or "skipped"
            if reason == "other_season":
                # 限定季订阅目录内其他季的合法文件，不属越界，忽略。
                continue
            out_range.append(rec)
            continue
        if rs <= 0 or re_ <= 0:
            rec["skip_reason"] = "bad_episode"
            out_range.append(rec)
            continue
        cnt = _int(base_counts.get(rs), 0)
        method = str(rr.get("method") or "")
        if cnt > 0 and re_ > cnt and method not in ("learned", "episode_offset"):
            rec["skip_reason"] = "out_of_range"
            out_range.append(rec)
            continue
        rec["season"], rec["episode"] = rs, re_
        if rec.get("episode_end") is not None:
            rec["episode_end"] = re_ + (int(rec["episode_end"]) - int(rec["raw_episode"]))
        effective.append(rec)
        if (rs, re_) != (rec["raw_season"], rec["raw_episode"]) or rr.get("remapped_from"):
            rec["wrong_reason"] = (
                "%s→%s（%s）" % (_season_label(rec["raw_season"], rec["raw_episode"]),
                                _season_label(rs, re_), rr.get("method") or "remap"))
            wrong.append(rec)

    # 重复集：按换算后的 (季, 集) 归并；同尺寸为可回收副本，不同尺寸保留为并行版本。
    by_pair = defaultdict(list)
    for rec in effective:
        by_pair[(rec["season"], rec["episode"])].append(rec)
    duplicates, parallel, dup_ids = [], [], set()
    for (sn, ep), lst in sorted(by_pair.items()):
        if len(lst) < 2:
            continue
        lst.sort(key=lambda x: (-_int(x.get("size"), 0),
                                library_audit_keep_rank(x, sn, ep),
                                str(x.get("name") or "")))
        sizes = {_int(x.get("size"), 0) for x in lst}
        if len(sizes) == 1 and 0 not in sizes:
            for x in lst[1:]:
                dup_ids.add(str(x.get("file_id") or ""))
                x["duplicate_of"] = str(lst[0].get("file_id") or "")
                duplicates.append({
                    "file_id": str(x.get("file_id") or ""),
                    "name": str(x.get("name") or ""),
                    "size": _int(x.get("size"), 0),
                    "parent_id": str(x.get("parent_id") or ""),
                    "dir_name": str(x.get("dir_name") or ""),
                    "season": sn, "episode": ep,
                    "keep_file_id": str(lst[0].get("file_id") or ""),
                    "keep_name": str(lst[0].get("name") or ""),
                })
        else:
            for x in lst[1:]:
                parallel.append({
                    "file_id": str(x.get("file_id") or ""),
                    "name": str(x.get("name") or ""),
                    "size": _int(x.get("size"), 0),
                    "season": sn, "episode": ep,
                })

    # 缺集：以季图建议（若有）或当前有效季集数为准；库内已换算的集号计入已有。
    effective_counts = dict(base_counts)
    if suggestion:
        effective_counts = episode_numbering.parse_season_counts(suggestion["season_map"]) or effective_counts
    expected = _expected_pairs(sub, detail, effective_counts, today=today)
    have = set()
    for rec in effective:
        have.add((rec["season"], rec["episode"]))
        if rec.get("episode_end"):
            for ep2 in range(rec["episode"] + 1, int(rec["episode_end"]) + 1):
                have.add((rec["season"], ep2))
    missing = sorted(expected - have) if expected else []

    # 目标文件名与 reorganize_show 共用 assign_target_names / Resolver。
    show, year = _show_for_folder(folder_name or name)
    name_items = []
    for rec in effective:
        fid = str(rec.get("file_id") or "")
        if not fid or fid in dup_ids:
            continue
        ext = str(rec.get("name") or "").rsplit(".", 1)[-1].lower() \
            if "." in str(rec.get("name") or "") else "mp4"
        name_items.append({
            "file_id": fid, "name": rec.get("name") or "",
            "size": _int(rec.get("size"), 0),
            "season": rec["season"], "episode": rec["episode"],
            "episode_end": rec.get("episode_end"),
            "quality": normalize._infer_quality(rec.get("name") or "", _int(rec.get("size"), 0)),
            "ext": ext,
        })
    targets = normalize.assign_target_names(show, year, name_items)
    rename_plans = []
    wrong_ids = {str(x.get("file_id") or "") for x in wrong}
    for rec in effective:
        fid = str(rec.get("file_id") or "")
        if not fid or fid in dup_ids:
            continue
        new = targets.get(fid) or ""
        old = str(rec.get("name") or "")
        if not new:
            continue
        if new == old and fid not in wrong_ids:
            continue
        rename_plans.append({
            "file_id": fid,
            "old": old,
            "new": new,
            "season": rec["season"],
            "episode": rec["episode"],
            "raw_season": rec["raw_season"],
            "raw_episode": rec["raw_episode"],
            "reason": rec.get("wrong_reason") or "规范文件名",
            "method": str((rec.get("resolved") or {}).get("method") or ""),
        })

    issues = []

    def _add_issue(code, level, title, detail, **kw):
        row = {"code": code, "level": level, "title": title, "detail": detail}
        row.update(kw)
        issues.append(row)

    if scan_error:
        _add_issue("scan_error", "error", "库内目录扫描失败", scan_error)
    if wrong:
        _add_issue("wrong_episode", "warn", "错集号",
                   "发现 %d 个错集号文件，可按纠偏/季图换算改名。" % len(wrong),
                   count=len(wrong))
    if duplicates:
        _add_issue("duplicate_episode", "warn", "重复集",
                   "发现 %d 个同尺寸重复副本，可安全回收（进 123 回收站）。" % len(duplicates),
                   count=len(duplicates))
    if parallel:
        _add_issue("parallel_versions", "info", "同集多版本",
                   "发现 %d 个不同尺寸的同集文件，保留为并行版本，不自动处理。" % len(parallel),
                   count=len(parallel))
    if out_range:
        _add_issue("out_of_range", "warn", "越界集号",
                   "发现 %d 个越界或季不符的集号，需人工确认或应用季图建议。"
                   % len(out_range), count=len(out_range))
    if missing:
        _add_issue("missing_episode", "warn", "缺集",
                   "缺少 %d 集：%s" % (len(missing),
                                     "、".join(_season_label(s, e) for s, e in missing[:30])),
                   count=len(missing))
    if unparsed:
        _add_issue("unparsed_file", "info", "未识别文件",
                   "发现 %d 个未识别集号的文件。" % len(unparsed), count=len(unparsed))
    for di in diag.get("issues") or []:
        code = di.get("code") or ""
        if code in ("empty", "no_tmdb", "movie"):
            continue
        _add_issue(code, di.get("level") or "info", di.get("title") or code,
                   di.get("detail") or "", season=di.get("season") or 0)

    actions = []
    if suggestion:
        actions.append(_action(
            sid, "season_map",
            "应用季图建议 %s" % suggestion["season_map"],
            season_map=suggestion["season_map"],
            reason=suggestion.get("reason") or "",
            confidence=suggestion.get("confidence") or ""))
    if duplicates:
        actions.append(_action(
            sid, "dedup", "回收重复副本（%d 个）" % len(duplicates),
            file_ids=[x["file_id"] for x in duplicates],
            files=duplicates))
    if rename_plans:
        actions.append(_action(
            sid, "rename",
            "批量改名（%d 个文件，含 %d 个错集）" % (len(rename_plans), len(wrong)),
            plans=rename_plans, wrong_count=len(wrong)))
    if missing:
        actions.append(_action(
            sid, "supplement", "补集（缺 %d 集）" % len(missing),
            missing=["%d:%d" % (s, e) for s, e in missing],
            missing_episodes=[_season_label(s, e) for s, e in missing],
            count=len(missing)))
    if out_range or unparsed:
        manual_bits = []
        if out_range:
            manual_bits.append("%d 个越界集号" % len(out_range))
        if unparsed:
            manual_bits.append("%d 个未识别文件" % len(unparsed))
        actions.append({
            "id": "%s:manual" % sid, "type": "manual", "executable": False,
            "label": "人工确认：" + "、".join(manual_bits),
            "out_of_range": [{"file_id": str(x.get("file_id") or ""),
                              "name": str(x.get("name") or ""),
                              "raw_season": x["raw_season"],
                              "raw_episode": x["raw_episode"],
                              "reason": x.get("skip_reason") or ""}
                             for x in out_range],
            "unparsed": unparsed,
        })

    counts = {
        "wrong_episode": len(wrong),
        "duplicate_episode": len(duplicates),
        "out_of_range": len(out_range),
        "missing_episode": len(missing),
        "parallel_versions": len(parallel),
        "unparsed_file": len(unparsed),
    }
    has_exec = any(a.get("executable") for a in actions)
    needs = bool(has_exec or out_range or unparsed or parallel or scan_error
                 or any(i.get("level") in ("warn", "error") for i in issues))
    return {
        "subscription_id": sid,
        "name": name,
        "category": cat,
        "season": _int(sub.get("season"), 0),
        "media_type": media_type,
        "tmdb_id": _int(sub.get("tmdb_id"), 0),
        "folder_id": folder_id,
        "folder_name": folder_name,
        "scan_error": bool(scan_error or diag.get("scan_error")),
        "raw_counts": diag.get("raw_counts") or {},
        "base_counts": diag.get("base_counts") or {},
        "library_counts": diag.get("library_counts") or {},
        "counts": counts,
        "issues": issues,
        "wrong_episodes": [{
            "file_id": str(x.get("file_id") or ""),
            "name": str(x.get("name") or ""),
            "raw_season": x["raw_season"], "raw_episode": x["raw_episode"],
            "season": x["season"], "episode": x["episode"],
            "method": str((x.get("resolved") or {}).get("method") or ""),
            "reason": x.get("wrong_reason") or "",
        } for x in wrong],
        "duplicates": duplicates,
        "parallel_versions": parallel,
        "out_of_range": [{
            "file_id": str(x.get("file_id") or ""),
            "name": str(x.get("name") or ""),
            "raw_season": x["raw_season"], "raw_episode": x["raw_episode"],
            "reason": x.get("skip_reason") or "",
        } for x in out_range],
        "unparsed": unparsed,
        "missing": [[s, e] for s, e in missing],
        "missing_episodes": [_season_label(s, e) for s, e in missing],
        "rename_plans": rename_plans,
        "season_diagnosis": diag,
        "season_suggestion": suggestion,
        "actions": actions,
        "needs_attention": needs,
        "ok": not needs,
    }


def library_audit_keep_rank(rec, season, episode):
    """与 library_audit._keep_rank 相同的保留优先级（避免跨模块私有调用耦合）。"""
    dir_name = str(rec.get("dir_name") or "")
    in_season = bool(re.match(r"(?i)^season\s*\d+$", dir_name.strip()))
    nm = str(rec.get("name") or "")
    std = (" - S%02dE%02d" % (_int(season), _int(episode))) in nm
    if in_season and std:
        return 0
    if in_season:
        return 1
    if std:
        return 2
    return 3


def build_plan(sub, pan=None, resolve_fn=None, detail=None, detail_fn=None):
    """读取 TMDB 与 123 库内目录后生成一个订阅的自愈计划（只读）。"""
    sub = dict(sub or {})
    if detail is None:
        title = str(sub.get("name") or sub.get("keyword") or "").strip()
        media_type = str(sub.get("media_type") or "tv")
        tid = _int(sub.get("tmdb_id"), 0)
        try:
            detail = (detail_fn or tmdb.details)(title, media_type, tid) or {}
        except Exception as e:
            detail = {}
            try:
                log.warn("sub_heal.tmdb", e, title)
            except Exception:
                pass
    if not season_diagnosis._counts_from_detail(detail) and str(sub.get("media_type") or "tv") != "movie":
        try:
            extra = episode_numbering.tmdb_counts(sub)
            if extra:
                detail = dict(detail or {})
                detail["seasons"] = [
                    {"season_number": sn, "episode_count": cnt}
                    for sn, cnt in sorted(extra.items())
                ]
        except Exception:
            pass
    scan = scan_sub_files(sub, pan=pan, resolve_fn=resolve_fn)
    return build_plan_from(
        sub, scan.get("files") or [], detail=detail,
        folder_id=scan.get("folder_id") or "",
        folder_name=scan.get("folder_name") or "",
        scan_error=scan.get("scan_error") or "")


def summarize(items):
    s = {
        "total": len(items or []),
        "needs_attention": 0,
        "wrong_episode": 0,
        "duplicate_episode": 0,
        "out_of_range": 0,
        "missing_episode": 0,
        "season_map": 0,
        "scan_error": 0,
        "renamable": 0,
        "dedupable": 0,
        "supplementable": 0,
    }
    for it in items or []:
        if it.get("needs_attention"):
            s["needs_attention"] += 1
        c = it.get("counts") or {}
        for k in ("wrong_episode", "duplicate_episode", "out_of_range", "missing_episode"):
            s[k] += _int(c.get(k), 0)
        if it.get("season_suggestion"):
            s["season_map"] += 1
        if it.get("scan_error"):
            s["scan_error"] += 1
        types = {a.get("type") for a in (it.get("actions") or []) if a.get("executable")}
        if "rename" in types:
            s["renamable"] += 1
        if "dedup" in types:
            s["dedupable"] += 1
        if "supplement" in types:
            s["supplementable"] += 1
    return s


def run_scan(sids=None, progress=None, save=True, plan_fn=None):
    """检查指定订阅（缺省为全部启用未归档的非电影订阅），保存报告。"""
    all_subs = db.list_pan_subs()
    want = None
    if sids is not None:
        try:
            want = {int(x) for x in sids}
        except Exception:
            want = set()
    subs = []
    for s in all_subs:
        if want is not None:
            if _int(s.get("id"), 0) not in want:
                continue
        else:
            if not s.get("enabled") or _int(s.get("archived"), 0):
                continue
            if str(s.get("media_type") or "tv") == "movie":
                continue
        subs.append(s)
    items = []
    for i, sub in enumerate(subs):
        if progress:
            try:
                progress("检查订阅 %d/%d：%s" % (i + 1, len(subs),
                                              sub.get("name") or sub.get("id")))
            except Exception:
                pass
        try:
            plan = plan_fn(sub) if plan_fn else build_plan(sub)
        except Exception as e:
            log.err("sub_heal.plan", e, sub.get("name"))
            plan = {
                "subscription_id": _int(sub.get("id"), 0),
                "name": str(sub.get("name") or sub.get("keyword") or ""),
                "category": str(sub.get("category") or ""),
                "media_type": str(sub.get("media_type") or "tv"),
                "season": _int(sub.get("season"), 0),
                "tmdb_id": _int(sub.get("tmdb_id"), 0),
                "scan_error": True,
                "issues": [{"code": "scan_error", "level": "error",
                            "title": "自愈检查失败", "detail": str(e)}],
                "actions": [], "counts": {}, "needs_attention": True, "ok": False,
            }
        items.append(plan)
    report = {
        "ok": True,
        "version": 1,
        "generated_at": _now(),
        "summary": summarize(items),
        "total": len(items),
        "items": items,
    }
    if save:
        save_report(report)
    return report


# ── 后台检查任务 ────────────────────────────────────────────────────────────
def _scan_running_locked():
    jid, t0 = _int(_SCAN_JOB.get("jid"), 0), float(_SCAN_JOB.get("started") or 0)
    if not jid:
        return False, 0
    if time.time() - t0 > 4 * 3600:
        return False, 0
    try:
        j = db.get_job(jid)
    except Exception:
        return False, 0
    if j and str(j.get("status") or "") == "running":
        return True, jid
    return False, 0


def scan_running():
    with _SCAN_JOB_LK:
        return _scan_running_locked()


def start_scan_job(sids=None, source="manual"):
    with _SCAN_JOB_LK:
        running, jid = _scan_running_locked()
        if running:
            return jid
        jid = db.add_job("self_heal", "订阅自愈", "running",
                         "订阅自愈检查中…" if source != "scheduled" else "定时自愈检查中…")
        _SCAN_JOB["jid"] = int(jid)
        _SCAN_JOB["started"] = time.time()
    try:
        save_state({"last_run": _now(), "last_job": int(jid)})
    except Exception:
        pass

    def _run():
        try:
            def _prog(msg):
                try:
                    db.update_job(jid, "running", msg)
                except Exception:
                    pass
            d = run_scan(sids=sids, progress=_prog)
            sm = d.get("summary") or {}
            msg = "自愈检查完成：%d 条订阅，待处理 %d（错集 %d / 重复 %d / 越界 %d / 缺集 %d）" % (
                sm.get("total", 0), sm.get("needs_attention", 0),
                sm.get("wrong_episode", 0), sm.get("duplicate_episode", 0),
                sm.get("out_of_range", 0), sm.get("missing_episode", 0))
            db.update_job(jid, "done", msg, {"summary": sm})
            save_state({"last_run": _now(), "last_job": int(jid)})
        except Exception as e:
            log.err("sub_heal.job", e)
            try:
                db.update_job(jid, "fail", "自愈检查失败：%s" % e)
            except Exception:
                pass
        finally:
            with _SCAN_JOB_LK:
                if _int(_SCAN_JOB.get("jid"), 0) == _int(jid, 0):
                    _SCAN_JOB["jid"] = 0
                    _SCAN_JOB["started"] = 0.0

    threading.Thread(target=_run, name="sub-heal", daemon=True).start()
    return jid


def _parse_ts(s):
    try:
        return time.mktime(time.strptime(str(s), "%Y-%m-%d %H:%M:%S"))
    except Exception:
        return 0.0


def maybe_run_scheduled(now=None):
    """调度器每 tick 调用：开启定期检查且到期时启动一次只读扫描。"""
    st = load_state()
    if not st.get("enabled"):
        return {"ran": False, "reason": "disabled"}
    now = time.time() if now is None else float(now)
    last = _parse_ts(st.get("last_run"))
    interval = max(1, _int(st.get("interval_hours"), 12)) * 3600
    if last and now - last < interval:
        return {"ran": False, "reason": "not_due"}
    running, jid = scan_running()
    if running:
        return {"ran": False, "reason": "running", "job": jid}
    jid = start_scan_job(source="scheduled")
    return {"ran": True, "job": jid}


# ── 执行修复 ────────────────────────────────────────────────────────────────
def _find_action(plan, typ):
    for a in (plan or {}).get("actions") or []:
        if a.get("type") == typ and a.get("executable"):
            return a
    return None


def _apply_dedup(plan, pan, recorder, errors):
    p = pan or pan123
    dups = plan.get("duplicates") or []
    if not dups:
        return 0
    by_parent = defaultdict(list)
    for d in dups:
        fid = str(d.get("file_id") or "")
        if fid:
            by_parent[str(d.get("parent_id") or "")].append(d)
    trashed = 0
    for parent, rows in by_parent.items():
        try:
            items = p._list_dir(parent) or []
        except Exception as e:
            errors.append("读取目录失败 %s：%s" % (parent, e))
            continue
        real = {str(it.get("FileId")): it for it in items}
        for d in rows:
            fid = str(d.get("file_id") or "")
            it = real.get(fid)
            if not it:
                errors.append("找不到重复文件：%s" % (d.get("name") or fid))
                continue
            if d.get("name") and str(it.get("FileName") or "") != str(d.get("name")):
                errors.append("文件已变化，请重新检查：%s" % d.get("name"))
                continue
            try:
                if not p.trash_item(it):
                    errors.append("回收重复文件失败：%s" % (d.get("name") or fid))
                    continue
                if callable(recorder):
                    recorder("trash_file", file_id=fid,
                             name=it.get("FileName") or d.get("name"),
                             parent=parent)
                trashed += 1
            except Exception as e:
                errors.append("回收重复文件异常 %s：%s" % (d.get("name") or fid, e))
    return trashed


def _default_supplement(sid):
    """通过调度器投递一次该订阅的运行（复用活跃占位与全局配额）。"""
    from services import scheduler
    ok = bool(scheduler._submit(int(sid)))
    return {"ok": ok, "started": ok,
            "reason": "" if ok else "订阅已在运行或运行队列已满"}


def apply_actions(sid, actions, confirm=False, plan_item=None, pan=None,
                  reorganize_fn=None, supplement_fn=None, strm_fn=None,
                  trigger_strm=True):
    """对一个订阅执行选中的修复动作；写操作必须 confirm=True。"""
    sid = _int(sid, 0)
    if not confirm:
        return {"ok": False, "subscription_id": sid, "error": "执行写操作必须 confirm=true",
                "results": []}
    if isinstance(actions, str):
        actions = [x.strip() for x in actions.split(",") if x.strip()]
    acts = []
    for a in actions or []:
        a = str(a or "").strip()
        if a and a not in acts:
            acts.append(a)
    bad = [a for a in acts if a not in _ALLOWED_ACTIONS]
    if bad:
        return {"ok": False, "subscription_id": sid,
                "error": "不支持的修复动作：%s" % ",".join(bad), "results": []}
    if not acts:
        return {"ok": False, "subscription_id": sid, "error": "actions 不能为空",
                "results": []}
    sub = db.get_pan_sub(sid)
    if not sub:
        return {"ok": False, "subscription_id": sid, "error": "订阅不存在", "results": []}
    plan = plan_item if isinstance(plan_item, dict) else None
    if plan is None:
        rep = load_report()
        for it in rep.get("items") or []:
            if _int(it.get("subscription_id"), 0) == sid:
                plan = it
                break
    if plan is None:
        try:
            plan = build_plan(sub, pan=pan)
        except Exception as e:
            return {"ok": False, "subscription_id": sid,
                    "error": "生成修复计划失败：%s" % e, "results": []}

    need_lock = any(a in ("rename", "dedup") for a in acts)
    locked = False
    manifest = None
    manifest_id = ""
    if need_lock:
        if not library_apply._APPLY_LOCK.acquire(blocking=False):
            return {"ok": False, "subscription_id": sid,
                    "error": "已有库整理任务在执行，请等待完成", "results": []}
        locked = True
    results = []
    all_errors = []
    try:
        if need_lock:
            manifest_id, manifest = library_apply.begin_manifest(
                "sub_heal", title="订阅自愈 · %s" % (sub.get("name") or sid),
                items=[{"id": sid, "folder_id": plan.get("folder_id"),
                        "name": plan.get("folder_name") or sub.get("name"),
                        "category": sub.get("category")}],
                extra={"subscription_id": sid, "actions": acts})

        def recorder(op, **kw):
            if manifest is not None:
                library_apply.record_op(manifest, op, **kw)

        ordered = [a for a in _ALLOWED_ACTIONS if a in acts]
        for typ in ordered:
            res = {"action": typ, "ok": True, "errors": []}
            try:
                if typ == "season_map":
                    act = _find_action(plan, "season_map") or {}
                    sm_raw = act.get("season_map") or (plan.get("season_suggestion") or {}).get("season_map") or ""
                    try:
                        sm = episode_numbering.normalize_season_map(sm_raw)
                    except ValueError as e:
                        res["ok"] = False
                        res["errors"].append(str(e))
                    else:
                        if not sm:
                            res["ok"] = False
                            res["errors"].append("没有可应用的季图建议")
                        else:
                            old_sm = str(sub.get("season_map") or "")
                            db.update_pan_sub(sid, season_map=sm)
                            sub = dict(sub)
                            sub["season_map"] = sm
                            res["season_map"] = sm
                            res["old_season_map"] = old_sm
                            recorder("season_map", old=old_sm, new=sm)
                elif typ == "dedup":
                    n = _apply_dedup(plan, pan, recorder, res["errors"])
                    res["trashed"] = n
                    if res["errors"]:
                        res["ok"] = False
                elif typ == "rename":
                    folder = str(plan.get("folder_name") or sub.get("name") or "")
                    if not folder:
                        res["ok"] = False
                        res["errors"].append("未找到库内剧集目录")
                    else:
                        fn = reorganize_fn or normalize.reorganize_show
                        r = fn(str(sub.get("category") or ""), folder,
                               year=normalize._year_of(folder) or None,
                               apply=True, recorder=recorder,
                               source_name=folder, sub=sub)
                        res["moved"] = len((r or {}).get("plans") or [])
                        res["msg"] = (r or {}).get("msg") or ""
                        if not (r or {}).get("ok"):
                            res["ok"] = False
                            res["errors"].append((r or {}).get("msg") or "整理失败")
                        elif trigger_strm:
                            try:
                                (strm_fn or _trigger_strm)(str(sub.get("category") or ""),
                                                           folder)
                                res["strm"] = "triggered"
                            except Exception as e:
                                res["errors"].append("STRM 触发失败：%s" % e)
                elif typ == "supplement":
                    if not (plan.get("missing") or []):
                        res["ok"] = False
                        res["errors"].append("没有缺集可补")
                    else:
                        sfn = supplement_fn or _default_supplement
                        sr = sfn(sid) or {}
                        res["supplement"] = sr
                        if not sr.get("ok", sr.get("started")):
                            res["ok"] = False
                            res["errors"].append(sr.get("reason") or "补集任务启动失败")
            except Exception as e:
                res["ok"] = False
                res["errors"].append(str(e))
            if res["errors"]:
                all_errors.extend(res["errors"])
            results.append(res)
        ok = all(r.get("ok") for r in results)
        if manifest is not None:
            library_apply.finish_manifest(manifest, ok=ok)
        return {"ok": ok, "subscription_id": sid,
                "name": str(sub.get("name") or ""),
                "manifest_id": manifest_id,
                "results": results, "errors": all_errors}
    finally:
        if locked:
            try:
                library_apply._APPLY_LOCK.release()
            except Exception:
                pass


def _trigger_strm(category, folder_name):
    from services import strm
    return strm.trigger(category, folder_name)


def apply_batch(items, confirm=False, pan=None, reorganize_fn=None,
                supplement_fn=None, strm_fn=None, trigger_strm=True):
    if not confirm:
        return {"ok": False, "error": "执行写操作必须 confirm=true", "results": []}
    if not isinstance(items, list) or not items:
        return {"ok": False, "error": "items 不能为空", "results": []}
    if len(items) > _MAX_BATCH:
        return {"ok": False, "error": "单批最多 %d 个订阅" % _MAX_BATCH, "results": []}
    out = []
    for it in items:
        if not isinstance(it, dict):
            out.append({"ok": False, "error": "items 元素格式无效", "results": []})
            continue
        sid = _int(it.get("subscription_id") or it.get("sid"), 0)
        acts = it.get("actions") or []
        if sid <= 0:
            out.append({"ok": False, "error": "缺少 subscription_id", "results": []})
            continue
        r = apply_actions(sid, acts, confirm=True, pan=pan,
                          reorganize_fn=reorganize_fn,
                          supplement_fn=supplement_fn, strm_fn=strm_fn,
                          trigger_strm=trigger_strm)
        out.append(r)
    return {"ok": all(r.get("ok") for r in out), "results": out}
