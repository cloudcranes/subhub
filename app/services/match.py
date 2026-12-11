"""候选与订阅的匹配打分（纯函数，无 IO / 无全局 config）。"""
import re

from services import metainfo

_PIX_RANK = {"480p": 1, "720p": 2, "1080p": 3, "2160p": 4}


def _norm_pix(v):
    s = str(v or "").lower()
    if not s:
        return ""
    if "2160" in s or "4k" in s or "uhd" in s:
        return "2160p"
    if "1080" in s or "fhd" in s:
        return "1080p"
    if "720" in s:
        return "720p"
    if "480" in s:
        return "480p"
    return ""


def _tokens(s):
    return set(re.findall(r"[a-z0-9]+|[\u4e00-\u9fff]", str(s or "").lower()))


def _jaccard(a, b):
    if not a or not b:
        return 0.0
    inter = len(a & b)
    union = len(a | b)
    return (inter / union) if union else 0.0


# D2-P2-18：中文单字切分使「无空格短剧名」（如 三体/狂飙/繁花）在含大量噪声 token
# （画质/集数/中字）的候选标题上 Jaccard 被稀释到 0.3 以下 → 误判无源。
# 修法：若候选标题（去空白、小写）完整包含剧名，直接给满分 1.0；否则退回 Jaccard。
# 防误配：剧名去空格后须 ≥2 字，且不能是纯季/集/画质噪声词（否则「第二季」这类通用名会乱命中）。
_TITLE_NOISE_RE = re.compile(r"^(第[一二三四五六七八九十0-9]+[季部集]|全[0-9]+集|[0-9]+集|共[0-9]+集|中字|国语|粤语|高清|标清)$")


def _norm_title_ws(s):
    return re.sub(r"\s+", "", str(s or "").lower())


def _title_tokens(s):
    return _tokens(s)


def _title_match(title, name, keyword):
    """剧名与候选标题的匹配度。订阅名/关键词被候选标题完整包含 → 1.0，否则 Jaccard。

    D2-P2-18 原意：候选标题（去空白、小写）完整包含剧名时直接给满分，防短剧名被噪声
    token 稀释。R4-F P1-11：原实现方向写反（判的是「候选标题被订阅名包含」），且噪声守卫
    加在候选标题上，短剧名依旧拿不到包含捷径。改为对订阅名/关键词做噪声守卫，
    并判「订阅名 ⊆ 候选标题」。
    """
    tn = _norm_title_ws(title)

    def _one(cand):
        if not cand:
            return 0.0
        cn = _norm_title_ws(cand)
        use_sub = bool(cn) and len(cn) >= 2 and not _TITLE_NOISE_RE.match(cn)
        if use_sub and tn and cn in tn:
            return 1.0
        return _jaccard(_title_tokens(title), _title_tokens(cand))

    return max(_one(name), _one(keyword))


def _coverage_gain(eps, season, existing_eps):
    """existing_eps 为 set[(season, ep)] 或 set[int] 时，返回 mi.episodes 中不在其中的个数；否则 0。"""
    if not isinstance(existing_eps, (set, frozenset)) or not eps:
        return 0
    sample = next(iter(existing_eps), None) if existing_eps else None
    if isinstance(sample, (tuple, list)):
        # 注意：metainfo 对「标题里没有季号」和「S00 特别篇」都返回 season=0，
        # 无法区分，故这里保持 `or 1`（无季号 → 按第 1 季比对）的既有语义。
        s = season or 1
        return sum(1 for e in eps if (s, e) not in existing_eps)
    if isinstance(sample, int):
        return sum(1 for e in eps if e not in existing_eps)
    if sample is None:  # 空集合：所有集都视为新增
        return len(eps)
    return 0


def score_candidate(cand, sub, existing_eps=None, opts=None):
    """给候选分享打分。返回 {passed, score, mi, reasons, match}。"""
    opts = opts if isinstance(opts, dict) else {}
    sub = sub if isinstance(sub, dict) else {}
    mi = metainfo.parse(cand)

    # 目标清晰度：sub.quality 优先，其次 opts.target_pix，默认 2160p。
    # quality="auto" 表示不设硬门槛，不能落回 2160p 把 1080p 整批剔除。
    _qraw = str(sub.get("quality") or "").strip().lower()
    _auto_pix = _qraw in ("auto", "any", "all")
    target = _norm_pix(sub.get("quality")) or _norm_pix(opts.get("target_pix")) or ("" if _auto_pix else "2160p")
    target_rank = _PIX_RANK.get(target, 0) if target else 0

    cand_pix = mi.get("pix") or "unknown"
    pix_known = cand_pix != "unknown"
    if target_rank <= 0:
        pix_ok = True
        pix_comp = 1.0
    elif not pix_known:
        pix_ok = False
        pix_comp = 0.5  # 未知清晰度视为部分命中
    else:
        pix_ok = _PIX_RANK.get(cand_pix, 0) >= target_rank
        pix_comp = 1.0 if pix_ok else 0.0

    sub_tags = set(mi.get("sub") or [])
    csub_ok = bool(sub_tags & {"CNSUB", "中字", "简中"})

    title = mi.get("title") or ""
    title_match = _title_match(title, sub.get("name"), sub.get("keyword"))

    coverage_gain = _coverage_gain(mi.get("episodes") or [], mi.get("season") or 0,
                                    existing_eps)

    w = {"pix": 0.5, "csub": 0.2, "title": 0.2, "cov": 0.1}
    ow = opts.get("weights")
    if isinstance(ow, dict):
        for k in list(w.keys()):
            if k in ow:
                try:
                    w[k] = float(ow[k])
                except Exception:
                    pass
    cov_comp = min(coverage_gain, 10) / 10.0
    score = (w["pix"] * pix_comp
             + w["csub"] * (1.0 if csub_ok else 0.0)
             + w["title"] * title_match
             + w["cov"] * cov_comp)
    score = round(score, 3)

    require_cnsub = bool(opts.get("require_cnsub", False))
    # 清晰度未知不能当硬失败：123/夸克分享标题常只写「全12集 中字」而不带分辨率，
    # 旧实现 pix_ok=False 直接让 passed=False，一旦打开 PAN_MATCH_STRICT=1 +
    # PAN_MATCH_DROP=1（严格剔除）就会把这类候选整批清空 → 误判成「无源」。
    # 未知只降分（pix_comp=0.5），不否决。
    passed = bool((pix_ok or not pix_known) and title_match >= 0.3
                  and ((not require_cnsub) or csub_ok))

    if cand_pix == "unknown":
        pix_note = "未知(部分命中)"
    else:
        pix_note = "达标" if pix_ok else "不足"
    reasons = [
        "画质 %s / 目标 %s：%s" % (cand_pix, target, pix_note),
        "中字：%s" % ("有" if csub_ok else "无"),
        "标题匹配：%.2f" % title_match,
        "新增集数：%d" % coverage_gain,
    ]
    return {
        "passed": passed,
        "score": score,
        "mi": mi,
        "reasons": reasons,
        "match": {
            "pix_ok": pix_ok,
            "pix_known": pix_known,
            "csub_ok": csub_ok,
            "title_match": round(title_match, 3),
            "coverage_gain": coverage_gain,
        },
    }
