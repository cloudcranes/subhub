"""AI 片名解析：把不确定的网盘分享名 → 规范片名（可对接本地 Ollama / OpenAI 兼容）。

流程：启发式清洗 → 本地大模型(qwen2.5vl:3b)解析 {title,year,season,media_type}
→ TMDB 校验取官方标题/年份/类型 → 生成建议文件夹名。
无大模型时自动退化为纯启发式 + TMDB 匹配（仍可用）。
"""

import json
import os
import re
import time
import urllib.request

from core import config
from services import tmdb

_TAG = re.compile(r"[\[\(【（][^\]\)】）]*[\]\)】）]")
_JUNK = re.compile(
    r"(2160p|1080p|720p|480p|4k|8k|bluray|blu-ray|web-?dl|webrip|hdtv|"
    r"x264|x265|h\.?264|h\.?265|hevc|avc|aac|ac3|dts|flac|10bit|8bit|hdr|"
    r"国语|粤语|日语|英语|中字|简中|繁中|简繁|双语|内嵌|外挂|无删减|"
    r"mp4|mkv|avi|mov|ts|高清|超清|蓝光|bd|remux|完整版)", re.I)
_CN_NUM = {"一":1,"二":2,"三":3,"四":4,"五":5,"六":6,"七":7,"八":8,"九":9,"十":10}


def _cfg(key, default):
    v = config.g(key, "")
    if v in (None, ""):
        v = os.environ.get(key)
    return v if v not in (None, "") else default


def _llm_url():
    return _cfg("AI_BASE_URL", _cfg("OLLAMA_URL", "http://127.0.0.1:11434"))


def _llm_model():
    return _cfg("AI_MODEL", "qwen2.5:7b")


def _season_from_text(s):
    m = re.search(r"第\s*([0-9一二三四五六七八九十]+)\s*[季部]", s)
    if m:
        t = m.group(1)
        if t.isdigit():
            return int(t)
        if t in _CN_NUM:
            return _CN_NUM[t]
        if len(t) == 2 and t[0] == "十":
            return 10 + _CN_NUM.get(t[1], 0)
    m = re.search(r"[Ss]eason\s*(\d{1,2})", s, re.I)
    if m:
        return int(m.group(1))
    m = re.search(r"(?:^|[\s\-\.\[\(])S(\d{1,2})E\d", s, re.I)
    if m:
        return int(m.group(1))
    return 0


def _year_from_text(s):
    for m in re.finditer(r"(19|20)\d{2}", s):
        y = int(m.group(0))
        if 1900 <= y <= 2099:
            return y
    return 0


def clean_name(raw):
    """启发式清洗：去标签/画质/语言/编码，得到候选片名 + 年份 + 季。"""
    s = str(raw or "")
    season = _season_from_text(s)
    year = _year_from_text(s)
    t = _TAG.sub(" ", s)
    t = _JUNK.sub(" ", t)
    t = re.sub(r"第\s*[0-9一二三四五六七八九十]+\s*[季部]", " ", t)
    t = re.sub(r"[Ss]eason\s*\d{1,2}", " ", t, flags=re.I)
    t = re.sub(r"S\d{1,2}E\d{1,3}(?:[-~]E?\d{1,3})?", " ", t, flags=re.I)
    t = re.sub(r"(全\s*)?\d{1,4}\s*集", " ", t)
    t = re.sub(r"更新至\s*\d{1,4}", " ", t)
    t = re.sub(r"[|｜&＆·•]+", " ", t)
    t = re.sub(r"[-_.]+", " ", t)
    t = re.sub(r"\s{2,}", " ", t).strip(" -_.·|")
    return {"title": t or s.strip(), "year": year, "season": season}


_LLM_FAILS = 0
_LLM_OPEN_UNTIL = 0.0


def _llm_fail():
    global _LLM_FAILS, _LLM_OPEN_UNTIL
    _LLM_FAILS += 1
    if _LLM_FAILS >= 3:
        _LLM_OPEN_UNTIL = time.time() + 120


def _llm_parse(raw, model="", samples=None):
    """调本地 Ollama（或 OpenAI 兼容）解析，失败返回 None。"""
    base = _llm_url().rstrip("/")
    model = model or _llm_model()
    sys_p = ("你是影视文件名解析器。只输出 JSON: "
             "{\"title\":\"作品标准中文名\",\"year\":\"首播年份(4位)或空\","
             "\"season\":季号整数(电影或不分季填0),\"media_type\":\"tv或movie\"}。"
             "去掉清晰度/字幕组/语言/编码/集数等标签，保留作品名；不要臆造年份。")
    user_msg = str(raw)
    if samples:
        user_msg += "\n\n【分享内文件样例，可据此判断作品名/季/集】\n" + "\n".join("- " + str(x) for x in list(samples)[:10])
    payload = {"model": model, "stream": False, "format": "json",
               "options": {"temperature": 0, "num_predict": 200},
               "messages": [{"role": "system", "content": sys_p},
                            {"role": "user", "content": user_msg}]}
    global _LLM_FAILS, _LLM_OPEN_UNTIL
    if time.time() < _LLM_OPEN_UNTIL:
        return None
    try:
        if "/v1" in base or base.endswith("/chat/completions"):
            url = base if base.endswith("/chat/completions") else base + "/chat/completions"
            body = {"model": model, "temperature": 0,
                    "messages": [{"role": "system", "content": sys_p},
                                 {"role": "user", "content": user_msg}]}
            req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=30) as r:
                data = json.load(r)
            txt = data["choices"][0]["message"]["content"]
        else:
            req = urllib.request.Request(base + "/api/chat", data=json.dumps(payload).encode(),
                                         headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=60) as r:
                data = json.load(r)
            txt = data.get("message", {}).get("content", "")
        obj = json.loads(txt)
        if not isinstance(obj, dict) or not obj.get("title"):
            _llm_fail()
            return None
        season = obj.get("season", 0)
        try:
            season = int(season or 0)
        except Exception:
            season = 0
        year = obj.get("year", "")
        ym = re.search(r"(19|20)\d{2}", str(year))
        _LLM_FAILS = 0
        return {"title": str(obj.get("title")).strip(),
                "year": int(ym.group(0)) if ym else 0,
                "season": season,
                "media_type": obj.get("media_type") or "tv",
                "by": "llm:" + model}
    except Exception:
        _llm_fail()
        return None


def _norm(s):
    return re.sub(r"[\s\-_.·:：!！?？,，、'\"()（）\[\]【】]+", "", str(s or "")).lower()


def resolve(raw, prefer_season=0, model="", samples=None, season_hint=0):
    """解析分享名（可参考文件样例）→ 建议。返回 dict。"""
    h = clean_name(raw)
    ai = _llm_parse(raw, model, samples) if _llm_enabled() else None
    q_title = (ai or {}).get("title") or h["title"]
    season = int(prefer_season or (ai or {}).get("season") or h["season"] or season_hint or 0)
    year_hint = (ai or {}).get("year") or h["year"] or 0
    cands = []
    try:
        cands = tmdb.search_candidates(q_title, 8) or []
    except Exception:
        cands = []
    best, confident = None, False
    if cands:
        nq = _norm(q_title)
        for c in cands:
            if _norm(c.get("title")) == nq or _norm(c.get("original_title")) == nq:
                best, confident = c, True
                break
        if not best and year_hint:
            for c in cands:
                if str(c.get("year")) == str(year_hint):
                    best, confident = c, True
                    break
        if not best:
            # 包含关系
            for c in cands:
                ct = _norm(c.get("title"))
                if ct and (ct in nq or nq in ct):
                    best = c
                    break
        if not best:
            best = cands[0]
    title = (best or {}).get("title") or q_title
    year = (best or {}).get("year") or (str(year_hint) if year_hint else "")
    media_type = (best or {}).get("media_type") or (ai or {}).get("media_type") or "tv"
    name = title + ((" (" + str(year) + ")") if year else "")
    return {
        "raw": raw,
        "cleaned": h,
        "ai": ai,
        "used_ai": bool(ai),
        "query": q_title,
        "season": season,
        "media_type": media_type,
        "tmdb": best,
        "confident": confident,
        "suggestion": name,
        "candidates": cands[:6],
    }


def _llm_enabled():
    return str(_cfg("AI_ENABLED", "1")) not in ("0", "false", "False", "")


def rank_candidates(query, year=0, media_type="", limit=6, cands=None):
    """给 TMDB 候选打分排序，供「AI 判 TMDB」把歧义条目收敛到唯一答案。

    打分（越高越可信）：
      +100 名称完全一致（归一化后）      +40 名称互相包含
      +30  年份一致                      +15 年份相差 1
      +10  媒介类型一致                  +  min(vote_average, 10) * 2
    返回 [{"id","media_type","title","original_title","year","vote_average",
           "score","reasons":[...]}]，按分数降序。
    """
    rows = cands
    if rows is None:
        try:
            rows = tmdb.search_candidates(query, 12) or []
        except Exception:
            rows = []
    nq = _norm(query)
    out = []
    for c in rows:
        score, reasons = 0.0, []
        ct = _norm(c.get("title"))
        co = _norm(c.get("original_title"))
        if nq and (ct == nq or co == nq):
            score += 100
            reasons.append("名称完全一致")
        elif nq and ct and (ct in nq or nq in ct):
            score += 40
            reasons.append("名称互相包含")
        cy = str(c.get("year") or "")
        if year and cy:
            try:
                if int(cy) == int(year):
                    score += 30
                    reasons.append("年份一致")
                elif abs(int(cy) - int(year)) == 1:
                    score += 15
                    reasons.append("年份相差 1")
                else:
                    # 年份对不上通常就是「同名不同剧」（死神 2022 vs 死神 2004）
                    score -= 35
                    reasons.append("年份不符")
            except Exception:
                pass
        if media_type and c.get("media_type") == media_type:
            score += 10
            reasons.append("媒介一致")
        try:
            score += min(float(c.get("vote_average") or 0), 10.0) * 2
        except Exception:
            pass
        out.append({"id": c.get("id"), "media_type": c.get("media_type"),
                    "title": c.get("title"), "original_title": c.get("original_title"),
                    "year": cy, "vote_average": c.get("vote_average"),
                    "score": round(score, 1), "reasons": reasons})
    out.sort(key=lambda x: (-x["score"], str(x.get("title") or "")))
    return out[: max(1, int(limit or 6))]


def _year_ok(best, year):
    """条目自带年份时，候选年份必须落在 ±1 内，否则不给「可信」。"""
    if not year:
        return True
    try:
        return abs(int(best.get("year") or 0) - int(year)) <= 1
    except Exception:
        return False


def suggest_for(raw, year=0, media_type="", samples=None, model="", limit=6):
    """歧义条目 → 建议的 TMDB 命中（AI 先解析片名，再对候选打分）。

    只返回建议，绝不写 override；调用方拿到 tmdb_id 后需自行确认并跑全量审计。
    """
    r = resolve(raw, samples=samples, model=model)
    ai = r.get("ai") or {}
    q = r.get("query") or ""
    y = int(year or ai.get("year") or (r.get("cleaned") or {}).get("year") or 0)
    mt = media_type or ai.get("media_type") or ""
    cands = r.get("candidates") or []
    ranked = rank_candidates(q, year=y, media_type=mt, limit=limit, cands=cands)
    best = ranked[0] if ranked else None
    gap = 0.0
    if len(ranked) > 1:
        gap = round(ranked[0]["score"] - ranked[1]["score"], 1)
    return {
        "raw": raw,
        "query": q,
        "year": y or "",
        "media_type": mt,
        "used_ai": bool(r.get("used_ai")),
        "ai": ai or None,
        "ranked": ranked,
        "best": best,
        # 领先第二名 10 分以上才认为可信，避免把「同名不同剧」硬塞给用户
        "confident": bool(best and best["score"] >= 120 and gap >= 10
                          and _year_ok(best, y)),
        "gap": gap,
    }

def list_models():
    """列出本地 Ollama 已安装模型名。"""
    base = _llm_url().rstrip("/")
    out = []
    try:
        with urllib.request.urlopen(base + "/api/tags", timeout=8) as r:
            data = json.load(r)
        for m in data.get("models", []):
            nm = m.get("name") or m.get("model")
            if nm:
                out.append(nm)
    except Exception:
        pass
    return {"default": _llm_model(), "models": out}
