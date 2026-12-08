"""网盘搜索 API。"""

import time as _time

from integrations import pan
from services import magnet_search, tmdb

_ALLOWED_CHANNEL_WORDS = ("123", "迅雷", "xunlei", "pansou")


def _allowed_link(link):
    # 空/缺失 channel 视为可放行：extract_123_links 已只抽 123 分享；
    # 有 channel 时按白名单（含 PanSou）大小写不敏感匹配。
    channel = str((link or {}).get("channel") or "").strip().lower()
    if not channel:
        return True
    return any(word in channel for word in _ALLOWED_CHANNEL_WORDS)


def handle(h, path, method, q, body):
    if path == "/api/magnet/search" and method == "GET":
        kw = (q.get("q") or q.get("kw") or [""])[0].strip()
        limit = (q.get("limit") or ["20"])[0]
        source = (q.get("source") or q.get("sources") or [""])[0].strip()
        sources = [x.strip() for x in source.split(",") if x.strip()] if source else None
        r = magnet_search.search(kw, limit=limit, sources=sources)
        h._json(200 if r.get("ok") else 400, r)
        return True
    if path == "/api/tmdb/search" and method == "GET":
        kw = (q.get("q") or [""])[0].strip()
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
        kw = (q.get("kw") or [""])[0]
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
