"""批量预演 job 层（A-32 facade 拆分 Phase B）。

本模块只迁入函数逻辑；全部可变/可 patch 对象（_BATCH_JOBS/_BATCH_LK/_BATCH_JOB_KIND/
_BATCH_TTL/_BPLAN_POOL/_SYNC_PLAN_POOL/_cf_wait/_cf_as_completed/db/config/log/threading）
仍留在 api.subs。测试 monkeypatch subs.db.list_pan_subs、subs._batch_plan_summary、
subs._cf_wait、subs._BATCH_JOBS 等必须继续生效，因此这里统一在函数内
`import api.subs as _T`，所有跨函数/全局访问一律走 `_T.<name>`，不复制状态。
模块顶层不 import api.subs，避免循环导入。
"""


def _batch_plan_summary(x):
    """单订阅预演摘要（复用同步路径 _one 的字段结构）。"""
    import api.subs as _T
    try:
        pl = _T.transfer._plan(x, apply=False)
        return {"id": x.get("id"), "name": x.get("name"),
                "ok": pl.get("ok"), "msg": pl.get("msg"),
                "missing_count": pl.get("missing_count"),
                "no_reuse": bool(pl.get("no_reuse")),
                "no_episode": bool(pl.get("no_episode"))}
    except Exception as e:
        return {"id": x.get("id"), "name": x.get("name"), "ok": False, "msg": str(e)}


def _bp_detail(row):
    import api.subs as _T
    d = (row or {}).get("detail")
    if isinstance(d, str):
        try:
            d = _T.json.loads(d)
        except Exception:
            d = {}
    return d or {}


def _bp_load(job_id):
    """从 DB 读取批量预演 job（权威来源），返回统一 dict；不存在/非本类型返回 None。"""
    import api.subs as _T
    try:
        jid = int(job_id)
    except Exception:
        return None
    try:
        row = _T.db.get_job(jid)
    except Exception:
        return None
    if not row or str(row.get("kind") or "") != _T._BATCH_JOB_KIND:
        return None
    d = _T._bp_detail(row)
    results = {}
    for k, v in (d.get("results") or {}).items():
        try:
            results[int(k)] = v
        except Exception:
            continue
    subs = {}
    for k, v in (d.get("subs") or {}).items():
        try:
            subs[int(k)] = v
        except Exception:
            continue
    order = []
    for x in (d.get("order") or []):
        try:
            order.append(int(x))
        except Exception:
            continue
    return {"id": jid, "job": str(jid), "ts": float(d.get("ts") or 0),
            "total": int(d.get("total") or len(order)), "order": order,
            "results": results, "done": len(results),
            "status": str(row.get("status") or d.get("status") or "running"),
            "cancel": bool(d.get("cancel")), "error": str(d.get("error") or ""),
            "owner": str(d.get("owner") or ""), "subs": subs}


def _bp_save(job, status=None, message=None):
    """把 job 权威状态写回 DB（detail=JSON，含 ts/order/results/subs/cancel/error）。"""
    import api.subs as _T
    status = status or job.get("status") or "running"
    d = {"ts": job.get("ts"), "total": job.get("total"), "order": job.get("order") or [],
         "results": job.get("results") or {}, "cancel": bool(job.get("cancel")),
         "error": job.get("error") or "", "subs": job.get("subs") or {},
         "owner": job.get("owner") or "",
         "status": status, "done": len(job.get("results") or {})}
    if status != "running":
        # 终态后不再需要整行订阅快照（重启恢复只用于 running）：subs 压缩为 id/name，
        # 仍保留待完成项名称回显，避免 job.detail 长期占用上百 KB。
        try:
            d, _ = _T.db.compact_job_detail(_T._BATCH_JOB_KIND, d)
        except Exception:
            pass
    try:
        _T.db.update_job(int(job["id"]), status, message if message is not None else "", d)
    except Exception as e:
        _T.log.err("subs.batch_plan.save", e, str(job.get("id")))


def _bp_cleanup(now_ts):
    """安全清理：把长时间停在 running 的批量预演 job（进程重启/线程丢失）标记为失败，
    避免任务中心永久 running；只处理超过 _BATCH_TTL 的旧任务。"""
    import api.subs as _T
    try:
        jobs = _T.db.list_jobs(limit=500, kind=_T._BATCH_JOB_KIND)
    except Exception:
        return
    for r in jobs:
        try:
            if str(r.get("status") or "") != "running":
                continue
            d = _T._bp_detail(r)
            ts = float(d.get("ts") or 0)
            if now_ts - ts > _T._BATCH_TTL:
                d["error"] = "超时未完成（可能进程重启/线程丢失），已标记失败"
                d["status"] = "error"
                try:
                    d, _ = _T.db.compact_job_detail(_T._BATCH_JOB_KIND, d)
                except Exception:
                    pass
                _T.db.update_job(int(r["id"]), "error", d["error"], d)
        except Exception:
            continue


def _batch_plan_worker(job_id):
    """后台线程：并发（<=4）计算每个订阅预演；每完成一项即持久化到 DB（可恢复）。"""
    import api.subs as _T
    job = _T._bp_load(job_id)
    if not job:
        return
    order = list(job.get("order") or [])
    ex = _T._BPLAN_POOL  # 模块级共享池
    futs = {}
    err = None
    try:
        for sid in order:
            j = _T._bp_load(job_id)
            # 取消或已被清理为终态（error 等）即停止提交剩余项
            if not j or j.get("cancel") or str(j.get("status") or "") not in ("running", ""):
                break
            sub_ = j.get("subs", {}).get(int(sid))
            if not sub_:
                continue
            futs[ex.submit(_T._batch_plan_summary, sub_)] = int(sid)
        for f in _T._cf_as_completed(list(futs.keys())):
            j = _T._bp_load(job_id)
            if not j or j.get("cancel") or str(j.get("status") or "") not in ("running", ""):
                # 取消/终态：不再计入剩余项，交由 finally 标记 cancelled 或保留已有结论
                break
            sid = futs[f]
            try:
                item = f.result()
            except Exception as e:
                item = {"id": sid, "name": (j.get("subs", {}).get(int(sid)) or {}).get("name"),
                        "ok": False, "msg": str(e)}
            item["state"] = "done"
            j = _T._bp_load(job_id)
            if not j or j.get("cancel") or str(j.get("status") or "") not in ("running", ""):
                break
            j["results"][int(sid)] = item
            _T._bp_save(j, status="running",
                        message="进行中 %d/%d" % (len(j["results"]), j.get("total") or 0))
    except Exception as e:  # 兜底：不让线程整体崩掉
        err = e
    finally:
        j = _T._bp_load(job_id)
        if j is not None:
            if err is not None:
                j["error"] = str(err)
                j["status"] = "error"
                _T._bp_save(j, status="error", message="失败：%s" % err)
            elif j.get("cancel") or str(j.get("status") or "") == "cancelled":
                j["status"] = "cancelled"
                _T._bp_save(j, status="cancelled",
                            message="已取消（完成 %d 项）" % len(j.get("results") or {}))
            elif str(j.get("status") or "") not in ("running", ""):
                # 已被清理/其它路径置为终态（如超时清理为 error）：保留已有结论，不覆盖
                pass
            else:
                j["status"] = "done"
                _T._bp_save(j, status="done",
                            message="完成（%d 项）" % len(j.get("results") or {}))


def _h_batch_plan(h, path, method, q, body, mg):
    import api.subs as _T
    ids = body.get("ids")
    subs = _T.db.list_pan_subs()
    if ids is None:
        # 未显式选择时只预演"活跃"订阅（enabled 且未归档）。此前会把全库
        # （线上 237 条，其中 182 条已归档）一次性塞进 4 线程池，每条都要扫
        # 123 目录 + TMDB，既打满上游配额，也让界面混入归档条目。
        # enabled 缺省按 1 处理（与 _meta_warm_loop 同口径），archived 缺省按 0。
        subs = [x for x in subs
                if int(x.get("archived") or 0) == 0
                and int(1 if x.get("enabled") is None else (x.get("enabled") or 0)) == 1]
    # A-19b：ids 显式提供就按其过滤（含空列表）。空列表=明确"无选中"，返回 0 项，
    # 不可退化成"全部"（旧实现 `and ids` 会把显式 [] 当成未提供）。
    if ids is not None:
        if isinstance(ids, list):
            try:
                _idset = set(int(i) for i in ids)
            except Exception:
                _idset = set()
            subs = [x for x in subs if int(x["id"]) in _idset]
        else:
            try:
                _one = int(ids)
                subs = [x for x in subs if int(x["id"]) == _one]
            except Exception:
                subs = []
    if not subs:
        h._json(200, {"ok": True, "job": "", "total": 0, "results": []})
        return True
    # 上限保护：job.detail 需要保存订阅快照（约 500B/条），且每完成一项都会整行重写，
    # 数量过大既拖慢预演也会让 /api/jobs 的响应体膨胀。超限要求显式分批。
    try:
        _max = int(_T.config.g("SUBHUB_BATCH_PLAN_MAX", "120") or 120)
    except Exception:
        _max = 120
    _max = max(1, min(500, _max))
    if len(subs) > _max:
        h._json(400, {"ok": False,
                      "error": "单次最多预演 %d 条（当前 %d 条），请分批选择" % (_max, len(subs)),
                      "total": len(subs), "max": _max})
        return True
    # 兼容旧脚本/旧页面：sync=true 保留旧的同步返回 {ok, results:[...]}
    if body.get("sync"):
        out = []
        _ex = _T._SYNC_PLAN_POOL
        # D-12：同步兜底超时必须小于 HTTP 超时（≤10s），未算完的项返回 preparing，
        # 而不是在请求线程里干等 75s 触发浏览器超时。前端默认走异步 job + 轮询。
        try:
            _wait_s = float(_T.config.g("SUBHUB_BATCH_PLAN_WAIT", "8") or 8)
        except Exception:
            _wait_s = 8.0
        _wait_s = max(3.0, min(10.0, _wait_s))
        _futs = {_ex.submit(_T._batch_plan_summary, x): x for x in subs}
        _done, _pending = _T._cf_wait(_futs, timeout=_wait_s)
        for _f in _done:
            try:
                out.append(_f.result())
            except Exception as e:
                _x = _futs.get(_f) or {}
                out.append({"id": _x.get("id"), "name": _x.get("name"), "ok": False, "msg": str(e)})
        for _f in _pending:
            try:
                _f.cancel()
            except Exception:
                pass
            _x = _futs.get(_f) or {}
            out.append({"id": _x.get("id"), "name": _x.get("name"), "ok": True,
                        "preparing": True, "pending": True, "reason": "计算中，稍后重试"})
        _order = {x["id"]: i for i, x in enumerate(subs)}
        out.sort(key=lambda o: _order.get(o.get("id"), 1 << 30))
        h._json(200, {"ok": True, "results": out})
        return True
    now_ts = _T.time.time()
    _T._bp_cleanup(now_ts)  # 安全回收上一次进程遗留的 running（重启/线程丢失）
    order = []
    subs_map = {}
    for x in subs:
        sid = int(x["id"])
        order.append(sid)
        subs_map[sid] = x
    # Phase4：为本次预演 job 生成归属令牌；只有持 owner 的调用方能取消（避免按 job id
    # 取消任意任务）。回归兼容：owner 缺省时 cancel 仍按旧行为，但审计记录。
    import secrets as _secrets
    _owner = _secrets.token_hex(16)
    detail = {"ts": now_ts, "total": len(subs), "order": order, "results": {},
              "cancel": False, "error": "", "subs": subs_map, "status": "running",
              "owner": _owner}
    try:
        jid = _T.db.add_job(_T._BATCH_JOB_KIND, "批量预演", "running",
                            "开始（%d 项）" % len(subs), detail=detail)
    except Exception as e:
        _T.log.err("subs.batch_plan.create", e)
        h._json(500, {"ok": False, "error": "创建批量预演任务失败：%s" % e})
        return True
    job_id = str(jid)
    with _T._BATCH_LK:
        _T._BATCH_JOBS[job_id] = {"job": job_id, "ts": now_ts, "status": "running"}
    _T.threading.Thread(target=_T._batch_plan_worker, args=(jid,), daemon=True).start()
    h._json(200, {"ok": True, "job": job_id, "total": len(subs), "status": "running",
                  "owner": _owner})
    return True


def _h_batch_plan_status(h, path, method, q, body, mg):
    import api.subs as _T
    job_id = (q.get("job") or [""])[0]
    job = _T._bp_load(job_id)  # 权威来源：DB job 表，关闭抽屉/进程重启后仍可恢复
    if not job:
        h._json(404, {"ok": False, "error": "job not found"})
        return True
    status = job.get("status")
    total = job.get("total") or 0
    order = list(job.get("order") or [])
    results = dict(job.get("results") or {})
    subs_map = job.get("subs") or {}
    cancelled = bool(job.get("cancel")) or status == "cancelled"
    out = []
    for sid in order:
        s = int(sid)
        if s in results:
            it = dict(results[s])
            it.setdefault("state", "done")
            out.append(it)
        else:
            nm = (subs_map.get(s) or {}).get("name")
            out.append({"id": s, "name": nm,
                        "state": ("cancelled" if cancelled else "pending")})
    h._json(200, {"ok": True, "job": str(job_id), "status": status, "total": total,
                  "done": len(results), "pending": max(0, total - len(results)),
                  "error": job.get("error") or "", "results": out})
    return True


def _h_batch_plan_cancel(h, path, method, q, body, mg):
    import api.subs as _T
    job_id = body.get("job") or ((q.get("job") or [""])[0])
    job = _T._bp_load(job_id)
    if not job:
        h._json(404, {"ok": False, "error": "job not found"})
        return True
    # Phase4：归属校验——若该 job 记录了 owner，则取消方必须提供匹配的 owner。
    _want = str(job.get("owner") or "")
    _got = str(body.get("owner") or ((q.get("owner") or [""])[0]) or "")
    if _want and _got != _want:
        h._json(403, {"ok": False, "error": "forbidden：缺省或错误的预演归属令牌"})
        return True
    job["cancel"] = True
    if job.get("status") == "running":
        job["status"] = "cancelled"
    _T._bp_save(job, status=job.get("status") or "cancelled", message="已请求取消")
    h._json(200, {"ok": True})
    return True
