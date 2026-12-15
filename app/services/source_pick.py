"""片源智能优选（v2.46.0）。

候选打分与片源健康记忆：
- 从候选标题/文件名提取画质、编码、HDR、片源、音轨、中字与体积等画像；
- 按订阅目标清晰度与用户偏好（编码/HDR/中字/BluRay/Atmos/做种数）加减分；
- 记录 123 分享与磁力候选的成功/失败，冷却期内降权并参与渠道健康度排序；
- 持久化到 DATA_DIR/source_health.json（原子写入，线程安全）。

纯函数部分不触网；健康记录只读写本地 JSON，失败不阻断主流程。
"""
import json
import math
import os
import re
import tempfile
import threading
import time

from core import log
from core.state import DATA_DIR

HEALTH_FILE = os.path.join(DATA_DIR, "source_health.json")

_LOCK = threading.RLock()
_MEM = {"path": None, "data": None}

_PIX_RANK = {"480p": 1, "720p": 2, "1080p": 3, "2160p": 4}

DEFAULT_SETTINGS = {
    "prefer_codec": "hevc",     # auto | hevc | av1 | h264
    "prefer_hdr": True,
    "prefer_cnsub": True,
    "prefer_bluray": True,
    "prefer_atmos": False,
    "min_seeders": 0,           # 0 = 不限制（仅对提供做种数的来源生效）
    "fail_cooldown_hours": 24,  # 失败候选降权冷却
    "skip_failed": False,       # True = 直接跳过冷却期内的失败候选
}

_CODEC_ORDER = ("hevc", "av1", "h264")
_SRC_ORDER = ("remux", "bluray", "webdl", "webrip", "hdtv", "dvd")
_SEEDERS_KNOWN_SOURCES = frozenset({"solidtorrents", "nyaa", "bt4g"})
_MAX_CANDIDATES = 800
_STALE_SECONDS = 30 * 86400

# ── 文本画像 ────────────────────────────────────────────────────────────────
_RES_RE = [
    ("2160p", re.compile(r"(?i)(?<![a-z0-9])(?:2160p?|4k|uhd)(?![a-z0-9])")),
    ("1080p", re.compile(r"(?i)(?<![a-z0-9])(?:1080p?|fhd)(?![a-z0-9])")),
    ("720p", re.compile(r"(?i)(?<![a-z0-9])720p?(?![a-z0-9])")),
    ("480p", re.compile(r"(?i)(?<![a-z0-9])480p?(?![a-z0-9])")),
]
_CODEC_RE = {
    "hevc": re.compile(r"(?i)(?<![a-z0-9])(?:hevc|x265|h\.?265)(?![a-z0-9])"),
    "av1": re.compile(r"(?i)(?<![a-z0-9])av1(?![a-z0-9])"),
    "h264": re.compile(r"(?i)(?<![a-z0-9])(?:x264|h\.?264|avc)(?![a-z0-9])"),
}
_HDR_RE = {
    "dv": re.compile(r"(?i)(?:dolby[\s._-]*vision|dovi|(?<![a-z0-9])dv(?![a-z0-9]))"),
    "hdr": re.compile(r"(?i)(?:hdr10\+?|(?<![a-z0-9])hdr(?![a-z0-9]))"),
}
_SRC_RE = {
    "remux": re.compile(r"(?i)(?<![a-z0-9])remux(?![a-z0-9])"),
    "bluray": re.compile(r"(?i)(?:blu-?ray|bluray|bdrip|brrip|bdmv)"),
    "webdl": re.compile(r"(?i)(?:web-?dl|webdl)"),
    "webrip": re.compile(r"(?i)webrip"),
    "hdtv": re.compile(r"(?i)hdtv"),
    "dvd": re.compile(r"(?i)dvdrip"),
}
_AUDIO_RE = {
    "atmos": re.compile(r"(?i)(?<![a-z0-9])atmos(?![a-z0-9])"),
    "truehd": re.compile(r"(?i)truehd"),
    "dts": re.compile(r"(?i)dts(?:-?hd)?(?:[\s._-]*(?:ma|hra))?"),
    "ac3": re.compile(r"(?i)(?:eac3|e-ac-3|ac3|ddp|dd5\.1)"),
    "aac": re.compile(r"(?i)(?<![a-z0-9])aac(?![a-z0-9])"),
    "flac": re.compile(r"(?i)(?<![a-z0-9])flac(?![a-z0-9])"),
}
_NO_SUB_RE = re.compile(r"(?:无|無|没有|無字幕|无字幕)\s*(?:中字|字幕|简中|繁中|中文)")
_CN_SUB_RE = re.compile(
    r"(?i)(?:中字|中文字幕|简中|繁中|简繁|双语|中英双字|中英|chs|cht|cnsub|内嵌字幕|外挂字幕)"
)
_SAMPLE_RE = re.compile(r"(?i)(?<![a-z0-9])sample(?![a-z0-9])")


def _first_match(text, table, order=None):
    keys = order or list(table.keys())
    for k in keys:
        if table[k].search(text):
            return k
    return ""


def parse_attrs(text="", files=None):
    """从标题/描述/文件名提取候选画像。

    cnsub 三态：True 有中字，False 明确无中字，None 未提及（不奖惩）。
    """
    parts = [str(text or "")]
    for f in files or []:
        if isinstance(f, dict):
            parts.append(str(f.get("fileName") or f.get("name") or ""))
        else:
            parts.append(str(f or ""))
    raw = " ".join(x for x in parts if x)
    res = ""
    for name, rx in _RES_RE:
        if rx.search(raw):
            res = name
            break
    codec = ""
    for name in _CODEC_ORDER:
        if _CODEC_RE[name].search(raw):
            codec = name
            break
    hdr = ""
    for name in ("dv", "hdr"):
        if _HDR_RE[name].search(raw):
            hdr = name
            break
    src_type = _first_match(raw, _SRC_RE, _SRC_ORDER)
    audio = ""
    for name in ("atmos", "truehd", "dts", "ac3", "aac", "flac"):
        if _AUDIO_RE[name].search(raw):
            audio = name
            break
    if _NO_SUB_RE.search(raw):
        cnsub = False
    elif _CN_SUB_RE.search(raw):
        cnsub = True
    else:
        cnsub = None
    return {
        "res": res,
        "codec": codec,
        "hdr": hdr,
        "src_type": src_type,
        "audio": audio,
        "cnsub": cnsub,
        "suspicious_sample": bool(_SAMPLE_RE.search(raw)),
        "raw_len": len(raw),
    }


def parse_candidate(cand, files=None):
    c = cand if isinstance(cand, dict) else {}
    text = " ".join(str(c.get(k) or "") for k in ("title", "note", "desc", "name"))
    return parse_attrs(text, files)


def _norm_res(v):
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
    return s


def attrs_public(attrs):
    """返回给前端展示的画像字段（过滤空值，cnsub 保留三态）。"""
    a = attrs if isinstance(attrs, dict) else {}
    return {
        "res": a.get("res") or "",
        "codec": a.get("codec") or "",
        "hdr": a.get("hdr") or "",
        "src_type": a.get("src_type") or "",
        "audio": a.get("audio") or "",
        "cnsub": a.get("cnsub"),
        "suspicious_sample": bool(a.get("suspicious_sample")),
    }


# ── 偏好与健康存储 ──────────────────────────────────────────────────────────
def _int(v, default=0):
    try:
        return int(v)
    except Exception:
        return default


def _flag(v, default=False):
    if isinstance(v, bool):
        return v
    if v is None:
        return default
    s = str(v).strip().lower()
    if s in ("1", "true", "yes", "on"):
        return True
    if s in ("0", "false", "no", "off", ""):
        return False
    return default


def _empty_data():
    return {"version": 1, "updated": 0, "channels": {}, "shares": {}, "magnets": {},
            "settings": {}}


def _load_locked():
    path = os.path.abspath(HEALTH_FILE)
    if _MEM["path"] == path and isinstance(_MEM["data"], dict):
        return _MEM["data"]
    data = _empty_data()
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if isinstance(raw, dict):
            for k in ("channels", "shares", "magnets", "settings"):
                if isinstance(raw.get(k), dict):
                    data[k] = raw[k]
            data["version"] = _int(raw.get("version"), 1)
            data["updated"] = _int(raw.get("updated"), 0)
    except Exception:
        pass
    _MEM["path"] = path
    _MEM["data"] = data
    return data


def _save_locked(data):
    path = os.path.abspath(HEALTH_FILE)
    try:
        data["updated"] = int(time.time())
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".",
                                   prefix=".source_pick.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2, sort_keys=True)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        except Exception:
            try:
                os.unlink(tmp)
            except Exception:
                pass
            raise
    except Exception as e:
        log.warn("source_pick.write", e, path)


def _prune_locked(data, now=None):
    """裁剪过期候选，避免健康文件无限增长。"""
    now = now or time.time()
    for bucket in ("shares", "magnets"):
        d = data.get(bucket) or {}
        if not isinstance(d, dict):
            continue
        stale = []
        for k, ent in d.items():
            if not isinstance(ent, dict):
                stale.append(k)
                continue
            last = max(_int(ent.get("last_ok"), 0), _int(ent.get("last_fail"), 0),
                       _int(ent.get("ts"), 0))
            if last and now - last > _STALE_SECONDS:
                stale.append(k)
        for k in stale:
            d.pop(k, None)
        if len(d) > _MAX_CANDIDATES:
            items = sorted(d.items(),
                           key=lambda kv: _int((kv[1] or {}).get("last_fail"), 0)
                           or _int((kv[1] or {}).get("last_ok"), 0))
            for k, _ in items[:len(d) - _MAX_CANDIDATES]:
                d.pop(k, None)


def get_settings():
    with _LOCK:
        data = _load_locked()
        raw = data.get("settings") if isinstance(data.get("settings"), dict) else {}
        out = dict(DEFAULT_SETTINGS)
        codec = str(raw.get("prefer_codec") or out["prefer_codec"]).lower()
        out["prefer_codec"] = codec if codec in ("auto",) + _CODEC_ORDER else out["prefer_codec"]
        for k in ("prefer_hdr", "prefer_cnsub", "prefer_bluray", "prefer_atmos", "skip_failed"):
            if k in raw:
                out[k] = _flag(raw.get(k), out[k])
        out["min_seeders"] = max(0, min(10000, _int(raw.get("min_seeders"), out["min_seeders"])))
        out["fail_cooldown_hours"] = max(
            1, min(720, _int(raw.get("fail_cooldown_hours"), out["fail_cooldown_hours"])))
        return out


def save_settings(patch):
    """校验并保存偏好；返回 (settings, error)。"""
    if not isinstance(patch, dict):
        return get_settings(), "设置必须是对象"
    clean = {}
    if "prefer_codec" in patch:
        codec = str(patch.get("prefer_codec") or "").strip().lower()
        if codec not in ("auto",) + _CODEC_ORDER:
            return get_settings(), "prefer_codec 仅支持 auto/hevc/av1/h264"
        clean["prefer_codec"] = codec
    for k in ("prefer_hdr", "prefer_cnsub", "prefer_bluray", "prefer_atmos", "skip_failed"):
        if k in patch:
            clean[k] = _flag(patch.get(k), DEFAULT_SETTINGS[k])
    if "min_seeders" in patch:
        try:
            v = int(patch.get("min_seeders"))
        except Exception:
            return get_settings(), "min_seeders 必须是整数"
        if v < 0 or v > 10000:
            return get_settings(), "min_seeders 需在 0-10000 之间"
        clean["min_seeders"] = v
    if "fail_cooldown_hours" in patch:
        try:
            v = int(patch.get("fail_cooldown_hours"))
        except Exception:
            return get_settings(), "fail_cooldown_hours 必须是整数"
        if v < 1 or v > 720:
            return get_settings(), "fail_cooldown_hours 需在 1-720 之间"
        clean["fail_cooldown_hours"] = v
    with _LOCK:
        data = _load_locked()
        cur = dict(data.get("settings") or {})
        cur.update(clean)
        data["settings"] = cur
        _save_locked(data)
    return get_settings(), ""


def _channel_entry(data, channel):
    ch = str(channel or "未知").strip() or "未知"
    chs = data.setdefault("channels", {})
    ent = chs.get(ch)
    if not isinstance(ent, dict):
        ent = {"ok": 0, "fail": 0, "last_ok": 0, "last_fail": 0, "last_error": ""}
        chs[ch] = ent
    return ch, ent


def _record_bucket(key, channel, ok, error="", kind="share", now=None, source=""):
    key = str(key or "").strip()
    if not key:
        return
    now = int(now or time.time())
    err = str(error or "")[:200]
    with _LOCK:
        data = _load_locked()
        ch, cent = _channel_entry(data, channel)
        bucket = "shares" if kind == "share" else "magnets"
        d = data.setdefault(bucket, {})
        ent = d.get(key)
        if not isinstance(ent, dict):
            ent = {"ok": 0, "fail": 0, "last_ok": 0, "last_fail": 0,
                   "last_error": "", "channel": ch, "ts": now}
            d[key] = ent
        # 探测成功按 1 小时去重，避免每轮预演把同一分享反复计为成功。
        _count_ch = True
        if ok and source == "probe":
            last_ok = _int(ent.get("last_ok"), 0)
            if last_ok and now - last_ok < 3600 and ent.get("last_channel") == ch:
                _count_ch = False
        if ok:
            ent["ok"] = _int(ent.get("ok"), 0) + 1
            ent["last_ok"] = now
            ent["channel"] = ch
            ent["last_channel"] = ch
            if source:
                ent["last_source"] = source
            if _count_ch:
                cent["ok"] = _int(cent.get("ok"), 0) + 1
                cent["last_ok"] = now
        else:
            ent["fail"] = _int(ent.get("fail"), 0) + 1
            ent["last_fail"] = now
            ent["last_error"] = err
            ent["channel"] = ch
            ent["last_channel"] = ch
            if source:
                ent["last_source"] = source
            cent["fail"] = _int(cent.get("fail"), 0) + 1
            cent["last_fail"] = now
            cent["last_error"] = err
        ent["ts"] = now
        _prune_locked(data, now)
        _save_locked(data)


def record_share(share_code, channel, ok, error="", source="transfer", now=None):
    """记录一次 123 分享结果；source=probe 时成功按小时去重。"""
    _record_bucket(share_code, channel, ok, error=error, kind="share",
                   now=now, source=source)


def record_magnet(info_hash, channel, ok, error="", now=None):
    _record_bucket(info_hash, channel, ok, error=error, kind="magnet",
                   now=now, source="transfer")


def _health_entry(data, key, kind="share"):
    bucket = "shares" if kind == "share" else "magnets"
    d = data.get(bucket) if isinstance(data.get(bucket), dict) else {}
    ent = d.get(str(key or "").strip())
    return ent if isinstance(ent, dict) else {}


def _is_blocked(ent, cooldown_h, now):
    if not ent:
        return False
    fail = _int(ent.get("fail"), 0)
    ok = _int(ent.get("ok"), 0)
    last_fail = _int(ent.get("last_fail"), 0)
    last_ok = _int(ent.get("last_ok"), 0)
    if not last_fail or last_ok >= last_fail:
        return False
    if now - last_fail > cooldown_h * 3600:
        return False
    return fail > ok or (fail >= 2 and fail >= ok)


def candidate_health(key, kind="share", now=None, settings=None):
    """返回候选健康信息（含是否处于失败冷却期）。"""
    now = int(now or time.time())
    settings = settings or get_settings()
    cooldown = _int(settings.get("fail_cooldown_hours"), 24)
    with _LOCK:
        data = _load_locked()
        ent = _health_entry(data, key, kind)
        blocked = _is_blocked(ent, cooldown, now)
        return {
            "ok": _int(ent.get("ok"), 0),
            "fail": _int(ent.get("fail"), 0),
            "last_ok": _int(ent.get("last_ok"), 0),
            "last_fail": _int(ent.get("last_fail"), 0),
            "last_error": str(ent.get("last_error") or ""),
            "channel": str(ent.get("channel") or ""),
            "blocked": bool(blocked),
        }


def channel_health(channel, now=None):
    """渠道历史表现调整：成功率高加分，连续失败扣分。"""
    now = int(now or time.time())
    with _LOCK:
        data = _load_locked()
        ent = (data.get("channels") or {}).get(str(channel or "未知").strip() or "未知")
        if not isinstance(ent, dict):
            return {"adjust": 0.0, "ok": 0, "fail": 0, "rate": None}
        ok = _int(ent.get("ok"), 0)
        fail = _int(ent.get("fail"), 0)
        total = ok + fail
        if total <= 0:
            return {"adjust": 0.0, "ok": 0, "fail": 0, "rate": None}
        rate = ok / float(total)
        adj = (rate - 0.5) * 60.0
        if total < 2:
            adj *= 0.5
        if fail >= 3 and rate < 0.25:
            adj -= 15.0
        adj = max(-35.0, min(30.0, adj))
        return {"adjust": round(adj, 2), "ok": ok, "fail": fail, "rate": round(rate, 3)}


def health_adjust(key, channel, kind="share", settings=None, now=None):
    """候选失败记忆 + 渠道健康度的总分调整与说明。"""
    now = int(now or time.time())
    settings = settings or get_settings()
    info = candidate_health(key, kind=kind, now=now, settings=settings)
    ch = channel_health(channel or info.get("channel"), now=now)
    adj = 0.0
    reasons = []
    if info["blocked"]:
        adj -= 180.0
        reasons.append("该候选近期失败（%s）" % (info.get("last_error") or "未知原因")[:40])
    elif info.get("last_fail") and info["last_fail"] > info["last_ok"]:
        age = now - info["last_fail"]
        cooldown = _int(settings.get("fail_cooldown_hours"), 24) * 3600
        if age <= cooldown:
            adj -= 45.0
            reasons.append("近期失败过，已降权")
    if ch["adjust"]:
        adj += float(ch["adjust"])
        if ch["adjust"] > 0:
            reasons.append("渠道 %s 历史成功率 %d%%" % (channel or "未知", round((ch["rate"] or 0) * 100)))
        else:
            reasons.append("渠道 %s 失败偏多" % (channel or "未知"))
    info["channel_adjust"] = ch["adjust"]
    info["channel_rate"] = ch["rate"]
    return round(adj, 2), reasons, info


# ── 打分 ────────────────────────────────────────────────────────────────────
def _attr_bonus(attrs, settings, reasons):
    """画像偏好加分（不含清晰度与健康度）。"""
    bonus = 0.0
    codec = attrs.get("codec") or ""
    want_codec = str(settings.get("prefer_codec") or "auto").lower()
    if want_codec != "auto" and codec:
        if codec == want_codec:
            bonus += 35.0
            reasons.append("编码 %s 符合偏好" % codec.upper())
        elif want_codec == "hevc" and codec == "h264":
            bonus -= 15.0
            reasons.append("编码 H.264 低于 HEVC 偏好")
        elif want_codec == "av1" and codec == "h264":
            bonus -= 10.0
    hdr = attrs.get("hdr") or ""
    if settings.get("prefer_hdr"):
        if hdr == "dv":
            bonus += 30.0
            reasons.append("杜比视界")
        elif hdr == "hdr":
            bonus += 20.0
            reasons.append("HDR")
    if settings.get("prefer_cnsub"):
        if attrs.get("cnsub") is True:
            bonus += 45.0
            reasons.append("含中字")
        elif attrs.get("cnsub") is False:
            bonus -= 25.0
            reasons.append("明确无中字")
    if settings.get("prefer_bluray"):
        st = attrs.get("src_type") or ""
        if st == "remux":
            bonus += 35.0
            reasons.append("REMUX 原盘")
        elif st == "bluray":
            bonus += 25.0
            reasons.append("BluRay")
        elif st == "webdl":
            bonus += 10.0
        elif st == "hdtv":
            bonus -= 10.0
    if settings.get("prefer_atmos"):
        audio = attrs.get("audio") or ""
        if audio == "atmos":
            bonus += 15.0
            reasons.append("Atmos 音轨")
        elif audio == "truehd":
            bonus += 8.0
    if attrs.get("suspicious_sample"):
        bonus -= 60.0
        reasons.append("疑似 Sample 文件")
    return bonus


def _size_bonus(total_size, episodes, reasons):
    try:
        size = int(total_size or 0)
        eps = int(episodes or 0)
    except Exception:
        return 0.0
    if size <= 0 or eps <= 0:
        return 0.0
    per_mb = size / float(eps) / (1024.0 ** 2)
    if per_mb < 50:
        reasons.append("单集体积偏小（%.0fMB）" % per_mb)
        return -40.0
    if per_mb > 30000:
        reasons.append("单集体积过大（%.1fGB）" % (per_mb / 1024.0))
        return -30.0
    if 400 <= per_mb <= 12000:
        return 10.0
    return 0.0


def _seeder_bonus(seeders, source, settings, reasons):
    src = str(source or "").lower()
    n = _int(seeders, 0)
    known = n > 0 or src in _SEEDERS_KNOWN_SOURCES
    if not known:
        return 0.0, False
    if n <= 0:
        reasons.append("做种数为 0")
        return -40.0, True
    if n < 3:
        reasons.append("做种偏少（%d）" % n)
        return 2.0, True
    bonus = min(30.0, 6.0 * math.log(1 + n, 2))
    if n >= 20:
        reasons.append("做种充足（%d）" % n)
    return round(bonus, 2), True


def score_share(cand, f, settings=None, now=None):
    """给 123 分享候选追加调整分（基础分仍由 ranking.score 计算）。"""
    settings = settings or get_settings()
    f = f if isinstance(f, dict) else {}
    attrs = f.get("attrs") if isinstance(f.get("attrs"), dict) else parse_candidate(cand)
    reasons = []
    parts = {}
    attr = _attr_bonus(attrs, settings, reasons)
    parts["attrs"] = round(attr, 2)
    size = _size_bonus(f.get("total_size"), f.get("episodes"), reasons)
    parts["size"] = round(size, 2)
    channel = str((cand or {}).get("channel") or "")
    share_code = str((cand or {}).get("shareCode") or "")
    health_adj, h_reasons, h_info = health_adjust(
        share_code, channel, kind="share", settings=settings, now=now)
    parts["health"] = health_adj
    reasons.extend(h_reasons)
    total = attr + size + health_adj
    return {
        "adjust": round(total, 2),
        "parts": parts,
        "reasons": reasons,
        "attrs": attrs_public(attrs),
        "health": h_info,
        "blocked": bool(h_info.get("blocked")),
    }


def score_magnet(it, sub, settings=None, now=None):
    """给磁力候选完整打分（含清晰度匹配）。"""
    settings = settings or get_settings()
    it = it if isinstance(it, dict) else {}
    sub = sub if isinstance(sub, dict) else {}
    attrs = parse_candidate(it, it.get("files"))
    reasons = []
    parts = {}
    target = _norm_res(sub.get("quality") or "")
    cand_res = attrs.get("res") or ""
    if target and target in _PIX_RANK:
        if cand_res in _PIX_RANK:
            if cand_res == target:
                q = 400.0
                reasons.append("清晰度匹配 %s" % target)
            elif _PIX_RANK.get(cand_res, 0) > _PIX_RANK.get(target, 0):
                q = 250.0
                reasons.append("清晰度高于目标 %s" % cand_res)
            else:
                q = -200.0 * (_PIX_RANK.get(target, 0) - _PIX_RANK.get(cand_res, 0))
                reasons.append("清晰度低于目标（%s）" % cand_res)
        else:
            q = 0.0
    else:
        q = 0.0
    parts["quality"] = round(q, 2)
    attr = _attr_bonus(attrs, settings, reasons)
    parts["attrs"] = round(attr, 2)
    eps = len(it.get("files") or []) or 1
    size = _size_bonus(it.get("size_bytes"), eps, reasons)
    parts["size"] = round(size, 2)
    seed, seed_known = _seeder_bonus(it.get("seeders"), it.get("source"), settings, reasons)
    parts["seeders"] = round(seed, 2)
    channel = str(it.get("source") or "未知")
    info_hash = str(it.get("info_hash") or "")
    health_adj, h_reasons, h_info = health_adjust(
        info_hash, channel, kind="magnet", settings=settings, now=now)
    parts["health"] = health_adj
    reasons.extend(h_reasons)
    total = q + attr + size + seed + health_adj
    return {
        "score": round(total, 2),
        "parts": parts,
        "reasons": reasons,
        "attrs": attrs_public(attrs),
        "health": h_info,
        "blocked": bool(h_info.get("blocked")),
        "seeders_known": bool(seed_known),
    }


def magnet_allowed(it, scored, settings=None):
    """返回 (allowed, reason)；用于 sub_magnet 过滤。"""
    settings = settings or get_settings()
    s = scored if isinstance(scored, dict) else {}
    if settings.get("skip_failed") and s.get("blocked"):
        return False, "近期失败候选（冷却期内）"
    try:
        min_s = int(settings.get("min_seeders") or 0)
    except Exception:
        min_s = 0
    if min_s > 0 and s.get("seeders_known"):
        n = _int((it or {}).get("seeders"), 0)
        if n < min_s:
            return False, "做种数 %d 低于阈值 %d" % (n, min_s)
    return True, ""


# ── 查询与维护 ──────────────────────────────────────────────────────────────
def _fmt_ts(ts):
    ts = _int(ts, 0)
    if ts <= 0:
        return ""
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))
    except Exception:
        return ""


def list_channels(now=None):
    now = int(now or time.time())
    with _LOCK:
        data = _load_locked()
        chs = data.get("channels") if isinstance(data.get("channels"), dict) else {}
        out = []
        for name, ent in chs.items():
            if not isinstance(ent, dict):
                continue
            ok = _int(ent.get("ok"), 0)
            fail = _int(ent.get("fail"), 0)
            total = ok + fail
            out.append({
                "channel": name,
                "ok": ok,
                "fail": fail,
                "total": total,
                "success_rate": round(ok / float(total), 3) if total else None,
                "last_ok": _int(ent.get("last_ok"), 0),
                "last_ok_text": _fmt_ts(ent.get("last_ok")),
                "last_fail": _int(ent.get("last_fail"), 0),
                "last_fail_text": _fmt_ts(ent.get("last_fail")),
                "last_error": str(ent.get("last_error") or ""),
            })
        out.sort(key=lambda x: (-x["total"], x["channel"]))
        return out


def list_failures(limit=60, now=None):
    now = int(now or time.time())
    settings = get_settings()
    cooldown = _int(settings.get("fail_cooldown_hours"), 24) * 3600
    rows = []
    with _LOCK:
        data = _load_locked()
        for kind, bucket in (("share", "shares"), ("magnet", "magnets")):
            d = data.get(bucket) if isinstance(data.get(bucket), dict) else {}
            for key, ent in d.items():
                if not isinstance(ent, dict):
                    continue
                fail = _int(ent.get("fail"), 0)
                if fail <= 0:
                    continue
                last_fail = _int(ent.get("last_fail"), 0)
                last_ok = _int(ent.get("last_ok"), 0)
                blocked = bool(last_fail and last_ok < last_fail and (now - last_fail) <= cooldown
                               and (fail > _int(ent.get("ok"), 0)
                                    or (fail >= 2 and fail >= _int(ent.get("ok"), 0))))
                rows.append({
                    "key": key,
                    "kind": kind,
                    "channel": str(ent.get("channel") or "未知"),
                    "ok": _int(ent.get("ok"), 0),
                    "fail": fail,
                    "last_fail": last_fail,
                    "last_fail_text": _fmt_ts(last_fail),
                    "last_error": str(ent.get("last_error") or ""),
                    "blocked": blocked,
                })
    rows.sort(key=lambda x: -x["last_fail"])
    return rows[:max(0, int(limit or 0))]


def summary(now=None):
    now = int(now or time.time())
    channels = list_channels(now=now)
    ok = sum(x["ok"] for x in channels)
    fail = sum(x["fail"] for x in channels)
    total = ok + fail
    failures = list_failures(limit=1000, now=now)
    blocked = sum(1 for x in failures if x["blocked"])
    return {
        "channels": len(channels),
        "ok": ok,
        "fail": fail,
        "total": total,
        "success_rate": round(ok / float(total), 3) if total else None,
        "blocked": blocked,
        "recent_failures": len(failures),
        "updated": _int(_load_locked().get("updated"), 0),
    }


def reset_health():
    """清空渠道与候选健康记录（保留偏好设置）。"""
    with _LOCK:
        data = _load_locked()
        data["channels"] = {}
        data["shares"] = {}
        data["magnets"] = {}
        _save_locked(data)
    return summary()


def public_state():
    with _LOCK:
        data = _load_locked()
        return {
            "settings": get_settings(),
            "summary": summary(),
            "channels": list_channels(),
            "failures": list_failures(limit=80),
            "updated": _int(data.get("updated"), 0),
            "updated_text": _fmt_ts(data.get("updated")),
        }
