"""v2.25.0 A-32 Phase E：api/subs.py 的「运行/预演/转存/批量/停止」HTTP handler 层。

拆分原则（facade 语义）：api/subs.py 仍是唯一状态持有者——线程池、锁、
_PENDING/_SLOTS/_RUN_*、_claim_active/_reserve_slots/_release_slots/
_submit_run/_submit_prepared/_is_pending/_untrack_pending 全部留在 facade。
本模块每个函数体首行 `import api.subs as _T`，所有跨函数调用与模块级名字
一律 `_T.<name>`，保证既有测试 monkeypatch `api.subs.<name>` 继续生效。
顶层禁止 import api.subs（避免循环导入）。
"""


def _h_sub_run(h, path, method, q, body, mg):
    import api.subs as _T
    apply_ = (q.get("apply") or ["0"])[0] in ("1", "true", "yes")
    sid = int(mg.group(1))
    # A-07/D-02：手动运行不再"提交即回 started 无 job"。改为：判重 → 预留容量 → 预建 queued
    # job → 投递；_run_pan 抢锁/租约失败时把该 job 回写 fail，绝不假 started。
    sub = _T.db.get_pan_sub(sid)
    if not sub:
        h._json(404, {"ok": False, "error": "not found"})
        return True
    if not _T._claim_active(sid):
        h._json(200, {"ok": False, "error": "already running", "running": True,
                      "queued": False, "apply": apply_})
        return True
    if not _T._reserve_slots(1):
        _T._untrack_pending(sid)
        h._json(429, {"ok": False, "error": "运行队列已满，请稍后重试"})
        return True
    try:
        jid = int(_T.db.add_job("pan_run", str(sub.get("name") or ("订阅%d" % sid)),
                                "queued", "已提交，排队中…", sid=sid))
    except Exception as e:
        _T.log.err("subs.sub_run.add_job", e)
        _T._release_slots(1)
        _T._untrack_pending(sid)
        h._json(200, {"ok": False, "error": "创建任务失败：%s" % e})
        return True

    def _runner():
        try:
            granted = _T.transfer._run_pan(sid, apply_, job_id=jid)
        except Exception as e:
            try:
                _T.db.update_job(jid, "fail", "运行异常：%s" % e)
            except Exception as e2:
                # A-39：运行异常回写 job 失败状态是状态写路径，记录后仍走 log.err。
                _T.log.err("subs.sub_run.runner.update_job", e2, extra="job=%s" % jid)
            _T.log.err("subs.sub_run.runner", e)
            return False
        if granted is False:
            try:
                _T.db.update_job(jid, "fail", "未获得执行权（重复/租约冲突），已跳过")
            except Exception as e2:
                # A-39：未获得执行权需回写 fail，写失败记录（状态写路径）。
                _T.log.err("subs.sub_run.notgranted", e2, extra="job=%s" % jid)
        return granted

    if not _T._submit_prepared(_runner, sid):
        # 投递失败：_submit_prepared 已释放 slot/quota/claim，这里只需补偿 job 行。
        try:
            _T.db.update_job(jid, "fail", "投递失败（运行队列已满）")
        except Exception as e2:
            # A-39：投递失败补偿 job 行，写失败记录（状态写路径）。
            _T.log.err("subs.sub_run.dispatch_fail", e2, extra="job=%s" % jid)
        h._json(429, {"ok": False, "error": "运行队列已满，请稍后重试"})
        return True
    h._json(200, {"ok": True, "started": True, "job": jid, "job_id": jid, "apply": apply_})
    return True


def _h_sub_plan(h, path, method, q, body, mg):
    import api.subs as _T
    sub_ = _T.db.get_pan_sub(int(mg.group(1)))
    if not sub_:
        h._json(404, {"error": "not found"})
        return True
    # 刷新预演时清掉 substat 的进程内完成度缓存，避免刚补完的集数仍显示缺失。
    if (q.get("refresh") or ["0"])[0] in ("1", "true", "yes"):
        try:
            _T.substat._CACHE.clear()
        except Exception:
            pass
    try:
        plan_ = _T.transfer._plan(sub_, apply=False, blocking=False, api=True)
    except Exception as e:
        plan_ = {"ok": False, "msg": str(e)}
    try:
        # F-P2-8：preparing 时立即返回即可。describe 不读缓存，会在请求线程内同步查
        # TMDB + 扫 STRM_ROOT/123 目录，抵消「非阻塞聚合候选」的设计并放大限流风险。
        if not plan_.get("preparing"):
            existing = plan_.get("existing") if isinstance(plan_.get("existing"), list) else None
            plan_.update(_T.substat.describe(sub_, existing_labels=existing))
    except Exception:
        # best-effort：预览响应补充完成度失败仅影响展示，保留基础 plan 不抛。
        pass
    plan_.pop("best", None)
    plan_.pop("picks", None)
    h._json(200, plan_)
    return True


def _precreate_transfer_job(target_name):
    """P1-09：为转存任务预建 job 行（queued）并返回其 id。

    目的：转存是异步投递到线程池执行的，job 行原本在线程内创建，接口无法同步拿到 id，
    导致前端 search.js `showTransferBar(jobId)` 的 `查看任务`/`停止` 得到 0。改为提交前
    预建 queued job 行，把 id 立即回传；线程内改为 update_job(running)，队列满时回写 fail，
    不会留下永久 queued 的孤儿行。add_job 异常时返回 0（线程内会自建 job，行为退化但可用）。
    """
    import api.subs as _T
    try:
        return int(_T.db.add_job("pan_transfer", target_name or "转存", "queued", "已提交，排队中…"))
    except Exception as e:
        _T.log.err("transfer_precreate_job", e)
        return 0


_TRANSFER_NAME_MAX = 200
_TRANSFER_CODE_MAX = 512
_TRANSFER_PICKS_MAX = 3000


def _h_transfer(h, path, method, q, body, mg):
    import api.subs as _T
    sc = body.get("shareCode") or body.get("shareCode".lower())
    rc = body.get("receiveCode", "")
    cat = body.get("category") or "未分类"
    nm = body.get("name") or ""
    # D4-P2-9：shareCode/receiveCode/name 做类型与长度校验，category 走白名单归一，
    # picks 逐项校验（此前无校验：可在 EMBY 下建任意命名分类目录、超长 name 污染 DB/日志）。
    if not isinstance(sc, str):
        h._json(400, {"error": "shareCode 类型非法"})
        return True
    sc = sc.strip()
    if not sc:
        h._json(400, {"error": "shareCode 必填"})
        return True
    if len(sc) > _TRANSFER_CODE_MAX:
        h._json(400, {"error": "shareCode 过长"})
        return True
    if rc is not None and not isinstance(rc, str):
        h._json(400, {"error": "receiveCode 类型非法"})
        return True
    if isinstance(rc, str) and len(rc) > _TRANSFER_CODE_MAX:
        h._json(400, {"error": "receiveCode 过长"})
        return True
    if nm is not None and not isinstance(nm, str):
        h._json(400, {"error": "name 类型非法"})
        return True
    if isinstance(nm, str) and len(nm) > _TRANSFER_NAME_MAX:
        h._json(400, {"error": "name 过长（上限 %d）" % _TRANSFER_NAME_MAX})
        return True
    _cat_key, _cat_err = _T._category_field({"category": cat})
    if _cat_err:
        h._json(400, {"error": _cat_err})
        return True
    cat = _cat_key
    ap = bool(body.get("apply")) or ((q.get("apply") or ["0"])[0] in ("1", "true", "yes"))
    picks = body.get("picks")
    if isinstance(picks, list):
        # picks 契约是「相对路径字符串列表」（见 services/transfer.py _selective_transfer
        # `picks = [str(p).strip("/") for p in picks]`）；此处校验每项为非空字符串路径。
        _bad = [p for p in picks if not isinstance(p, str) or not p.strip("/")]
        if _bad:
            h._json(400, {"error": "picks 元素非法：需为非空字符串（相对路径）"})
            return True
        if len(picks) > _TRANSFER_PICKS_MAX:
            h._json(400, {"error": "picks 过多（上限 %d）" % _TRANSFER_PICKS_MAX})
            return True
        if not picks:
            h._json(400, {"error": "picks 为空：请至少勾选一项"})
            return True
        jid = _T._precreate_transfer_job(nm or sc)
        if not _T._submit_run(_T.transfer._run_selective_transfer, sc, rc, cat, nm, picks, ap, job_id=jid):
            if jid:
                _T.db.update_job(jid, "fail", "转存队列已满，未执行")
            h._json(429, {"ok": False, "error": "转存队列已满，请稍后重试",
                          "job_id": int(jid or 0), "job": int(jid or 0)})
            return True
        h._json(200, {"ok": True, "started": True, "apply": ap, "selective": True,
                      "count": len(picks), "job_id": int(jid or 0), "job": int(jid or 0)})
        return True
    jid = _T._precreate_transfer_job(nm or sc)
    if not _T._submit_run(_T.transfer._run_share_transfer, sc, rc, cat, nm, ap, job_id=jid):
        if jid:
            _T.db.update_job(jid, "fail", "转存队列已满，未执行")
        h._json(429, {"ok": False, "error": "转存队列已满，请稍后重试",
                      "job_id": int(jid or 0), "job": int(jid or 0)})
        return True
    h._json(200, {"ok": True, "started": True, "apply": ap,
                  "job_id": int(jid or 0), "job": int(jid or 0)})
    return True


def _h_batch_run(h, path, method, q, body, mg):
    import api.subs as _T
    apply_ = bool(body.get("apply")) or ((q.get("apply") or ["0"])[0] in ("1", "true", "yes"))
    ids = body.get("ids")
    subs = _T.db.list_pan_subs()
    # A-19：仅 ids is None 表示"全部启用订阅"；显式空列表 [] 表示"空选择"→ 0 项，
    # 不再被 `and ids` 误当成全部（前端全选后取消所有勾选点批量运行会误触发全部）。
    if ids is not None:
        if isinstance(ids, list):
            try:
                _idset = set(int(i) for i in ids)
            except Exception:
                _idset = set()
        else:
            try:
                _idset = {int(ids)}
            except Exception:
                _idset = set()
        subs = [x for x in subs if x["id"] in _idset]
    started = []
    skipped_full = []
    skipped_dup = []
    # 第一步：判重（按 sid 活跃）+ 一次性判定容量
    candidates = []  # [(sid, name)]
    for x in subs:
        if not x.get("enabled"):
            continue
        sid = x["id"]
        if not _T._claim_active(sid):
            skipped_dup.append(sid)
            continue
        candidates.append((sid, x.get("name")))
    granted = _T._reserve_slots(len(candidates))
    ready = candidates[:granted]
    # 容量不足：超出部分回滚已占用的 claim，计入 skipped_full
    for sid, _nm in candidates[granted:]:
        _T._untrack_pending(sid)
        skipped_full.append(sid)
    if not ready:
        h._json(200, {"ok": True, "started": started, "skipped_full": skipped_full,
                      "skipped_dup": skipped_dup,
                      "total": len(started) + len(skipped_full) + len(skipped_dup),
                      "apply": apply_})
        return True
    # 第二步：单事务批量建 queued job 行；任一失败整体回滚 → 释放全部 claim+slot，零线程零残留
    try:
        pairs = _T.db.add_pan_run_jobs([(sid, nm) for sid, nm in ready])
    except Exception as e:
        try:
            _T.log.err("subs.batch_run", e)
        except Exception:
            pass
        for sid, _nm in ready:
            _T._untrack_pending(sid)
        _T._release_slots(len(ready))
        h._json(200, {"ok": False, "error": str(e), "started": [],
                      "skipped_full": skipped_full, "skipped_dup": skipped_dup,
                      "total": len(skipped_full) + len(skipped_dup), "apply": apply_})
        return True
    # 第三步：全部建行成功后逐项投递（runner 复用预建 job 行）
    jid_by_sid = dict(pairs)
    for sid, _nm in ready:
        jid = jid_by_sid.get(sid)

        def _runner(s=sid, j=jid):
            # M-07：_run_pan 返回执行权；False 表示未取得锁/租约（重复或冲突），
            # 必须把预建的 queued 行回写 fail，否则该 job 会永久停在 queued。
            try:
                granted = _T.transfer._run_pan(s, apply_, job_id=j)
            except Exception as e:
                try:
                    if j is not None:
                        _T.db.update_job(j, "fail", "运行异常：%s" % e)
                except Exception as e2:
                    # A-39：批量分支运行异常回写 fail 失败记录（状态写路径）。
                    _T.log.err("subs.batch_run.runner.update_job", e2, extra="job=%s" % j)
                try:
                    _T.log.err("subs.batch_run.runner", e)
                except Exception:
                    pass
                return False
            if granted is False and j is not None:
                try:
                    _T.db.update_job(j, "fail", "未获得执行权（重复/租约冲突），已跳过")
                except Exception as e2:
                    # A-39：批量未获执行权回写 fail 失败记录（状态写路径）。
                    _T.log.err("subs.batch_run.notgranted", e2, extra="job=%s" % j)
            return granted

        if _T._submit_prepared(_runner, sid):
            started.append(sid)
        else:
            # 投递失败：补偿 job 行（slot/quota/claim 已由 _submit_prepared 释放）
            try:
                if jid is not None:
                    _T.db.update_job(jid, "fail", "投递失败")
            except Exception as e2:
                # A-39：批量投递失败补偿 job 行，写失败记录（状态写路径）。
                _T.log.err("subs.batch_run.dispatch_fail", e2, extra="job=%s" % jid)
            skipped_full.append(sid)
    h._json(200, {"ok": True, "started": started, "skipped_full": skipped_full,
                  "skipped_dup": skipped_dup,
                  "total": len(started) + len(skipped_full) + len(skipped_dup),
                  "apply": apply_})
    return True


def _h_batch_enable(h, path, method, q, body, mg):
    import api.subs as _T
    ids = body.get("ids")
    # D4-P2-6：ids 必须是列表，否则字符串会被按字符迭代误改（如 "12" → 改 id 1、2）。
    if not isinstance(ids, list):
        h._json(400, {"ok": False, "error": "ids 必须是数组"})
        return True
    try:
        on = int(body.get("enabled", 1) or 0)
    except Exception:
        h._json(400, {"ok": False, "error": "enabled 参数非法"})
        return True
    # 事务化批量启用/停用（单事务，任一异常整体回滚）
    try:
        n = _T.db.set_pan_subs_enabled(ids, on)
        h._json(200, {"ok": True, "updated": n, "enabled": on})
    except Exception as e:
        _T.log.err("subs.batch_enable", e)
        h._json(200, {"ok": False, "updated": 0, "enabled": on, "error": str(e)})
    return True


def _h_batch_delete(h, path, method, q, body, mg):
    import api.subs as _T
    ids = body.get("ids")
    # D4-P2-6：ids 必须是列表，否则字符串会被按字符迭代误删（如 "12" → 删 id 1、2）。
    if not isinstance(ids, list):
        h._json(400, {"ok": False, "error": "ids 必须是数组"})
        return True
    # 事务化批量删除（单事务，任一异常整体回滚）
    try:
        n = _T.db.delete_pan_subs(ids)
        h._json(200, {"ok": True, "deleted": n})
    except Exception as e:
        _T.log.err("subs.batch_delete", e)
        h._json(200, {"ok": False, "deleted": 0, "error": str(e)})
    return True


def _h_sub_stop(h, path, method, q, body, mg):
    import api.subs as _T
    try:
        sid = int((body or {}).get("id") or ((q.get("id") or ["0"])[0]) or 0)
    except Exception:
        sid = 0
    if not sid:
        h._json(400, {"ok": False, "error": "missing id"})
        return True
    # A-06/D-03：先判定运行/排队状态，只在真正运行或排队时才置取消位。
    # 空闲点击绝不能 request_cancel，否则会毒化下一次运行（开跑即被取消）。
    running = False
    try:
        s = _T.db.get_pan_sub(sid)
        # 仅当持有运行租约(run_started_at 非空)才算在跑；避免 run 刚结束的窄窗把状态误置 stopping 而无线程回收（U3-15）
        running = bool(s and s.get("run_started_at"))
    except Exception:
        running = False
    try:
        _pending = bool(_T._is_pending(sid))
    except Exception:
        _pending = False
    if not running and not _pending:
        # 既未运行也未排队：空闲点击，直接忽略，不写取消位。
        # 也不再写 pan_stop job 行：停止是"无副作用"操作，落一行 done job 只会
        # 让任务中心堆满噪音（历史 500 条 job 里已有大量此类记录）。
        h._json(200, {"ok": True, "id": sid, "running": False, "queued": False,
                      "msg": "当前无运行中的任务"})
        return True
    # 置取消位：运行中的线程在检查点退出；排队任务由 core 在 claim 后消费该位直接终止。
    try:
        cres = _T.transfer.request_cancel(sid)
    except Exception:
        cres = True
    # request_cancel 返回值细化：兼容 "queued" / {"queued": true} 等富语义（core 侧契约）。
    _hit_queued = (cres == "queued") or (isinstance(cres, dict) and bool(cres.get("queued")))
    # 排队中：未真正开跑（run_started_at 为空）且命中排队取消信号或本地跟踪到待处理运行。
    queued = (not running) and (_hit_queued or _pending)
    if running:
        # 只有确实在运行时才置 stopping，避免对未运行/已停用订阅留下永久"停止中"（R-03）
        try:
            _T.db.set_pan_sched(sid, last_status="stopping")
        except Exception as e2:
            # A-39：置"停止中"是关键调度状态写，写失败记录。
            _T.log.err("subs.sub_stop.set_stopping", e2, extra="sid=%s" % sid)
        _T.db.add_job("pan_stop", str(sid), "done", "请求停止运行", sid=sid)
        h._json(200, {"ok": True, "id": sid, "running": True, "queued": False,
                      "msg": "已请求停止，运行将在下一个检查点退出"})
        return True
    if queued:
        # 排队中：不置永久 stopping，仅标记取消，core 在开跑前消费后直接停止。
        _T.db.add_job("pan_stop", str(sid), "done", "排队中，已标记取消", sid=sid)
        h._json(200, {"ok": True, "id": sid, "running": False, "queued": True,
                      "msg": "任务排队中，已标记取消，将在开跑前终止"})
        return True
    # 空闲点击「停止」不写 job 行：这类空操作每次都会插一行 pan_stop，
    # 只会把任务表灌满噪音（线上 2600+ 行里大量是「无运行中的任务，已忽略」）。
    h._json(200, {"ok": True, "id": sid, "running": False, "queued": False,
                  "msg": "当前无运行中的任务"})
    return True


def _h_transfer_stop(h, path, method, q, body, mg):
    import api.subs as _T
    # M-09：支持按 job_id 精确取消单个分享/选择性转存任务；无 id 时为全局停止
    # （全局为兼容路径，崩溃遗留 running job 仍由启动清理兜底 R-04）。
    b = body or {}
    try:
        # 前端 search.js stopTransferJob 传 {"job_id": N}，dashboard 等旧调用传 {"id": N}；两者都兼容。
        jid = int(b.get("job_id") or b.get("id")
                  or ((q.get("job_id") or q.get("id") or ["0"])[0]) or 0)
    except Exception:
        jid = 0
    if jid:
        try:
            _T.transfer.request_cancel_job(jid)
            ok = True
        except Exception:
            ok = False
        finally:
            # D-28：若该 job 既不在运行也不在排队（无工作线程会消费取消位），立即清理
            # _CANCEL["j:<jid>"]，避免取消位长期泄漏、内存单调增长。
            try:
                _j = _T.db.get_job(jid)
                _st = str((_j or {}).get("status") or "")
                if _st not in ("running", "queued"):
                    _T.transfer.clear_cancel_job(jid)
            except Exception:
                pass
        h._json(200, {"ok": bool(ok), "stopped": ([jid] if ok else []), "id": jid, "scope": "single"})
        return True
    # /cancel 专用于精确取消：缺少 id 直接报错，避免误触全局停止
    if str(path).rstrip("/").endswith("/transfer/cancel"):
        h._json(400, {"ok": False, "error": "missing id（/cancel 需指定 job id；全局停止请用 /transfer/stop 且不传 id）"})
        return True
    ids = []
    try:
        for r in _T.db.list_jobs(200):
            if r.get("kind") == "pan_transfer" and r.get("status") == "running":
                ids.append(int(r["id"]))
    except Exception as e:
        # A-39：全局停止需枚举运行中任务，枚举失败会导致漏停，记录后可观测。
        _T.log.err("subs.transfer_stop.list_running", e)
    for j in ids:
        try:
            _T.transfer.request_cancel_job(int(j))
        except Exception:
            pass
    h._json(200, {"ok": True, "stopped": ids, "scope": "all"})
    return True
