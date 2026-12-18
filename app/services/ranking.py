"""候选打分排序：对搜索候选按清晰度/完整性/新鲜度评分，选最优再转存。"""
import json
import re
import threading
import datetime

from core import config
from core.state import VIDEO_EXTS, _QMAP
from services import source_pick

_QORDER = {"4320p": 5, "2160p": 4, "1080p": 3, "720p": 2, "576p": 1, "480p": 1}

# 标题严格匹配：去掉年份、画质、字幕、集数、评分等噪音后再比较核心标题。
_TITLE_NOISE_RE = re.compile(
    r"(?i)(?<![a-z0-9])(?:4k|8k|2160p?|1080p?|720p?|576p?|480p?|hdr10?|hdr|dv|dolby\s*vision|"
    r"remux|web[- ]?dl|webrip|blu[- ]?ray|bluray|hevc|h\.?265|h\.?264|avc|aac|dts|truehd|"
    r"atmos|flac|web|hq)(?![a-z0-9])|"
    r"(?:高清|超清|蓝光|原盘|高码率?|简体|繁体|中字|双语|国语|英语|内嵌|外挂|字幕|无水印)",
    re.I,
)


def _core_title(text):
    """返回用于严格匹配的核心标题；只去掉元数据，不做模糊同名。"""
    s = str(text or "").strip()
    if not s:
        return ""
    s = re.sub(r"^[\s🎬🔥📺🎞️]+", "", s)
    # 候选标题常把介绍/标签接在后面，先截断
    s = re.split(r"\s*(?:类型|画质|视频|字幕|大小|分享|评分|豆瓣评分|TMDB评分|更新时间|集数|状态)\s*[:：]", s, 1)[0]
    s = s.split("|")[0]
    # 年份、方括号标签
    s = re.sub(r"[\(（]\s*(?:19|20)\d{2}\s*[\)）]", " ", s)
    s = re.sub(r"[\[【][^\]】]{0,60}[\]】]", " ", s)
    s = _TITLE_NOISE_RE.sub(" ", s)
    # 单集/更新信息
    s = re.sub(r"(?i)\bS\d{1,2}\s*E\d{1,4}\b.*$", " ", s)
    s = re.sub(r"(?i)\bEP?\.?\s*\d{1,4}\b.*$", " ", s)
    s = re.sub(r"第\s*\d{1,4}\s*[集话話回].*$", " ", s)
    s = re.sub(r"(?i)更新(?:至|到)?\s*\d+\s*集?.*$", " ", s)
    s = re.sub(r"(?i)全\s*\d+\s*集.*$", " ", s)
    s = re.sub(r"(?i)完整版|完结|全集", " ", s)
    s = re.sub(r"[\s\-_·:：,，.。!！?？/\\]+", "", s)
    return s.lower()


_ALIAS_CACHE = {"raw": None, "groups": []}

# 内置别名组：同一部剧在不同平台/网盘的常见标题写法，人工确认后才允许互相放行。
_BUILTIN_ALIAS_GROUPS = [
    ["校园之外", "校外", "Off Campus"],
    ["你的友好邻居蜘蛛侠", "你的好邻居蜘蛛侠", "Your Friendly Neighborhood Spider-Man"],
    ["克雷瓦提斯", "克雷瓦提斯-魔兽之王与婴儿与尸之勇者-",
     "クレバテス-魔獣の王と赤子と屍の勇者", "Clevatess"],
]


def _alias_groups():
    """Optional exact alias groups, e.g. TITLE_ALIASES=[["旺达幻视","WandaVision"]]."""
    raw = str(config.g("TITLE_ALIASES", "") or "")
    if _ALIAS_CACHE["raw"] == raw:
        return _ALIAS_CACHE["groups"]
    groups = [list(g) for g in _BUILTIN_ALIAS_GROUPS]
    if raw:
        try:
            data = json.loads(raw)
            if isinstance(data, list):
                groups.extend([g for g in data if isinstance(g, list) and len(g) >= 2])
        except Exception:
            pass
    _ALIAS_CACHE["raw"] = raw
    _ALIAS_CACHE["groups"] = groups
    return groups


def title_matches(query, candidate):
    """严格标题匹配：核心标题必须完全相同（允许候选尾随「第N季」）。
    返回 (ok, score)，score 1.0/0.95/0.0。
    """
    q = _core_title(query)
    c = _core_title(candidate)
    if not q:
        return True, 1.0
    if not c:
        return False, 0.0
    if c == q:
        return True, 1.0
    # 显式别名白名单只放行人工确认过的同剧别名。
    for group in _alias_groups():
        names = {_core_title(x) for x in group}
        if q in names and c in names:
            return True, 0.95
    # 同一剧的「第N季」分享仍允许；其余额外文字一律拒绝，避免「斗破苍穹」冒充「一斩苍穹」。
    if re.fullmatch(re.escape(q) + r"第[0-9一二三四五六七八九十]+季", c):
        return True, 0.95
    return False, 0.0


def _q(name):
    low = (name or "").lower()
    for k, v in _QMAP:
        if k in low:
            return v
    return ""


def _qs(q):
    # 未标分辨率不应稳定低于 720p；给中性档，让标题/做种/体积等信号决定排序。
    return _QORDER.get(q, 3)


def _ep_num(name):
    n = name or ""
    for k, _ in _QMAP:
        n = re.sub(re.escape(k), " ", n, flags=re.I)
    for pat in [r"(?i)S\d{1,2}E(\d{1,4})", r"(?i)\bEP?\.?\s*(\d{1,4})",
                r"第\s*(\d{1,4})\s*[集话話回]", r"[\[\(【]\s*(\d{1,4})\s*[\]\)】]",
                r"^\s*(\d{1,4})[\s\.\-_]*"]:
        m = re.search(pat, n)
        if m:
            try:
                return int(m.group(1))
            except Exception:
                pass
    return None


def _se_ep(name):
    """返回 (season, episode) 元组用于去重；季号取不到按 0。用于 F-P2-7：
    S01E01 与 S02E01 应按 (季,集) 分别计数，而非都塌成集号 1。"""
    n = name or ""
    for k, _ in _QMAP:
        n = re.sub(re.escape(k), " ", n, flags=re.I)
    m = re.search(r"(?i)S(\d{1,2})E(\d{1,4})", n)
    if m:
        return (int(m.group(1)), int(m.group(2)))
    m = re.search(r"(?i)season\s*(\d{1,2}).*?(?:E|EP|第)\s*(\d{1,4})", n)
    if m:
        return (int(m.group(1)), int(m.group(2)))
    e = _ep_num(n)
    if e is None:
        return None
    return (0, e)


def _pub_ts(s):
    if not s:
        return 0
    s = str(s).strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%Y/%m/%d %H:%M:%S", "%Y/%m/%d"):
        try:
            return int(datetime.datetime.strptime(s[:len(datetime.datetime.now().strftime(fmt))], fmt).timestamp())
        except Exception:
            continue
    m = re.search(r"(20\d{2})[-/](\d{1,2})[-/](\d{1,2})", s)
    if m:
        try:
            return int(datetime.datetime(int(m.group(1)), int(m.group(2)), int(m.group(3))).timestamp())
        except Exception:
            pass
    return 0


def features(link, lst):
    """从 share-info 的 list 计算候选特征。"""
    videos = []
    for x in lst or []:
        nm = x.get("fileName") or ""
        ext = nm.rsplit(".", 1)[-1].lower() if "." in nm else ""
        if ext in VIDEO_EXTS:
            videos.append(x)
    sizes = [int(x.get("fileSize") or 0) for x in (lst or [])]
    total = sum(sizes)
    is_pack = bool(lst) and (bool((lst[0] or {}).get("isFolder")) or len(videos) > 1)
    # 清晰度：视频文件名里最好的
    q = ""
    for v in videos:
        qq = _q(v.get("fileName"))
        if _qs(qq) > _qs(q):
            q = qq
    if not q:
        q = _q(link.get("title")) or _q(link.get("note")) or _q(link.get("desc"))
    eps = set()
    _ep_hit = False
    for v in videos:
        se = _se_ep(v.get("fileName"))
        if se is not None:
            eps.add(se)
            _ep_hit = True
    episodes = len(eps) if _ep_hit else (len(videos) if is_pack else 1)
    attrs = source_pick.parse_candidate(link, videos)
    return {"quality": q, "qscore": _qs(q), "is_pack": is_pack, "episodes": episodes,
            "video_count": len(videos), "total_size": total, "pub_ts": _pub_ts(link.get("pubDate")),
            "channel": link.get("channel") or "", "attrs": attrs}


def score(f, pref="quality", now_ts=None, prefer_quality=""):
    import time as _t
    now_ts = now_ts or _t.time()
    fresh = 8 if (f["pub_ts"] and (now_ts - f["pub_ts"]) < 30 * 86400) else 0
    size_gb = (f["total_size"] or 0) / (1024 ** 3)
    if pref == "completeness":
        base = f["episodes"] * 6 + f["qscore"] * 40
    elif pref == "size":
        base = min(size_gb, 200) * 0.8 + f["qscore"] * 30 + f["episodes"] * 2
    else:  # quality
        base = f["qscore"] * 100 + f["episodes"] * 2 + (30 if f["is_pack"] else 0)
    if prefer_quality and prefer_quality != "auto":
        want = _qs(prefer_quality)
        if want:
            if f["qscore"] == want:
                base += 500
            elif f["qscore"] > want:
                base += 150
            elif f["qscore"] == want - 1:
                base += 60
            else:
                base -= 80
    return round(base + fresh, 2)


# share-info 探测期的上游异常收集器：rank_candidates 内部吞异常（单条失败不影响
# 其它候选），但"全部候选都因上游 500/超时失败"与"候选真的都失效"必须区分开，
# 否则 run_pan 会把上游故障当 no_source 记 12 小时退避。transfer 侧读这个列表补记。
# 用 thread-local：预演计算会在线程池里并发跑多个订阅，共用一份列表会互相串味
# （A 订阅的上游 500 被记到 B 订阅头上 → B 被误判 source_error）。
_INFO_TLS = threading.local()


def _info_list():
    lst = getattr(_INFO_TLS, "errs", None)
    if not isinstance(lst, list):
        lst = []
        _INFO_TLS.errs = lst
    return lst


def info_errors():
    """返回当前线程最近一次 rank_candidates 期间记录的上游异常（最多 20 条）。"""
    return list(_info_list())


# 只有"传输层/服务端"类失败才算上游异常；"分享为空""提取码错误"这类是候选本身失效，
# 属于真正的 no_source，必须继续走 12 小时退避，不能被当成源故障反复重试。
_UPSTREAM_RE = re.compile(
    r"(?i)http\s*error|timed?\s*out|timeout|connection|refused|reset|unreachable|"
    r"temporarily|too\s+many\s+requests|\b(?:403|429|500|502|503|504)\b|"
    r"未登录|登录失败|鉴权失败|unauthorized|forbidden|"
    r"频繁|稍后再试|稍后重试|"
    r"请求失败|超时|服务不可用|连接失败|网络")


def _info_fail(exc):
    try:
        msg = str(exc)[:120]
    except Exception:
        msg = "unknown"
    if not msg or not _UPSTREAM_RE.search(msg):
        return
    lst = _info_list()
    if len(lst) < 20:
        lst.append(msg)


def clear_info_errors():
    _info_list().clear()


def _pan123_lst(sc, rc):
    """123 直连预览 → 转成 CloudSaver list 形状（支持单文件分享）。

    返回 (lst, err, biz)：拿不到 list 时 err 为 123 直连给出的原因（可能为空）；
    biz=True 表示原因来自 123 分享接口的结构化业务失败（非异常），biz=False 表示
    调用抛异常或静默空树。不在此处记上游异常，由 rank_candidates 结合直连结果统一判定，
    避免 CloudSaver 500 包装失效分享时被提前记成源故障或重复计数。
    """
    err = ""
    biz = False
    try:
        from integrations import pan123
        pv = pan123.preview_share(sc, rc or "")
        if isinstance(pv, dict):
            tl = pv.get("tree") or []
            if not tl:
                err = str(pv.get("error") or "")
                biz = bool(err)
        else:
            tl = []
    except Exception as e:
        err = str(e)
        tl = []
    if not tl:
        return None, err, biz
    return [{"fileName": n.get("name") or "", "fileSize": n.get("size") or 0,
             "isFolder": bool(n.get("isDir"))} for n in tl], "", False


def rank_candidates(cands, topk=8, pref="quality", prefer_quality="", query=""):
    """对候选逐个查 share-info 打分。返回 (valid_sorted, scored_all)。

    query 非空时先做严格标题匹配，近似标题/错标分享直接淘汰。
    """
    from integrations import pan
    _info_list().clear()
    scored = []
    try:
        sp_settings = source_pick.get_settings()
    except Exception:
        sp_settings = dict(source_pick.DEFAULT_SETTINGS)
    # P1：先按标题匹配度/已有信号做一次排序再截断，避免候选多于 topk 时"截断发生在
    # 打分之前"——原来直接对 (cands)[:topk] 截断，若列表未按相关性排序会漏掉更好的
    # 候选（top 之外的真命中被丢弃 → 漏转 + 12h 退避）。这里对明显标题不匹配的往后放，
    # 命中关键词/标题完全等价的往前放，再用原 topk 作为打分上限。
    _cands = list(cands or [])
    if query:
        def _pre_rank(c):
            texts = [x for x in (c.get("title") or "", c.get("note", ""), c.get("desc", "")) if x]
            best = 0.0
            _hit = 0
            for x in texts:
                try:
                    ok, tm = title_matches(query, x)
                except Exception:
                    ok, tm = False, 0.0
                if ok:
                    _hit = 1
                if tm > best:
                    best = tm
            return (_hit, best)
        try:
            _cands.sort(key=_pre_rank, reverse=True)
        except Exception:
            pass
    for c in _cands[:max(0, int(topk))]:
        sc = c.get("shareCode")
        if not sc:
            continue
        item = {"shareCode": sc, "receiveCode": c.get("receiveCode", ""),
                "title": c.get("title") or c.get("note") or "", "channel": c.get("channel") or ""}
        if query:
            texts = [x for x in (item["title"], c.get("note", ""), c.get("desc", "")) if x]
            matched = [(x, title_matches(query, x)) for x in texts]
            tm = max([m[1][1] for m in matched] or [0.0])
            ok = any(m[1][0] for m in matched)
            item["title_match"] = round(tm, 2)
            if not ok:
                item.update({"valid": False, "err": "标题不匹配：%s" % item["title"][:60]})
                scored.append(item)
                continue
        cs_err = ""
        try:
            info = pan.cs_share_info(sc, c.get("receiveCode", ""))
            data = info.get("data") if isinstance(info, dict) else None
            lst = data.get("list") if isinstance(data, dict) else None
        except Exception as e:
            lst = None
            cs_err = str(e)
        if not lst:
            # 123 单文件分享：CloudSaver 只解析文件夹分享 / 也可能直接 500 → 改走 123 直连预览
            lst, direct_err, direct_biz = _pan123_lst(sc, c.get("receiveCode", ""))
            if lst:
                item["via"] = "123"
            else:
                # 123 直连是候选是否失效的权威判断：CloudSaver 对失效分享也会抛 500，
                # 不能拿它的异常直接当上游故障。直连给出结构化业务失败且不属于上游/
                # 限流/鉴权类文案时，视为候选失效（不记源故障）；其余情况（直连抛异常、
                # 上游/限流文案、静默空树）按上游异常记一次，优先采用直连原因。
                _why = (direct_err or cs_err or "无 list")[:80]
                _authoritative_dead = bool(direct_err and direct_biz
                                           and not _UPSTREAM_RE.search(direct_err))
                if not _authoritative_dead:
                    _before = len(_info_list())
                    if direct_err:
                        _info_fail(RuntimeError(direct_err))
                    if cs_err and len(_info_list()) == _before:
                        _info_fail(RuntimeError(cs_err))
                item.update({"valid": False, "err": _why})
                try:
                    source_pick.record_share(sc, c.get("channel") or "未知", False,
                                             _why, source="probe")
                except Exception:
                    pass
                scored.append(item)
                continue
        f = features(c, lst)
        try:
            sp = source_pick.score_share(c, f, settings=sp_settings)
            base = score(f, pref, prefer_quality=prefer_quality) + (100 if query else 0)
            item.update({"valid": True, "score": round(base + sp["adjust"], 2),
                         "quality": f["quality"], "episodes": f["episodes"],
                         "is_pack": f["is_pack"], "total_size": f["total_size"],
                         "attrs": sp["attrs"], "score_parts": sp["parts"],
                         "reasons": sp["reasons"], "health": sp["health"],
                         "blocked": sp["blocked"], "lst": lst})
            source_pick.record_share(sc, c.get("channel") or "未知", True,
                                     source="probe")
        except Exception:
            item.update({"valid": True,
                         "score": score(f, pref, prefer_quality=prefer_quality) + (100 if query else 0),
                         "quality": f["quality"], "episodes": f["episodes"],
                         "is_pack": f["is_pack"], "total_size": f["total_size"],
                         "lst": lst})
        scored.append(item)
    valid = [x for x in scored if x.get("valid")]
    valid.sort(key=lambda x: -x.get("score", 0))
    if sp_settings.get("skip_failed"):
        healthy = [x for x in valid if not x.get("blocked")]
        if healthy:
            valid = healthy
    return valid, scored


def fmt_ep_range(nums):
    """[11,12,13,20] -> 'E11–E13,E20' 紧凑表示。"""
    nums = sorted(set(int(n) for n in nums))
    if not nums:
        return ""
    out = []
    start = prev = nums[0]
    for n in nums[1:]:
        if n == prev + 1:
            prev = n
            continue
        out.append(("E%02d" % start) if start == prev else ("E%02d–E%02d" % (start, prev)))
        start = prev = n
    out.append(("E%02d" % start) if start == prev else ("E%02d–E%02d" % (start, prev)))
    return ",".join(out)


def tree_features(tree):
    """从 preview 树(含嵌套文件夹)统计真实集数与清晰度。"""
    videos = []
    for n in (tree or []):
        if n.get("isDir"):
            continue
        nm = n.get("name") or ""
        ext = nm.rsplit(".", 1)[-1].lower() if "." in nm else ""
        if ext in VIDEO_EXTS:
            videos.append(nm)
    q = ""
    eps = set()
    _ep_hit = False
    for nm in videos:
        qq = _q(nm)
        if _qs(qq) > _qs(q):
            q = qq
        se = _se_ep(nm)
        if se is not None:
            eps.add(se)
            _ep_hit = True
    return {"quality": q, "episodes": len(eps) if _ep_hit else len(videos),
            "video_count": len(videos)}
