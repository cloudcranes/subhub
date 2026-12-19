"""命名 / 剧集规范化（纯逻辑 + CD2 改名）。"""
import re

from core.state import VIDEO_EXTS, _QMAP, _CN_NUM
from core import config, log
from integrations import cd2, pan123
# A-21：改为依赖独立 naming 模块，解除对 services.transfer 的依赖（normalize ↔ transfer 不再双向）。
from services.naming import _sub_keyword


def _num(s):
    s = str(s).strip()
    if s.isdigit():
        return int(s)
    if s == "十":
        return 10
    if s.startswith("十"):
        return 10 + _CN_NUM.get(s[1:], 0)
    if s.endswith("十"):
        return _CN_NUM.get(s[:-1], 1) * 10
    if "十" in s:
        a, b = s.split("十", 1)
        return _CN_NUM.get(a, 1) * 10 + (_CN_NUM.get(b, 0) if b else 0)
    return _CN_NUM.get(s, None)


_CN_DIGIT = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
             "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_CN_UNIT = {"十": 10, "百": 100, "千": 1000}


def _cn2int(s):
    """中文数字转整数，支持 十/百/千 组合（三百六十 → 360）。无法解析返回 0。

    长番常用「第三百六十话」这种写法，纯 `第\\d+集` 匹配不到，会整条被当成未识别文件。
    """
    s = str(s or "").strip()
    if not s:
        return 0
    if s.isdigit():
        return int(s)
    total, cur = 0, 0
    for ch in s:
        if ch in _CN_DIGIT:
            cur = _CN_DIGIT[ch]
        elif ch in _CN_UNIT:
            unit = _CN_UNIT[ch]
            if cur == 0:
                cur = 1
            total += cur * unit
            cur = 0
        else:
            return 0
    return total + cur


def _season_marker(s):
    """识别季标记，返回 int（保留 0）；无季标记返回 None。"""
    s = s or ""
    m = re.search(r"第\s*([一二三四五六七八九十百\d]+)\s*季", s)
    if m:
        n = _num(m.group(1))
        return int(n) if n is not None else 0
    m = re.search(r"(?i)(?:^|[^a-z])S(\d{1,2})(?![0-9])", s)
    if m:
        return int(m.group(1))
    m = re.search(r"(?i)(?:^|[^a-z])season\s*[.\-_]?\s*(\d{1,2})(?![0-9])", s)
    if m:
        return int(m.group(1))
    m = re.search(r"(?i)(?:^|[^a-z])(\d{1,2})(?:st|nd|rd|th)\s+season\b", s)
    if m:
        return int(m.group(1))
    return None


def _parse_season(name):
    s = _season_marker(name)
    return s if s is not None else 1


def _season_or_none(name):
    """严格季号解析：只有命中季标记才返回 int（**保留 0**），否则返回 None。

    与 `_parse_season` 的区别：后者无季标记时兜底 1，导致调用方无法区分
    「没有季标记」与「第 1 季」，`0 or x` 会把 Season 0（特别篇）吞成正片 S01。
    需要继承父目录季号的场景（如 `Season 2/Extras/`）必须用本函数。
    """
    return _season_marker(name)


def _parse_quality(name):
    low = (name or "").lower()
    for k, v in _QMAP:
        if k in low:
            return v
    return ""


# 显式 SxxExx：命中即采信，不做清晰度/年份数值过滤（否则「火影 S01E360」「柯南 S01E1997」
# 这类真实集号会被 _bad / 1900-2099 误杀）。模糊模式（裸数字、方括号等）仍需过滤。
_EP_EXPLICIT_RE = re.compile(
    r"(?i)S\d{1,2}\s*[.\-_ ]?\s*(?:Episode|EP|E)\.?\s*(\d{1,4})")
_EP_WORD_EXPLICIT_RE = re.compile(
    r"(?i)\bseason\s*[.\-_]?\s*\d{1,2}\b[\s._\-]*(?:Episode|EP|E)\.?\s*(\d{1,4})")
_EP_RANGE_RE = re.compile(r"(?i)S\d{1,2}\s*[.\-_ ]?\s*E(\d{1,4})\s*[-–—~]\s*(E)?(\d{1,4})(?!\d)")
_EP_BARE_RANGE_RE = re.compile(
    r"(?i)(?:^|[^a-z])(?:Episode|EP|E)\.?\s*(\d{1,4})\s*[-–—~]\s*((?:Episode|EP|E)\.?)?\s*(\d{1,4})(?!\d)")
_EP_CN_RANGE_RE = re.compile(
    r"第\s*([零〇一二三四五六七八九十百千两\d]{1,9})\s*[-–—~至到]\s*"
    r"([零〇一二三四五六七八九十百千两\d]{1,9})\s*[集话話回期]")
_EP_BAD_NUMS = {480, 720, 1080, 1440, 2160, 4320, 576, 360}


def _parse_episode_range(name):
    """识别多集连写 `S01E02 - E03` / `S01E02-E03` / `E02-E03` / `第5-6集`，返回 (start, end)。

    第二个数字带 E 前缀时直接采信；不带 E 前缀时必须是安全数值（排除清晰度与年份），
    避免把 `S01E104 - 2160p` 误判成区间。区间跨度上限 12 集，防止异常命名炸开。
    """
    n = name or ""
    m = _EP_RANGE_RE.search(n)
    if m:
        try:
            start = int(m.group(1))
            end = int(m.group(3))
        except Exception:
            return None
        if end <= start or end - start > 12:
            return None
        if not m.group(2):
            if end in _EP_BAD_NUMS or 1900 <= end <= 2099:
                return None
        return (start, end)
    m = _EP_CN_RANGE_RE.search(n)
    if m:
        try:
            start = _cn2int(m.group(1))
            end = _cn2int(m.group(2))
        except Exception:
            start, end = 0, 0
        if not start or not end or end <= start or end - start > 12:
            return None
        return (start, end)
    m = _EP_BARE_RANGE_RE.search(n)
    if m:
        try:
            start = int(m.group(1))
            end = int(m.group(3))
        except Exception:
            return None
        if start <= 0 or end <= start or end - start > 12:
            return None
        if not m.group(2) and (end in _EP_BAD_NUMS or 1900 <= end <= 2099):
            return None
        return (start, end)
    return None


def _parse_episode(name):
    n = name or ""
    for _rex in (_EP_EXPLICIT_RE, _EP_WORD_EXPLICIT_RE):
        m = _rex.search(n)
        if m:
            try:
                return int(m.group(1))
            except Exception:
                pass
    # 去掉清晰度 token，避免把 2160 当成集数
    n2 = n
    for k, _ in _QMAP:
        n2 = re.sub(re.escape(k), " ", n2, flags=re.I)
    # 常见分辨率/年份数值，排除被误当成集数
    _bad = _EP_BAD_NUMS
    # 显式「第N集/话/回/期」（含中文数字）：后缀已经声明这是集号，不再套清晰度/年份过滤，
    # 否则「第三百六十话」「第1997话」这类长番会被 360 / 1900-2099 规则误杀。
    mcn = re.search(r"第\s*([零〇一二三四五六七八九十百千两]{1,9}|\d{1,4})\s*[集话話回期]", n2)
    if mcn:
        v = _cn2int(mcn.group(1))
        if v:
            return v
    for pat in [r"(?i)S\d{1,2}E(\d{1,4})",
                r"(?i)S\d{1,2}\s*[.\-_]\s*(\d{1,4})(?!\d)",
                r"(?i)\bEpisode\s*\.?\s*(\d{1,4})",
                r"(?i)\bEP?\.?\s*(\d{1,4})",
                r"第\s*(\d{1,4})\s*[集话話回期]",
                r"[\[\(【]\s*(\d{1,4})(?:v\d+)?\s*[\]\)】]",
                r"^\s*(\d{1,4})(?:v\d+)?[\s\.\-_]*",
                # 字幕组常见写法："] 01 ["（"[ANi] 01 [1080P]…"）、"S2 - 01"、"- 12 ["
                r"\]\s*(\d{1,3})(?:v\d+)?\s*\[",
                r"(?i)\bS\d{1,2}\s*[-–—]\s*(\d{1,3})(?:v\d+)?\b",
                r"[-–—]\s*(\d{1,3})(?:v\d+)?\s*\["]:
        m = re.search(pat, n2)
        if m:
            try:
                v = int(m.group(1))
            except Exception:
                continue
            if v in _bad:
                continue
            # 年份（1900–2099）常以 (1996) 形式出现在剧名里，不能当成集号，
            # 否则「名侦探柯南 (1996)- S01E1997」这类会把电影年份误解析为第 1997 集。
            if 1900 <= v <= 2099:
                continue
            return v
    return None


def _ep_newname(title, season, episode, quality, ext, tmpl):
    tmpl = tmpl or "{title} S{season:02d}E{episode:02d} {quality}.{ext}"
    try:
        s = tmpl.format(title=title, season=int(season), episode=int(episode),
                        quality=quality or "", ext=ext)
    except Exception:
        s = "%s S%02dE%02d %s.%s" % (title, int(season), int(episode), quality or "", ext)
    s = re.sub(r"\s+", " ", s).strip()
    s = s.replace(" .", ".").strip()
    return s


def _normalize_episodes(sub, folder_path, title=None, apply=True):
    """把文件夹(及其 Season 子目录)内的剧集文件按 剧名+SxxExx+清晰度 规范化重命名。
    剧名取关键词，季/集/清晰度自动从目录名与文件名解析。返回 (说明, [{from,to,ok}])。"""
    title = (title or _sub_keyword(sub) or sub.get("name") or "").strip()
    title = re.sub(r"\s*[（(]\s*\d{4}\s*[)）]\s*$", "", title).strip() or title
    tmpl = sub.get("ep_template")
    folder_path = folder_path.rstrip("/")
    try:
        top = cd2.list_dir(folder_path, force=True).get("files", []) or []
    except Exception as e:
        log.err("normalize.list_dir", e, folder_path)
        return ("集名规范化：列目录失败 %s" % e), []
    folder_season = _parse_season(folder_path.rsplit("/", 1)[-1])
    # 处理根目录直属文件 + 一层 Season 子目录
    targets = [(folder_path, folder_season, [f for f in top if not f.get("isDirectory")])]
    for f in top:
        if f.get("isDirectory"):
            subp = folder_path + "/" + (f.get("name") or "")
            try:
                sf = cd2.list_dir(subp, force=True).get("files", []) or []
            except Exception as e:
                log.err("normalize.list_subdir", e, subp)
                sf = []
            targets.append((subp, (_season_or_none(f.get("name") or "") if _season_or_none(f.get("name") or "") is not None else folder_season),
                            [x for x in sf if not x.get("isDirectory")]))
    plans = []  # (dirpath, old, new)
    try:
        from services import episode_numbering as _numbering
        _resolver = _numbering.Resolver(sub or {})
    except Exception:
        _resolver = None
    for dirpath, season, files in targets:
        for f in files:
            name = f.get("name") or ""
            ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
            if ext not in VIDEO_EXTS:
                continue
            ep = _parse_episode(name)
            if ep is None:
                continue
            rng = _parse_episode_range(name)
            _start = rng[0] if rng else ep
            _end = rng[1] if rng else None
            _season_in = _season_or_none(name)
            _known = _season_in is not None
            _target_s = _season_in if _known else season
            if _resolver is not None:
                try:
                    rr = _resolver.resolve(
                        _season_in if _known else None, _start,
                        season_known=_known)
                    if rr and not rr.get("skipped") and int(rr.get("episode") or 0) > 0:
                        if rr.get("season") not in (None, ""):
                            _target_s = int(rr.get("season"))
                        if _end is not None:
                            _end = int(rr["episode"]) + (_end - _start)
                        _start = int(rr["episode"])
                except Exception:
                    pass
            ep = _start
            quality = _parse_quality(name)
            new = _ep_newname(title, _target_s, ep, quality, ext, tmpl)
            plans.append((dirpath, name, new))
    if not apply:
        return ("集名规范化(预演)：%d 个文件待改名" % len(plans)), \
               [{"from": "%s/%s" % (d.rsplit("/", 1)[-1], a), "to": b, "ok": None} for d, a, b in plans]
    done = []
    for dirpath, old, new in plans:
        if old == new:
            done.append({"from": old, "to": new, "ok": True})
            continue
        rp = cd2.rename_file(dirpath + "/" + old, new)
        done.append({"from": old, "to": new, "ok": bool(rp.get("success")),
                     "err": rp.get("error") or rp.get("errmsg")})
    n_ok = sum(1 for d in done if d.get("ok"))
    sample = "；".join("%s → %s" % (d["from"], d["to"]) for d in done[:3])
    return ("集名规范化：%d/%d 个成功" % (n_ok, len(done)) + (("，例：" + sample) if sample else "")), done


# ===== 用户标准剧集目录树（2026-11-24）=====
_YEAR_RE = re.compile(r"(?<!\d)((?:19|20)\d{2})(?!\d|[pP])")
_QUAL_CUT_RE = re.compile(r"(?i)(?:\b(?:4320p|2160p|1080p|720p|576p|480p|4k|web[- .]?dl|webrip|bluray|blu[- .]?ray|hdr10\+?|hdr|dovi|dolby|h\.?26[45]|x26[45]|hevc|avc|ddp?\d?(?:\.\d)?|aac|atmos|vinenc|nf|amzn|blacktv|proper|repack)\b)")


def _year_of(*names):
    for n in names:
        if not n:
            continue
        m = _YEAR_RE.search(str(n))
        if m:
            return m.group(1)
    return None


_TITLE_JUNK_RE = re.compile(
    r"(?i)(?:^|\s)[\[【][^\]】]{0,40}[\]】]"          # 字幕组方括号：[LoliHouse] …
    r"|www\.\S+|\S+@\S+"                              # 网址 / 邮箱式组名
    r"|字幕组|中英双字|国语配音|内封|内嵌|中字|简繁")
_TITLE_EPTAIL_RE = re.compile(r"(?i)^E?\d{1,4}$")


def _ep_title(name):
    """从文件名提取集标题：显式 SxxExx 之后、清晰度/编码/来源标记之前。

    无显式 SxxExx 时无法可靠定位标题段（fansub 命名会回退整串，与剧名重复），一律返回空串；
    标题与集号重复（`S01E315 - 315 - 1080p` → `315`）、多集尾巴（`E03`）、纯数字/纯符号、
    字幕组残留（`[LoliHouse] …`）一律清洗为空，避免噪声落进目标名。
    """
    stem = (name or "").rsplit(".", 1)[0]
    m = re.search(r"(?i)S\d{1,2}E\d{1,4}", stem)
    if not m:
        return ""
    tail = stem[m.end():]
    tail = re.sub(r"^[\s._\-–—]+", "", tail)
    tail = _QUAL_CUT_RE.split(tail)[0]
    tail = _TITLE_JUNK_RE.sub(" ", tail)
    tail = re.sub(r"[._]+", " ", tail)
    tail = re.sub(r"\s+", " ", tail).strip(" -_[]()（）")
    if not tail or _TITLE_EPTAIL_RE.match(tail) or re.fullmatch(r"[\d\W]+", tail):
        return ""
    return tail


def _infer_quality(name, size=0):
    q = _parse_quality(name)
    if q:
        return q
    try:
        size = int(size or 0)
    except Exception:
        size = 0
    if size >= 3 * 1024 ** 3:
        return "2160p"
    if size >= 300 * 1024 ** 2:
        return "1080p"
    return ""


_STD_TMPL_KEYS = ("show", "year", "season", "episode", "title", "quality", "ext")
_YEAR_TAIL_RE = re.compile(r"\s*[（(]\s*((?:19|20)\d{2})\s*[)）]\s*$")


def subscription_year(sub):
    """订阅年份：名称尾部已有年份优先，否则按 tmdb_id 直查 TMDB。

    只认 `tmdb_id` 直查结果，不按标题搜索猜年份（避免同名翻拍误配）；任何异常/缺 key
    一律返回空串，由调用方降级原名，不阻塞转存。
    """
    if not isinstance(sub, dict):
        return ""
    nm = str(sub.get("name") or "").strip()
    m = _YEAR_TAIL_RE.search(nm)
    if m:
        return m.group(1)
    try:
        tid = int(sub.get("tmdb_id") or 0)
    except Exception:
        tid = 0
    if tid <= 0:
        return ""
    title = str(sub.get("keyword") or nm or "").strip()
    mt = "movie" if str(sub.get("media_type") or "").strip().lower() == "movie" else "tv"
    try:
        from services import tmdb
        d = tmdb.details(title, mt, tid) or {}
    except Exception:
        return ""
    y = str(d.get("year") or "").strip()
    return y if re.fullmatch(r"(?:19|20)\d{2}", y) else ""


def subscription_show_name(sub, name=None):
    """订阅新建目录/目标名：`剧名 (年份)`（半角括号 + 单空格）。

    名称尾部已有括号年份（半角/全角）时原样保留；无年份且能由 tmdb_id 取到年份时补
    ` (YYYY)`；取不到年份返回原名，绝不臆测。
    """
    raw = name if name is not None else (
        (sub or {}).get("name") if isinstance(sub, dict) else "")
    raw = str(raw or "").strip()
    if not raw:
        return raw
    if _YEAR_TAIL_RE.search(raw):
        return raw
    year = subscription_year(sub)
    if not year:
        return raw
    return "%s (%s)" % (raw, year)


def dir_match_rank(nm, target):
    """已有目录名 nm 与目标名 target 的匹配度。

    返回 2=完全同名，1=同剧名同年份（兼容半/全角括号与空格）/无年份目标命中带年份同名，
    0=无年份目标的前缀别名，None=不匹配。target 带括号年份时绝不把不同年份的同名目录
    （翻拍/续作）合并进来；无年份 target 保持旧的前缀兜底行为。
    """
    nm = str(nm or "").strip()
    target = str(target or "").strip()
    if not nm or not target:
        return None
    if nm == target:
        return 2
    tm = _YEAR_TAIL_RE.search(target)
    if tm:
        ty = tm.group(1)
        tb = target[:tm.start()].strip()
        nm_m = _YEAR_TAIL_RE.search(nm)
        if nm_m:
            if nm[:nm_m.start()].strip() == tb and nm_m.group(1) == ty:
                return 1
            return None
        if nm == tb:
            return 0
        return None
    nm_m = _YEAR_TAIL_RE.search(nm)
    if nm_m and nm[:nm_m.start()].strip() == target:
        return 1
    if nm.startswith(target + " ") or nm.startswith(target + "(") or nm.startswith(target + "（"):
        return 0
    return None


def pick_existing_dir(names, target):
    """从已有目录名列表挑匹配 target 的最佳目录名；精确 > 同年份 > 无年份原名/前缀别名。"""
    best = None
    for nm in names or []:
        r = dir_match_rank(nm, target)
        if r is None:
            continue
        if best is None or r > best[0]:
            best = (r, nm)
            if r == 2:
                break
    return best[1] if best else None


def _clean_name_part(s):
    """文件名片段清洗：去掉 / 与 NUL（会破坏 123 路径），压缩空白。"""
    s = str(s or "").replace("\x00", " ").replace("/", " ")
    return re.sub(r"\s+", " ", s).strip()


def _std_name(show, season, episode, title, quality, ext, template=None, year=None,
              episode_end=None):
    """标准集文件名：`剧名 (年份) - SxxExx - 标题 [清晰度].ext`。

    template 支持 {show}/{year}/{season}/{episode}/{title}/{quality}/{ext}；
    不含 {show} 时自动前缀 `剧名 - `，不含 {ext} 时自动补扩展名。
    show 可能已带 `(年份)`（reorganize_show 传入的就是带年份的 show），此处统一拆解，
    保证不会出现两个年份。格式异常一律回退默认格式，不抛异常。
    episode_end 给定时输出多集连写 `S01E02-E03`（end 必须大于 start，否则忽略）。
    """
    show = _clean_name_part(show)
    m = _YEAR_TAIL_RE.search(show)
    if m:
        show_base = show[:m.start()].strip() or show
        yr = str(year or "").strip() or m.group(1)
    else:
        show_base = show
        yr = str(year or "").strip() or (_year_of(show) or "")
    disp = ("%s (%s)" % (show_base, yr)) if (show_base and yr) else (show_base or show)
    try:
        season = int(season)
        episode = int(episode)
    except Exception:
        season, episode = 0, 0
    try:
        ep_end = int(episode_end) if episode_end is not None else 0
    except Exception:
        ep_end = 0
    if ep_end <= episode:
        ep_end = 0
    ext = _clean_name_part(ext).lstrip(".").lower() or "mp4"
    title = _clean_name_part(title)
    quality = _clean_name_part(quality)

    def _default():
        if ep_end:
            head = "%s - S%02dE%02d-E%02d" % (disp, season, episode, ep_end)
        else:
            head = "%s - S%02dE%02d" % (disp, season, episode)
        q = ("[%s]" % quality) if quality else ""
        if title and q:
            return "%s - %s %s" % (head, title, q)
        if title:
            return "%s - %s" % (head, title)
        if q:
            return "%s %s" % (head, q)
        return head

    s = ""
    if template:
        try:
            t = str(template)
            s = t.format(show=disp, year=yr, season=season, episode=episode,
                         title=title, quality=quality, ext=ext, episode_end=ep_end or "")
            if "{show}" not in t:
                s = (disp + " - " + s) if disp else s
            if "{ext}" not in t:
                s = s.rstrip(" .") + "." + ext
        except Exception:
            s = ""
    if not s:
        s = _default() + "." + ext
    s = _clean_name_part(s).replace(" .", ".")
    s = re.sub(r"\s*-\s*-\s*", " - ", s)
    return s or ("S%02dE%02d.%s" % (season, episode, ext))


def _with_version(name, n):
    """在扩展名之前插入 ` (vN)` 版本后缀，用于同集多版本的同名消解。"""
    stem, dot, ext = (name or "").rpartition(".")
    if not dot:
        return "%s (v%d)" % (name or "", n)
    return "%s (v%d).%s" % (stem, n, ext)


def assign_target_names(show, year, items, template=None):
    """为一组剧集文件分配唯一目标名，返回 {file_id: target_name}。

    items: [{file_id, name, size, season, episode, episode_end, quality, ext}]。
    目标名冲突（典型是同集多版本）时排序取 rank：size 降序 → 当前名已等于目标名的优先 → name 升序；
    rank 0 保持无后缀，rank ≥1 加 ` (v2)` / ` (v3)`。
    「已等于目标名的优先」是幂等关键：改名后再跑，v2 那份算出的目标名仍是无后缀 base，
    但它当前名不等于 base，因此继续排第二、继续拿到 (v2)，不会来回翻转。
    审计（library_audit）与执行（reorganize_show）必须共用本函数，否则审计会永远报命名不符。
    """
    groups = {}
    for it in (items or []):
        if not isinstance(it, dict):
            continue
        nm = it.get("name") or ""
        try:
            season = int(it.get("season")) if it.get("season") is not None else 1
        except Exception:
            season = 1
        ep = it.get("episode")
        try:
            ep = int(ep) if ep is not None else 0
        except Exception:
            ep = 0
        ep_end = it.get("episode_end")
        ext = it.get("ext") or (nm.rsplit(".", 1)[-1] if "." in nm else "mp4")
        base = _std_name(show, season, ep, _ep_title(nm), it.get("quality") or "", ext,
                         template=template, year=year, episode_end=ep_end)
        groups.setdefault(base, []).append(it)
    out = {}
    for base, lst in groups.items():
        if len(lst) == 1:
            out[str(lst[0].get("file_id"))] = base
            continue
        lst.sort(key=lambda p: (-int(p.get("size") or 0),
                                0 if str(p.get("name") or "") == base else 1,
                                str(p.get("name") or "")))
        for idx, it in enumerate(lst):
            out[str(it.get("file_id"))] = base if idx == 0 else _with_version(base, idx + 1)
    return out


def _pan_items(parent_id):
    try:
        return pan123._list_dir(parent_id) or []
    except Exception:
        return []


def _pan_items_strict(parent_id):
    """严格列举：失败或被截断时抛错，绝不返回 []。

    _pan_items 的宽松版会把「123 限流/网络失败/翻页截断」当成空目录返回 []；
    用于删除（trash_item）判定时，这会把仍含残留文件的目录误判为空目录而整体删除，
    且外层 `except: pass` 把错误吞掉、无日志。破坏性路径必须走本函数。
    """
    items = pan123._list_dir(parent_id) or []
    try:
        if getattr(pan123, "last_list_truncated", lambda: False)():
            raise RuntimeError("目录 %s 列举被截断，无法确认是否为空" % parent_id)
    except RuntimeError:
        raise
    except Exception:
        pass
    return items


def _pan_find_dir(parent_id, name):
    items = _pan_items(parent_id)
    best = None
    for it in items:
        if int(it.get("Type") or 0) != 1:
            continue
        nm = it.get("FileName") or ""
        r = dir_match_rank(nm, name)
        if r is None:
            continue
        if best is None or r > best[0]:
            best = (r, it)
            if r == 2:
                break
    return best[1] if best else None


def _pan_collect(dir_id, dir_name, depth=0):
    """递归收集目录内视频（最多 2 层子目录），返回 (file_item, season_hint) 列表。"""
    out = []
    try:
        items = _pan_items(dir_id)
    except Exception:
        return out
    for it in items:
        isdir = int(it.get("Type") or 0) == 1
        if isdir:
            if depth < 2:
                out.extend(_pan_collect(str(it.get("FileId")), it.get("FileName") or "", depth + 1))
            continue
        nm = it.get("FileName") or ""
        ext = nm.rsplit(".", 1)[-1].lower() if "." in nm else ""
        if ext in VIDEO_EXTS:
            out.append((it, dir_name, depth, dir_id))
    return out


def _pan_collect_sidecars(dir_id, dir_name, depth=0):
    """递归收集目录内非视频文件（nfo/海报/字幕/bif 等），返回 (file_item, dir_name, depth, dir_id)。

    .strm 是播放指针（由 SmartStrm 生成），不是元数据附件，一律不动。
    """
    out = []
    try:
        items = _pan_items(dir_id)
    except Exception:
        return out
    for it in items:
        isdir = int(it.get("Type") or 0) == 1
        if isdir:
            if depth < 2:
                out.extend(_pan_collect_sidecars(str(it.get("FileId")), it.get("FileName") or "", depth + 1))
            continue
        nm = it.get("FileName") or ""
        ext = nm.rsplit(".", 1)[-1].lower() if "." in nm else ""
        if ext in VIDEO_EXTS or ext == "strm":
            continue
        out.append((it, dir_name, depth, dir_id))
    return out


# sidecar 后缀约定：-thumb（媒体工具缩略图）、-320-10（媒体工具缓存图）。
# 这类后缀跟视频一一对应，改名时必须保留，否则媒体工具认不出配套文件。
_SIDECAR_SUFFIX_RE = re.compile(r"(-thumb|-\d{2,4}-\d{1,3})$")


def _stem_of(name):
    """去掉最后一个扩展名，得到文件主名。"""
    nm = str(name or "")
    return nm.rsplit(".", 1)[0] if "." in nm else nm


def _sidecar_new_name(old_name, stem):
    """按新的视频文件名推导 sidecar（nfo/字幕/海报）的新名字，保持后缀语义。

    -thumb / -320-10 这类后缀是 Emby 等媒体工具的约定，必须跟着视频一起保留；
    清晰度、字幕组这类前缀由视频名承载，sidecar 直接沿用新 stem。
    """
    old_name = str(old_name or "")
    ext = old_name.rsplit(".", 1)[-1].lower() if "." in old_name else ""
    base = old_name[:-(len(ext) + 1)] if ext else old_name
    m = _SIDECAR_SUFFIX_RE.search(base or "")
    suf = m.group(1) if m else ""
    if ext:
        return "%s%s.%s" % (stem, suf, ext)
    return "%s%s" % (stem, suf)


def _sidecar_episode(name):
    """从 sidecar 文件名解析 (season, episode)；解析不出返回 None。"""
    nm = str(name or "")
    ep = _parse_episode(nm)
    if ep is None:
        return None
    season = 1
    if re.search(r"(?i)(?:^|[^a-z])S\d{1,2}(?:[^0-9]|$)", nm) or re.search(r"第\s*[一二三四五六七八九十\d]+\s*季", nm):
        season = _parse_season(nm)
    season = int(season) if season is not None else 1
    return (season, ep)


def _collect_sidecar_plans(sources, plans):
    """给 sidecar（nfo/字幕/海报/bif）生成搬迁与改名计划。

    匹配顺序（越精确越优先）：
    1. 同目录、视频主名是 sidecar 主名的前缀（``剧名 S01E01 1080p.组-320-10.bif`` 这类）；
    2. 同目录按季集号匹配；
    3. 跨目录按季集号匹配（合并重复目录后，视频与元数据可能分处不同目录）。
    匹配不到的是剧集级/季级元数据（season.nfo、海报、tvshow.nfo 等），
    按所在目录名判定季号；判不出季号就留在剧集根目录。
    """
    out = []
    if not plans:
        return out
    by_dir_stem = {}
    by_dir_se = {}
    by_se = {}
    for p in plans:
        by_dir_stem.setdefault((p["dir_id"], p["old_stem"].lower()), (p["season"], p["new_stem"]))
        by_dir_se.setdefault((p["dir_id"], p["season"], p["episode"]), (p["season"], p["new_stem"]))
        by_se.setdefault((p["season"], p["episode"]), (p["season"], p["new_stem"]))
    for did, dname in sources:
        for it, hint, depth, pid in _pan_collect_sidecars(did, dname):
            raw = it.get("FileName") or ""
            pdir = str(pid)
            stem = _stem_of(raw).lower()
            hit = None
            best = -1
            for (d, ost), val in by_dir_stem.items():
                if d == pdir and ost and stem.startswith(ost) and len(ost) > best:
                    best = len(ost)
                    hit = val
            if hit is None:
                se = _sidecar_episode(raw)
                if se:
                    hit = by_dir_se.get((pdir, se[0], se[1])) or by_se.get((se[0], se[1]))
            season = None
            if hit:
                season = hit[0]
                new_name = _sidecar_new_name(raw, hit[1])
            else:
                m = re.match(r"(?i)^season\s*(\d+)\s*$", hint or "")
                if m:
                    season = int(m.group(1))
                new_name = raw
            out.append({"dir_id": pdir, "file_id": str(it.get("FileId")), "old": raw,
                        "season": season, "new": new_name})
    return out


def reorganize_show(category, target_name, year=None, apply=True, template=None,
                    rename_regex=None, rename_repl=None, recorder=None, source_name=None,
                    sub=None):
    """把某剧在 123 的目录整理成：
    /EMBY/<分类>/<剧名>（年份）/Season N/<剧名>（年份）- SxxExx - 标题 [清晰度].ext
    兼容旧目录已有文件：合并旧目录到新命名目录后删除空旧目录。全部走 123 原生 API，不依赖 CD2。

    apply=False 为只读预览：不建目录/不改名/不移动/不删除，只返回 plans（old/new/season）。
    rename_regex/rename_repl 在解析季集与标题之前应用到文件名；template 为 ep_template。
    recorder(op, **kw) 仅在 apply=True 时逐条记录已执行的移动/改名/回收站动作，供回滚。
    """
    _rx = None
    if rename_regex:
        try:
            _rx = re.compile(str(rename_regex))
        except re.error as e:
            return {"ok": False, "msg": "rename_regex 无效: %s" % e, "plans": []}
    _repl = "" if rename_repl is None else str(rename_repl)
    cat = str(category).strip("/")
    try:
        emby = config.g("EMBY_CID", "6543013")
        from core import categories
        if apply:
            cat_id = pan123.ensure_folder_path(emby, categories.rel(cat))
        else:
            # 预览是只读操作：逐级查找分类目录，缺失就报错，绝不创建。
            cat_id = str(emby)
            for _seg in [x for x in categories.rel(cat).split("/") if x]:
                _hit = next((it for it in _pan_items(cat_id)
                             if int(it.get("Type") or 0) == 1
                             and (it.get("FileName") or "") == _seg), None)
                if not _hit:
                    return {"ok": False, "msg": "未找到分类目录：%s" % _seg, "plans": []}
                cat_id = str(_hit.get("FileId"))
        cat_items = _pan_items(cat_id)
    except Exception as e:
        return {"ok": False, "msg": "列分类目录失败：%s" % e}
    base = re.sub(r"\s*[（(]\s*\d{4}\s*[)）]\s*$", "", (target_name or "")).strip() or target_name
    year = year or _year_of(target_name)
    if not year:
        for _it in cat_items:
            _nm = _it.get("FileName") or ""
            if int(_it.get("Type") or 0) != 1:
                continue
            if not (_nm == base or _nm.startswith(base + "（") or _nm.startswith(base + "(") or _nm.startswith(base + " ")):
                continue
            _y = _year_of(_nm)
            if _y:
                year = _y
                break
    show = f"{base} ({year})" if year else base
    # 源目录优先按调用方给的 source_name 定位：合并重复目录时 source_name 才是
    # 真正装着文件的那个目录。若先按 show（=target_name）匹配，会命中已经被搬空的
    # 目标目录，导致源目录里的文件不进 plans、报「无可整理文件」。
    old_item = None
    src_name = str(source_name or "").strip()
    if src_name:
        old_item = _pan_find_dir(cat_id, src_name)
    if old_item is None:
        for it in cat_items:
            if int(it.get("Type") or 0) == 1 and (it.get("FileName") or "") == show:
                old_item = it
                break
    if old_item is None:
        old_item = _pan_find_dir(cat_id, target_name)
    if old_item is None:
        return {"ok": False, "msg": "未找到剧集目录：" + str(src_name or target_name)}
    old_id = str(old_item.get("FileId"))
    old_name = old_item.get("FileName") or ""
    _rec = recorder if callable(recorder) else None
    new_id = old_id
    target_item = next((x for x in cat_items if int(x.get("Type") or 0) == 1 and (x.get("FileName") or "") == show), None)
    if old_name != show:
        if target_item is None:
            if apply:
                if not pan123.rename(old_id, show):
                    return {"ok": False, "msg": "目录改名失败：" + str(old_name)}
                if _rec:
                    _rec("rename_folder", file_id=old_id, old=old_name, new=show)
            # 预览不落盘，只按新名继续算 plan
            old_name = show
        else:
            new_id = str(target_item.get("FileId"))
    # 收集源文件
    sources = [(new_id, show)]
    if old_id != new_id:
        sources.append((old_id, old_name))
    plans = []
    raw_items = []
    prelim = []
    for did, dname in sources:
        for it, hint, _, pid in _pan_collect(did, dname):
            raw = it.get("FileName") or ""
            nm = _rx.sub(_repl, raw) if _rx is not None else raw
            ext = nm.rsplit(".", 1)[-1].lower() if "." in nm else ""
            # 多集连写 `S01E02 - E03`：拆成 episode + episode_end，落进同一个目标名
            rng = _parse_episode_range(nm)
            ep = rng[0] if rng else _parse_episode(nm)
            if ep is None:
                continue
            # 文件名中有显式季标记时优先按文件名判定；目录名只在无显式季号时兜底
            s_mark = _season_or_none(nm)
            if s_mark is None:
                s_mark = _season_or_none(hint)
            season_known = s_mark is not None
            season = int(s_mark) if season_known else 1
            prelim.append({"it": it, "hint": hint, "pid": pid, "nm": nm, "ext": ext,
                           "rng": rng, "ep": int(ep), "season": season,
                           "season_known": season_known})
    _resolver = None
    _ctx_sub = sub if isinstance(sub, dict) else None
    if _ctx_sub is None:
        try:
            from services import episodes as _eps_ctx
            _ctx_sub = _eps_ctx.plan_sub()
        except Exception:
            _ctx_sub = None
    if _ctx_sub:
        try:
            from services import episode_numbering as _numbering
            _sm_counts = _numbering.effective_season_map(_ctx_sub)
            _ex_seen = set()
            for _p in prelim:
                if _p.get("season_known") and _p.get("ep"):
                    _ps, _pe = int(_p["season"]), int(_p["ep"])
                    # 显式 season_map 下，超过该季声明集数的既有文件视为待换算的
                    # 绝对集号，不计入“库内绝对编号习惯”，否则会自我阻断换算。
                    if _sm_counts and _ps in _sm_counts and _pe > _sm_counts[_ps]:
                        continue
                    _ex_seen.add((_ps, _pe))
            _resolver = _numbering.Resolver(_ctx_sub, ex_pairs=_ex_seen)
        except Exception:
            _resolver = None
    for p in prelim:
        it, nm, rng = p["it"], p["nm"], p["rng"]
        season, ep = int(p["season"]), int(p["ep"])
        end = rng[1] if rng else None
        if _resolver is not None:
            try:
                rr = _resolver.resolve(
                    p["season"] if p.get("season_known") else None, ep,
                    season_known=bool(p.get("season_known")))
                if rr and not rr.get("skipped") and int(rr.get("episode") or 0) > 0:
                    season = int(rr.get("season") or 0)
                    new_ep = int(rr["episode"])
                    if end is not None:
                        end = new_ep + (int(end) - ep)
                    ep = new_ep
            except Exception:
                pass
        raw_items.append({"file_id": str(it.get("FileId")), "dir_id": str(p["pid"]),
                          "name": nm, "size": int(it.get("Size") or 0),
                          "season": season, "episode": ep,
                          "episode_end": end,
                          "quality": _infer_quality(nm, it.get("Size")),
                          "ext": p["ext"], "old_stem": _stem_of(nm)})
    # 目标名统一由 assign_target_names 分配（library_audit 审计判定必须共用同一函数），
    # 同集多版本会得到 ` (v2)` / ` (v3)` 后缀，按 size 降序保证重跑幂等。
    targets = assign_target_names(show, year, raw_items, template=template)
    for it in raw_items:
        new_name = targets.get(it["file_id"]) or ""
        plans.append({"dir_id": it["dir_id"], "file_id": it["file_id"], "old": it["name"],
                      "season": it["season"], "episode": it["episode"],
                      "episode_end": it.get("episode_end"),
                      "old_stem": it["old_stem"], "new_stem": _stem_of(new_name),
                      "new": new_name})
    # sidecar（nfo / 字幕 / 海报 / bif）也要跟着视频一起搬走并改名：
    # 只搬视频的话，旧目录会残留元数据，合并后既清不空也回收不掉。
    sidecar_plans = _collect_sidecar_plans(sources, plans)
    if not apply:
        # A-12 同样适用于预览：0 个可整理文件不是成功，否则前端会显示「已就绪」。
        if not plans:
            return {"ok": False, "msg": "无可整理文件", "plans": []}
        return {"ok": True,
                "msg": "预演：%d 个视频 / %d 个元数据待整理" % (len(plans), len(sidecar_plans)),
                "plans": plans, "sidecars": sidecar_plans}
    okn = 0
    okn_side = 0
    details = []
    season_ids = {}
    need_seasons = {p["season"] for p in plans}
    need_seasons |= {sp["season"] for sp in sidecar_plans if sp.get("season") is not None}
    for season in sorted(need_seasons):
        try:
            season_ids[season] = pan123.ensure_folder(new_id, "Season %d" % season)
        except Exception as e:
            details.append({"from": "", "to": "Season %d" % season, "ok": False, "err": str(e)})
    for p in plans:
        sid = season_ids.get(p["season"])
        if not sid:
            continue
        cur_id = p["file_id"]
        if p["dir_id"] != sid:
            if not pan123.move_files([cur_id], sid):
                details.append({"from": p["old"], "to": p["new"], "ok": False, "err": "移动失败"})
                continue
            if _rec:
                _rec("move", file_id=cur_id, old_parent=p["dir_id"], new_parent=sid, name=p["old"])
        if p["old"] != p["new"]:
            if not pan123.rename(cur_id, p["new"]):
                details.append({"from": p["old"], "to": p["new"], "ok": False, "err": "改名失败"})
                continue
            if _rec:
                _rec("rename", file_id=cur_id, old=p["old"], new=p["new"])
        okn += 1
        details.append({"from": p["old"], "to": p["new"], "ok": True})
    # sidecar 跟视频同迁同改：先搬进目标季目录，再按新视频名改名。
    for sp in sidecar_plans:
        target = season_ids.get(sp["season"]) if sp.get("season") is not None else new_id
        if not target:
            continue
        sid_ = sp["file_id"]
        if sp["dir_id"] != str(target):
            if not pan123.move_files([sid_], target):
                details.append({"from": sp["old"], "to": sp["new"], "ok": False, "err": "移动失败"})
                continue
            if _rec:
                _rec("move", file_id=sid_, old_parent=sp["dir_id"], new_parent=target, name=sp["old"])
        if sp["new"] != sp["old"]:
            if not pan123.rename(sid_, sp["new"]):
                details.append({"from": sp["old"], "to": sp["new"], "ok": False, "err": "改名失败"})
                continue
            if _rec:
                _rec("rename", file_id=sid_, old=sp["old"], new=sp["new"])
        okn_side += 1
        details.append({"from": sp["old"], "to": sp["new"], "ok": True})
    # 清理合并后的空旧目录：先清空的季子目录，再清旧目录本身。
    # 破坏性操作：必须用严格列举；任何一次列举失败/截断都中止回收（宁可留残留目录，
    # 也不能因限流把仍含文件的目录整体删了），且失败写日志不静默吞。
    if old_id != new_id:
        try:
            for sub in _pan_items_strict(old_id):
                if int(sub.get("Type") or 0) != 1:
                    continue
                sub_id = str(sub.get("FileId"))
                if not _pan_items_strict(sub_id):
                    if _rec:
                        _rec("trash", file_id=sub_id, name=sub.get("FileName"))
                    pan123.trash_item(sub)
            if not _pan_items_strict(old_id):
                if _rec:
                    _rec("trash", file_id=old_id, name=old_name)
                pan123.trash_item(old_item)
        except Exception as e:
            try:
                from core import log as _log
                _log.err("normalize.recycle_empty_dir", e, "old_id=%s" % old_id)
            except Exception:
                pass
    total = len(plans)
    if total == 0:
        # A-12：无可整理文件不能算成功，否则调用方/用户会误以为已入库。
        return {"ok": False, "msg": "无可整理文件",
                "details": details, "plans": []}
    ok = (okn == total)
    if ok:
        msg = "整理 %d/%d 个视频（%d 个元数据）到 %s/Season N" % (okn, total, okn_side, show)
    else:
        msg = "部分整理失败：%d/%d 个视频（%d 个元数据）到 %s/Season N" % (okn, total, okn_side, show)
    return {"ok": ok, "msg": msg, "details": details, "plans": plans,
            "sidecars": sidecar_plans, "sidecar_ok": okn_side}
