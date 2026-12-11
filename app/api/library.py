"""库级整理 API：只读审计、预演、确认执行、manifest 回滚。"""
import csv
import gzip
import io
import json
import os
import re

from core import db, log
from services import library_apply, library_audit

_RE_ITEM = re.compile(r"^/api/library/audit/item$")
_RE_MANIFEST = re.compile(r"^/api/library/manifests/([A-Za-z0-9_\-]+)$")
_AI_CSV_REL = os.path.join("reports", "review", "code-review2", "00-ai-tmdb-suggestions.csv")


def _one(q, key, default=""):
    v = (q or {}).get(key)
    if isinstance(v, list):
        return v[0] if v else default
    return v if v is not None else default


def _flag(q, key):
    return str(_one(q, key, "")).lower() in ("1", "true", "yes", "on")


def _int(v, default=0):
    try:
        return int(v)
    except Exception:
        return default


def _h_audit_get(h, path, method, q, body):
    category = str(_one(q, "category", "") or "").strip()
    if _flag(q, "refresh") or _flag(q, "run"):
        jid = library_audit.start_audit_job(category=category, refresh=True,
                                            limit=_int(_one(q, "limit", 0)),
                                            offset=_int(_one(q, "offset", 0)))
        cached = library_audit.load_audit()
        h._json(200, {"ok": True, "running": True, "job": jid, "audit": cached or None})
        return True
    d = library_audit.load_audit()
    if not d:
        jid = library_audit.start_audit_job(category=category, refresh=True)
        h._json(200, {"ok": True, "running": True, "job": jid, "audit": None})
        return True
    if category:
        items = [x for x in (d.get("items") or []) if x.get("category") == category]
        d = dict(d)
        d["items"] = items
        d["total"] = len(items)
    h._json(200, d)
    return True


def _h_audit_import(h, path, method, q, body):
    # text/plain 属于 CORS 简单请求，恶意页面可跨站 POST 覆盖审计缓存；
    # 要求自定义头，浏览器必须先通过 preflight，跨站页面无法直接伪造。
    if str((getattr(h, "headers", None) or {}).get("X-SubHub-Import") or "") != "1":
        h._json(403, {"ok": False, "error": "缺少 X-SubHub-Import: 1"})
        return True
    raw = b""
    if isinstance(body, dict):
        raw = body.get("_raw") or b""
    if not raw:
        h._json(400, {"ok": False, "error": "需要 text/plain 的 gzip JSON 请求体"})
        return True
    try:
        # Phase4：gzip 解压前先限制解压后大小，防 zip/gzip 炸弹把 8MB 请求体膨胀成 GB 级 OOM。
        # 解压输出超过 MAX_DECOMPRESSED（默认 64MB）即中止；同时 item 数量上限在校验时再看。
        if raw[:2] == b"\x1f\x8b":
            _dobj = gzip.GzipFile(fileobj=io.BytesIO(raw))
            _limit = 64 * 1024 * 1024
            _chunks = []
            _size = 0
            while True:
                _buf = _dobj.read(1024 * 1024)
                if not _buf:
                    break
                _size += len(_buf)
                if _size > _limit:
                    raise ValueError("解压后数据过大（超过 %d MB）" % (_limit // (1024 * 1024)))
                _chunks.append(_buf)
            raw = b"".join(_chunks)
        d = json.loads(raw.decode("utf-8"))
        if not isinstance(d, dict) or not isinstance(d.get("items"), list):
            raise ValueError("缺少 items 数组")
        if len(d["items"]) > 5000:
            raise ValueError("条目过多")
        ok = library_audit.save_audit(d)
        if not ok:
            raise RuntimeError("写入审计缓存失败")
        r = library_audit.recheck_audit()
        h._json(200, r)
    except Exception as e:
        h._json(400, {"ok": False, "error": str(e)})
    return True


def _h_audit_recheck(h, path, method, q, body):
    r = library_audit.recheck_audit()
    h._json(200 if r.get("ok") else 400, r)
    return True


def _h_audit_start(h, path, method, q, body):
    category = str((body or {}).get("category") or _one(q, "category", "") or "").strip()
    jid = library_audit.start_audit_job(category=category, refresh=True,
                                        limit=_int((body or {}).get("limit"), 0),
                                        offset=_int((body or {}).get("offset"), 0))
    h._json(200, {"ok": True, "running": True, "job": jid})
    return True


def _h_audit_item(h, path, method, q, body):
    item_id = str(_one(q, "id", "") or (body or {}).get("id") or "").strip()
    if not item_id:
        h._json(400, {"ok": False, "error": "缺少 id"})
        return True
    d = library_audit.load_audit()
    for it in d.get("items") or []:
        if str(it.get("id")) == item_id:
            h._json(200, {"ok": True, "item": it})
            return True
    h._json(404, {"ok": False, "error": "条目不存在，请先刷新审计"})
    return True


def _h_audit_export(h, path, method, q, body):
    d = library_audit.load_audit()
    fmt = str(_one(q, "format", "json") or "json").lower()
    if fmt == "csv":
        out = io.StringIO()
        w = csv.writer(out)
        w.writerow(["id", "category", "current_name", "kind", "status", "tmdb_id",
                    "media_type", "target_name", "target_category", "issues",
                    "expected", "existing", "missing", "extra"])
        for it in d.get("items") or []:
            m = it.get("match") or {}
            c = it.get("completion") or {}
            w.writerow([it.get("id"), it.get("category"), it.get("current_name"), it.get("kind"),
                        m.get("status"), m.get("tmdb_id"), m.get("media_type"),
                        m.get("target_name"), m.get("target_category"),
                        ",".join(it.get("issues") or []), c.get("expected"), c.get("existing"),
                        c.get("missing"), c.get("extra")])
        h._html(200, out.getvalue(), "text/csv; charset=utf-8")
        return True
    h._json(200, d)
    return True


def _h_audit_apply(h, path, method, q, body):
    body = body or {}
    ids = body.get("item_ids") or body.get("ids") or []
    if isinstance(ids, str):
        ids = [x.strip() for x in ids.split(",") if x.strip()]
    if not isinstance(ids, list):
        h._json(400, {"ok": False, "error": "item_ids 必须是数组"})
        return True
    action_ids = body.get("action_ids") or []
    if isinstance(action_ids, str):
        action_ids = [x.strip() for x in action_ids.split(",") if x.strip()]
    dry = body.get("dry_run", True)
    dry = str(dry).lower() not in ("0", "false", "no", "off")
    confirm = str(body.get("confirm", False)).lower() in ("1", "true", "yes", "on")
    if dry:
        r = library_apply.apply_items(ids, action_ids=action_ids, dry_run=True, confirm=False)
        h._json(200, r)
        return True
    if not confirm:
        h._json(400, {"ok": False, "error": "执行写操作必须 confirm=true"})
        return True
    jid = library_apply.start_apply_job(ids, action_ids=action_ids, dry_run=False, confirm=True)
    h._json(200, {"ok": True, "running": True, "job": jid})
    return True


def _h_audit_override(h, path, method, q, body):
    body = body or {}
    item_id = str(body.get("item_id") or body.get("id") or "").strip()
    tmdb_id = _int(body.get("tmdb_id"), 0)
    if not item_id or tmdb_id <= 0:
        h._json(400, {"ok": False, "error": "需要 item_id 和 tmdb_id"})
        return True
    ok = library_audit.set_override(item_id, tmdb_id,
                                    media_type=body.get("media_type") or "tv",
                                    title=body.get("title") or "")
    h._json(200, {"ok": bool(ok), "error": "" if ok else "写入 override 失败"})
    return True


def _h_ai_suggest(h, path, method, q, body):
    """AI 判 TMDB：对歧义/未匹配条目给出候选排序建议（只写报告，不写 override）。"""
    from services import title_ai

    body = body or {}
    ids = body.get("item_ids") or body.get("ids") or []
    if isinstance(ids, str):
        ids = [x.strip() for x in ids.split(",") if x.strip()]
    limit = _int(body.get("limit"), 40) or 40
    want = {str(x) for x in ids} if isinstance(ids, list) and ids else set()
    d = library_audit.load_audit()
    rows, picked = [], 0
    for it in d.get("items") or []:
        if it.get("kind") != "tv":
            continue
        m = it.get("match") or {}
        if m.get("status") not in ("ambiguous", "unmatched"):
            continue
        if want and str(it.get("id")) not in want:
            continue
        if picked >= limit:
            break
        picked += 1
        samples = [f.get("name") for f in (it.get("files") or [])][:8]
        raw = it.get("current_name") or ""
        try:
            r = title_ai.suggest_for(raw, year=_int(it.get("year_hint"), 0),
                                     media_type="tv", samples=samples)
        except Exception as e:
            rows.append({"item_id": it.get("id"), "category": it.get("category"),
                         "current_name": raw, "query": "", "year": "",
                         "used_ai": False, "confident": False, "gap": "",
                         "cand_id": "", "cand_title": "", "cand_year": "",
                         "score": "", "reasons": "AI 调用失败：%s" % e})
            continue
        ranked = r.get("ranked") or []
        if not ranked:
            rows.append({"item_id": it.get("id"), "category": it.get("category"),
                         "current_name": raw, "query": r.get("query") or "",
                         "year": r.get("year") or "", "used_ai": bool(r.get("used_ai")),
                         "confident": False, "gap": "", "cand_id": "",
                         "cand_title": "", "cand_year": "", "score": "",
                         "reasons": "TMDB 无候选"})
            continue
        for idx, c in enumerate(ranked):
            rows.append({
                "item_id": it.get("id"), "category": it.get("category"),
                "current_name": raw, "query": r.get("query") or "",
                "year": r.get("year") or "", "used_ai": bool(r.get("used_ai")),
                "confident": bool(r.get("confident")) if idx == 0 else False,
                "gap": r.get("gap") if idx == 0 else "",
                "cand_id": c.get("id"), "cand_title": c.get("title"),
                "cand_year": c.get("year"), "score": c.get("score"),
                "reasons": " / ".join(c.get("reasons") or []),
            })
    out = {"ok": True, "scanned": picked, "rows": len(rows), "csv": ""}
    if rows:
        out["csv"] = _write_ai_csv(rows)
    h._json(200, out)
    return True


def _csv_safe(v):
    """D4-P2：防 CSV 公式注入——以 = + - @ 或制表/回车开头的单元格前置单引号。"""
    if v is None:
        return ""
    s = str(v)
    if s and s[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + s
    return s


def _write_ai_csv(rows):
    """把建议写到 reports/review/code-review2/00-ai-tmdb-suggestions.csv，失败退回 data/。"""
    from core import config
    from core.state import HERE

    cols = ["item_id", "category", "current_name", "query", "year", "used_ai",
            "confident", "gap", "cand_id", "cand_title", "cand_year", "score", "reasons"]
    _default = os.path.abspath(os.path.join(HERE, "..", "..", _AI_CSV_REL))
    target = config.g("AI_SUGGEST_CSV", "") or _default
    # B-P2-7：AI_SUGGEST_CSV 是可在 .env 中设置的任意路径，必须限制在 DATA_DIR 下，
    # 否则 post-auth 可借 open(p,"w")+makedirs 任意落盘。含 `..` 或越出 DATA_DIR 即回退默认。
    try:
        target = os.path.abspath(str(target))
        _allowed_roots = (os.path.abspath(library_apply._DATA_DIR), _default)
        _ok_path = any(
            target == r or target.startswith(r + os.sep) for r in _allowed_roots
        ) and ".." not in str(target).split(os.sep)
        if not _ok_path:
            log.warn("AI_SUGGEST_CSV 非法路径已回退默认", target)
            target = _default
    except Exception:
        target = _default
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
    w.writeheader()
    for r in rows:
        w.writerow({k: _csv_safe(r.get(k)) for k in cols})
    for p in (target, os.path.join(library_apply._DATA_DIR, "ai-tmdb-suggestions.csv")):
        try:
            os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
            with open(p, "w", encoding="utf-8", newline="") as f:
                f.write(buf.getvalue())
            return p
        except Exception as e:
            log.warn("AI 建议 CSV 写入失败 %s：%s" % (p, e))
    return ""


def _h_manifests(h, path, method, q, body):
    rows = []
    try:
        names = sorted(os.listdir(library_apply.MANIFEST_DIR), reverse=True)
    except Exception:
        names = []
    for n in names:
        if not n.endswith(".json"):
            continue
        try:
            with open(os.path.join(library_apply.MANIFEST_DIR, n), "r", encoding="utf-8") as f:
                d = json.load(f)
            rows.append({"id": d.get("id") or n[:-5], "created_at": d.get("created_at"),
                         "status": d.get("status"), "items": len(d.get("items") or []),
                         "ops": len(d.get("ops") or [])})
        except Exception:
            continue
    h._json(200, {"ok": True, "manifests": rows[:100]})
    return True


def _h_manifest_get(h, path, method, q, body):
    mid = path.rsplit("/", 1)[-1]
    p = os.path.join(library_apply.MANIFEST_DIR, mid + ".json")
    try:
        with open(p, "r", encoding="utf-8") as f:
            d = json.load(f)
        h._json(200, {"ok": True, "manifest": d})
    except Exception:
        h._json(404, {"ok": False, "error": "manifest 不存在"})
    return True


def _h_rollback(h, path, method, q, body):
    body = body or {}
    mid = str(body.get("manifest_id") or "").strip()
    confirm = str(body.get("confirm", False)).lower() in ("1", "true", "yes", "on")
    if not mid:
        h._json(400, {"ok": False, "error": "缺少 manifest_id"})
        return True
    r = library_apply.rollback(mid, confirm=confirm)
    h._json(200, r)
    return True


_ROUTES = [
    ("GET", "/api/library/audit", _h_audit_get),
    ("POST", "/api/library/audit", _h_audit_start),
    ("POST", "/api/library/audit/recheck", _h_audit_recheck),
    ("POST", "/api/library/audit/import", _h_audit_import),
    ("GET", _RE_ITEM, _h_audit_item),
    ("GET", "/api/library/audit/export", _h_audit_export),
    ("POST", "/api/library/audit/apply", _h_audit_apply),
    ("POST", "/api/library/audit/override", _h_audit_override),
    ("POST", "/api/library/audit/ai-suggest", _h_ai_suggest),
    ("GET", "/api/library/manifests", _h_manifests),
    ("GET", _RE_MANIFEST, _h_manifest_get),
    ("POST", "/api/library/audit/rollback", _h_rollback),
]


def _match(matcher, path):
    if hasattr(matcher, "fullmatch"):
        return matcher.fullmatch(path)
    if isinstance(matcher, tuple):
        return path in matcher
    return path == matcher


def handle(h, path, method, q, body):
    for methods, matcher, fn in _ROUTES:
        if method not in (methods if isinstance(methods, tuple) else (methods,)):
            continue
        if _match(matcher, path):
            return fn(h, path, method, q, body)
    return False
