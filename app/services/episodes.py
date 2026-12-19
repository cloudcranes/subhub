"""追更补缺集：比对库中已有集，算出候选分享里缺哪些集（按 季+集 判定，只转缺的）。"""
import inspect
import json
import os
import re
import threading
import time

from core import config
from core.state import VIDEO_EXTS, STRM_ROOT
from core.cache import LRUDict
from integrations import pan123
from services import normalize

_EMPTY_SEASONS = (None, "")
# v2.42.0：集号越界/无法换算的命名哨兵（调用方据此跳过该文件）
SKIP_WANT = object()
_SEASON_RE = re.compile(r"(第\s*[一二三四五六七八九十\d]+\s*季)|((?:^|[^a-z])S\d{1,2}(?:[^0-9]|$))|(season\s*\d{1,2})", re.I)

# 内置别名组：同一剧在不同来源/TMDB 下常见不同中文名，用于目录匹配。
_BUILTIN_ALIASES = [
    ["你的友好邻居蜘蛛侠", "你的好邻居蜘蛛侠", "Your Friendly Neighborhood Spider-Man"],
    ["校园之外", "校外", "Off Campus"],
    ["綠箭俠", "绿箭侠", "Arrow"],
    ["Onmyouji: Heian Monogatari", "Onmyouji Heian Monogatari", "阴阳师·平安物语", "阴阳师平安物语"],
    ["摆出讨厌的表情露出胖次", "一脸嫌弃表情的妹子给你看胖次"],
    ["重生之道", "东京复仇者", "Tokyo Revengers"],
    ["大主宰", "大主宰之万古之王"],
]


def _has_season(name):
    return bool(_SEASON_RE.search(name or ""))


_RANGE_RE = re.compile(r"S(\d+)E(\d+)\s*(?:[-~&]\s*E?(\d+)|E(\d+))", re.I)
_EP_RE = re.compile(r"S(\d+)E(\d+)", re.I)


def eps_from_filename(fn):
    """从文件名解析 [(季, 集), ...]，支持联播集 S03E21-E22 / S00E02-E03 / S03E01E02 / S03E21-22。"""
    out = []
    fn = fn or ""
    spans = []
    for m in _RANGE_RE.finditer(fn):
        try:
            s = int(m.group(1)); a = int(m.group(2))
            b = int(m.group(3) or m.group(4) or a)
        except Exception:
            continue
        if b < a or b - a > 60:  # 明显不合理，退回单集
            b = a
        for e in range(a, b + 1):
            out.append((s, e))
        spans.append((m.start(), m.end()))
    for m in _EP_RE.finditer(fn):
        st, en = m.span()
        if any(sp <= st < ep or sp <= en <= ep for sp, ep in spans):
            continue
        out.append((int(m.group(1)), int(m.group(2))))
    return out


def _norm_key(name):
    """归一化标题：去掉空格/标点/括号年份，用于宽松目录匹配。"""
    s = re.sub(r"\s*[（(]\s*\d{4}\s*[)）]\s*$", "", str(name or ""))
    s = re.sub(r"[^\w一-鿿]+", "", s.lower())
    return s


def _catpath(category):
    from core import categories
    return categories.base(category)


class EpisodeScanError(RuntimeError):
    """123 目录列举失败：调用方必须中止本次判缺/转存，不能当成空目录。"""


def _list_show_dirs(category):
    # 顶层分类目录列举失败必须上抛；返回空字典会被误判成「分类下没有这部剧」。
    from core import categories as _categories
    cat_id = pan123.ensure_folder_path(config.g("EMBY_CID", "6543013"), _categories.rel(category))
    files = pan123._list_dir(cat_id)
    return {f.get("FileName") or "": str(f.get("FileId"))
            for f in files if int(f.get("Type") or 0) == 1}


def _alias_groups():
    """内置别名组 + 配置 TITLE_ALIASES（JSON: [["别名A","别名B"], ...]）。"""
    groups = [list(g) for g in _BUILTIN_ALIASES]
    raw = str(config.g("TITLE_ALIASES", "") or "")
    if raw:
        try:
            data = json.loads(raw)
            if isinstance(data, list):
                for g in data:
                    if isinstance(g, list) and len(g) >= 2:
                        groups.append([str(x) for x in g])
        except Exception:
            pass
    return groups


def _alias_expand(names):
    """把每个名称展开成 [原名, 别名...]，用于目录匹配。"""
    out = []
    groups = _alias_groups()
    for n in list(names or []):
        n = str(n or "").strip()
        if not n or n in out:
            continue
        out.append(n)
        for g in groups:
            if n in g:
                for x in g:
                    if x not in out:
                        out.append(x)
    return out


def resolve_show_dir_multi(category, names):
    """List the category once and match several title aliases against it.

    命中多个候选目录时选择「实际集数最多」的那个，避免空壳目录（0 集）
    遮蔽真实目录导致误判缺集 / 重复转存。
    """
    dirs = _list_show_dirs(category)
    cleaned = []
    for target_name in _alias_expand(list(names or [])):
        tn = re.sub(r'[\/:*?"<>|]', "_", (target_name or "").strip())
        if tn and tn not in cleaned:
            cleaned.append(tn)
    cands = []
    seen = set()
    _year_tail = re.compile(r"\s*[（(]\s*((?:19|20)\d{2})\s*[)）]\s*$")
    for tn in cleaned:
        if tn in dirs and dirs[tn] not in seen:
            seen.add(dirs[tn])
            cands.append((dirs[tn], tn))
        _ym = _year_tail.search(tn)
        _ty = _ym.group(1) if _ym else ""
        base = tn[:_ym.start()].strip() if _ym else tn
        base_key = _norm_key(base)
        for nm, fid in dirs.items():
            if fid in seen:
                continue
            if _ty:
                # 目标带明确年份：只接受精确无年份原名、同剧名同年份（兼容全/半角），
                # 或同年的别名前缀；绝不跨年份匹配（同名翻拍/续作不合并）。
                if nm == base:
                    seen.add(fid)
                    cands.append((fid, nm))
                    continue
                _nm = _year_tail.search(nm)
                _ny = _nm.group(1) if _nm else ""
                _nb = nm[:_nm.start()].strip() if _nm else nm
                if _ny == _ty and _nb == base:
                    seen.add(fid)
                    cands.append((fid, nm))
                    continue
                if base_key and _ny == _ty and _norm_key(nm).startswith(base_key):
                    seen.add(fid)
                    cands.append((fid, nm))
                    continue
                if base_key and not _ny and _norm_key(nm) == base_key:
                    seen.add(fid)
                    cands.append((fid, nm))
                continue
            if base and (nm == base or nm.startswith(base + " ") or nm.startswith(base + "(")
                         or nm.startswith(base + "（")):
                seen.add(fid)
                cands.append((fid, nm))
                continue
            # 归一化匹配：忽略空格/标点/分隔符差异，例如
            # 「克雷瓦提斯」 vs 「克雷瓦提斯-魔兽之王与婴儿与尸之勇者- (2025)」
            if base_key and _norm_key(nm).startswith(base_key):
                seen.add(fid)
                cands.append((fid, nm))
    if not cands:
        return None, (cleaned[0] if cleaned else "")
    if len(cands) == 1:
        return cands[0]
    # 多候选目录按"集数最多"挑首选目；但 _scan_eps 在列举失败/被限流/被截断时
    # 会抛 EpisodeScanError——绝不能把它当成 cnt=0 后照样选 cands[0]（那会选中空壳
    # 目录 → 误判整剧缺失 → 重复转存）。这里逐个尝试：能成功扫描的候选才参与排序，
    # 全部扫描失败则直接上抛，让调用方中止本轮而不是盲目选第一个。
    best = None
    scan_errors = []
    for fid, nm in cands:
        try:
            cnt = len(_scan_eps(fid))
        except EpisodeScanError as e:
            scan_errors.append(str(e))
            continue
        if best is None or cnt > best[0]:
            best = (cnt, fid, nm)
    if best is None:
        raise EpisodeScanError("多候选目录扫描全部失败：%s" % ("; ".join(scan_errors[:3]) or "未知"))
    return best[1], best[2]


def resolve_show_dir(category, target_name):
    """在分类目录里按「同名 / 去括号年份前缀」匹配已有剧集目录，返回 (folder_id|None, 实际名)。"""
    return resolve_show_dir_multi(category, [target_name])


def _add(eps, name, fb_season=1):
    nm = name or ""
    ext = nm.rsplit(".", 1)[-1].lower() if "." in nm else ""
    if ext not in VIDEO_EXTS:
        return
    pairs = eps_from_filename(nm)
    if not pairs:
        rng = normalize._parse_episode_range(nm)
        if rng:
            pairs = [(None, e) for e in range(rng[0], rng[1] + 1)]
        else:
            e = normalize._parse_episode(nm)
            if e is None:
                return
            pairs = [(None, e)]
    if _has_season(nm):
        s0 = normalize._parse_season(nm)
    else:
        # fb_season=0 是合法的特别篇季号，不能用 `or 1` 兜底
        s0 = fb_season if fb_season is not None else 1
    for s, e in pairs:
        eps.add((int(s if s is not None else s0), int(e)))


def _scan_eps(folder_id, _depth=0, _season=None, _seen=None):
    """递归扫描目录收集剧集号（D-21：支持季目录内多级子目录，如
    「Season 1/Extras/」或 「第一季/分卷/」）。带深度上限与 seen 防环，季节名向下继承。"""
    eps = set()
    if _seen is None:
        _seen = set()
    try:
        fid = int(folder_id)
    except (TypeError, ValueError):
        fid = folder_id
    if fid in _seen or _depth > 6:
        return eps
    _seen.add(fid)
    try:
        fs = pan123._list_dir(folder_id)
    except Exception:
        fs = []
    # 截断 = 目录没列全；不能当成"这个目录只有这些集"，否则会误判缺集→重复转存。
    try:
        if getattr(pan123, "last_list_truncated", lambda: False)():
            raise EpisodeScanError("目录 %s 列举被截断（页数上限），无法确定完整集数" % folder_id)
    except EpisodeScanError:
        raise
    except Exception:
        pass
    for f in fs:
        nm = f.get("FileName") or ""
        try:
            is_dir = int(f.get("Type") or 0) == 1
        except (TypeError, ValueError):
            is_dir = False
        if is_dir:
            # `_parse_season` 永不返回 None，`or _season or 1` 会把 Season 0 吞成
            # 继承值/1，也会让 Extras/SPs 这类无季号目录覆盖掉继承季号。
            _s = normalize._season_or_none(nm)
            s = _s if _s is not None else (_season if _season is not None else 1)
            eps |= _scan_eps(f.get("FileId"), _depth + 1, s, _seen)
        else:
            _add(eps, nm, _season if _season is not None else 1)
    return eps


_PLAN_CTX = threading.local()


def set_plan_season(season):
    """设定当前线程的补全季范围（0 = 全部季）。供 transfer 在执行订阅前设置。"""
    try:
        _PLAN_CTX.season = int(season or 0)
    except Exception:
        _PLAN_CTX.season = 0
    # 单设季号时清掉旧订阅上下文，避免线程复用残留上一部剧的季结构/纠偏规则。
    _PLAN_CTX.sub = None
    _PLAN_CTX.existing = None


def set_plan_context(sub=None, season=None, existing=None):
    """同时设置当前线程的订阅上下文（季范围 + 订阅 season_map/tmdb_id/纠偏规则）。"""
    if season is None and isinstance(sub, dict):
        season = sub.get("season") or 0
    try:
        _PLAN_CTX.season = int(season or 0)
    except Exception:
        _PLAN_CTX.season = 0
    _PLAN_CTX.sub = dict(sub) if isinstance(sub, dict) else None
    if existing is None:
        _PLAN_CTX.existing = None
    else:
        try:
            _PLAN_CTX.existing = {(int(a), int(b)) for a, b in existing}
        except Exception:
            _PLAN_CTX.existing = None


def clear_plan_context():
    """清空当前线程的订阅/季/已有集上下文（防止线程池复用串联上一部剧）。"""
    _PLAN_CTX.season = 0
    _PLAN_CTX.sub = None
    _PLAN_CTX.existing = None


def snapshot_plan_context():
    sub = getattr(_PLAN_CTX, "sub", None)
    ex = getattr(_PLAN_CTX, "existing", None)
    return (getattr(_PLAN_CTX, "season", 0),
            dict(sub) if isinstance(sub, dict) else None,
            set(ex) if isinstance(ex, set) else None)


def restore_plan_context(snap):
    try:
        season, sub, ex = snap
    except Exception:
        clear_plan_context()
        return
    try:
        _PLAN_CTX.season = int(season or 0)
    except Exception:
        _PLAN_CTX.season = 0
    _PLAN_CTX.sub = dict(sub) if isinstance(sub, dict) else None
    _PLAN_CTX.existing = set(ex) if isinstance(ex, set) else None


def set_plan_existing(existing=None):
    if existing is None:
        _PLAN_CTX.existing = None
    else:
        try:
            _PLAN_CTX.existing = {(int(a), int(b)) for a, b in existing}
        except Exception:
            _PLAN_CTX.existing = None


def plan_existing():
    ex = getattr(_PLAN_CTX, "existing", None)
    return ex if isinstance(ex, set) else None


def plan_sub():
    s = getattr(_PLAN_CTX, "sub", None)
    return s if isinstance(s, dict) else None


def plan_season():
    try:
        return int(getattr(_PLAN_CTX, "season", 0) or 0)
    except Exception:
        return 0


def parse_season_episode(name, rel=None):
    """解析文件名/相对路径的 (season_or_None, episode, season_known)。

    显式 SxxExx（含 S00 特别篇）优先；其余用严格季标记（文件名 → 相对路径），
    均无季标记时 season=None 交给 episode_numbering.Resolver 按订阅上下文判定。
    """
    nm = name or ""
    pairs = eps_from_filename(nm)
    if pairs:
        try:
            s, e = pairs[0]
            return int(s), int(e), True
        except Exception:
            pass
    s = normalize._season_or_none(nm)
    if s is None and rel:
        s = normalize._season_or_none(rel)
    try:
        e = normalize._parse_episode(nm)
    except Exception:
        e = None
    if e is None:
        return None, 0, False
    if s is None:
        return None, int(e), False
    return int(s), int(e), True


def _label_sort_key(lb):
    m = re.match(r"(?i)S(\d+)E(\d+)", str(lb or ""))
    if m:
        return (int(m.group(1)), int(m.group(2)))
    return (10 ** 6, 10 ** 6)


def _plan_resolver(sub=None, ex=None):
    """构建一次规划共用的编号解析器；无订阅上下文时仍可读取线程内的 sub。"""
    from services import episode_numbering
    use_sub = sub if isinstance(sub, dict) else plan_sub()
    try:
        return episode_numbering.Resolver(use_sub or {}, ex_pairs=ex)
    except Exception:
        return None


def _target_season(sub=None):
    if isinstance(sub, dict):
        try:
            return int(sub.get("season") or 0)
        except Exception:
            return 0
    return plan_season()


def _scan_eps_strict(folder_id, _depth=0, _season=None, _seen=None):
    """严格递归扫描目录；任何一层列举失败都上抛。

    与宽松版 `_scan_eps` 的区别：不允许把 123 限流/网络错误吞成空目录，
    也不只下探一层。调用方据此区分「目录真的为空」与「扫描失败」。
    """
    eps = set()
    if _seen is None:
        _seen = set()
    try:
        fid = int(folder_id)
    except (TypeError, ValueError):
        fid = folder_id
    if fid in _seen or _depth > 6:
        return eps
    _seen.add(fid)
    fs = pan123._list_dir(folder_id)  # 任何一层失败都向上抛
    for f in fs:
        nm = f.get("FileName") or ""
        try:
            is_dir = int(f.get("Type") or 0) == 1
        except (TypeError, ValueError):
            is_dir = False
        if is_dir:
            _s = normalize._season_or_none(nm)
            s = _s if _s is not None else (_season if _season is not None else 1)
            eps |= _scan_eps_strict(f.get("FileId"), _depth + 1, s, _seen)
        else:
            _add(eps, nm, _season if _season is not None else 1)
    return eps


def existing_episodes(category, target_name, all_seasons=False):
    p, _ = resolve_show_dir(category, target_name)
    if not p:
        return set()
    # 123 列表 API 偶发返回截断/空页：重扫一次取较大集合；
    # 两次都失败时必须抛错，不能返回空集让上层误判整季缺失。
    best = set()
    ok_any = False
    last_err = None
    for attempt in range(2):
        try:
            ex = _scan_eps_strict(p)
            ok_any = True
        except Exception as e:
            ex = set()
            last_err = e
        # 取两次扫描并集：避免首次返回被截断的非空页时按截断集合误判缺集（R-08）
        best |= ex
        if attempt == 0:
            time.sleep(0.3)
    if not ok_any:
        raise EpisodeScanError("123 目录扫描失败：%s" % (last_err or "未知错误"))
    eps = best
    if not all_seasons:
        sn = plan_season()
        if sn > 0:
            eps = {(a, b) for (a, b) in eps if int(a) == sn}
    return eps


def _existing_both(category, target_name):
    """返回 (目标季过滤后的已有集, 全季已有集)。

    v2.42.0：编号换算的合并单季回退/库内绝对习惯判断需要全季已有集，
    而展示/判缺仍只针对当前限定季；对测试里只接受两参的 existing_episodes
    桩保持兼容。
    """
    fn = existing_episodes
    try:
        params = inspect.signature(fn).parameters
    except Exception:
        params = {}
    if "all_seasons" in params:
        raw = fn(category, target_name, all_seasons=True)
        sn = plan_season()
        if sn > 0:
            ex = {(a, b) for (a, b) in raw if int(a) == sn}
        else:
            ex = set(raw)
        return ex, set(raw)
    ex = fn(category, target_name)
    ex = set(ex or ())
    return ex, ex


def _label(se):
    s, e = se
    return "S%02dE%02d" % (int(s), int(e))


def plan_missing(tree, category, target_name, sub=None):
    """根据预览树算缺集。返回 (picks[rel], missing_labels[sorted], existing_labels[sorted])。"""
    ex, ex_all = _existing_both(category, target_name)
    resolver = _plan_resolver(sub, ex_all)
    target_season = _target_season(sub)
    picks, missing = [], []
    for node in (tree or []):
        if node.get("isDir"):
            continue
        name = node.get("name") or ""
        ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
        if ext not in VIDEO_EXTS:
            continue
        raw_s, raw_e, known = parse_season_episode(name, node.get("rel") or "")
        if not raw_e:
            continue
        key = (int(raw_s or 0), int(raw_e))
        if resolver is not None:
            rr = resolver.resolve(raw_s, raw_e, season_known=known)
            if rr.get("skipped") or int(rr.get("episode") or 0) <= 0:
                continue
            key = (int(rr.get("season") or 0), int(rr["episode"]))
        if target_season > 0 and int(key[0]) != target_season:
            continue
        if key in ex:
            continue
        picks.append(node.get("rel") or name)
        missing.append(key)
    return picks, [_label(k) for k in sorted(set(missing))], [_label(k) for k in sorted(ex)]


def _leaf_key(node):
    if node.get("isDir"):
        return None
    name = node.get("name") or ""
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if ext not in VIDEO_EXTS:
        return None
    raw_s, raw_e, known = parse_season_episode(name, node.get("rel") or "")
    if not raw_e:
        return None
    if known and raw_s is not None:
        s = raw_s
    else:
        s = 1
    return (int(s), int(raw_e))


def tree_has_episode(tree):
    """预览树中是否存在可识别集号的视频文件。

    用于把“电影合集/单部电影”从 TV 订阅候选中剔除；空树或只有目录也返回 False。
    """
    for node in (tree or []):
        if _leaf_key(node) is not None:
            return True
    return False


def plan_puzzle(trees, category, target_name, sub=None):
    """拼图式：跨多个候选树按(季,集)聚合，每集择优，返回每分享的 picks + 覆盖/仍缺。
    返回 {existing[], covered[], still_missing[], picks_by_share:[{shareCode,receiveCode,picks[],episodes[]}], remapped[]}"""
    from services import ranking
    ex, ex_all = _existing_both(category, target_name)
    resolver = _plan_resolver(sub, ex_all)
    target_season = _target_season(sub)
    best = {}
    seen = set()
    remapped = []
    _remap_seen = set()
    for t in (trees or []):
        sc = t.get("shareCode"); rc = t.get("receiveCode", "")
        for node in (t.get("tree") or []):
            if node.get("isDir"):
                continue
            name = node.get("name") or ""
            ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
            if ext not in VIDEO_EXTS:
                continue
            raw_s, raw_e, known = parse_season_episode(name, node.get("rel") or "")
            if not raw_e:
                continue
            k = (int(raw_s if raw_s is not None else 1), int(raw_e))
            remap_from = None
            if resolver is not None:
                rr = resolver.resolve(raw_s, raw_e, season_known=known)
                if rr.get("skipped") or int(rr.get("episode") or 0) <= 0:
                    continue
                k = (int(rr.get("season") or 0), int(rr["episode"]))
                if rr.get("remapped_from"):
                    rf = rr["remapped_from"]
                    try:
                        remap_from = (int(rf[0]), int(rf[1]))
                    except Exception:
                        remap_from = None
            if target_season > 0 and int(k[0]) != target_season:
                continue
            seen.add(k)
            if k in ex:
                continue
            if remap_from and remap_from != k and remap_from not in _remap_seen:
                _remap_seen.add(remap_from)
                remapped.append({"from": _label(remap_from), "to": _label(k)})
            q = normalize._parse_quality(name)
            qs = ranking._qs(q) if q else 0
            cur = best.get(k)
            if cur is None or qs > cur[0]:
                best[k] = (qs, sc, rc, node.get("rel") or name)
    groups = {}
    for k, (qs, sc, rc, rel) in best.items():
        g = groups.setdefault(sc, {"shareCode": sc, "receiveCode": rc, "picks": [], "episodes": []})
        g["picks"].append(rel)
        g["episodes"].append(_label(k))
    for g in groups.values():
        # 必须保持 picks 与 episodes 一一对应：下游按 max_episodes_per_run 截断时
        # 是 `picks[:_n]` / `episodes[:_n]` 成对切片，并把 `episodes[_n:]` 记回
        # still_missing。旧实现只 sorted(set(episodes))，picks 仍是遍历序，
        # 两者错位 → 报告"已取"的集与实际取的文件不一致，still_missing 被写错，
        # 下一轮会把已经入库的集再抓一遍。
        _pair = {}
        for _e, _p in zip(g["episodes"], g["picks"]):
            _pair.setdefault(_e, _p)          # 同一集重复出现时保留首个文件
        g["episodes"] = sorted(_pair)
        g["picks"] = [_pair[_e] for _e in g["episodes"]]
    still = sorted(seen - ex - set(best.keys()))
    return {"existing": [_label(k) for k in sorted(ex)],
            "covered": [_label(k) for k in sorted(best.keys())],
            "still_missing": [_label(k) for k in still],
            "picks_by_share": list(groups.values()),
            "remapped": sorted(remapped, key=lambda x: (
                _label_sort_key(x.get("to")), _label_sort_key(x.get("from"))))}


# ---- 本地 strm 快照 & 差异告警（执行判缺加速，v2.16.1） ----
_DIFF_SEEN = LRUDict(1024)  # M-14：有界化，避免长跑无界增长


def local_strm_existing(category, names):
    """扫描本地 strm 目录，返回已有集集合 {(s,e)}；目录不存在或无 strm 返回 None。

    R4-F P0-1：分类目录口径与 substat._strm_existing / strm._strm_dir_for 对齐——
    用 categories.rel(cat) 剥掉 123 侧的 `EMBY/` 前缀。否则「华语电影」这类映射到
    `电影/华语电影` 的分类会指向不存在的 STRM_ROOT/华语电影，本地 strm 被误判为空
    （返回 None），existing_fast 在两源一致时信任快照 → 已存在集被重复转存。
    """
    root = config.g("STRM_ROOT", STRM_ROOT)
    cat = str(category or "").strip("/")
    try:
        from core import categories
        _rel = categories.rel(cat)
        if _rel.startswith("EMBY/"):
            _rel = _rel[5:]
        _rel = _rel.strip("/")
        if _rel:
            cat = _rel
    except Exception:
        pass
    cdir = os.path.join(root, cat)
    try:
        entries = os.listdir(cdir)
    except Exception:
        return None

    def _base(n):
        return re.sub(r"\s*[（(]\s*\d{4}\s*[)）]\s*$", "", str(n or "")).strip()

    cand = set()
    for nm in names or []:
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
    best, best_n = None, 0
    for name in cand:
        d = os.path.join(cdir, name)
        if not os.path.isdir(d):
            continue
        eps = set()
        for _dp, _dn, files in os.walk(d):
            try:
                _s = normalize._season_or_none(os.path.basename(_dp))
            except Exception:
                _s = None
            for fn in files:
                if fn.lower().endswith(".strm"):
                    pairs = eps_from_filename(fn)
                    if pairs:
                        eps.update(pairs)
                        continue
                    # D2-P2-9：回退——SmartStrm 直接沿用视频名（如「…E01 2160p…strm」不含
                    # SxxExx）。只认 SxxExx 会把这类整季 strm 漏成 0，与 substat._strm_existing
                    # 口径不一致，existing_fast 在两源一致时信任快照 → 漏判已存在集重复转存。
                    try:
                        _ep = normalize._parse_episode(fn)
                    except Exception:
                        _ep = None
                    if _ep:
                        eps.add((_s if _s is not None else 1, int(_ep)))
        if len(eps) > best_n:
            best_n, best = len(eps), eps
    return best if best_n > 0 else None


def _alert_strm_diff(category, target_name, miss_on_strm, extra_on_strm):
    key = (str(category), str(target_name))
    now = int(time.time())
    if now - _DIFF_SEEN.get(key, 0) < 600:
        return
    _DIFF_SEEN[key] = now
    try:
        from core import db
        db.add_notif(
            "warn",
            "STRM 与 123 不一致：%s / %s（strm 缺 %d 集、strm 多 %d 集）" %
            (category, target_name, len(miss_on_strm), len(extra_on_strm)),
            kind="strm_diff", target=target_name)
    except Exception:
        pass


def existing_fast(category, target_name, names=None, file_names=None):
    """执行判缺用的已有集：优先本地 strm 快照；与 123 目录一致则直接用（省一次 123 扫描），
    不一致则回源 existing_episodes 全量校验并写差异告警（123 为权威，避免漏补/重复）。

    names: 剧名别名（定位本地 strm 目录），默认 [target_name]
    file_names: 已列出的 123 目标目录文件名集合；None 才回源 existing_episodes
    """
    names = list(dict.fromkeys([str(n) for n in (names or [target_name]) if str(n or "").strip()]))
    strs = local_strm_existing(category, names)
    if file_names is not None:
        drive, drive_known = set(), True
        for fn in file_names:
            for k in eps_from_filename(fn):
                drive.add(k)
    else:
        drive, drive_known = set(), False

    if strs is None:
        # 本地无 strm：以 123 为准
        if drive_known:
            return drive if drive else set(existing_episodes(category, target_name))
        return set(existing_episodes(category, target_name))

    if drive_known and drive:
        if strs == drive:
            return strs  # 两源一致 → 直接信任快照，省掉回源扫描
        _alert_strm_diff(category, target_name, sorted(drive - strs), sorted(strs - drive))
        return set(existing_episodes(category, target_name))

    # 123 目录为空/未知：回源一次确认，防止 strm 滞后误判
    full = set(existing_episodes(category, target_name))
    if full and full != strs:
        _alert_strm_diff(category, target_name, sorted(full - strs), sorted(strs - full))
        return full
    if full:
        return full
    if strs:
        _alert_strm_diff(category, target_name, [], sorted(strs))
    return full  # 123 权威为空 → 视为缺失
