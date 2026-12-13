"""飞牛影视媒体库只读 API。

直接读取本机 trim.media 的 SQLite（默认 /usr/local/apps/@appdata/trim.media/database/trimmedia.db），
不依赖飞牛 Web 登录；媒体库归属来自 item_ancestor.ancestor_guid -> MediaDB item。
"""
import os
import sqlite3
import urllib.parse

from core import config, log
from core.errtext import safe_err
from integrations import feiniu_media

DB_PATH = lambda: config.g("FEINIU_DB", "/usr/local/apps/@appdata/trim.media/database/trimmedia.db")
IMG_DIR = lambda: config.g("FEINIU_IMG_DIR", "/vol1/@appmeta/trim.media/img")


def _conn():
    p = DB_PATH()
    if not os.path.isfile(p):
        raise FileNotFoundError("飞牛影视数据库不存在: %s" % p)
    c = sqlite3.connect("file:%s?mode=ro" % p, uri=True, timeout=3)
    c.row_factory = sqlite3.Row
    return c


def _libraries(c):
    rows = c.execute("""
        SELECT i.guid, i.title, i.type, c.category, c.dir_list
        FROM item i LEFT JOIN mediadb_config c ON c.item_guid = i.guid
        WHERE i.type = 'MediaDB' ORDER BY i.title
    """).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        counts = {x["type"]: x["c"] for x in c.execute(
            "SELECT i.type, COUNT(*) c FROM item_ancestor a JOIN item i ON i.guid=a.item_guid "
            "WHERE a.ancestor_guid=? AND i.type IN ('TV','Movie') GROUP BY i.type", (d["guid"],))}
        d["tv_count"] = counts.get("TV", 0)
        d["movie_count"] = counts.get("Movie", 0)
        d["count"] = d["tv_count"] + d["movie_count"]
        d.pop("dir_list", None)
        out.append(d)
    return out


def _poster_url(r):
    p = (r["posters"] or "").strip()
    if not p:
        return ""
    return "/api/feiniu/poster?p=" + urllib.parse.quote(p, safe="")


def _items(c, library, q, offset, limit):
    if library == "all":
        where = ("i.type IN ('TV','Movie') AND EXISTS ("
                 "SELECT 1 FROM item_ancestor a JOIN item m ON m.guid=a.ancestor_guid "
                 "WHERE a.item_guid=i.guid AND m.type='MediaDB')")
        args = []
    else:
        where = ("i.type IN ('TV','Movie') AND EXISTS ("
                 "SELECT 1 FROM item_ancestor a WHERE a.item_guid=i.guid AND a.ancestor_guid=?)")
        args = [library]
    if q:
        where += " AND (i.title LIKE ? OR i.original_title LIKE ?)"
        args += ["%" + q + "%", "%" + q + "%"]
    total = c.execute("SELECT COUNT(*) FROM item i WHERE " + where, args).fetchone()[0]
    rows = c.execute("""
        SELECT i.guid,i.type,i.title,i.original_title,i.posters,i.release_date,i.first_air_date,
               i.number_of_seasons,i.number_of_episodes,i.vote_average
        FROM item i
        WHERE %s ORDER BY i.title COLLATE NOCASE, i.guid LIMIT ? OFFSET ?
    """ % where, args + [int(limit), int(offset)]).fetchall()
    items = []
    for r in rows:
        d = dict(r)
        y = (d.get("release_date") or d.get("first_air_date") or "")[:4]
        d["year"] = y
        d["poster"] = _poster_url(d)
        d["kind"] = "剧集" if d["type"] == "TV" else "电影"
        items.append(d)
    return {"items": items, "total": total, "offset": int(offset), "limit": int(limit)}


def _file_rows(c, item_guid):
    rows = c.execute("""
        SELECT m.path,m.size,m.item_guid,m.type,i.title,i.season_number,i.episode_number
        FROM item_media m JOIN item i ON i.guid=m.item_guid
        WHERE m.item_guid=? ORDER BY i.season_number,i.episode_number,m.path
    """, (item_guid,)).fetchall()
    # D4-P2：对外只暴露文件名，不回显本机绝对路径（避免泄露部署目录结构）。
    return [{"path": os.path.basename(r["path"] or "") or (r["path"] or ""), "size": r["size"], "season": r["season_number"],
             "episode": r["episode_number"], "title": r["title"]} for r in rows]


def _detail(c, guid):
    r = c.execute("""SELECT guid,type,title,original_title,overview,posters,release_date,first_air_date,
                     number_of_seasons,number_of_episodes,vote_average,path FROM item WHERE guid=?""", (guid,)).fetchone()
    if not r:
        return None
    d = dict(r); d.pop("path", None)  # B-P2-3：不对外回显本机绝对路径
    d["poster"] = _poster_url(d); d["kind"] = "剧集" if d["type"] == "TV" else "电影"
    d["year"] = (d.get("release_date") or d.get("first_air_date") or "")[:4]
    d["seasons"] = []; d["files"] = []
    if d["type"] == "TV":
        seasons = c.execute("SELECT guid,title,season_number FROM item WHERE parent_guid=? AND type='Season' ORDER BY season_number", (guid,)).fetchall()
        for s in seasons:
            eps = c.execute("""SELECT i.guid,i.title,i.season_number,i.episode_number,i.path,
                               (SELECT m.path FROM item_media m WHERE m.item_guid=i.guid LIMIT 1) mp,
                               (SELECT m.size FROM item_media m WHERE m.item_guid=i.guid LIMIT 1) msize
                               FROM item i WHERE i.parent_guid=? AND i.type='Episode'
                               ORDER BY i.episode_number""", (s["guid"],)).fetchall()
            sd = {"guid": s["guid"], "title": s["title"], "season": s["season_number"], "episode_count": len(eps),
                  "episodes": []}
            for e in eps:
                sd["episodes"].append({"guid": e["guid"], "title": e["title"], "season": e["season_number"],
                                       "episode": e["episode_number"],
                                       "path": os.path.basename((e["mp"] or e["path"]) or "") or (e["mp"] or e["path"]),
                                       "size": e["msize"] or 0})
                d["files"].append(sd["episodes"][-1])
            d["seasons"].append(sd)
    else:
        d["files"] = _file_rows(c, guid)
    return d


def _send_bytes(h, b, ctype):
    h.send_response(200)
    h.send_header("Content-Type", ctype)
    h.send_header("Cache-Control", "public, max-age=86400")
    h.send_header("Content-Length", str(len(b)))
    h.end_headers()
    h.wfile.write(b)


def _send_poster(h, p):
    p = urllib.parse.unquote(p or "")
    if p.startswith("remote:"):
        try:
            b, ctype = feiniu_media.poster_bytes(p[len("remote:"):])
        except Exception as e:
            log.warn("feiniu.poster", e)
            return h._json(502, {"error": safe_err(e)})
        return _send_bytes(h, b, ctype)
    if not p or ".." in p:
        return h._json(404, {"error": "poster not found"})
    root = os.path.realpath(IMG_DIR())
    full = os.path.realpath(os.path.join(root, p.lstrip("/")))
    if not full.startswith(root + os.sep) or not os.path.isfile(full):
        return h._json(404, {"error": "poster not found"})
    ext = os.path.splitext(full)[1].lower()
    ctype = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
             ".webp": "image/webp", ".gif": "image/gif"}.get(ext, "application/octet-stream")
    with open(full, "rb") as f:
        b = f.read()
    _send_bytes(h, b, ctype)


def handle(h, path, method, q, body):
    try:
        if path == "/api/feiniu/libraries" and method == "GET":
            warn = ""
            if feiniu_media.configured():
                try:
                    h._json(200, {"libraries": feiniu_media.libraries(),
                                  "source": "remote",
                                  "server": feiniu_media.server_label()})
                    return True
                except Exception as e:
                    warn = safe_err(e)
                    log.warn("feiniu.remote", e)
            c = _conn()
            try:
                out = {"libraries": _libraries(c), "source": "local"}
            finally:
                c.close()
            if warn:
                out["warning"] = warn
            h._json(200, out)
            return True
        if path == "/api/feiniu/items" and method == "GET":
            lib = (q.get("library") or ["all"])[0] or "all"
            kw = (q.get("q") or [""])[0].strip()
            try:
                off = max(0, int((q.get("offset") or ["0"])[0]))
                lim = min(200, max(1, int((q.get("limit") or ["80"])[0])))
            except Exception:
                off, lim = 0, 80
            warn = ""
            if feiniu_media.configured():
                try:
                    out = feiniu_media.items(lib, kw, off, lim)
                    out.update({"source": "remote",
                                "server": feiniu_media.server_label()})
                    h._json(200, out)
                    return True
                except Exception as e:
                    warn = safe_err(e)
                    log.warn("feiniu.remote", e)
            c = _conn()
            try:
                out = _items(c, lib, kw, off, lim)
                out["source"] = "local"
            finally:
                c.close()
            if warn:
                out["warning"] = warn
            h._json(200, out)
            return True
        if path == "/api/feiniu/item" and method == "GET":
            guid = (q.get("guid") or [""])[0]
            warn = ""
            if feiniu_media.configured():
                try:
                    d = feiniu_media.item(guid)
                    if not d:
                        h._json(404, {"error": "not found"})
                    else:
                        d["source"] = "remote"
                        d["server"] = feiniu_media.server_label()
                        h._json(200, d)
                    return True
                except Exception as e:
                    warn = safe_err(e)
                    log.warn("feiniu.remote", e)
            c = _conn()
            try:
                d = _detail(c, guid)
            finally:
                c.close()
            if not d:
                h._json(404, {"error": "not found"})
            else:
                if warn:
                    d["warning"] = warn
                h._json(200, d)
            return True
        if path == "/api/feiniu/poster" and method == "GET":
            _send_poster(h, (q.get("p") or [""])[0])
            return True
    except Exception as e:
        h._json(500, {"error": safe_err(e)})
        return True
    return False
