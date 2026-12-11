"""候选元信息解析（纯函数，无 IO / 无全局 config）。

parse(cand) 把候选分享的 title/note/name/desc 拼成 raw，尽最大努力解析出
季、集、清晰度、字幕、编码、来源、版本、发布组等结构化字段。
全部用正则实现，容错：非 dict / None 不抛异常，返回空结构。
"""
import re

# 季：第N季 / Season N / 年番N / Sxx
_SEASON_PATTERNS = [
    re.compile(r"第\s*(\d{1,2})\s*季"),
    re.compile(r"(?i)season\s*(\d{1,2})"),
    re.compile(r"年番\s*(\d{1,2})"),
    re.compile(r"(?i)(?:^|[^a-z0-9])s(\d{1,2})(?:[^0-9]|$)"),
]

# 集：E01-E12 / 第1-12集 / 01-12（区间），以及单集 E05 / 第5集
_EP_RANGE = re.compile(r"(?i)(?:^|[^a-z])e(?:p)?\.?\s*(\d{1,4})\s*[-~至]\s*(?:e(?:p)?\.?\s*)?(\d{1,4})")
_EP_SINGLE = re.compile(r"(?i)(?:^|[^a-z])e(?:p)?\.?\s*(\d{1,4})")
_CN_EP_RANGE = re.compile(r"第\s*(\d{1,4})\s*[-~至]\s*(\d{1,4})\s*[集话話回]")
_CN_EP_SINGLE = re.compile(r"第\s*(\d{1,4})\s*[集话話回]")
_BARE_RANGE = re.compile(r"(?<![\dA-Za-z])(\d{1,3})\s*[-~]\s*(\d{1,3})(?![\dA-Za-z])")
_TOTAL_RE = re.compile(r"(?:全|共)\s*(\d{1,4})\s*集")

_TEXT_KEYS = ("title", "note", "name", "desc")

_PIX_2160 = re.compile(r"(?i)(2160p|4k|uhd)")
_PIX_1080 = re.compile(r"(?i)(1080p|fhd)")
_PIX_720 = re.compile(r"(?i)720p")
_PIX_480 = re.compile(r"(?i)480p")

_CODEC_H265 = re.compile(r"(?i)(x265|h265|hevc|h\.265)")
_CODEC_H264 = re.compile(r"(?i)(x264|h264|avc|h\.264)")
_CODEC_AV1 = re.compile(r"(?i)(?:^|[^a-z0-9])av1(?:[^0-9]|$)")

_TEAM_RE = re.compile(r"[-@]([A-Za-z][A-Za-z0-9]{1,15})\s*$")
_TEAM_BLOCK = {"web", "dl", "webdl", "web-dl", "webrip", "h265", "h264", "av1",
               "hevc", "x265", "x264", "bluray", "remux", "bdrip", "hdr", "dv",
               "sdr", "dts", "atmos", "aac", "uhd", "fhd", "cnsub", "chs", "cht"}


def _empty(raw=""):
    return {
        "raw": raw,
        "title": "",
        "season": 0,
        "episodes": [],
        "total_episodes": 0,
        "is_pack": False,
        "pix": "unknown",
        "sub": [],
        "codec": "",
        "source": "",
        "edition": [],
        "team": "",
    }


def _raw_text(cand):
    if not isinstance(cand, dict):
        return ""
    parts = []
    for k in _TEXT_KEYS:
        v = cand.get(k)
        if isinstance(v, str) and v.strip():
            parts.append(v.strip())
    return " ".join(parts)


def _parse_season(raw):
    for pat in _SEASON_PATTERNS:
        m = pat.search(raw)
        if m:
            try:
                n = int(m.group(1))
            except Exception:
                continue
            if 1 <= n <= 99:
                return n
    return 0


def _parse_episodes(raw):
    eps = set()
    ranged = False
    for pat, is_range in ((_EP_RANGE, True), (_CN_EP_RANGE, True), (_BARE_RANGE, True)):
        for m in pat.finditer(raw):
            try:
                a, b = int(m.group(1)), int(m.group(2))
            except Exception:
                continue
            if b < a:
                a, b = b, a
            if a <= 0 or b - a > 200:
                continue
            for e in range(a, b + 1):
                eps.add(e)
            ranged = True
    for pat in (_EP_SINGLE, _CN_EP_SINGLE):
        for m in pat.finditer(raw):
            try:
                eps.add(int(m.group(1)))
            except Exception:
                continue
    eps = {e for e in eps if 0 < e <= 2000}
    return sorted(eps), ranged


def _parse_pix(raw):
    if _PIX_2160.search(raw):
        return "2160p"
    if _PIX_1080.search(raw):
        return "1080p"
    if _PIX_720.search(raw):
        return "720p"
    if _PIX_480.search(raw):
        return "480p"
    return "unknown"


def _parse_sub(raw):
    subs = []

    def add(x):
        if x not in subs:
            subs.append(x)

    low = raw.lower()
    # 「无中字 / 無中字 / 无字幕」不是字幕；先剔除否定短语再做子串匹配。
    sub_raw = re.sub(r"(?:无|無|没有|沒有)\s*(?:中字|字幕|简中|繁中)", " ", raw)
    if "cnsub" in low or "中字" in sub_raw or "简体" in sub_raw or "简中" in sub_raw or re.search(r"(?i)\bchs\b", raw):
        add("CNSUB")
    if "中字" in sub_raw:
        add("中字")
    if "简中" in sub_raw:
        add("简中")
    if "繁中" in sub_raw or "繁体" in sub_raw or re.search(r"(?i)\bcht\b", raw):
        add("繁中")
    if "特效" in raw:
        add("特效")
    if "内嵌" in raw:
        add("内嵌")
    if "外挂" in raw:
        add("外挂")
    if "多字幕" in raw:
        add("多字幕")
    return subs


def _parse_codec(raw):
    if _CODEC_H265.search(raw):
        return "H265"
    if _CODEC_H264.search(raw):
        return "H264"
    if _CODEC_AV1.search(raw):
        return "AV1"
    return ""


def _parse_source(raw):
    if re.search(r"(?i)web[- .]?dl", raw):
        return "WEB-DL"
    if re.search(r"(?i)remux", raw):
        return "REMUX"
    if re.search(r"(?i)bdrip", raw):
        return "BDRip"
    if re.search(r"(?i)blu[- .]?ray", raw):
        return "BluRay"
    return ""


def _parse_edition(raw):
    ed = []

    def add(x):
        if x not in ed:
            ed.append(x)

    if "杜比" in raw or re.search(r"(?i)dolby", raw):
        add("杜比")
    if re.search(r"(?i)\bdts\b", raw):
        add("DTS")
    if re.search(r"(?i)atmos", raw):
        add("Atmos")
    if re.search(r"(?i)hdr", raw):
        add("HDR")
    if re.search(r"(?i)\bdv\b|\bdovi\b", raw):
        add("DV")
    if re.search(r"(?i)\bsdr\b", raw):
        add("SDR")
    return ed


def _parse_team(raw):
    m = _TEAM_RE.search(raw.strip())
    if not m:
        return ""
    cand = m.group(1)
    if cand.lower() in _TEAM_BLOCK:
        return ""
    return cand


def _clean_title(cand):
    t = ""
    if isinstance(cand, dict):
        for k in ("title", "name"):
            v = cand.get(k)
            if isinstance(v, str) and v.strip():
                t = v.strip()
                break
    if not t:
        return ""
    # 去掉清晰度 / 编码 / 来源 / 音频等技术标记（长的优先，避免只吃掉半截）
    t = re.sub(
        r"(?i)\b(?:4320p|2160p|1080p|720p|576p|480p|4k|uhd|fhd|web[- .]?dl|webrip|"
        r"bdrip|remux|blu[- .]?ray|x265|h265|hevc|x264|h264|avc|av1|hdr10\+?|hdr|"
        r"sdr|dts|dolby|atmos|dovi|dv|cnsub|chs|cht|aac|ddp?|hd|web)\b",
        " ", t)
    # 去掉季/集标记
    t = re.sub(r"(?i)第\s*\d+\s*[季集话話回]|season\s*\d+|年番\s*\d+|e(?:p)?\.?\s*\d+", " ", t)
    t = re.sub(r"\b\d{1,3}\s*[-~]\s*\d{1,3}\b", " ", t)
    t = re.sub(r"\b(?:19|20)\d{2}\b", " ", t)
    # 去掉字幕 / 版本 / 音效类中文标记
    t = re.sub(r"(?:合集|全集|全\s*\d+\s*集|中字|简体|繁体|简中|繁中|字幕|特效|内嵌|外挂|多字幕|杜比|音效|臻彩|高码|帧享|高帧|完整版|未删减)", " ", t)
    t = re.sub(r"[\[\]【】()（）]", " ", t)
    t = re.sub(r"[._/\\|·]+", " ", t)
    t = re.sub(r"[-–—_]+", " ", t)
    t = re.sub(r"\s+", " ", t).strip(" -_")
    return t


def parse(cand):
    """把候选 dict 解析为结构化元信息；非 dict / None 返回空结构。"""
    raw = _raw_text(cand)
    mi = _empty(raw)
    if not raw.strip():
        return mi
    mi["season"] = _parse_season(raw)
    eps, ranged = _parse_episodes(raw)
    mi["episodes"] = eps
    total = max(eps) if eps else 0
    if total == 0:
        m = _TOTAL_RE.search(raw)
        if m:
            try:
                total = int(m.group(1))
            except Exception:
                total = 0
    mi["total_episodes"] = total
    mi["is_pack"] = bool(ranged or len(eps) >= 2
                         or re.search(r"合集|全集|全\s*\d+\s*集", raw))
    mi["pix"] = _parse_pix(raw)
    mi["sub"] = _parse_sub(raw)
    mi["codec"] = _parse_codec(raw)
    mi["source"] = _parse_source(raw)
    mi["edition"] = _parse_edition(raw)
    mi["team"] = _parse_team(raw)
    mi["title"] = _clean_title(cand)
    return mi
