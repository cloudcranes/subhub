"""订阅完成度：按 TMDB 标准季集数判断订阅是否完整。

只做只读比对：TMDB 提供标准季/集数，本地 123 云盘目录提供已有季/集。
"""
import os
import re
import threading
import time

from core import config
from core.state import STRM_ROOT
from services import tmdb, episodes, normalize
from core.cache import LRUDict

_CACHE = LRUDict(2048)  # R-15 有界化
_TTL = 120
_DESC_HIT = threading.local()  # 标记本次 describe 是否缓存命中（线程内单次调用）


def _labels_to_set(labels):
    out = set()
    for label in labels or []:
        if isinstance(label, (tuple, list)) and len(label) >= 2:
            try:
                out.add((int(label[0]), int(label[1])))
                continue
            except Exception:
                pass
        m = re.search(r"S(\d+)E(\d+)", str(label), re.I)
        if m:
            out.add((int(m.group(1)), int(m.group(2))))
    return out


def _label(season, episode):
    return "S%02dE%02d" % (int(season), int(episode))


def _existing_set(sub, detail, expected=0, out=None):
    """Find the show's existing episode set on the 123 drive, with aliases.

    The 123 list API can transiently return a partial page.  Resolve the show
    folder once, scan it a couple of times, and keep the largest result instead
    of reporting a whole show as missing because one request was truncated.

    out 若为 dict，会写入解析到的真实库内目录名（folder），供上层 strm 回补时
    按同一目录触发 SmartStrm，避免订阅名命中本地空壳目录导致「strm 未增长」。
    """
    names = [sub.get("name"), sub.get("keyword")]
    if detail:
        names += [detail.get("title"), detail.get("original_title")]
    cat = sub.get("category") or ""
    try:
        folder, folder_name = episodes.resolve_show_dir_multi(cat, names)
    except Exception:
        folder, folder_name = None, None
    if isinstance(out, dict):
        # 只有真正匹配到目录才记录；resolve_show_dir_multi 未命中时也会回传
        # 请求名，不能拿来当 SmartStrm 的目标路径。
        out["folder"] = (folder_name or "") if folder else ""
    if not folder:
        return set()
    best = set()
    _all_failed = True
    for attempt in range(3):
        try:
            # 严格版顶层失败会抛（区分「目录为空」与「请求失败/限流」）；
            # 抛了再用宽松版兜一次，两者都拿不到内容才算「扫描失败」。
            ex = episodes._scan_eps_strict(folder)
            _all_failed = False
        except Exception:
            try:
                ex = episodes._scan_eps(folder)
                if ex:
                    _all_failed = False
            except Exception:
                ex = set()
        if len(ex) > len(best):
            best = ex
        if best and (not expected or len(best) >= expected):
            break
        if attempt < 2:
            time.sleep(0.35 if attempt == 0 else 1.2)
    if _all_failed and not best:
        # 123 限流/网络故障：返回 None，让上层按「扫描失败」处理，
        # 而不是当成「库内一集都没有」→ 误判全缺 → 重复转存。
        return None
    return best


def _strm_existing(sub, detail):
    """按本地 strm 文件统计已有集数。

    同名目录可能有多个（如「钢铁之心」与「钢铁之心 (2025)」、繁简差异的空壳目录），
    取 strm 数量最多的那个；若命中的目录全是空壳则返回 None，交由 123 目录扫描兜底。
    """
    root = config.g("STRM_ROOT", STRM_ROOT)
    cat = str(sub.get("category") or "").strip("/")
    from core import categories
    _rel = categories.rel(cat)
    if _rel.startswith("EMBY/"):
        _rel = _rel[5:]
    cdir = os.path.join(root, _rel.strip("/")) if _rel else os.path.join(root, cat)
    try:
        entries = os.listdir(cdir)
    except Exception:
        entries = []
    names = [sub.get("name"), sub.get("keyword")]
    if detail:
        names += [detail.get("title"), detail.get("original_title")]

    def _base(n):
        return re.sub(r"\s*[（(]\s*\d{4}\s*[)）]\s*$", "", str(n or "")).strip()

    cand = set()
    for nm in names:
        nm = str(nm or "").strip()
        if not nm:
            continue
        if nm in entries:
            cand.add(nm)
        b = _base(nm)
        if not b:
            continue
        for e in entries:
            if e == b or e.startswith(b + " ") or e.startswith(b + "(") or e.startswith(b + "（"):
                cand.add(e)
    if not cand:
        return None

    best = None
    best_n = 0
    for name in cand:
        d = os.path.join(cdir, name)
        if not os.path.isdir(d):
            continue
        eps = set()
        for _dp, _dn, files in os.walk(d):
            # 季号取自 strm 所在目录（Season / Season N / 特别篇…），无季号默认 1
            try:
                _s = normalize._season_or_none(os.path.basename(_dp))
            except Exception:
                _s = None
            for fn in files:
                if not fn.lower().endswith(".strm"):
                    continue
                pairs = episodes.eps_from_filename(fn)
                if pairs:
                    eps.update(pairs)
                    continue
                # 回退：SmartStrm 直接沿用视频名（如「李熊猫 E01 2160p.Panda.(mp4).strm」，
                # 不含 SxxExx）。只认 SxxExx 会把这类整季 strm 漏成 0，导致 strm_ok 永远
                # 为假、每轮都去「补齐 strm」而 SmartStrm 全部跳过（strm 未增长 18 → 18）。
                try:
                    _ep = normalize._parse_episode(fn)
                except Exception:
                    _ep = None
                if _ep:
                    eps.add((_s if _s is not None else 1, int(_ep)))
        if len(eps) > best_n:
            best_n = len(eps)
            best = eps
    if best_n == 0:
        return None
    return best


def _movie_present(sub, detail):
    """电影是否已在库：只认「电影式」文件（无 SxxExx），避免把同名剧集目录当电影。"""
    root = config.g("STRM_ROOT", STRM_ROOT)
    cat = str(sub.get("category") or "").strip("/")
    from core import categories
    _rel = categories.rel(cat)
    if _rel.startswith("EMBY/"):
        _rel = _rel[5:]
    cdir = os.path.join(root, _rel.strip("/")) if _rel else os.path.join(root, cat)
    try:
        entries = os.listdir(cdir)
    except Exception:
        entries = []
    names = [sub.get("name"), sub.get("keyword")]
    if detail:
        names += [detail.get("title"), detail.get("original_title")]
    year = str((detail or {}).get("year") or "")

    def _base(n):
        return re.sub(r"\s*[（(]\s*\d{4}\s*[)）]\s*$", "", str(n or "")).strip()

    def _is_episode(fn):
        return bool(re.search(r"S\d+E\d+", fn, re.I))

    def _movie_files(d):
        hit = False
        for _dp, _dn, files in os.walk(d):
            for fn in files:
                lf = fn.lower()
                if _is_episode(fn):
                    continue
                if lf.endswith(".strm"):
                    hit = True
                else:
                    ext = fn.rsplit(".", 1)[-1].lower() if "." in fn else ""
                    if ext in episodes.VIDEO_EXTS:
                        hit = True
        return hit

    cands = []
    for nm in names:
        b = _base(nm)
        if not b:
            continue
        for e in entries:
            if e == b or e.startswith(b + " ") or e.startswith(b + "(") or e.startswith(b + "（"):
                if e not in cands:
                    cands.append(e)
    # 带正确年份的目录优先
    cands.sort(key=lambda e: 0 if (year and (("(" + year + ")") in e or ("（" + year + "）") in e)) else 1)
    for e in cands:
        d = os.path.join(cdir, e)
        if os.path.isdir(d) and _movie_files(d):
            return True, "strm"
    # 123 目录兜底
    try:
        fid, _nm = episodes.resolve_show_dir_multi(cat, names)
    except Exception:
        fid = None
    if fid:
        def _scan_drive(pid, depth=0):
            # F-P2-14：123 顶层扫描会漏掉落在子目录里的电影文件 → 误判未入库 → 每轮重复补。
            # 递归一层子目录再判定。
            try:
                from integrations import pan123
                items = pan123._list_dir(pid)
            except Exception:
                items = []
            for it in items or []:
                fn = str(it.get("FileName") or "")
                isdir = bool(it.get("isDirectory")) or int(it.get("Type") or 0) == 1
                if isdir:
                    if depth < 1:
                        if _scan_drive(str(it.get("FileId") or ""), depth + 1):
                            return True
                    continue
                if _is_episode(fn):
                    continue
                ext = fn.rsplit(".", 1)[-1].lower() if "." in fn else ""
                if ext in episodes.VIDEO_EXTS:
                    return True
            return False
        if _scan_drive(fid):
            return True, "drive"
        return False, "drive"
    return False, "none"


def _describe_movie(sub, detail):
    present, src = _movie_present(sub, detail)
    expected = 1 if detail else 0
    existing = 1 if present else 0
    missing = 1 if (expected and not present) else 0
    return {
        "tmdb": detail or {},
        "seasons": [],
        "completion": {
            "expected": expected, "existing": existing, "missing": missing, "extra": 0,
            "complete": bool(expected) and present, "source": src, "total_seasons": 0,
            "media_type": "movie", "future": 0,
            # A-08 的 strm 口径对电影同样适用：只有本地 strm 已存在才算 strm 齐全。
            # 此前电影 completion 不带 strm_ok，_apply_best 会把「已齐全且 strm 已生成」
            # 的电影当成 strm 缺失，每轮都触发 a_task；电影只有 1 个文件，SmartStrm
            # 增量不会再出片 → 永远「strm 未增长（1 → 1）」，fail_count 一路涨到 20。
            "strm_ok": (src == "strm"),
            "expected_by_season": [], "existing_by_season": [], "missing_by_season": [],
        },
    }


def _empty(detail=None):
    return {
        "tmdb": detail or {},
        "seasons": [],
        "completion": {
            "expected": 0, "existing": 0, "missing": 0, "extra": 0,
            "complete": False, "source": "none", "total_seasons": 0, "future": 0,
            "expected_by_season": [], "existing_by_season": [], "missing_by_season": [],
        },
    }


def _season_started(season, today):
    """TMDB 里未开播的季（占位季）不计入应集数，避免永久显示缺集。"""
    ad = str(season.get("air_date") or "").strip()[:10]
    if not ad:
        return True
    return ad <= today


def _describe(sub, existing_labels=None, force=False):
    """Return TMDB detail + per-season episode status + completion summary.

    existing_labels may be supplied by transfer._plan to avoid a second drive scan.
    force=True 跳过缓存读（仍回写）：用于"必须拿当轮真实盘面"的判定，例如
    transfer._auto_archive —— 它紧跟在 gate/transfer 的 describe 之后执行，
    若读 120s 内旧缓存会把"本轮刚补齐"的订阅判成未完成，导致不归档。
    """
    _DESC_HIT.hit = False
    title = (sub.get("name") or sub.get("keyword") or "").strip()
    media_type = sub.get("media_type") or "tv"
    try:
        want_season = int(sub.get("season") or 0)
    except Exception:
        want_season = 0
    ck = (int(sub.get("id") or 0), title, sub.get("category") or "", media_type,
          want_season)
    _sm = str(sub.get("season_map") or "")
    if _sm:
        ck = ck + (_sm,)
    now = time.time()
    hit = _CACHE.get(ck) if (existing_labels is None and not force) else None
    if hit and now - hit[1] < _TTL:
        _DESC_HIT.hit = True
        return hit[0]

    _tid = int(sub.get("tmdb_id") or 0)
    detail = tmdb.details(title, media_type, _tid)
    if not detail and media_type != "movie":
        # TMDB 说没有这部剧：尝试按电影再查一次（订阅类型可能是旧的 tv）
        md = tmdb.details(title, "movie", _tid)
        if md and md.get("media_type") == "movie":
            detail = md
    if not detail:
        out = _empty()
        out["completion"]["media_type"] = media_type
        _CACHE[ck] = (out, now)
        return out

    real_mt = detail.get("media_type") or media_type
    if real_mt == "movie":
        out = _describe_movie(sub, detail)
        _CACHE[ck] = (out, now)
        return out

    # v2.42.0：订阅级季集数覆盖（season_map）优先于 TMDB 季结构，可修正
    # TMDB 合并单季或集数缺漏；覆盖表里新增的季在 TMDB 无对应条目时补一行。
    try:
        from services import episode_numbering as _numbering
        _sm = _numbering.parse_season_counts(sub.get("season_map"))
    except Exception:
        _sm = {}
    if _sm:
        detail = dict(detail)
        _rows = []
        _seen_sn = set()
        for _s in detail.get("seasons") or []:
            if not isinstance(_s, dict):
                continue
            _sn = int(_s.get("season_number") or 0)
            _seen_sn.add(_sn)
            if _sn in _sm:
                _s = dict(_s)
                _s["episode_count"] = _sm[_sn]
                _s["_season_total"] = _sm[_sn]
                # 覆盖表已重新定义该季总集数，清掉 TMDB 裁剪残留的未播数，
                # 避免 season_map 修正后仍被旧 _unaired 卡住完成/归档。
                _s["_unaired"] = 0
            _rows.append(_s)
        for _sn, _cnt in sorted(_sm.items()):
            if _sn not in _seen_sn:
                _rows.append({"season_number": _sn, "episode_count": _cnt,
                              "name": "Season %d" % _sn, "air_date": "",
                              "_season_total": _cnt})
        _rows.sort(key=lambda x: int(x.get("season_number") or 0))
        detail["seasons"] = _rows

    all_seasons = detail.get("seasons") or []
    today = time.strftime("%Y-%m-%d")
    seasons = [s for s in all_seasons if _season_started(s, today)]
    # 订阅锁定的季还没开播时，卡片要能区分「未开播」和「匹配失败」。
    pending_air = ""
    if want_season > 0 and not any(int(s.get("season_number") or 0) == want_season for s in seasons):
        held = next((s for s in all_seasons if int(s.get("season_number") or 0) == want_season), None)
        if held:
            pending_air = str(held.get("air_date") or "").strip()[:10]
    if want_season > 0:
        seasons = [s for s in seasons if int(s.get("season_number") or 0) == want_season]
    if [int(s.get("season_number") or 0) for s in seasons] != [int(s.get("season_number") or 0) for s in (detail.get("seasons") or [])]:
        detail = dict(detail)
        detail["seasons"] = seasons
    expected = []
    for s in seasons:
        sn = int(s.get("season_number") or 0)
        for ep in range(1, int(s.get("episode_count") or 0) + 1):
            expected.append((sn, ep))

    src = "drive"
    scan_error = False
    _folder_out = {}
    if existing_labels is not None:
        ex = _labels_to_set(existing_labels)
    else:
        ex = _strm_existing(sub, detail)
        if ex is None:
            # 本地 strm 尚未生成：回落到 123 目录扫描
            ex = _existing_set(sub, detail, len(expected), out=_folder_out)
            if ex is None:
                ex = set()
                scan_error = True
        else:
            src = "strm"
            # strm 可能是补集前的旧快照；若 123 目录已有更多集，以实际库为准。
            try:
                drive_ex = _existing_set(sub, detail, len(expected), out=_folder_out)
                if drive_ex is None:
                    scan_error = True
                elif len(drive_ex) > len(ex):
                    ex = drive_ex
                    src = "drive"
            except Exception:
                pass
    if want_season > 0:
        # 绝对集号对齐：部分长篇（如航海王 S23 用 E1156-E1180）在库内按全剧绝对编号，
        # 而 TMDB 按季内 1..N 编号。重映射必须在「季号过滤」之前完成——否则把库内扁平
        # /绝对编号的条目按 want_season 先过滤掉后，剩余集号恒为空或残缺，就把整季误判缺失。
        # 这里先对全部 ex 的绝对集号做重映射（仅当该季集号连续且整体大于应集上限时），
        # 再按 want_season 过滤。
        exp_nums = [b for (a, b) in expected if int(a) == want_season]
        _flat_nums = sorted({b for (_a, b) in ex})
        if (exp_nums and _flat_nums and min(_flat_nums) > max(exp_nums)
                and _flat_nums == list(range(_flat_nums[0], _flat_nums[-1] + 1))):
            relabel = {n: i + 1 for i, n in enumerate(_flat_nums)}
            ex = {(a, relabel.get(b, b)) for (a, b) in ex}
        ex = {(a, b) for (a, b) in ex if int(a) == want_season}
    # TMDB 把多季合并成单季（如长篇动画 1 季 85 集），库内仍按 S01-S04 存放：
    # 按全库唯一集数映射到 TMDB 的单季绝对集号，避免把 S02-S04 误判为缺集。
    if want_season == 0 and len(seasons) == 1 and len({int(a) for a, _ in ex}) > 1:
        _ordered = sorted(ex)
        # 每个库内季的集号必须从 1 连续到该季实际集数；总数还必须与 TMDB 完全相等。
        # 旧逻辑只看 len >= expected，缺一集多一集也会被伪造成 1..N 并归档。
        _contiguous = True
        for _sn in {int(a) for a, _ in ex}:
            _nums = sorted(b for a, b in ex if int(a) == _sn)
            if _nums != list(range(1, len(_nums) + 1)):
                _contiguous = False
                break
        if len(_ordered) == len(expected) and _contiguous:
            _sn0 = int(seasons[0].get("season_number") or 1)
            ex = {(_sn0, i + 1) for i in range(len(expected))}
    expected_set = set(expected)
    # 全量集（含未定档 / 未播占位）：库内提前播出、或 TMDB 漏填 air_date 但实际已播的集，
    # 只要落在本季总集数范围内，就不算「多集」。
    total_set = set()
    for s in seasons:
        sn = int(s.get("season_number") or 0)
        tot = int(s.get("_season_total") or s.get("episode_count") or 0)
        for ep in range(1, tot + 1):
            total_set.add((sn, ep))
    missing_set = expected_set - ex
    existing_set = expected_set & ex
    extra_set = ex - total_set

    season_rows = []
    expected_by_season = []
    existing_by_season = []
    missing_by_season = []
    for s in seasons:
        sn = int(s.get("season_number") or 0)
        count = int(s.get("episode_count") or 0)
        eps = []
        for ep in range(1, count + 1):
            key = (sn, ep)
            eps.append({
                "episode_number": ep,
                "label": _label(sn, ep),
                "existing": key in existing_set,
            })
        have = sum(1 for e in eps if e["existing"])
        season_rows.append({
            "season_number": sn,
            "name": s.get("name") or ("第 %d 季" % sn),
            "episode_count": count,
            "air_date": s.get("air_date") or "",
            "overview": s.get("overview") or "",
            "poster": s.get("poster") or "",
            "vote_average": s.get("vote_average") or 0,
            "existing": have,
            "missing": count - have,
            "episodes": eps,
        })
        expected_by_season.append({"season_number": sn, "count": count})
        existing_by_season.append({"season_number": sn, "count": have})
        missing_by_season.append({"season_number": sn, "count": count - have})

    out = {
        "tmdb": detail,
        "seasons": season_rows,
        "completion": {
            "expected": len(expected_set),
            "existing": len(existing_set),
            "missing": len(missing_set),
            "extra": len(extra_set),
            "library_total": len(ex),
            "complete": bool(expected_set) and not missing_set,
            "source": src,
            "strm_ok": (src == "strm"),
            "folder": _folder_out.get("folder") or "",
            "scan_error": bool(scan_error),
            "media_type": "tv",
            "season": want_season,
            "pending_air": pending_air,
            "future": sum(int(x.get("_unaired") or 0) for x in seasons),
            "tmdb_total": sum(int(x.get("_season_total") or x.get("episode_count") or 0) for x in seasons),
            "total_seasons": len(seasons),
            "expected_by_season": expected_by_season,
            "existing_by_season": existing_by_season,
            "missing_by_season": missing_by_season,
        },
    }
    if existing_labels is None:
        _CACHE[ck] = (out, now)
    return out


def completion_key(sub):
    """A-29：对外公开的缓存 key 构造。

    dashboard 等调用方不应直接访问 _CACHE 私有结构或手工拼元组；统一走此函数，
    保证与 _describe 内部缓存键完全一致。
    """
    title = (sub.get("name") or sub.get("keyword") or "").strip()
    media_type = sub.get("media_type") or "tv"
    try:
        want_season = int(sub.get("season") or 0)
    except Exception:
        want_season = 0
    key = (int(sub.get("id") or 0), title, sub.get("category") or "", media_type, want_season)
    _sm = str(sub.get("season_map") or "")
    return key + (_sm,) if _sm else key


def get_cached_completion(key):
    """A-29：只读公开接口——按 key 在 TTL 内命中时返回 completion，否则返回 {}。

    不同步调用 describe：dashboard 冷缓存不会阻塞（历史 2.21.92 实测 57s），
    未命中交由后台 _meta_warm_loop 预热。
    """
    try:
        hit = _CACHE.get(key)
        if hit and time.time() - hit[1] < _TTL:
            return (hit[0] or {}).get("completion") or {}
    except Exception:
        pass
    return {}


def describe(sub, existing_labels=None, force=False):
    """计时包装：缓存命中记 scan_hit（不计 scan_ms/scan_count）；未命中原样计时。

    force=True 表示跳过缓存读，用于必须基于当轮真实盘面的判定。
    """
    _t0 = time.time()
    try:
        return _describe(sub, existing_labels, force=force)
    finally:
        try:
            from core import metrics
            if getattr(_DESC_HIT, "hit", False):
                metrics.inc("scan_hit")
            else:
                metrics.observe("scan_ms", (time.time() - _t0) * 1000.0)
                metrics.inc("scan_count")
        except Exception:
            pass


def check_many(subs):
    """Enrich a list of subscriptions; preserves input order.

    Keep this sequential: concurrent 123 directory listings are frequently
    rate-limited/truncated, which made complete shows look empty.
    """
    if not subs:
        return []
    return [describe(s) for s in subs]
