"""网盘搜索 API。"""

import re
import time as _time

from integrations import pan
from services import magnet_search, tmdb

_ALLOWED_CHANNEL_WORDS = ("123", "迅雷", "xunlei", "pansou")


def _allowed_link(link):
    # cs_search_links 只产出 123 分享，但 CloudSaver 的频道名不一定带「123」字样
    # （如 pan_guangya / taoxgzy）。URL 已能证明来源时直接放行，避免误杀整条频道。
    link = link or {}
    if pan.SHARE_RE.search(str(link.get("url") or "")):
        return True
    # 空/缺失 channel 视为可放行：extract_123_links 已只抽 123 分享；
    # 有 channel 时按白名单（含 PanSou）大小写不敏感匹配。
    channel = str(link.get("channel") or "").strip().lower()
    if not channel:
        return True
    return any(word in channel for word in _ALLOWED_CHANNEL_WORDS)


def _clean_kw(kw):
    """去掉书名号并压缩空白；标题内部的标点保留。"""
    s = re.sub(r"[《》]", "", str(kw or "")).strip()
    return re.sub(r"\s+", " ", s)


def _norm_text(s):
    return re.sub(r"\s+", "", str(s or "").lower())


def _link_score(link, kw):
    """关键词相关性：标题全等 > 标题包含 > 备注/描述包含 > 分词命中。"""
    k = _norm_text(kw)
    if not k:
        return 0
    link = link or {}
    title = _norm_text(link.get("title") or link.get("note"))
    note = _norm_text(link.get("note"))
    desc = _norm_text(link.get("desc"))
    sc = 0
    if title:
        if title == k:
            sc += 100
        elif k in title:
            sc += 60
    if note and note != title and k in note:
        sc += 30
    if desc and k in desc:
        sc += 10
    toks = [t for t in re.split(r"[\s,，、+/|·:：;；\-—_]+", str(kw or "").lower()) if t]
    if len(toks) > 1:
        for t in toks:
            if t in title:
                sc += 12
            elif t in note:
                sc += 6
            elif t in desc:
                sc += 2
    if link.get("shareCode"):
        sc += 1
    if link.get("image"):
        sc += 1
    return sc


def _rank_links(links, kw):
    """按相关性稳定排序；同分保持聚合源的原始顺序。"""
    return sorted(list(links or []), key=lambda x: -_link_score(x, kw))


def handle(h, path, method, q, body):
    if path == "/api/magnet/search" and method == "GET":
        kw = _clean_kw((q.get("q") or q.get("kw") or [""])[0])
        limit = (q.get("limit") or ["20"])[0]
        source = (q.get("source") or q.get("sources") or [""])[0].strip()
        sources = [x.strip() for x in source.split(",") if x.strip()] if source else None
        kw, qseason = magnet_search.parse_season_query(kw)
        try:
            season = max(0, int((q.get("season") or ["0"])[0] or 0))
        except Exception:
            season = 0
        season = season or qseason
        r = magnet_search.search(kw, limit=limit, sources=sources, season=season)
        h._json(200 if r.get("ok") else 400, r)
        return True
    if path == "/api/tmdb/search" and method == "GET":
        kw = _clean_kw((q.get("q") or [""])[0])
        if not kw:
            h._json(400, {"error": "q required"})
            return True
        try:
            cands = tmdb.search_candidates(kw)
        except Exception:
            cands = []
        h._json(200, {"query": kw, "count": len(cands), "candidates": cands})
        return True
    if path == "/api/search" and method == "GET":
        kw = _clean_kw((q.get("kw") or [""])[0])
        if not kw:
            h._json(400, {"error": "kw required"})
            return True
        links = []
        sources = []
        errors = []

        t0 = _time.time()
        try:
            links = pan.cs_search_links(kw) or []
            sources.append({"name": "cloudsaver", "ok": True,
                            "count": len(links),
                            "ms": int((_time.time() - t0) * 1000)})
        except Exception as e:
            links = []
            sources.append({"name": "cloudsaver", "ok": False, "count": 0,
                            "ms": int((_time.time() - t0) * 1000),
                            "error": str(e)})
            errors.append({"source": "cloudsaver", "error": str(e)})

        if not links:
            t1 = _time.time()
            try:
                d = pan.pansou_search(kw)
                plinks = pan.extract_123_links(d) or []
                links = plinks
                sources.append({"name": "pansou", "ok": True,
                                "count": len(plinks),
                                "ms": int((_time.time() - t1) * 1000)})
            except Exception as e:
                sources.append({"name": "pansou", "ok": False, "count": 0,
                                "ms": int((_time.time() - t1) * 1000),
                                "error": str(e)})
                errors.append({"source": "pansou", "error": str(e)})

        links = [x for x in links if _allowed_link(x)]
        # 先按相关性排序再截断：否则聚合源排在后段的高相关结果会被 60 条上限丢掉。
        links = _rank_links(links, kw)
        source_error = bool(errors) and len(links) == 0
        try:
            ps = pan.pansou_source_status()
        except Exception:
            ps = {"ok": False, "error": "status unavailable"}
        h._json(200, {"keyword": kw, "count": len(links), "links": links[:60],
                      "sources": sources, "errors": errors,
                      "source_error": source_error, "pansou": ps})
        return True
    return False
