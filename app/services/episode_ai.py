"""逐集文件名 AI 解析（规则兜底，默认只给建议）。

背景：normalize._parse_episode 是纯正则，遇到「集号恰好等于清晰度/年份数字」
（如 火影 S01E360、名侦探柯南 S01E1997）或完全没有集号标记的文件时返回 None。
本模块用本地 Ollama（复用 title_ai 的 AI_BASE_URL / AI_MODEL / AI_ENABLED 配置）
对这些文件再猜一次，输出 {season, episode, episode_end, title, quality, media_type}。

安全约定：
- 默认 AI_EPISODE_ACCEPT=0 → 只产出建议（写进 reports / API 响应），审计与执行
  仍完全按规则走，绝不因为 AI 猜错而改名或移动任何文件；
- 只有显式设置 AI_EPISODE_ACCEPT=1 时，library_audit 才会把 AI 结果当作集号使用；
- 结果按文件名做磁盘缓存（data/episode_ai_cache.json），同一文件只问一次模型；
- 模型不可用/超时/返回非法 JSON 时一律返回 None，调用方退回纯规则。
"""

import hashlib
import json
import os
import re
import tempfile
import threading
import urllib.request

from core import config, log
from core.state import DATA_DIR, HERE
from services import title_ai

_DATA_DIR = DATA_DIR
CACHE_FILE = os.path.join(_DATA_DIR, "episode_ai_cache.json")
_MAX_CACHE = 20000
# F-P2-7：媒体库审计的 4 个 libmatch 线程会并发 parse；缓存「读整份→改一条→覆盖写」
# 无锁时后写者会覆盖先写者新增的条目。锁只包读与合并写，LLM 调用仍在锁外。
_CACHE_LK = threading.Lock()

_SYS_PROMPT = (
    "你是影视单集文件名解析器。只输出 JSON："
    "{\"season\":季号整数(特别篇/OVA填0,无法判断填0),"
    "\"episode\":集号整数(无法判断填0),"
    "\"episode_end\":多集连写的结束集号整数(单集填0),"
    "\"title\":本集标题(没有就填空串),"
    "\"quality\":\"清晰度如1080p/2160p,没有填空串\","
    "\"media_type\":\"tv或movie\"}。"
    "不要臆造集号：文件名里没有任何集号线索时 episode 填 0。"
)


def _cfg(key, default=""):
    v = config.g(key, "")
    if v in (None, ""):
        v = os.environ.get(key)
    return v if v not in (None, "") else default


def enabled():
    """AI 是否启用（复用 title_ai 的开关）。"""
    return title_ai._llm_enabled()


def accepted():
    """是否允许把 AI 结果当作真实集号使用（默认否）。"""
    return str(_cfg("AI_EPISODE_ACCEPT", "0")).lower() in ("1", "true", "yes", "on")


def _key(name):
    return hashlib.sha1(str(name or "").encode("utf-8")).hexdigest()[:20]


def _load_cache():
    try:
        with open(CACHE_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save_cache(d):
    try:
        d_dir = os.path.dirname(CACHE_FILE) or "."
        os.makedirs(d_dir, exist_ok=True)
        if len(d) > _MAX_CACHE:
            # 只保留最近一半，避免无限增长
            keys = list(d.keys())
            for k in keys[: len(keys) // 2]:
                d.pop(k, None)
        # 临时文件必须和目标同目录，否则跨设备 os.replace 会 EXDEV
        fd, tmp = tempfile.mkstemp(dir=d_dir, prefix=".epai-", suffix=".json")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False)
        os.replace(tmp, CACHE_FILE)
        return True
    except Exception as e:
        log.warn("episode_ai 缓存写入失败：%s" % e)
        return False


def _clean(obj, name):
    """把模型输出收敛成安全结构；非法/无集号返回 None。"""
    if not isinstance(obj, dict):
        return None
    try:
        season = int(obj.get("season") or 0)
        ep = int(obj.get("episode") or 0)
        ep_end = int(obj.get("episode_end") or 0)
    except Exception:
        return None
    if season < 0 or season > 99 or ep <= 0 or ep > 9999:
        return None
    if ep_end and (ep_end <= ep or ep_end - ep > 12):
        ep_end = 0
    return {
        "season": season,
        "episode": ep,
        "episode_end": ep_end or None,
        "title": str(obj.get("title") or "").strip()[:120],
        "quality": str(obj.get("quality") or "").strip().lower()[:16],
        "media_type": "movie" if str(obj.get("media_type") or "").lower() == "movie" else "tv",
    }


def _llm_parse(name, show="", model=""):
    base = title_ai._llm_url().rstrip("/")
    model = model or title_ai._llm_model()
    user_msg = str(name or "")
    if show:
        user_msg = "【剧名】%s\n【文件名】%s" % (show, name)
    payload = {"model": model, "stream": False, "format": "json",
               "options": {"temperature": 0, "num_predict": 160},
               "messages": [{"role": "system", "content": _SYS_PROMPT},
                            {"role": "user", "content": user_msg}]}
    try:
        if "/v1" in base or base.endswith("/chat/completions"):
            url = base if base.endswith("/chat/completions") else base + "/chat/completions"
            body = {"model": model, "temperature": 0,
                    "messages": [{"role": "system", "content": _SYS_PROMPT},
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
    except Exception as e:
        log.warn("episode_ai 解析失败：%s" % e)
        return None
    got = _clean(obj, name)
    if not got:
        return None
    got["by"] = "llm:" + model
    return got


def parse(name, show="", model="", use_cache=True):
    """解析单个文件名 → {season,episode,episode_end,title,quality,media_type,by} 或 None。"""
    if not name:
        return None
    k = _key(name)
    if use_cache:
        with _CACHE_LK:
            cache = _load_cache()
        if k in cache:
            v = cache.get(k)
            return v if isinstance(v, dict) else None
    if not enabled():
        return None
    got = _llm_parse(name, show=show, model=model)
    # 只缓存成功结果；模型超时/限流返回 None 时不能永久记成“无集号”。
    # F-P2-7：写前在锁内重读并合并，避免并发线程互相覆盖各自新增的条目。
    if use_cache and got:
        with _CACHE_LK:
            cur = _load_cache()
            cur[k] = got
            _save_cache(cur)
    return got


def suggest(names, show="", model="", limit=50):
    """批量给建议：只对规则解析不出集号的文件调用模型。

    返回 [{"name": 原名, "ai": {...} | None, "reason": 说明}]，不改动任何数据。
    """
    from services import normalize

    out = []
    for nm in list(names or [])[: max(0, int(limit or 0))]:
        nm = str(nm or "")
        if not nm:
            continue
        rule_ep = normalize._parse_episode(nm)
        if rule_ep is not None:
            out.append({"name": nm, "ai": None, "reason": "规则已可解析（%s）" % rule_ep})
            continue
        if not enabled():
            out.append({"name": nm, "ai": None, "reason": "AI 未启用（AI_ENABLED=0）"})
            continue
        got = parse(nm, show=show, model=model)
        out.append({"name": nm, "ai": got,
                    "reason": "AI 建议" if got else "AI 也无法判断"})
    return out


def cache_stats():
    d = _load_cache()
    hit = sum(1 for v in d.values() if isinstance(v, dict))
    return {"total": len(d), "hit": hit, "miss": len(d) - hit,
            "enabled": enabled(), "accepted": accepted(),
            "model": title_ai._llm_model(), "url": title_ai._llm_url()}
