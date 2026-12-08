"""通知 / 派生通知 / 概要层（A-32 facade 拆分 Phase D）。

本模块只迁入函数逻辑；`_NOTIF_READ`/`_NOTIF_READ_DDL`/`_DERIVED_STATUS`/
`_DERIVED_WINDOW_H`/`_POSTER_POOL`/`db`/`tmdb`/`time` 等模块级名字仍留在 api.subs。
测试 monkeypatch subs.db.list_notifs、subs._derived_notifs、subs._mark_derived_read
等必须继续生效，因此每个函数体首行 `import api.subs as _T`，所有跨函数调用与
模块级名字一律走 `_T.<name>`，不复制状态。模块顶层不 import api.subs（避免循环导入）。
"""


def _notif_read_set():
    """读取派生通知的已读键集合（惰性建表）。"""
    import api.subs as _T
    try:
        with _T.db.connx() as c:
            c.execute(_T._NOTIF_READ_DDL)
            return {r[0] for r in c.execute("SELECT key FROM notif_read")}
    except Exception:
        return set()


def _mark_derived_read(key):
    import api.subs as _T
    try:
        with _T.db.connx() as c:
            c.execute(_T._NOTIF_READ_DDL)
            c.execute("INSERT OR REPLACE INTO notif_read(key, ts) VALUES(?, ?)",
                      (str(key), _T.db.now()))
        return True
    except Exception:
        return False


def _derived_notifs(within_hours=24):
    """从 job 表派生近 N 小时 fail/error/timeout/interrupted 的通知（不落 notif 表）。"""
    import api.subs as _T
    _since = _T.time.time() - within_hours * 3600
    cutoff = _T.time.strftime("%Y-%m-%d %H:%M:%S", _T.time.localtime(_since))
    # 必须走轻量查询：list_jobs() 会把 limit 夹到 500 且 SELECT *（含 detail）。
    # 旧实现 list_jobs(2000) 实际只拿到最近 500 条 —— 实测 24h 内有 539 条 job，
    # 最早那批失败通知被静默丢弃；同时每次轮询都要读出数百 KB 的 detail。
    try:
        jobs = _T.db.list_jobs_light(2000, since=_since,
                                     statuses=_T._DERIVED_STATUS)
    except Exception:
        return []
    out, seen = [], set()
    for j in jobs:
        try:
            st = str(j.get("status") or "").lower()
            if st not in _T._DERIVED_STATUS:
                continue
            ts = str(j.get("ts") or "")
            if not ts or ts < cutoff:
                continue
            kind = str(j.get("kind") or "")
            target = str(j.get("target") or "")
            key = (kind, target, ts)
            if key in seen:
                continue
            seen.add(key)
            jid = int(j.get("id") or 0)
            out.append({
                "id": "j%d" % jid, "ts": ts, "level": "error",
                "text": str(j.get("message") or ("%s %s" % (kind, st)))[:480],
                "kind": kind, "target": target, "status": st,
                "derived": True, "job_id": jid,
            })
        except Exception:
            continue
    return out


def _h_notifications(h, path, method, q, body, mg):
    import api.subs as _T
    # M-10：通知中心 = 持久化 notif 表 + 从近期失败 job 派生（仅展示，不写表）。
    # A-14：派生项与持久化通知统一按同一 (ts,id) 游标合并、只切一页；不再「先合并再 items[:_limit]」，
    #       且 count 恒等于本页实际条数。游标 before_ts/before_id = 上一页最后一条，取严格更旧者。
    try:
        _limit = max(1, min(500, int((q.get("limit") or ["100"])[0] or 100)))
    except Exception:
        _limit = 100
    try:
        _offset = max(0, int((q.get("offset") or ["0"])[0] or 0))
    except Exception:
        _offset = 0
    _before_ts = ((q.get("before_ts") or [""])[0] or "")
    try:
        _before_id = int((q.get("before_id") or [""])[0] or 0)
    except Exception:
        _before_id = 0
    _kind = (q.get("kind") or [""])[0]
    readset = _T._notif_read_set()
    derived = _T._derived_notifs()

    def _idnum(x):
        i = x.get("id")
        if isinstance(i, int):
            return i
        s = str(i or "")
        if s[:1] in ("j", "J"):
            try:
                return int(s[1:] or 0)
            except Exception:
                return 0
        try:
            return int(s or 0)
        except Exception:
            return 0

    # A-20：持久化通知改走 SQL 分页（offset 深页 / (ts,id) 游标），不再"多取 offset+200 后本地切片"。
    # 仅用较小 newest 窗口做去重/已记录判定；派生项只在首页或游标页参与合并（深 offset 页只取持久化表）。
    try:
        _nidx_items = _T.db.list_notifs(500, offset=0)
    except Exception:
        _nidx_items = []
    nidx = {}
    for x in _nidx_items:
        nidx.setdefault((str(x.get("kind") or ""), str(x.get("target") or "")),
                        []).append(str(x.get("ts") or ""))
    existing_keys = {(str(x.get("kind") or ""), str(x.get("target") or ""),
                      str(x.get("ts") or "")) for x in _nidx_items}

    use_cursor = bool(_before_ts or _before_id)
    if use_cursor:
        base_items = _T.db.list_notifs(_limit, offset=0, kind=(_kind or None),
                                       before_ts=(_before_ts or None),
                                       before_id=(_before_id or None))
        take_derived = True
    elif _offset == 0:
        base_items = _T.db.list_notifs(_limit, offset=0, kind=(_kind or None))
        take_derived = True
    else:
        base_items = _T.db.list_notifs(_limit, offset=_offset, kind=(_kind or None))
        take_derived = False

    # 派生项去重后合并（job 失败通常另写一条同 (kind,target) 的 notif，ts>=job.ts 即视为已记录）。
    merged = []
    for d in derived:
        if _kind and str(d.get("kind") or "") != _kind:
            continue
        if (d["kind"], d["target"], d["ts"]) in existing_keys:
            continue
        if any(nts >= d["ts"] for nts in nidx.get((d["kind"], d["target"]), [])):
            continue
        d["read"] = 1 if d["id"] in readset else 0
        merged.append(d)

    page_items = list(base_items) + (list(merged) if take_derived else [])
    if use_cursor:
        _cur = (_before_ts, _before_id)
        page_items = [x for x in page_items
                      if (str(x.get("ts") or ""), _idnum(x)) < _cur]
    page_items.sort(key=lambda x: (str(x.get("ts") or ""), _idnum(x)), reverse=True)
    page = page_items[:_limit]

    derived_unread = sum(1 for d in merged if d.get("read") == 0)
    # 无 kind 时不传 kwarg，兼容既有 monkeypatch(lambda: 0) 与旧签名。
    total_unread = ((_T.db.notif_unread(kind=_kind) if _kind else _T.db.notif_unread())
                    + derived_unread)
    h._json(200, {"items": page, "count": len(page),
                  "unread": total_unread, "now": _T.db.now()})
    return True


def _h_notif_read(h, path, method, q, body, mg):
    import api.subs as _T
    # M-10：单条已读（body.id 或 ?id=）。支持持久化 notif（int id）与派生项（"j<job>"）。
    # 缺省回退全量已读，保持旧前端兼容。
    raw = None
    try:
        raw = (body or {}).get("id")
    except Exception:
        raw = None
    if raw in (None, "", 0):
        raw = (q.get("id") or [None])[0]
    _idtxt = "" if raw in (None, "") else str(raw).strip()
    if _idtxt[:1] in ("j", "J"):
        _T._mark_derived_read(_idtxt)
        h._json(200, {"ok": True, "id": _idtxt})
        return True
    try:
        _nid = int(_idtxt or 0)
    except Exception:
        _nid = 0
    try:
        if _nid:
            with _T.db.connx() as _c:
                _c.execute("UPDATE notif SET read=1 WHERE id=?", (_nid,))
        else:
            _T.db.mark_notifs_read()
    except Exception:
        pass
    h._json(200, {"ok": True, "id": _nid or None})
    return True


def _h_posters(h, path, method, q, body, mg):
    import api.subs as _T
    subs = _T.db.list_pan_subs()
    if (q.get("enabled") or ["0"])[0] in ("1", "true", "yes"):
        subs = [s for s in subs if int(s.get("enabled") or 0) == 1]
    if (q.get("archived") or ["0"])[0] in ("0", "false", "no"):
        subs = [s for s in subs if int(s.get("archived") or 0) == 0]

    def _one(s):
        title = (s.get("name") or s.get("keyword") or "").strip()
        return str(s.get("id") or ""), _T.tmdb.poster_url(title, s.get("media_type") or "tv", int(s.get("tmdb_id") or 0))
    rows = list(_T._POSTER_POOL.map(_one, subs))
    h._json(200, {"posters": {k: v for k, v in rows if k and v}})
    return True


def _h_summary(h, path, method, q, body, mg):
    import api.subs as _T
    subs = _T.db.list_pan_subs()
    enabled = [s for s in subs if int(s.get("enabled") or 0) == 1]
    by_status = {}
    for s in subs:
        k = str(s.get("last_status") or "idle")
        by_status[k] = by_status.get(k, 0) + 1
    jobs = _T.db.list_jobs_light(200)
    h._json(200, {
        "total": len(subs), "enabled": len(enabled),
        "disabled": len(subs) - len(enabled),
        "archived": len([s for s in subs if int(s.get("archived") or 0) == 1]),
        "running": len([s for s in enabled if str(s.get("last_status") or "") == "running"]),
        "status": by_status,
        "jobs_running": len([j for j in jobs if j.get("status") == "running"]),
        "jobs_failed": len([j for j in jobs if j.get("status") in ("fail", "error", "timeout")]),
        "generated_at": _T.db.now(),
    })
    return True
