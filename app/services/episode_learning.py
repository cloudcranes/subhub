"""人工集号纠偏学习（v2.42.0）。

用户在「媒体库重命名」或「人工复核」中把错误集号改成正确集号后，把
(source season, source episode) -> (target season, target episode) 记入
`episode_correction` 表；后续磁力/网盘规划同名剧时由
`services.episode_numbering.Resolver` 优先采用已学到的映射。

v2.43.0 起记录可停用/删除；`infer_season_map()` 从绝对集号纠偏反推
前季累计集数，生成可核对后应用的 season_map 建议。
"""
import re

from services import episode_numbering as numbering


def _base_show(s):
    s = re.sub(r"\s*[（(]\s*(?:19|20)\d{2}\s*[)）]\s*$", "", str(s or "")).strip()
    return s


def _norm_show(s):
    return numbering.show_norm(_base_show(s))


def find_sub_by_show(show, category=None):
    """按剧名在订阅中查找最匹配的一条（供学习纠偏归属 tmdb_id/剧名）。"""
    target = _norm_show(show)
    if not target:
        return {}
    try:
        from core import db
        subs = db.list_pan_subs()
    except Exception:
        return {}
    cat = str(category or "").strip().strip("/")
    best = None
    for s in subs:
        if cat:
            sc = str(s.get("category") or "").strip().strip("/")
            if sc and sc != cat:
                continue
        for n in (s.get("name"), s.get("keyword")):
            k = _norm_show(n)
            if not k:
                continue
            if k == target or (len(k) >= 2 and (target.startswith(k) or k.startswith(target))):
                score = (1 if k == target else 0, len(k))
                if best is None or score > best[0]:
                    best = (score, s)
    return best[1] if best else {}


def find_sub_by_path(path):
    """从云盘路径（如 /123云盘/EMBY/tv/剧名 (2025)/Season 1/...）反查订阅。"""
    segs = [x for x in str(path or "").replace("\\", "/").split("/") if x]
    best = None
    for seg in segs:
        if re.match(r"(?i)^season\s*\d+$", seg) or seg.startswith("EMBY") or seg.startswith("123"):
            continue
        sub = find_sub_by_show(seg)
        if sub:
            score = len(_norm_show(seg))
            if best is None or score > best[0]:
                best = (score, sub)
    return best[1] if best else {}


def show_from_path(path):
    """路径兜底取剧名：优先订阅匹配，否则取 EMBY/<分类>/<剧名> 结构。"""
    sub = find_sub_by_path(path)
    if sub:
        return str(sub.get("name") or sub.get("keyword") or ""), int(sub.get("tmdb_id") or 0)
    segs = [x for x in str(path or "").replace("\\", "/").split("/") if x]
    for i, seg in enumerate(segs):
        if seg.upper() == "EMBY":
            if len(segs) > i + 2:
                return _base_show(segs[i + 2]), 0
            break
    # 兜底：取文件名之前一级目录
    if len(segs) >= 2:
        return _base_show(segs[-2]), 0
    return "", 0


def record_correction(show="", tmdb_id=0, season=0, from_episode=0,
                      to_season=0, to_episode=0, source="", show_name=""):
    """写入一条纠偏（同名+同季+同源集号幂等 upsert）。返回是否成功写入。"""
    try:
        season = int(season or 0)
        from_ep = int(from_episode or 0)
        to_s = int(to_season or 0)
        to_ep = int(to_episode or 0)
        tid = int(tmdb_id or 0)
    except Exception:
        return False
    if season < 0 or from_ep <= 0 or to_ep <= 0:
        return False
    if to_s <= 0:
        to_s = season
    if s_same_target(season, from_ep, to_s, to_ep):
        return False
    keys = numbering.show_keys(None, title=show, tmdb_id=tid)
    if not keys:
        return False
    # 只存最强的一个键：有 tmdb_id 用 tmdb，否则剧名归一化；查询端按全部键 IN 匹配。
    show_key = keys[0]
    disp = show_name or show or ("tmdb:%d" % tid if tid else "")
    try:
        from core import db
        db.add_episode_correction(
            show_key=show_key, show_name=str(disp or ""),
            season=season, from_episode=from_ep,
            to_season=to_s, to_episode=to_ep,
            source=str(source or ""))
        return True
    except Exception:
        return False


def s_same_target(s1, e1, s2, e2):
    return int(s1 or 0) == int(s2 or 0) and int(e1 or 0) == int(e2 or 0)


def _int(v, default=0):
    try:
        return int(v)
    except Exception:
        return default


def _rule_label(r):
    """一条纠偏的可读标签，如 S02E181→S02E11。"""
    return "S%02dE%d→S%02dE%d" % (
        _int(r.get("season"), 0), _int(r.get("from_episode"), 0),
        _int(r.get("to_season"), 0), _int(r.get("to_episode"), 0))


def _offset_candidates(rules):
    """按目标季聚合「绝对集号减季内集号」的偏移证据。

    只把 to_season>=2 的记录视为可反推前季集数的证据；同目标季出现
    势均力敌的不同偏移时拒绝猜测，避免把一次普通改号误当成整季偏移。
    """
    groups = {}
    for r in rules or []:
        try:
            ts = _int(r.get("to_season"), 0)
            fe = _int(r.get("from_episode"), 0)
            te = _int(r.get("to_episode"), 0)
        except Exception:
            continue
        if ts < 2 or fe <= 0 or te <= 0:
            continue
        off = fe - te
        if off < 2:
            continue
        g = groups.setdefault((ts, off), {
            "target": ts, "offset": off, "eps": set(), "rules": []})
        g["eps"].add((_int(r.get("season"), 0), fe))
        g["rules"].append(r)
    by_target = {}
    for g in groups.values():
        support = len(g["eps"])
        hits = sum(max(1, _int(r.get("hits"), 1)) for r in g["rules"])
        start = any(_int(r.get("to_episode"), 0) <= 2 for r in g["rules"])
        if not (support >= 2 or hits >= 2 or start or g["offset"] >= 10):
            continue
        by_target.setdefault(g["target"], []).append({
            "target": g["target"], "offset": g["offset"],
            "support": support, "hits": hits, "start": start,
            "rules": g["rules"],
        })
    out = {}
    for ts, cands in by_target.items():
        cands.sort(key=lambda x: (-x["support"], -x["hits"], -x["offset"]))
        top = cands[0]
        if len(cands) > 1:
            second = cands[1]
            if (second["support"], second["hits"]) >= (top["support"], top["hits"]):
                continue
        out[ts] = top
    return out


def infer_season_map(rules, target_season=0, base_counts=None, base_source=""):
    """从纠偏记录反推某个订阅季的 season_map。

    纠偏 (from_episode → to_episode) 若来自全剧绝对集号，则
    `from_episode - to_episode` 就是目标季之前的累计集数。对 S02 可直接得到
    S01 集数；对 S03 需要同时存在 S02/S03 的偏移证据，才能拆出 S01/S02。
    当前季集数优先沿用现有 season_map/TMDB；都没有时按已观察到的最大目标集号
    兜底，并在结果里标注 `current_source="observed"`，提示用户核对后再应用。
    """
    target = _int(target_season, 0)
    if target < 2:
        return None
    tops = _offset_candidates(rules)
    counts = {}
    details = []
    frontier = 0
    for ts in range(2, target + 1):
        cand = tops.get(ts)
        if not cand:
            return None
        count = cand["offset"] - frontier
        if count <= 0:
            return None
        counts[ts - 1] = count
        details.append({"season": ts - 1, "count": count,
                        "support": cand["support"], "hits": cand["hits"]})
        frontier = cand["offset"]
    base = {}
    try:
        base = numbering.parse_season_counts(base_counts or {})
    except Exception:
        base = {}
    cur = _int(base.get(target), 0)
    cur_src = ""
    if cur > 0:
        cur_src = str(base_source or "现有季图/TMDB")
    else:
        vals = [_int(r.get("to_episode"), 0) for r in (rules or [])
                if _int(r.get("to_season"), 0) == target]
        cur = max(vals or [0])
        if cur <= 0:
            return None
        cur_src = "observed"
    counts[target] = cur
    text = ",".join("%d:%d" % (k, counts[k]) for k in sorted(counts))
    try:
        season_map = numbering.normalize_season_map(text)
    except Exception:
        return None
    tc = tops.get(target) or {}
    support, hits = _int(tc.get("support"), 0), _int(tc.get("hits"), 0)
    confidence = "high" if (support >= 2 or hits >= 2) else "medium"
    if cur_src == "observed":
        confidence = "low"
    reason = "；".join(
        ["S%02d 共 %d 集（%d 条纠偏）" % (d["season"], d["count"], d["support"])
         for d in details] +
        (["S%02d 集数按已观察到的最大集号 %d，建议核对" % (target, cur)]
         if cur_src == "observed" else
         ["S%02d 集数沿用 %s=%d" % (target, cur_src, cur)]))
    evidence = []
    for d in details:
        cand = tops.get(d["season"] + 1) or {}
        for r in (cand.get("rules") or [])[:4]:
            label = _rule_label(r)
            if label not in evidence:
                evidence.append(label)
    return {
        "season_map": season_map,
        "season_map_text": text,
        "counts": counts,
        "details": details,
        "confidence": confidence,
        "support": support,
        "hits": hits,
        "offset": _int(tc.get("offset"), 0),
        "current_source": cur_src,
        "reason": reason,
        "evidence": evidence[:8],
    }


def _parse_label(name, season_hint=0):
    """解析文件名/目标名中的 (季, 集)；显式季优先，其次 hint。解析失败返回 (None/0, 0)。"""
    from services import normalize
    try:
        s = normalize._season_or_none(name)
    except Exception:
        s = None
    try:
        e = normalize._parse_episode(name)
    except Exception:
        e = None
    if s is None:
        try:
            s = int(season_hint or 0)
        except Exception:
            s = 0
    return (s if s is not None else 0), int(e or 0)


def observe_rename(old_name, new_name, show="", tmdb_id=0, season_hint=0,
                   source="rename", show_name=""):
    """观察一次人工改名：旧名集号 → 新名集号，记录纠偏。返回是否记录。"""
    if not old_name or not new_name or str(old_name) == str(new_name):
        return False
    old_s, old_e = _parse_label(old_name, season_hint)
    new_s, new_e = _parse_label(new_name, old_s)
    if old_e <= 0 or new_e <= 0:
        return False
    if not old_s and new_s:
        old_s = new_s
    if not new_s:
        new_s = old_s
    if s_same_target(old_s, old_e, new_s, new_e):
        return False
    return record_correction(
        show=show or show_name, tmdb_id=tmdb_id, season=old_s,
        from_episode=old_e, to_season=new_s, to_episode=new_e,
        source=source, show_name=show_name or show)


def observe_cloud_rename(path, new_name, source="cloud_rename"):
    """媒体库手动改名入口：从旧路径解析剧名/旧文件名并学习集号纠偏。"""
    try:
        p = str(path or "").replace("\\", "/")
        old_name = p.rsplit("/", 1)[-1] if "/" in p else p
        if not old_name or old_name == str(new_name or ""):
            return False
        show, tid = show_from_path(p)
        sub = find_sub_by_path(p)
        if sub:
            show = str(sub.get("name") or sub.get("keyword") or show)
            tid = int(sub.get("tmdb_id") or 0)
        if not show and not tid:
            return False
        return observe_rename(old_name, str(new_name or ""), show=show, tmdb_id=tid,
                              season_hint=int((sub or {}).get("season") or 0),
                              source=source, show_name=str((sub or {}).get("name") or show))
    except Exception:
        return False


def observe_review(item, new_season=None, new_episode=None, new_name="",
                   source="review"):
    """人工复核处置：把台账原季/集/名 → 修正后的季/集/名 记为纠偏。"""
    if not isinstance(item, dict):
        return False
    try:
        old_name = str(item.get("name") or item.get("raw_name") or "")
        old_raw = str(item.get("raw_name") or old_name)
        old_s0 = int(item.get("season") or 0)
        old_e0 = int(item.get("episode") or 0)
        if old_e0 <= 0 and old_raw:
            ps, pe = _parse_label(old_raw)
            old_s0, old_e0 = ps, pe
        if old_e0 <= 0 and old_name:
            ps, pe = _parse_label(old_name)
            old_s0, old_e0 = ps, pe
        if old_e0 <= 0:
            return False
        path = str(item.get("cd2_path") or "")
        sub = find_sub_by_path(path)
        show, tid = show_from_path(path)
        if sub:
            show = str(sub.get("name") or sub.get("keyword") or show)
            tid = int(sub.get("tmdb_id") or 0)
        old_s = old_s0 if old_s0 > 0 else int((sub or {}).get("season") or 0)
        old_e = old_e0
        new_s = old_s if new_season in (None, "") else int(new_season)
        new_e = old_e if new_episode in (None, "") else int(new_episode)
        nm = str(new_name or "").strip()
        if nm and (new_season in (None, "") or new_episode in (None, "")):
            ns2, ne2 = _parse_label(nm, new_s)
            if new_season in (None, "") and ns2:
                new_s = ns2
            if new_episode in (None, "") and ne2:
                new_e = ne2
        if old_e <= 0 or new_e <= 0:
            return False
        if not new_s:
            new_s = old_s
        if s_same_target(old_s, old_e, new_s, new_e):
            return False
        return record_correction(
            show=show, tmdb_id=tid, season=old_s, from_episode=old_e,
            to_season=new_s, to_episode=new_e, source=source,
            show_name=str((sub or {}).get("name") or show))
    except Exception:
        return False
