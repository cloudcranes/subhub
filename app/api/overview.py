"""概览 / 订阅聚合 API（MoviePilot 已下线，改为纯网盘统计）。"""

from core import db, log


def _backfill_titles():
    """A-30：真实回填——为缺少 tmdb_id 的订阅按名称搜索 TMDB 并写回最佳候选。

    仅处理 tmdb_id 为空/0 且具备名称的订阅；优先同 media_type 候选，无则取首个有效候选。
    命中则 db.update_pan_sub 写回 tmdb_id（类型漂移时同步修正 media_type）。
    返回 (resolved, unresolved) 两个列表，元素为 {id, name, ...}。
    """
    from services import tmdb
    resolved, unresolved = [], []
    try:
        subs = db.list_pan_subs()
    except Exception as e:
        # A-39：订阅列表读取失败会让整个回填空跑，记录后可观测（仍返回空结果不抛）。
        log.err("overview.backfill.list_subs", e)
        return resolved, unresolved
    for s in subs:
        try:
            sid = int(s.get("id") or 0)
            if not sid or int(s.get("tmdb_id") or 0):
                continue  # 已有 TMDB 绑定，跳过
            title = (s.get("name") or s.get("keyword") or "").strip()
            mt = s.get("media_type") or "tv"
            if not title:
                unresolved.append({"id": sid, "name": ""})
                continue
            rows = tmdb.search_candidates(title, limit=8) or []
            cand = None
            for r in rows:
                if str(r.get("media_type") or "") == str(mt) and int(r.get("id") or 0):
                    cand = r
                    break
            if cand is None:
                for r in rows:
                    if int(r.get("id") or 0):
                        cand = r
                        break
            tid = int((cand or {}).get("id") or 0)
            if tid:
                upd = {"tmdb_id": tid}
                cmt = (cand or {}).get("media_type")
                if cmt in ("tv", "movie") and cmt != mt:
                    # 搜索命中另一类型时同步修正，避免后续按旧类型查详情失败
                    upd["media_type"] = cmt
                db.update_pan_sub(sid, **upd)
                resolved.append({"id": sid, "name": title, "tmdb_id": tid,
                                 "media_type": upd.get("media_type", mt)})
            else:
                unresolved.append({"id": sid, "name": title})
        except Exception as e:
            # A-39：单条订阅回填/写回失败是关键状态写入路径，记录后计入未解析。
            log.err("overview.backfill.item", e, extra="sid=%s" % (s.get("id")))
            try:
                unresolved.append({"id": int(s.get("id") or 0), "name": str(s.get("name") or "")})
            except Exception:
                # best-effort：追加未解析记录本身的异常可忽略（不影响返回值结构）。
                pass
    return resolved, unresolved


def handle(h, path, method, q, body):
    if path == "/api/overview" and method == "GET":
        subs = db.list_pan_subs()
        ov = {"subs_count": len(subs), "subs_running": 0,
              "sites_count": 0, "plugins_total": 0, "plugins_enabled": 0, "sites": []}
        ov["pan_subs"] = len(subs)
        ov["recent_jobs"] = db.list_jobs(5)
        h._json(200, ov)
        return True
    if path == "/api/subscriptions" and method == "GET":
        h._json(200, {"mp": [], "pan": db.list_pan_subs()})
        return True
    if path == "/api/sub/backfill" and method == "POST":
        # D4-P2-12：回填会写库（update_pan_sub + add_job），属状态变更，只接受 POST。
        # 原 GET 有副作用，会被浏览器预取/爬虫/URL 预览意外触发，改为 GET 返回 405。
        resolved, unresolved = _backfill_titles()
        try:
            db.add_job("backfill_titles", "", "done",
                       "回填 %d 成功 / %d 未解析" % (len(resolved), len(unresolved)))
        except Exception as e:
            # A-39：回填审计 job 写入失败需记录（审计写路径）。
            log.err("overview.backfill.add_job", e)
        h._json(200, {"ok": True, "resolved": resolved, "unresolved": unresolved,
                      "counts": {"resolved": len(resolved), "unresolved": len(unresolved)}})
        return True
    if path == "/api/sub/backfill" and method == "GET":
        # D4-P2-12：GET 不再触发写库回填（副作用），明确 405 并提示改用 POST。
        h._json(405, {"ok": False, "error": "回填会写库，请使用 POST /api/sub/backfill"})
        return True
    return False
