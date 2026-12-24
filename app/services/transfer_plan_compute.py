"""预演规划（A-32 facade 拆分 Phase D）：_sub_target_name / _plan_compute。

从 services/transfer.py 原样迁出，services/transfer.py 通过显式
``from services.transfer_plan_compute import _sub_target_name, _plan_compute``
继续导出同名符号（facade），旧调用点与测试 monkeypatch 语义完全不变。

硬约束（同 transfer_plan.py / transfer_backends.py）：
  * 本模块顶层**禁止** ``import services.transfer``（避免循环导入）；
  * 每个函数体第一行 ``import services.transfer as _T``；
  * 函数体内对 transfer 模块级名字（含其它已迁出模块的 facade 名字）的访问一律走
    ``_T.<name>``，从而保证 ``monkeypatch.setattr(transfer, "...")`` 仍然生效。
"""


def _sub_target_name(sub, fallback="未命名"):
    """订阅目标目录名：`剧名 (年份)`（已有尾部年份保留，缺失时按 tmdb_id 补全）。"""
    sub = sub if isinstance(sub, dict) else {}
    nm = str(sub.get("name") or "").strip()
    if not nm:
        return str(fallback or "").strip()
    try:
        from services import normalize
        return normalize.subscription_show_name(sub, nm) or nm
    except Exception:
        return nm


def _plan_compute(sub, apply=False):
    """拼图式预演：聚合多个候选分享的每集文件，按(季,集)比对库中已有，算可补/仍缺。"""
    import services.transfer as _T
    from services import ranking, episodes
    try:
        _T._episodes.set_plan_context(sub, int(sub.get("season") or 0))
    except Exception:
        pass
    _qp_fb = None
    if _T._quark_primary():
        _tn0 = _T._sub_target_name(sub)
        _qp0 = _T._clouds.get("quark").plan_payload(sub, _tn0, apply, [])
        if _qp0 and _qp0.get("ok") and int(_qp0.get("missing_count") or 0) > 0:
            return _qp0
        if _qp0:
            # 夸克只能秒传：本次无可搬的哈希（或一集都认不出），先留作兜底，继续尝试迅雷/阿里源
            _qp_fb = _qp0
    cands = _T._clouds.dest().candidates(sub)
    if not cands:
        _tn = _T._sub_target_name(sub)
        _qp = _T._clouds.get("quark").plan_payload(sub, _tn, apply, [])
        if _qp and _qp.get("ok") and int(_qp.get("missing_count") or 0) > 0:
            return _qp
        if _qp:
            _qp_fb = _qp
        _xt, _xs = _T._xl_stage_trees(sub, _tn, None)
        try:
            if _xt:
                _pz = episodes.plan_puzzle(_xt, sub["category"], _tn)
                _cov, _miss, _ex = _pz["covered"], _pz["still_missing"], _pz["existing"]
                _msg = "迅雷源 · 已有 %d 集；本次可补 %d 集（%s）%s（聚合 %d 个分享）" % (
                    len(_ex), len(_cov), ", ".join(_cov[:12]),
                    ("；仍缺 %d 集" % len(_miss)) if _miss else "", len(_xt))
                return {"ok": True, "dry": not apply, "target_name": _tn,
                        "shares": _pz["picks_by_share"], "shares_count": len(_pz["picks_by_share"]),
                        "covered": _cov, "missing": _cov, "missing_count": len(_cov),
                        "still_missing": _miss, "existing": _ex, "existing_count": len(_ex),
                        "msg": _msg, "ranking": [], "via": "xunlei"}
        finally:
            for _s in _xs:
                try: _T.cd2x.cleanup(_s)
                except Exception: pass
        _ap = _T._clouds.get("aliyun").plan_payload(sub, _tn, apply, [])
        adv, _st = _T._source_advice(_T._sub_keyword(sub))
        _chn = _T._chan_report(0, _st, _qp_fb or _qp, len(_xt or []), _ap)
        if _ap:
            _ap.setdefault("channels", _chn)
            return _ap
        if _qp_fb:
            _qp_fb.setdefault("channels", _chn)
            return _qp_fb
        msg = "123 无可用候选"
        if adv:
            msg += "；来源统计：" + adv
        return _T.source_error_result({"msg": msg, "stats": _st, "channels": _chn, "ranking": []})
    topk = int(_T.config.g("PAN_TOP_K", "8") or 8)
    pref = _T.config.g("PAN_PREF", "quality") or "quality"
    qpref = str(sub.get("quality") or "2160p").strip()
    valid, scored = ranking.rank_candidates(cands, topk=topk, pref=pref, prefer_quality=qpref, query=_T._sub_keyword(sub))
    # share-info 探测期的上游异常（CloudSaver 500 / 123 超时等）在 ranking 内部被吞掉，
    # 这里补记到源状态：否则"上游挂了"会被当成"候选都失效"记 12 小时 no_source 退避。
    _T._flush_info_errors("shareinfo")
    ranking_pub = [{k: v for k, v in r.items() if k != "lst"} for r in scored]
    if not valid:
        _tn = _T._sub_target_name(sub)
        _qp = _T._clouds.get("quark").plan_payload(sub, _tn, apply, ranking_pub)
        if _qp and _qp.get("ok") and int(_qp.get("missing_count") or 0) > 0:
            return _qp
        if _qp:
            _qp_fb = _qp
        _xt, _xs = _T._xl_stage_trees(sub, _tn, None)
        try:
            if _xt:
                _pz = episodes.plan_puzzle(_xt, sub["category"], _tn)
                _cov, _miss, _ex = _pz["covered"], _pz["still_missing"], _pz["existing"]
                _msg = "迅雷源 · 已有 %d 集；本次可补 %d 集（%s）%s（聚合 %d 个分享）" % (
                    len(_ex), len(_cov), ", ".join(_cov[:12]),
                    ("；仍缺 %d 集" % len(_miss)) if _miss else "", len(_xt))
                return {"ok": True, "dry": not apply, "target_name": _tn,
                        "shares": _pz["picks_by_share"], "shares_count": len(_pz["picks_by_share"]),
                        "covered": _cov, "missing": _cov, "missing_count": len(_cov),
                        "still_missing": _miss, "existing": _ex, "existing_count": len(_ex),
                        "msg": _msg, "ranking": ranking_pub, "via": "xunlei"}
        finally:
            for _s in _xs:
                try: _T.cd2x.cleanup(_s)
                except Exception: pass
        _ap = _T._clouds.get("aliyun").plan_payload(sub, _tn, apply, ranking_pub)
        adv, _st = _T._source_advice(_T._sub_keyword(sub))
        _chn = _T._chan_report(len(cands), _st, _qp_fb or _qp, len(_xt or []), _ap)
        if _ap:
            _ap.setdefault("channels", _chn)
            return _ap
        if _qp_fb:
            _qp_fb.setdefault("channels", _chn)
            return _qp_fb
        reasons = sorted({(r.get("err") or "") for r in scored})
        msg = "123 无可用源"
        if _T._has_dead_candidate(reasons):
            msg += "（候选多为空分享或已失效）"
        if adv:
            msg += "；来源统计：" + adv
        return _T.source_error_result({"msg": msg, "stats": _st, "channels": _chn, "ranking": ranking_pub})
    target_name = _T._sub_target_name(sub, (valid[0].get("title") if valid else "") or "未命名")
    n_scan = int(_T.config.g("PAN_SCAN_N", "5") or 5)
    if valid and all((not v.get("is_pack")) and int(v.get("episodes") or 1) <= 1 for v in valid[:n_scan]):
        n_scan = max(n_scan, int(_T.config.g("PAN_SCAN_SINGLE", "24") or 24))
    trees = []
    for c in valid[:n_scan]:
        pv, via = _T._preview_candidate(c, keep=False)
        if pv.get("success") and pv.get("tree"):
            trees.append({"shareCode": c["shareCode"], "receiveCode": c.get("receiveCode", ""),
                          "tree": pv.get("tree", []), "quality": c.get("quality"),
                          "channel": c.get("channel"), "via": via,
                          "items": {n.get("rel"): n for n in pv.get("tree", []) if not n.get("isDir")}})
    trees = _T._mark_non_episode_trees(trees, ranking_pub, sub.get("media_type"))
    if not trees:
        _qp = _T._clouds.get("quark").plan_payload(sub, target_name, apply, ranking_pub)
        if _qp and _qp.get("ok") and int(_qp.get("missing_count") or 0) > 0:
            return _qp
        if _qp:
            _qp_fb = _qp
        _xt2, _xs2 = _T._xl_stage_trees(sub, target_name, None)
        try:
            if _xt2:
                _pz = episodes.plan_puzzle(_xt2, sub["category"], target_name)
                _cov, _miss, _ex = _pz["covered"], _pz["still_missing"], _pz["existing"]
                _msg = "迅雷源 · 已有 %d 集；本次可补 %d 集（%s）%s（聚合 %d 个分享）" % (
                    len(_ex), len(_cov), ", ".join(_cov[:12]),
                    ("；仍缺 %d 集" % len(_miss)) if _miss else "", len(_xt2))
                return {"ok": True, "dry": not apply, "target_name": target_name,
                        "shares": _pz["picks_by_share"], "shares_count": len(_pz["picks_by_share"]),
                        "covered": _cov, "missing": _cov, "missing_count": len(_cov),
                        "still_missing": _miss, "existing": _ex, "existing_count": len(_ex),
                        "msg": _msg, "ranking": ranking_pub, "via": "xunlei"}
        finally:
            for _s in _xs2:
                try: _T.cd2x.cleanup(_s)
                except Exception: pass
        _ap = _T._clouds.get("aliyun").plan_payload(sub, target_name, apply, ranking_pub)
        adv, _st = _T._source_advice(_T._sub_keyword(sub))
        _chn = _T._chan_report(len(cands), _st, _qp_fb or _qp, len(_xt2 or []), _ap)
        if _ap:
            _ap.setdefault("channels", _chn)
            return _ap
        if not _qp_fb:
            _T._flush_info_errors("preview")
        if _qp_fb:
            _qp_fb.setdefault("channels", _chn)
            return _qp_fb
        msg = "预览失败：候选分享均不可用"
        if adv:
            msg += "；来源统计：" + adv
        return _T.source_error_result({"msg": msg, "stats": _st, "channels": _chn, "ranking": ranking_pub})
    if _T._is_movie_sub(sub):
        _mpv = _T._movie_plan_payload(sub, trees, target_name, ranking_pub, apply)
        if _mpv:
            return _mpv
    pz = episodes.plan_puzzle(trees, sub["category"], target_name)
    cov, miss, ex = pz["covered"], pz["still_missing"], pz["existing"]
    shares = list(pz["picks_by_share"])
    quark_note = ""
    if miss and _T._quark_enabled():
        try:
            q_trees = _T._quark_stage_trees(sub, target_name, miss)
            if q_trees:
                pzq = episodes.plan_puzzle(q_trees, sub["category"], target_name)
                need = set(miss)
                qreuse, _qnr = _T._quark_reuse_probe(sub, q_trees, pzq, target_name)
                qset = set(qreuse or [])
                qcov = [x for x in pzq["covered"] if x in need and x in qset]
                for g in pzq["picks_by_share"]:
                    g2 = _T._filter_group(None, g, set(qcov))
                    if g2:
                        shares.append(g2)
                if qcov:
                    cov = sorted(set(cov) | set(qcov))
                    miss = sorted(need - set(qcov))
                    quark_note = "；夸克源可秒传补 %d 集" % len(qcov)
                else:
                    quark_note = "；夸克源无可秒传"
        except Exception as e:
            # F-P2-9：补缺阶段上游失败不再静默吞掉，note 里记录，便于排障（不臆造为成功）
            from core import errtext as _et
            quark_note = "；夸克源补缺异常(%s)" % _et.safe_err(e, 80)
    xl_note, xl_slots = "", []
    if miss and _T._xl_enabled():
        try:
            xl_trees, xl_slots = _T._xl_stage_trees(sub, target_name, miss)
            if xl_trees:
                pzx = episodes.plan_puzzle(xl_trees, sub["category"], target_name)
                need = set(miss)
                xcov = [x for x in pzx["covered"] if x in need]
                for g in pzx["picks_by_share"]:
                    g2 = _T._filter_group(None, g, need)
                    if g2:
                        shares.append(g2)
                if xcov:
                    cov = sorted(set(cov) | set(xcov))
                    miss = sorted(need - set(xcov))
                    xl_note = "；迅雷源补 %d 集" % len(xcov)
        except Exception as e:
            from core import errtext as _et
            xl_note = "；迅雷源补缺异常(%s)" % _et.safe_err(e, 80)
        finally:
            for _s in xl_slots:
                try: _T.cd2x.cleanup(_s)
                except Exception: pass
    ali_note = ""
    if miss and _T._ali_enabled():
        try:
            ali_trees = _T._ali_stage_trees(sub, target_name, miss)
            if ali_trees:
                pza = episodes.plan_puzzle(ali_trees, sub["category"], target_name)
                need = set(miss)
                acov = [x for x in pza["covered"] if x in need]
                for g in pza["picks_by_share"]:
                    g2 = _T._filter_group(None, g, need)
                    if g2:
                        shares.append(g2)
                if acov:
                    cov = sorted(set(cov) | set(acov))
                    miss = sorted(need - set(acov))
                    ali_note = "；阿里云盘补 %d 集" % len(acov)
        except Exception as e:
            from core import errtext as _et
            ali_note = "；阿里云盘补缺异常(%s)" % _et.safe_err(e, 80)
    rng = ", ".join(cov[:12]) + (" …" if len(cov) > 12 else "")
    mrng = ", ".join(miss[:12]) + (" …" if len(miss) > 12 else "")
    parts = ["已有 %d 集" % len(ex)]
    parts.append(("本次可补 %d 集（%s）" % (len(cov), rng)) if cov else "本次无可补")
    if miss:
        parts.append("仍缺 %d 集（%s）" % (len(miss), mrng))
    msg = "拼图 · " + "；".join(parts) + "（聚合 %d 个分享%s%s%s）" % (len(trees), quark_note, xl_note, ali_note)
    return {"ok": True, "dry": not apply, "target_name": target_name,
            "shares": shares, "shares_count": len(shares),
            "covered": cov, "missing": cov, "missing_count": len(cov),
            "still_missing": miss, "existing": ex, "existing_count": len(ex),
            "msg": msg, "ranking": ranking_pub,
            "remapped": pz.get("remapped") or [],
            "candidate": {"shareCode": trees[0]["shareCode"] if trees else None}}
