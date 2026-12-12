"""库级媒体审计：扫描 123 /EMBY，按 TMDB 生成可审批的整理计划。

设计原则：
- 只读扫描，不创建/改名/移动/删除任何 123 文件；
- 同名不同媒介（动画/真人）或不同年份/TMDB id 不是重复，标记为 parallel_versions；
- 只有 (media_type, tmdb_id) 完全相同才进入 duplicate 合并；
- TMDB 失败不阻塞其它条目，条目标记 unmatched，等待人工确认。
"""
import hashlib
import json
import os
import re
import tempfile
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed

from core import categories, config, db, log
from core.state import DATA_DIR, HERE, VIDEO_EXTS
from integrations import pan123
from services import normalize, tmdb

_DATA_DIR = DATA_DIR
AUDIT_FILE = os.path.join(_DATA_DIR, "library_audit.json")
OVERRIDE_FILE = os.path.join(_DATA_DIR, "library_overrides.json")
_CACHE = {"at": 0.0, "data": None}
_CACHE_TTL = 600
_DETAIL_CACHE = {}
_LOCK = threading.RLock()

_MOVIE_CATS = {"华语电影", "外语电影", "动画电影"}
_SKIP_CATS = {"演唱会"}


# ── 基础工具 ────────────────────────────────────────────────────────────────
def _atomic_json(path, obj):
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".lib.", suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=2, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        return True
    except Exception as e:
        try:
            os.unlink(tmp)
        except Exception:
            pass
        log.err("library.audit.write", e, path)
        return False


def _read_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, type(default)) else default
    except Exception:
        return default


def _norm(s):
    s = str(s or "").strip().lower()
    s = re.sub(r"[\s\.\-_·:：,，!！?？'\"“”‘’（）()\[\]【】]+", "", s)
    return s


def _strip_year(name):
    return re.sub(r"\s*[（(]\s*(?:19|20)\d{2}\s*[)）]\s*$", "", str(name or "")).strip()


def parse_dir_name(name):
    """从目录名提取 title/year；去掉年份、季、清晰度、字幕组方括号。"""
    raw = str(name or "").strip()
    year = normalize._year_of(raw) or ""
    s = re.sub(r"[\[【][^\]】]*[\]】]", " ", raw)
    s = re.sub(r"[（(]\s*(?:19|20)\d{2}\s*[)）]", " ", s)
    s = re.sub(r"(?i)\bS\d{1,2}\b", " ", s)
    s = re.sub(r"(?i)season\s*\d+", " ", s)
    s = re.sub(r"(?i)\b(?:2160p|1080p|720p|576p|480p|4k|web[- .]?dl|webrip|bluray|blu[- .]?ray|hdr10\+?|hdr|dovi|dolby|h\.?26[45]|x26[45]|hevc|avc|ddp?\d?(?:\.\d)?|aac|atmos|proper|repack)\b", " ", s)
    s = re.sub(r"[\._]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip(" -_")
    return {"title": s or _strip_year(raw) or raw, "year": year}


def _entry_id(category, folder_id):
    h = hashlib.sha1(("%s/%s" % (category, folder_id)).encode("utf-8")).hexdigest()
    return h[:16]


def _is_video(name):
    ext = str(name or "").rsplit(".", 1)[-1].lower() if "." in str(name or "") else ""
    return ext in VIDEO_EXTS


def _resolve_rel(rel, root_id=None):
    """只读解析相对 EMBY 的目录，不存在返回 ''，绝不创建。"""
    cur = str(root_id or config.g("EMBY_CID", "6543013"))
    for seg in [x for x in str(rel or "").split("/") if x]:
        hit = None
        for it in pan123._list_dir(cur) or []:
            if int(it.get("Type") or 0) == 1 and (it.get("FileName") or "") == seg:
                hit = it
                break
        if not hit:
            return ""
        cur = str(hit.get("FileId"))
    return cur


def _keep_rank(rec, season, episode):
    """同集多文件时，谁该留下：已经在季目录里、名字已经是标准式的优先。

    0 = 已在 Season N 目录且已是标准名，1 = 已在季目录，2 = 标准名但目录不对，3 = 都不满足。
    这样 奇迹人 S01E03（根目录旧名）会被 Season 1 里那份标准名取代，
    而不是反过来把整理好的那份删掉。
    """
    dir_name = str(rec.get("dir_name") or "")
    in_season = bool(re.match(r"(?i)^season\s*\d+$", dir_name.strip()))
    nm = str(rec.get("name") or "")
    std = (" - S%02dE%02d" % (int(season), int(episode))) in nm
    if in_season and std:
        return 0
    if in_season:
        return 1
    if std:
        return 2
    return 3


def _collect_files(folder_id, folder_name, depth=0, max_depth=2, _err=None):
    """递归收集视频文件。

    D2-P2-6：列举失败不再静默吞成「0 个文件」——把失败记录进 _err 标志位，
    调用方据此把该剧标成 scan_error（不产生写操作，但不会虚高 missing_episode）。
    """
    out = []
    try:
        items = pan123._list_dir(folder_id) or []
    except Exception as e:
        log.err("library.audit.list", e, folder_id)
        if _err is not None:
            _err.append(str(e))
        return out
    for it in items:
        if int(it.get("Type") or 0) == 1:
            if depth < max_depth:
                out.extend(_collect_files(str(it.get("FileId")), it.get("FileName") or "",
                                          depth + 1, max_depth, _err))
            continue
        name = it.get("FileName") or ""
        if not _is_video(name):
            continue
        out.append({
            "file_id": str(it.get("FileId") or ""),
            "parent_id": str(folder_id),
            "dir_name": folder_name,
            "name": name,
            "size": int(it.get("Size") or 0),
            "depth": depth,
        })
    return out


def _episode_of(file, hint, allow_ai=False):
    """返回 (season, episode, episode_end)。episode_end 仅多集连写 `S01E02-E03` 时非 None。

    allow_ai=True 且 AI_EPISODE_ACCEPT=1 时，规则解析不出集号的文件会再问一次本地模型
    （services/episode_ai）；默认 AI_EPISODE_ACCEPT=0，AI 结果只作为建议，不影响审计。
    """
    name = file.get("name") or ""
    explicit = bool(re.search(r"(?i)(?:^|[^a-z])S\d{1,2}(?:[^0-9]|$)", name)
                    or re.search(r"第\s*[一二三四五六七八九十\d]+\s*季", name))
    if explicit:
        season = normalize._parse_season(name)
    elif re.search(r"(?i)(?:^|[^a-z])S\d{1,2}(?:[^0-9]|$)", hint or "") or \
            re.search(r"第\s*[一二三四五六七八九十\d]+\s*季", hint or ""):
        season = normalize._parse_season(hint)
    else:
        season = 1
    rng = normalize._parse_episode_range(name)
    ep = rng[0] if rng else normalize._parse_episode(name)
    ep_end = rng[1] if rng else None
    if ep is None and allow_ai:
        try:
            from services import episode_ai
            if episode_ai.accepted() and episode_ai.enabled():
                got = episode_ai.parse(name, show=str(hint or ""))
                if got and got.get("episode"):
                    # 模型无法区分「特别篇」和「不知道」，season=0 时沿用规则推断的季号
                    gs = got.get("season")
                    return (int(gs) if gs else (int(season) if season is not None else 1),
                            got.get("episode"), got.get("episode_end"))
        except Exception:
            pass
    return (int(season) if season is not None else 1), ep, ep_end


def scan_category(category, resolve_fn=None):
    """扫描一个分类的一级条目。返回条目列表（尚未 TMDB 匹配）。"""
    cat = str(category or "").strip("/")
    if cat in _SKIP_CATS:
        return []
    rel = categories.rel(cat)
    root = (resolve_fn or _resolve_rel)(rel)
    if not root:
        return []
    out = []
    try:
        items = pan123._list_dir(root) or []
    except Exception as e:
        log.err("library.audit.cat", e, cat)
        return []
    kind = "movie" if cat in _MOVIE_CATS else "tv"
    dirs = []
    for it in items:
        if int(it.get("Type") or 0) != 1:
            continue
        name = it.get("FileName") or ""
        if not name or name.startswith((".", "@", "#")):
            continue
        dirs.append((str(it.get("FileId") or ""), name))

    def _one(pair):
        fid, name = pair
        _scan_err = []
        files = _collect_files(fid, name, _err=_scan_err)
        scan_error = bool(_scan_err)
        eps, unparsed = [], []
        for f in files:
            season, ep, ep_end = _episode_of(f, f.get("dir_name") or "", allow_ai=True)
            if ep is None:
                unparsed.append({"file_id": f["file_id"], "name": f["name"], "size": f["size"]})
                continue
            rec = dict(f)
            rec["season"] = season
            rec["episode"] = int(ep)
            rec["episode_end"] = ep_end
            rec["quality"] = normalize._infer_quality(f["name"], f["size"])
            eps.append(rec)
        # 同 (季, 集) 多文件：size 完全相同 = 纯副本（可去重），size 不同 = 真多版本（保留）。
        # 保留者与 normalize.assign_target_names 的 rank 0 保持一致：size 降序 → name 升序。
        by_key = defaultdict(list)
        for rec in eps:
            by_key[(rec["season"], rec["episode"])].append(rec)
        dup_same, dup_diff = [], []
        for key, lst in by_key.items():
            if len(lst) < 2:
                continue
            sizes = {int(x.get("size") or 0) for x in lst}
            season, ep = key
            lst.sort(key=lambda x: (-int(x.get("size") or 0),
                                    _keep_rank(x, season, ep),
                                    str(x.get("name") or "")))
            if len(sizes) == 1 and 0 not in sizes:
                dup_same.extend(lst[1:])
            else:
                dup_diff.extend(lst[1:])
        # episode_set：多集连写按区间展开，否则 S01E02-E03 只算 1 集会误报缺集
        pair_set = set()
        for rec in eps:
            pair_set.add((rec["season"], rec["episode"]))
            if rec.get("episode_end"):
                try:
                    for ep2 in range(rec["episode"] + 1, int(rec["episode_end"]) + 1):
                        pair_set.add((rec["season"], ep2))
                except Exception:
                    pass
        p = parse_dir_name(name)
        return {
            "id": _entry_id(cat, fid),
            "category": cat,
            "folder_id": fid,
            "current_name": name,
            "kind": kind,
            "title_hint": p["title"],
            "year_hint": p["year"],
            "files": files,
            "episodes": eps,
            "unparsed": unparsed,
            "duplicate_episodes": dup_same + dup_diff,
            "duplicate_same": dup_same,
            "duplicate_diff": dup_diff,
            "flat_files": sum(1 for f in files if f.get("parent_id") == fid),
            "seasons": sorted({e["season"] for e in eps}),
            "episode_set": sorted(pair_set),
            "total_files": len(files),
            "scan_error": scan_error,
        }

    if not dirs:
        return out
    # 123 列表是网络瓶颈：4 路并发（pan123._req 内部另有全局 4 并发闸门）
    got = [None] * len(dirs)
    with ThreadPoolExecutor(max_workers=4, thread_name_prefix="libscan") as ex:
        futs = {ex.submit(_one, pair): i for i, pair in enumerate(dirs)}
        for fut in as_completed(futs):
            i = futs[fut]
            try:
                got[i] = fut.result()
            except Exception as e:
                log.err("library.audit.entry", e, dirs[i][1])
    out.extend(x for x in got if x)
    return out


# ── TMDB 匹配 ───────────────────────────────────────────────────────────────
def score_candidate(entry, cand):
    title = _norm(entry.get("title_hint"))
    ct = _norm(cand.get("title"))
    co = _norm(cand.get("original_title"))
    score = 0
    if title and title == ct:
        score += 50
    elif title and title == co:
        score += 45
    elif title and (ct.startswith(title) or co.startswith(title)):
        score += 25
    elif title and (title in ct or title in co):
        score += 10
    year = str(entry.get("year_hint") or "")
    cy = str(cand.get("year") or "")
    if year and cy:
        if year == cy:
            score += 30
        else:
            try:
                if abs(int(year) - int(cy)) == 1:
                    score += 10
            except Exception:
                pass
    want = "movie" if entry.get("kind") == "movie" else "tv"
    if cand.get("media_type") == want:
        score += 20
    try:
        score += min(10, int(float(cand.get("vote_average") or 0)))
    except Exception:
        pass
    return score


def _detail(media_type, tmdb_id, title):
    key = (str(media_type), int(tmdb_id or 0))
    if key in _DETAIL_CACHE:
        return _DETAIL_CACHE[key]
    try:
        d = tmdb.details(title, media_type=media_type, tmdb_id=int(tmdb_id or 0)) or {}
    except Exception as e:
        log.err("library.audit.details", e, "%s/%s" % key)
        d = {}
    _DETAIL_CACHE[key] = d
    return d


def match_entry(entry, search_fn=None, details_fn=None, overrides=None):
    """为单个条目匹配 TMDB。返回 (match_dict, candidates)。"""
    ov = (overrides or {}).get(entry.get("id")) or {}
    if ov.get("tmdb_id"):
        mt = ov.get("media_type") or ("movie" if entry.get("kind") == "movie" else "tv")
        d = (details_fn or _detail)(mt, int(ov["tmdb_id"]), ov.get("title") or entry["title_hint"])
        if d:
            return _match_from_detail(entry, d, 100, "override"), []
        return {"status": "unmatched", "reason": "override 详情不可用"}, []
    search = search_fn or tmdb.search_candidates
    try:
        rows = search(entry.get("title_hint") or "", 12) or []
    except Exception as e:
        log.err("library.audit.search", e, entry.get("title_hint"))
        rows = []
    if not rows:
        return {"status": "unmatched", "reason": "TMDB 无候选"}, []
    scored = sorted(((score_candidate(entry, r), r) for r in rows),
                    key=lambda x: (-x[0], -int(x[1].get("id") or 0)))
    best_score, best = scored[0]
    if best_score >= 80:
        mt = best.get("media_type") or ("movie" if entry.get("kind") == "movie" else "tv")
        d = (details_fn or _detail)(mt, int(best.get("id") or 0), best.get("title") or entry["title_hint"])
        if d:
            return _match_from_detail(entry, d, best_score, "auto"), rows[:5]
        return {"status": "ambiguous", "reason": "候选详情不可用", "score": best_score,
                "candidates": rows[:5]}, rows[:5]
    status = "ambiguous" if best_score >= 50 else "unmatched"
    return {"status": status, "reason": "需人工确认", "score": best_score,
            "candidates": rows[:5]}, rows[:5]


def _category_from_detail(d):
    """按 TMDB detail 的 genres/original_language/origin_country 直接判分类，避免二次搜索。"""
    mt = str(d.get("media_type") or "tv").lower()
    genres = [str(g) for g in (d.get("genres") or [])]
    anim = any(("动画" in g) or ("anim" in g.lower()) for g in genres)
    lang = str(d.get("original_language") or "").lower()
    oc = [str(x).upper() for x in (d.get("origin_country") or [])]
    cn = ("CN", "HK", "TW")
    if mt == "movie":
        if anim:
            return "动画电影"
        if lang in ("zh", "cn") or any(c in cn for c in oc):
            return "华语电影"
        return "外语电影"
    if anim:
        if lang == "ja" or "JP" in oc or "日本" in oc:
            return "日番"
        if lang in ("zh", "cn") or any(c in cn for c in oc):
            return "国漫"
        return "欧美剧"
    if lang in ("ja", "ko") or any(c in ("JP", "KR") for c in oc):
        return "日韩剧"
    if lang in ("zh", "cn") or any(c in cn for c in oc):
        return "国产剧"
    return "欧美剧"


def _match_from_detail(entry, d, score, how):
    mt = d.get("media_type") or ("movie" if entry.get("kind") == "movie" else "tv")
    title = d.get("title") or entry.get("title_hint") or ""
    year = str(d.get("year") or entry.get("year_hint") or "")
    target_name = ("%s (%s)" % (title, year)) if year else title
    target_cat = _category_from_detail(d)
    return {
        "status": "matched",
        "how": how,
        "score": score,
        "tmdb_id": int(d.get("id") or 0),
        "media_type": mt,
        "title": title,
        "year": year,
        "target_name": target_name,
        "target_category": target_cat or entry.get("category") or "",
        "number_of_seasons": int(d.get("number_of_seasons") or 0),
        "number_of_episodes": int(d.get("number_of_episodes") or 0),
        "seasons": d.get("seasons") or [],
        "genres": d.get("genres") or [],
        "original_language": d.get("original_language") or "",
    }


# ── 合规/动作 ───────────────────────────────────────────────────────────────
def _expected_pairs(match):
    out = []
    for s in match.get("seasons") or []:
        try:
            sn = int(s.get("season_number") or 0)
            n = int(s.get("episode_count") or 0)
        except Exception:
            continue
        # D2-P2-8：特别篇（season 0 / S00）也要进 expected，否则库内已有的 S00Exx
        # 会被算成 extra_episode 产生噪声。仅跳过负季号。
        if sn < 0:
            continue
        out.extend((sn, ep) for ep in range(1, n + 1))
    return out


def _file_target_name(match, e):
    """单个文件的目标名；与批量分配共用 normalize.assign_target_names，保证审计与执行一致。

    season 0 是合法季号（特别篇/OVA），assign_target_names 内部按 None 判定，不会吞成 1。
    """
    got = normalize.assign_target_names(match.get("target_name") or "",
                                        match.get("year") or None, [dict(e)])
    return got.get(str(e.get("file_id"))) or ""


def evaluate_entry(entry, match):
    """在匹配结果上生成 issues/actions/completion。"""
    issues = []
    actions = []
    if match.get("status") != "matched":
        issues.append("unmatched" if match.get("status") == "unmatched" else "ambiguous")
        actions.append({"id": "manual_review", "type": "manual_review", "label": "人工确认 TMDB"})
        return {"issues": issues, "actions": actions, "completion": {}}
    mt = match.get("media_type") or "tv"
    cur = entry.get("current_name") or ""
    if not entry.get("year_hint"):
        issues.append("no_year")
    if match.get("target_name") and match["target_name"] != cur:
        issues.append("name_mismatch")
        actions.append({"id": "rename_folder", "type": "rename_folder",
                        "label": "目录改名：%s" % match["target_name"]})
    if match.get("target_category") and match["target_category"] != entry.get("category"):
        issues.append("wrong_category")
        actions.append({"id": "move_folder", "type": "move_folder",
                        "label": "移动分类：%s" % match["target_category"]})
    if entry.get("flat_files"):
        issues.append("flat_files")
    is_movie = (entry.get("kind") == "movie") or mt == "movie"
    # 重复集分两类：size 完全相同 = 纯副本（可安全去重），size 不同 = 真多版本（保留为并行版本）。
    dup_same = entry.get("duplicate_same")
    dup_diff = entry.get("duplicate_diff")
    if dup_same is None and dup_diff is None:
        # 旧快照 / 测试构造的条目只有 duplicate_episodes：保守当成多版本，不自动去重
        dup_all = entry.get("duplicate_episodes") or []
        dup_same, dup_diff = [], list(dup_all)
    if dup_same:
        issues.append("duplicate_episode")
        actions.append({"id": "dedup_files", "type": "dedup_files",
                        "label": "删除同尺寸重复文件（%d 个）" % len(dup_same),
                        "file_ids": [x.get("file_id") for x in dup_same]})
    if dup_diff:
        issues.append("parallel_versions")
    # 电影条目本来就没有集号，解析不出集号不算问题（否则 346 部电影全部误报）
    if entry.get("unparsed") and not is_movie:
        issues.append("unparsed_file")
    expected = _expected_pairs(match) if mt == "tv" else []
    actual = [tuple(x) for x in (entry.get("episode_set") or [])
              if isinstance(x, (list, tuple)) and len(x) >= 2]
    # D2-P2-6：目录列举失败时盘点不可信——标 scan_error，且不据此判缺集/多余集，
    # 避免把「扫不到」误报成 missing_episode（也不产生任何写操作）。
    if entry.get("scan_error"):
        issues.append("scan_error")
        return {"issues": issues, "actions": actions, "completion": {}}
    layout = ""
    if mt == "tv" and expected:
        if match.get("number_of_seasons") and len(entry.get("seasons") or []) and \
                int(match["number_of_seasons"]) != len(entry.get("seasons") or []) and \
                len(expected) == len(actual):
            layout = "season_layout_mismatch"
            issues.append(layout)
    exp_set = set(expected)
    act_set = set(actual)
    missing = sorted(exp_set - act_set) if expected and not layout else []
    extra = sorted(act_set - exp_set) if expected else []
    if missing:
        issues.append("missing_episode")
    if extra:
        issues.append("extra_episode")
    # 文件级目标名对比：与执行侧共用 assign_target_names（同集多版本会拿到 (v2) 后缀），
    # 待去重的同尺寸副本不参与命名比对——它们会先被 dedup_files 回收。
    dedup_ids = {str(x.get("file_id")) for x in (dup_same or [])}
    items = [dict(e) for e in (entry.get("episodes") or [])
             if str(e.get("file_id")) not in dedup_ids]
    targets = normalize.assign_target_names(match.get("target_name") or "",
                                            match.get("year") or None, items) if items else {}
    bad_names = []
    for e in items:
        want = targets.get(str(e.get("file_id"))) or ""
        if want and want != e.get("name"):
            bad_names.append({"file_id": e.get("file_id"), "old": e.get("name"), "new": want})
    if bad_names:
        issues.append("file_name_mismatch")
    if entry.get("flat_files") or bad_names:
        actions.append({"id": "reorganize_files", "type": "reorganize_files",
                        "label": "整理季目录/文件名（%d 个文件）" % len(bad_names or entry.get("files") or [])})
    if layout:
        actions.append({"id": "manual_review_layout", "type": "manual_review",
                        "label": "TMDB 单季/库内多季结构不一致，需人工确认"})
    if entry.get("unparsed") and not is_movie:
        actions.append({"id": "manual_review_files", "type": "manual_review",
                        "label": "存在未识别文件，需人工确认"})
    return {
        "issues": sorted(set(issues)),
        "actions": actions,
        "completion": {
            "expected": len(expected) if expected else (1 if mt == "movie" else 0),
            "existing": len(actual) if mt == "tv" else (1 if entry.get("total_files") else 0),
            "missing": len(missing),
            "extra": len(extra),
            "missing_episodes": ["S%02dE%02d" % x for x in missing[:30]],
            "layout": layout,
        },
    }


# ── 汇总 ────────────────────────────────────────────────────────────────────
def _mark_duplicates(entries):
    by_key = defaultdict(list)
    by_title = defaultdict(list)
    for e in entries:
        m = e.get("match") or {}
        if m.get("status") != "matched":
            continue
        by_key[(m.get("media_type"), int(m.get("tmdb_id") or 0))].append(e)
        by_title[_norm(m.get("title") or e.get("title_hint"))].append(e)
    for key, group in by_key.items():
        if len(group) < 2:
            continue
        cats = {str(e.get("category") or "") for e in group}
        if len(cats) > 1:
            # 同名动画/真人或同一 TMDB 条目被放在不同分类：保留为并行版本，
            # 绝不自动合并/移动；例如《苍兰诀》动画版与真人版、《阴阳师》国漫/日番。
            for e in group:
                e.setdefault("issues", []).append("parallel_versions")
                e["issues"] = [x for x in e["issues"] if x != "wrong_category"]
                e["actions"] = [a for a in (e.get("actions") or [])
                                if a.get("type") != "move_folder"]
            continue
        # 规范目录（canonical）优先取「目录名 == TMDB target_name」的那一个：
        # 合并后最终目录名就是 target_name，若规范目录本身不叫这个名字，
        # 改名时会和已存在的同名目录冲突（123 只能自动加后缀），目录就永远收不干净。
        def _canon_key(x):
            m = x.get("match") or {}
            exact = 1 if (x.get("current_name") or "") == (m.get("target_name") or "") else 0
            return (-exact,
                    -len(x.get("episode_set") or []),
                    -sum(int(f.get("size") or 0) for f in x.get("files") or []),
                    x.get("current_name") or "")
        group.sort(key=_canon_key)
        canonical = group[0]
        canonical["canonical"] = True
        for e in group:
            e.setdefault("issues", []).append("duplicate_folder")
            if e is not canonical:
                e.setdefault("actions", []).append({
                    "id": "merge_folder", "type": "merge_folder",
                    "label": "合并到 %s" % canonical.get("current_name"),
                    "merge_into": canonical.get("folder_id"),
                })
    for title, group in by_title.items():
        if len(group) < 2:
            continue
        types = {g["match"].get("media_type") for g in group}
        ids = {int(g["match"].get("tmdb_id") or 0) for g in group}
        years = {str(g["match"].get("year") or "") for g in group}
        if len(types) > 1:
            for e in group:
                e.setdefault("issues", []).append("parallel_versions")
        elif len(ids) > 1 or len(years) > 1:
            for e in group:
                e.setdefault("issues", []).append("different_versions")


def _summary(entries):
    s = {"total": len(entries), "tv": 0, "movie": 0, "matched": 0, "ambiguous": 0,
         "unmatched": 0, "duplicates": 0, "parallel_versions": 0, "noncompliant": 0,
         "missing_episode": 0, "wrong_category": 0, "no_year": 0, "scan_error": 0}
    for e in entries:
        if e.get("kind") == "movie":
            s["movie"] += 1
        else:
            s["tv"] += 1
        st = (e.get("match") or {}).get("status") or "unmatched"
        if st in s:
            s[st] += 1
        issues = set(e.get("issues") or [])
        if "duplicate_folder" in issues and not e.get("canonical"):
            s["duplicates"] += 1
        if "parallel_versions" in issues:
            s["parallel_versions"] += 1
        if issues - {"parallel_versions", "different_versions"}:
            s["noncompliant"] += 1
        if "missing_episode" in issues:
            s["missing_episode"] += 1
        if "wrong_category" in issues:
            s["wrong_category"] += 1
        if "no_year" in issues:
            s["no_year"] += 1
        if "scan_error" in issues:
            s["scan_error"] += 1
    return s


def load_audit():
    d = _read_json(AUDIT_FILE, {})
    return d if isinstance(d, dict) and d.get("items") is not None else {}


def save_audit(d):
    """保存外部导入/离线计算的审计结果。"""
    if not isinstance(d, dict) or not isinstance(d.get("items"), list):
        return False
    d = dict(d)
    d.setdefault("ok", True)
    d.setdefault("version", 1)
    d["generated_at"] = d.get("generated_at") or time.strftime("%Y-%m-%d %H:%M:%S")
    if not _atomic_json(AUDIT_FILE, d):
        return False
    with _LOCK:
        _CACHE = {"at": time.time(), "data": d}
    return True


def recheck_audit():
    """不重新扫描 123，仅按当前规则重算 issues/actions/重复标记（用于规则修正后刷新）。"""
    d = load_audit()
    items = d.get("items") or []
    if not items:
        return {"ok": False, "error": "没有可复用的审计结果，请先扫描"}
    for e in items:
        e.pop("canonical", None)
        match = e.get("match") or {"status": "unmatched", "reason": "未匹配"}
        ev = evaluate_entry(e, match)
        e["issues"] = ev["issues"]
        e["actions"] = ev["actions"]
        e["completion"] = ev["completion"]
    _mark_duplicates(items)
    d["summary"] = _summary(items)
    d["generated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    if _atomic_json(AUDIT_FILE, d):
        with _LOCK:
            _CACHE = {"at": time.time(), "data": d}
    return {"ok": True, "summary": d["summary"], "total": len(items)}


def audit_library(category=None, refresh=False, limit=0, offset=0, scan_fn=None,
                  search_fn=None, details_fn=None, save=True, overrides=None, progress=None):
    """执行只读审计。scan_fn(category)->entries 用于测试/离线注入。"""
    global _CACHE
    with _LOCK:
        if not refresh and not scan_fn and _CACHE.get("data"):
            return _CACHE["data"]
        if not refresh and not scan_fn:
            cached = load_audit()
            if cached:
                _CACHE = {"at": time.time(), "data": cached}
                return cached
    ov = overrides if isinstance(overrides, dict) else _read_json(OVERRIDE_FILE, {})
    cats = [category] if category else [c for c in categories.CATEGORIES if c not in _SKIP_CATS]
    entries = []
    for ci, cat in enumerate(cats):
        if progress:
            try:
                progress("扫描 %s（%d/%d）…" % (cat, ci + 1, len(cats)))
            except Exception:
                pass
        try:
            got = scan_fn(cat) if scan_fn else scan_category(cat)
        except Exception as e:
            log.err("library.audit.scan", e, cat)
            got = []
        entries.extend(got or [])
        if progress:
            try:
                progress("扫描 %s 完成：%d 条，累计 %d 条" % (cat, len(got or []), len(entries)))
            except Exception:
                pass
    def _match_one(e):
        match, cands = match_entry(e, search_fn=search_fn, details_fn=details_fn, overrides=ov)
        ev = evaluate_entry(e, match)
        return match, cands, ev

    if entries:
        done = [0]
        with ThreadPoolExecutor(max_workers=4, thread_name_prefix="libmatch") as ex:
            futs = {ex.submit(_match_one, e): i for i, e in enumerate(entries)}
            for fut in as_completed(futs):
                i = futs[fut]
                e = entries[i]
                try:
                    match, cands, ev = fut.result()
                except Exception as exc:
                    log.err("library.audit.match", exc, e.get("current_name"))
                    match, cands = {"status": "unmatched", "reason": "匹配异常"}, []
                    ev = evaluate_entry(e, match)
                e["match"] = match
                e["candidates"] = cands
                e["issues"] = ev["issues"]
                e["actions"] = ev["actions"]
                e["completion"] = ev["completion"]
                done[0] += 1
                if progress and (done[0] % 10 == 0 or done[0] == len(entries)):
                    try:
                        progress("匹配 TMDB %d/%d：%s" % (done[0], len(entries),
                                                         e.get("current_name") or ""))
                    except Exception:
                        pass
    _mark_duplicates(entries)
    total = len(entries)
    off = max(0, int(offset or 0))
    lim = max(0, int(limit or 0))
    page = entries[off:off + lim] if lim else entries[off:]
    # R5C-04：limit/offset 只用于本次返回的分页；落盘/缓存始终保存完整 entries。
    # 旧实现把分页后的 items 写进 library_audit.json，而 summary/total 仍是全量，
    # 之后所有 GET 都只能看到这一页且无法翻页（事实性丢失，只能重扫恢复）。
    full = {
        "ok": True,
        "version": 1,
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "category": category or "",
        "summary": _summary(entries),
        "total": total,
        "items": entries,
    }
    data = dict(full, page_count=len(page), offset=off, limit=lim, items=page)
    if save and not scan_fn:
        _atomic_json(AUDIT_FILE, full)
        with _LOCK:
            _CACHE = {"at": time.time(), "data": full}
    return data


def set_override(item_id, tmdb_id, media_type="tv", title=""):
    ov = _read_json(OVERRIDE_FILE, {})
    ov[str(item_id)] = {"tmdb_id": int(tmdb_id or 0), "media_type": media_type or "tv",
                        "title": title or ""}
    return _atomic_json(OVERRIDE_FILE, ov)


# ── 后台任务 ────────────────────────────────────────────────────────────────
_AUDIT_JOB = {"jid": 0, "started": 0.0}
_AUDIT_JOB_LK = threading.Lock()


def _audit_running_locked():
    """调用方须持有 _AUDIT_JOB_LK；逻辑与 audit_running 相同。"""
    jid, t0 = int(_AUDIT_JOB.get("jid") or 0), float(_AUDIT_JOB.get("started") or 0)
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


def audit_running():
    """是否有审计任务在跑；返回 (bool, job_id)。超时（>4h）视为僵死不再阻塞。"""
    with _AUDIT_JOB_LK:
        return _audit_running_locked()


def start_audit_job(category="", refresh=True, limit=0, offset=0):
    """启动一次全量审计。

    同一时刻只允许一个审计任务：审计要逐分类列 123 目录 + 查 TMDB，持续数分钟；
    此前每打开一次媒体库页（`data/library_audit.json` 为空时）都会再起一个，
    线上曾出现 2748/2749 两个任务并发扫同一批目录，既慢又浪费上游配额。
    """
    # R5C-05：判定「没有在跑」→ 建 job → 登记必须同一临界区。旧实现先 audit_running()
    # 再 add_job，两个并发请求都看到「未在跑」→ 同时起两个全量审计（线上曾 2748/2749）。
    with _AUDIT_JOB_LK:
        running, jid = _audit_running_locked()
        if running:
            return jid
        jid = db.add_job("library_audit", category or "全库", "running", "媒体库审计中…")
        _AUDIT_JOB["jid"] = int(jid)
        _AUDIT_JOB["started"] = time.time()
    def _run():
        try:
            def _prog(msg):
                try:
                    db.update_job(jid, "running", msg)
                except Exception:
                    pass
            d = audit_library(category=category or None, refresh=refresh, limit=limit,
                              offset=offset, progress=_prog)
            msg = "审计完成：%d 条，匹配 %d，待确认 %d，未匹配 %d" % (
                d.get("summary", {}).get("total", 0), d.get("summary", {}).get("matched", 0),
                d.get("summary", {}).get("ambiguous", 0), d.get("summary", {}).get("unmatched", 0))
            db.update_job(jid, "done", msg, {"summary": d.get("summary")})
        except Exception as e:
            log.err("library.audit.job", e)
            db.update_job(jid, "fail", "审计失败：%s" % e)
        finally:
            with _AUDIT_JOB_LK:
                if int(_AUDIT_JOB.get("jid") or 0) == int(jid):
                    _AUDIT_JOB["jid"] = 0
                    _AUDIT_JOB["started"] = 0.0
    threading.Thread(target=_run, name="library-audit", daemon=True).start()
    return jid
