"""网盘后端层（facade 实现）：transfer.py 的 29 个 xl / ali / quark + copy 辅助函数。

A-32 Phase C：从 services/transfer.py 原样迁出，services/transfer.py 通过显式
``from services.transfer_backends import (...)`` 继续导出同名符号（facade），
因此 ``transfer.<name>`` 的旧调用点（services/clouds/*、
既有测试的 monkeypatch）语义完全不变。

硬约束：
  * 本模块顶层**禁止** ``import services.transfer``（避免循环导入）；
  * 每个函数体第一行 ``import services.transfer as _T``；
  * 函数体内对 transfer 模块级名字（含本模块 29 个函数之间的互调）的访问一律走
    ``_T.<name>``，从而保证 ``monkeypatch.setattr(transfer, "...")`` 仍然生效。
"""
import os
import re
import time
import urllib.parse


def _want_name_for(picked_name, base, rel=None):
    import services.transfer as _T
    """按剧名+文件名（含来源相对路径的季号）推算规范集名；非视频或识别不到集号返回 None。

    v2.42.0：存在补全上下文（当前订阅的 season_map/TMDB 季集数/人工纠偏）时，
    先做集号智能换算（绝对集号→季内集号、跨季纠偏、越界跳过）。集号越界/
    无法换算时返回 episodes.SKIP_WANT，调用方应跳过该文件而不是按原名落库。
    """
    from services import normalize, episodes
    ext = base.rsplit(".", 1)[-1].lower() if "." in base else ""
    if ext not in normalize.VIDEO_EXTS:
        return None
    raw_s, raw_e, known = episodes.parse_season_episode(base, rel)
    if not raw_e:
        return None
    if not known:
        _ps = normalize._season_or_none(picked_name)
        if _ps is not None:
            raw_s, known = _ps, True
    ep = raw_e
    season = None
    ctx_sub = episodes.plan_sub()
    if ctx_sub:
        try:
            from services import episode_numbering
            rr = episode_numbering.Resolver(
                ctx_sub, ex_pairs=episodes.plan_existing()).resolve(
                    raw_s, raw_e, season_known=known)
            if rr.get("skipped") or int(rr.get("episode") or 0) <= 0:
                return episodes.SKIP_WANT
            season = int(rr.get("season") or 0)
            ep = int(rr["episode"])
        except Exception:
            season = None
    if season is None:
        season = _T._season_for(picked_name, base, rel)
        season = 0 if season is None else season
    quality = normalize._parse_quality(base)
    _title = (_T._sub_keyword({"name": picked_name, "category": ""}) or picked_name)
    _title = re.sub(r"\s*[（(]\s*\d{4}\s*[)）]\s*$", "", _title).strip() or _title
    try:
        return normalize._ep_newname(_title, season, ep, quality, ext, None)
    except Exception:
        return None

def _xl_enabled():
    import services.transfer as _T
    if not _T._src_allowed("xunlei"):
        return False
    return str(_T.config.g("PAN_XL", "1")).lower() not in ("0", "false", "no", "off", "")


def _xl_stage_trees(sub, target_name, needed=None):
    import services.transfer as _T
    """秒存迅雷候选到独立暂存槽并建树。返回 (trees, slots)。"""
    from services import episodes
    if not _T._xl_enabled():
        return [], []
    try:
        n = int(_T.config.g("PAN_XL_N", "2") or 2)
    except Exception:
        n = 2
    try:
        cands = _T.cd2x.search(_T._sub_keyword(sub), limit=max(4, n))
    except Exception:
        cands = []
    need = set(needed or [])
    trees, slots = [], []
    for c in cands[:n]:
        slot = _T.cd2x.new_slot()
        st = {"ok": False}
        try:
            st = _T.cd2x.stage(c.get("url", ""), c.get("pwd", ""), slot)
        except Exception as e:
            st = {"ok": False, "msg": str(e)}
        tr = []
        if st.get("ok"):
            try:
                tr = _T.cd2x.tree(st.get("path") or "")
            except Exception:
                tr = []
            # D3-P2：tree 触到节点/深度上限时返回的是残缺清单，不能拿去规划转存。
            try:
                if _T.cd2x.last_tree_truncated():
                    print("[xunlei] 迅雷分享目录过大（tree 触达上限），跳过该候选：%s"
                          % (st.get("path") or ""), flush=True)
                    tr = []
            except Exception:
                pass
        if not tr:
            try:
                _T.cd2x.cleanup(slot)
            except Exception:
                pass
            continue
        t = {"shareCode": "xl:" + (st.get("path") or ""), "receiveCode": "",
             "tree": tr, "quality": None, "channel": "迅雷", "via": "xunlei",
             "slot": slot, "note": c.get("note", ""),
             "items": {x.get("rel"): x for x in tr if not x.get("isDir")}}
        trees.append(t)
        slots.append(slot)
        if need:
            pz = episodes.plan_puzzle(trees, sub["category"], target_name)
            if need <= set(pz.get("covered") or []):
                break
    return trees, slots


def _filter_group(t, g, keep_labels):
    import services.transfer as _T
    """按集标签过滤某分享组的 picks；返回新组或 None。keep_labels=None 表示全保留。"""
    from services import episodes
    if keep_labels is None:
        return {"shareCode": g["shareCode"], "receiveCode": g.get("receiveCode", ""),
                "picks": list(g.get("picks") or []), "episodes": list(g.get("episodes") or [])}
    keep = set(keep_labels or [])
    rels, eps = [], []
    for rel, lab in zip(g.get("picks") or [], g.get("episodes") or []):
        if lab in keep:
            rels.append(rel); eps.append(lab)
    if not rels:
        return None
    return {"shareCode": g["shareCode"], "receiveCode": g.get("receiveCode", ""),
            "picks": rels, "episodes": eps}


def _copy_prelude(t, picks, category, check=False):
    import services.transfer as _T
    """三源共用入参归一 + 空选/空间检查。返回 (early_result_or_None, cat, picks, items)。"""
    cat = str(category).strip("/")
    picks = [str(p).strip("/") for p in (picks or []) if str(p).strip()]
    items = t.get("items") or {}
    if not picks:
        return {"ok": False, "msg": "未选择任何内容", "moved": [], "skipped": [], "done": True}, cat, picks, items
    if check:
        need = sum(int((items.get(p) or {}).get("size") or 0) for p in picks)
        ok, smsg = _T.guards.check_space(need)
        if not ok:
            return {"ok": False, "msg": smsg, "moved": [], "skipped": [], "done": True}, cat, picks, items
    return None, cat, picks, items


def _copy_scan_existing(picks, items, picked_name, ex, ex_keys, other, missing_key):
    import services.transfer as _T
    """三源共用去重扫描。返回 (todo=[(rel,base,want)], skipped=[文案])。"""
    from services import episodes as _eps
    try:
        _eps.set_plan_existing(ex_keys)
    except Exception:
        pass
    todo, skipped = [], []
    for rel in picks:
        base = rel.split("/")[-1]
        k = _eps._leaf_key(items.get(rel) or {})
        if k is not None and k in ex_keys:
            skipped.append(base + "（该集已存在）"); continue
        want = _T._want_name_for(picked_name, base, rel)
        if want is _eps.SKIP_WANT:
            skipped.append(base + "（集号越界或无法换算，已跳过）"); continue
        if base in ex or (want and want in ex):
            skipped.append(base + "（已存在）"); continue
        if base in other:
            skipped.append(base + "（其它分类已存在）"); continue
        it = items.get(rel) or {}
        if not it.get(missing_key):
            skipped.append(base + "（源缺失）"); continue
        todo.append((rel, base, want))
    return todo, skipped


def _copy_rename_one(tgt, base, want, logtag):
    import services.transfer as _T
    """单个文件改名，失败回退原名，异常仅记录。返回最终名。"""
    final = want or base
    if final != base:
        try:
            rn = _T.cd2.rename_file(tgt + "/" + base, final)
            if not (isinstance(rn, dict) and rn.get("success")):
                final = base
        except Exception as _re:
            final = base
            _T._tflog("[%s] 改名失败回退原名 %s -> %s: %s" % (logtag, base, final, _re))
    return final


def _copy_rename_part(tgt, part, logtag):
    import services.transfer as _T
    """对一批 (rel,base,want) 批量改名，返回最终名列表（顺序同入参）。"""
    return [_T._copy_rename_one(tgt, base, want, logtag) for rel, base, want in part]


def _copy_finalize_strm(category, picked_name, names_joined, t, moved, tag_suffix):
    import services.transfer as _T
    """统一 规范化+strm 触发+抽检。返回 strm_failed 列表。"""
    from services import normalize
    _strm_failed = []
    try:
        _yp = normalize._year_of(picked_name, names_joined, (t or {}).get("note", ""))
        normalize.reorganize_show(category, picked_name, year=_yp, apply=True)
    except Exception as _e:
        _T._tferr("reorganize" + tag_suffix, _e)
    try:
        _strm_before = _T._strm._strm_count_for(category, picked_name)
    except Exception:
        _strm_before = None
    try:
        _T._strm.trigger(category, picked_name)
    except Exception as _e:
        _strm_failed.append(_T._tferr("strm_trigger" + tag_suffix, _e))
    else:
        try:
            _T._strm_spot_check(category, picked_name, moved, before=_strm_before)
        except Exception:
            pass
    return _strm_failed


def _copy_result(moved, skipped, tgt, strm_failed, label, expected=0):
    import services.transfer as _T
    """统一构造 ok 结果 dict + 文案。

    A-16：原实现仅按 strm_failed 判失败——移动阶段全部 skipped 时仍 ok=True。改为：
      ok = (not strm_failed) and (moved>0 or (expected<=0 and 所有 skip 均为已存在/源缺失))
    expected 为本次期望复制(todo)的条目数；expected>0 而 moved==0 表示应复制却未成，判失败，
    避免"空操作成功"。
    """
    msg = "%s：%d 项" % (label, len(moved))
    if skipped:
        msg += "，跳过 %d" % len(skipped)
    if strm_failed:
        msg += "；strm 触发失败 %d 项" % len(strm_failed)
    _benign = ("已存在", "源缺失")
    _all_benign = all(any(m in str(s) for m in _benign) for s in (skipped or []))
    try:
        _exp = int(expected or 0)
    except Exception:
        _exp = 0
    _ok = (not strm_failed) and (len(moved) > 0 or (_exp <= 0 and _all_benign))
    # A-16：仅当"无移动且无 strm 失败"时才追加空操作失败说明；strm 失败时保留原文案，
    # 且不新增返回键（保持既有 golden dict 逐字段等价）。
    if (not _ok) and (not strm_failed) and len(moved) == 0:
        msg += "；未实际复制任何文件，判失败"
    return {"ok": bool(_ok), "msg": msg, "moved": moved, "skipped": skipped,
            "target": tgt, "done": True, "strm_failed": strm_failed}


def _copy_xl_group(t, picks, category, target_name):
    import services.transfer as _T
    """把已暂存的迅雷文件 CD2 复制到 123 目标目录，规范化集名并出 strm。"""
    if not _T._src_allowed("xunlei"):
        return {"ok": False, "msg": "转存来源白名单未包含迅雷（PAN_TRANSFER_SOURCES）", "moved": [], "skipped": [], "done": True}
    early, cat, picks, items = _T._copy_prelude(t, picks, category, check=True)
    if early is not None:
        return early
    catpath = _T.categories.base(cat)
    _T._ensure_cat(cat)
    dirs = _T._cd2_list_dirs(catpath, retries=1)
    _clerr = ""
    try:
        from services import naming as _nm
        _clerr = _nm.last_cd2_error()
    except Exception:
        _clerr = ""
    if _clerr:
        # D2-P2-4：CD2 列举失败时不能当成"空目录"→新建重复剧目录。显式失败并允许重试。
        return {"ok": False, "msg": "目标目录枚举失败，已中止以免新建重复目录：%s" % _clerr,
                "moved": [], "skipped": [], "done": False, "retry": True}
    tn = re.sub(r'[\\/:*?"<>|]', "_", (target_name or "未命名").strip() or "未命名")
    picked_name, tgt = tn, None
    base_tn = re.sub(r"\s*[（(]\s*\d{4}\s*[)）]\s*$", "", tn).strip()
    for d in dirs:
        nm = d.get("name") or ""
        if nm == tn:
            picked_name, tgt = nm, d.get("path"); break
    if not tgt:
        # 短名 → 带年份/别名的真实目录：用 episodes 解析器（前缀+别名+按集数择优）
        try:
            from services import episodes as _eps_res
            _r = _eps_res.resolve_show_dir_multi(cat, [target_name, tn, base_tn])
            _nm = (_r or [None, None])[1]
        except Exception:
            _nm = None
        if _nm:
            for d in dirs:
                if (d.get("name") or "") == _nm:
                    picked_name, tgt = _nm, d.get("path"); break
    if not tgt:
        from services import normalize as _nz
        _has_year = bool(_nz._YEAR_TAIL_RE.search(tn))
        for d in dirs:
            nm = d.get("name") or ""
            if _nz.dir_match_rank(nm, tn) is not None:
                picked_name, tgt = nm, d.get("path"); break
            if (not _has_year) and base_tn and (
                    nm.startswith(base_tn + "-") or nm.startswith(base_tn + "－") or nm.startswith(base_tn + "—")):
                picked_name, tgt = nm, d.get("path"); break
    if not tgt:
        _T.cd2.create_folder(catpath, picked_name)
        tgt = catpath + "/" + picked_name
    try:
        ex = _T._cd2_existing(tgt)
        from services import episodes as _eps
        ex_keys = _eps.existing_fast(category, picked_name, names=[picked_name], file_names=ex)
    except Exception as e:
        return {"ok": False, "stage": "target_scan", "retry": True,
                "msg": "目标目录扫描失败，已中止本次转存：%s" % (e or "未知错误"),
                "moved": [], "skipped": []}
    bases = [p.split("/")[-1] for p in picks]
    other = _T.guards.cross_dir_dupes(category, picked_name, bases)
    todo, skipped = _T._copy_scan_existing(picks, items, picked_name, ex, ex_keys, other, "fullPath")
    moved = []
    _strm_failed = []
    if todo:
        _chunk = max(1, int(_T.config.g("PAN_COPY_CHUNK", "8") or 8))
        for _i in range(0, len(todo), _chunk):
            if _T.is_cancelled():
                return {"ok": True, "stopped": True,
                        "msg": "已按请求停止（已复制 %d 项，未触发 strm）" % len(moved),
                        "moved": moved, "skipped": skipped, "target": tgt, "done": True}
            part = todo[_i:_i + _chunk]
            r = _T.cd2x.copy_files([items[rel]["fullPath"] for rel, _, _ in part], tgt)
            if not r.get("ok"):
                return {"ok": False, "msg": "CD2 复制任务创建失败", "moved": moved, "skipped": skipped, "done": True}
            _tw = time.time()
            wr = _T._wait_copy_cancelable(tgt, [b for _, b, _ in part],
                                       int(_T.config.g("PAN_XL_TIMEOUT", "5400") or 5400), stage="cd2_wait_xl")
            _T._observe_wait("cd2_wait_xl", _tw)
            if wr.get("stopped"):
                return {"ok": True, "stopped": True,
                        "msg": "已按请求停止（已复制 %d 项，未触发 strm）" % len(moved),
                        "moved": moved, "skipped": skipped, "target": tgt, "done": True}
            if not wr.get("ok"):
                return {"ok": False, "msg": "CD2 复制未完成：" + str(wr.get("last") or wr.get("msg") or ""),
                        "moved": moved, "skipped": skipped, "done": False}
            for _final, (_rel, _base, _want) in zip(_T._copy_rename_part(tgt, part, "rename_xl"), part):
                moved.append(_final); ex.add(_base); ex.add(_final)
                # F-4：同步更新 ex_keys，防同批同集多画质重复转存（对齐 123 原生路径）
                _kf = _eps._leaf_key(items.get(_rel) or {})
                if _kf is not None:
                    ex_keys.add(_kf)
        if _T.is_cancelled():
            return {"ok": True, "stopped": True,
                    "msg": "已按请求停止（已复制 %d 项，未触发 strm）" % len(moved),
                    "moved": moved, "skipped": skipped, "target": tgt, "done": True}
        if moved:
            _strm_failed = _T._copy_finalize_strm(category, picked_name,
                                               " ".join([b for _, b, _ in todo]), t, moved, "_xl")
    return _T._copy_result(moved, skipped, tgt, _strm_failed, "迅雷源复制", expected=len(todo))


def _apply_xl(sub, target_name, need_labels=None):
    import services.transfer as _T
    """对 123 拼图后仍缺的集，用迅雷源经 CD2 复制补齐。need_labels=None 表示全部缺集。"""
    from services import episodes
    need = set(need_labels) if need_labels is not None else None
    if need is not None and not need:
        return {"ok": True, "moved": [], "skipped_count": 0, "still_missing": []}
    if not _T._xl_enabled():
        return {"ok": True, "moved": [], "skipped_count": 0, "still_missing": sorted(need or [])}
    trees, slots = _T._xl_stage_trees(sub, target_name, need)
    if not trees:
        return {"ok": True, "moved": [], "skipped_count": 0, "still_missing": sorted(need or []), "msg": "迅雷源无可用分享"}
    keep_slots = set()
    try:
        pz = episodes.plan_puzzle(trees, sub["category"], target_name)
        try:
            _limit = max(0, int(sub.get("max_episodes_per_run") or 0))
        except Exception:
            _limit = 0
        if _limit:
            _remain = _limit
            _kept, _dropped = [], []
            for _g in pz.get("picks_by_share") or []:
                _p, _e = list(_g.get("picks") or []), list(_g.get("episodes") or [])
                if _remain <= 0:
                    _dropped += _e
                    continue
                _n = min(_remain, len(_p))
                _kept.append(dict(_g, picks=_p[:_n], episodes=_e[:_n]))
                _dropped += _e[_n:]
                _remain -= _n
            pz["picks_by_share"] = _kept
            if _dropped:
                pz["still_missing"] = sorted(set(pz.get("still_missing") or []) | set(_dropped))
        bysc = {t["shareCode"]: t for t in trees}
        moved, skipped, done_labels = [], 0, set()
        _strm_failed = []
        for g in pz["picks_by_share"]:
            t = bysc.get(g["shareCode"])
            g2 = _T._filter_group(t, g, need)
            if not g2 or not t:
                continue
            r = _T._clouds.get("xunlei").copy_group(t, g2["picks"], sub["category"], target_name)
            moved += r.get("moved") or []
            skipped += len(r.get("skipped") or [])
            _strm_failed += r.get("strm_failed") or []
            if r.get("ok"):
                done_labels |= set(g2["episodes"])
            if not r.get("done", True):
                keep_slots.add(t.get("slot"))
        still = sorted((need if need is not None else set(pz["still_missing"])) - done_labels - set(pz.get("existing") or []))
        _amsg = "迅雷源补 %d 集" % len(moved)
        if _strm_failed:
            _amsg += "；strm 触发失败 %d 项" % len(_strm_failed)
        return {"ok": True, "moved": moved, "filled": sorted(done_labels),
                "skipped_count": skipped, "still_missing": still,
                "msg": _amsg, "strm_failed": _strm_failed}
    finally:
        for s in slots:
            if s in keep_slots:
                continue
            try:
                _T.cd2x.cleanup(s)
            except Exception:
                pass


def _ali_enabled():
    import services.transfer as _T
    if not _T._src_allowed("aliyun"):
        return False
    try:
        if not _T.aliyun.configured():
            return False
    except Exception:
        return False
    return str(_T.config.g("PAN_ALI", "1")).lower() not in ("0", "false", "no", "off", "")


def _ali_candidates(sub, limit=4):
    import services.transfer as _T
    """从 PanSou aliyun 分类里取阿里分享，按「全集/4K/1080/HDR」粗排。"""
    try:
        d = _T.pan.pansou_search(_T._sub_keyword(sub), cloud="aliyun")
    except Exception:
        return []
    lst = ((d.get("data") or {}).get("merged_by_type") or {}).get("aliyun") or []
    out, seen = [], set()
    for it in lst:
        u = it.get("url") or it.get("link") or ""
        m = _T._ALI_RE.search(u)
        if not m:
            continue
        sid = m.group(1)
        if sid in seen:
            continue
        seen.add(sid)
        pwd = it.get("password") or it.get("pwd") or ""
        if not pwd and "?" in u:
            try:
                pwd = (urllib.parse.parse_qs(urllib.parse.urlparse(u).query).get("pwd") or [""])[0]
            except Exception:
                pwd = ""
        out.append({"shareId": sid, "pwd": pwd,
                    "note": it.get("note") or it.get("title") or "", "url": u})

    def _score(c):
        n = c.get("note") or ""
        s = 0
        if re.search(r"全\s*\d+\s*集|全集|完结", n):
            s += 40
        if "4K" in n or "2160" in n:
            s += 30
        elif "1080" in n:
            s += 20
        if "HDR" in n:
            s += 5
        return -s

    out.sort(key=_score)
    out = out[:limit]
    return out


def _ali_stage_trees(sub, target_name, needed=None):
    import services.transfer as _T
    """匿名预览阿里分享并建树（阿里分享无需转存即可列目录）。"""
    from services import episodes
    if not _T._ali_enabled():
        return []
    try:
        n = int(_T.config.g("PAN_ALI_N", "4") or 4)
    except Exception:
        n = 4
    cands = _T._ali_candidates(sub, max(4, n))
    need = set(needed or [])
    trees = []
    for c in cands[:n]:
        try:
            pv = _T.aliyun.preview_share(c["shareId"], c.get("pwd", ""))
        except Exception:
            pv = {"ok": False}
        tr = pv.get("tree") if pv.get("ok") else None
        if not tr:
            continue
        # D3-P2：阿里云分享目录列举被翻页上限截断时，tr 只是子集；把它当完整清单
        # 会漏集。跳过该候选（其他源仍会尝试），避免用残缺树去转存。
        if pv.get("truncated"):
            print("[aliyun] 分享 %s 目录列举触达上限，跳过该候选" % c.get("shareId"), flush=True)
            continue
        trees.append({"shareCode": "ali:" + c["shareId"], "receiveCode": c.get("pwd", ""),
                      "tree": tr, "quality": None, "channel": "阿里云盘", "via": "aliyun",
                      "note": c.get("note", ""),
                      "items": {x.get("rel"): x for x in tr if not x.get("isDir")}})
        if need:
            pz = episodes.plan_puzzle(trees, sub["category"], target_name)
            if need <= set(pz.get("covered") or []):
                break
    return trees


def _ali_find_target(cat, target_name):
    import services.transfer as _T
    """在 123 的 /EMBY/<cat> 下找同名/去(YYYY)前缀的剧目录，没有则创建。返回 (picked_name, path)。"""
    catpath = _T.categories.base(cat)
    _T._ensure_cat(cat)
    dirs = _T._cd2_list_dirs(catpath, retries=1)
    try:
        from services import naming as _nm
        _clerr = _nm.last_cd2_error()
    except Exception:
        _clerr = ""
    if _clerr:
        # D2-P2-4：枚举失败不得当成空目录去新建重复剧目录；抛出让 _copy_ali_group 上层判失败。
        raise RuntimeError("目标目录枚举失败，已中止以免新建重复目录：%s" % _clerr)
    from services import normalize as _nz
    tn = re.sub(r'[\\/:*?"<>|]', "_", (target_name or "未命名").strip() or "未命名")
    _pick = _nz.pick_existing_dir([d.get("name") or "" for d in dirs], tn)
    if _pick:
        for d in dirs:
            if (d.get("name") or "") == _pick:
                return d.get("name"), d.get("path")
    _T.cd2.create_folder(catpath, tn)
    return tn, catpath + "/" + tn


def _ali_plan_payload(sub, tn, apply, ranking_pub):
    import services.transfer as _T
    """仅用阿里源生成预演结果；无可用树返回 None。"""
    from services import episodes
    if not _T._ali_enabled():
        return None
    tr = _T._ali_stage_trees(sub, tn, None)
    if not tr:
        return None
    pz = episodes.plan_puzzle(tr, sub["category"], tn)
    cov, miss, ex = pz["covered"], pz["still_missing"], pz["existing"]
    msg = "阿里云盘源 · 已有 %d 集；本次可补 %d 集（%s）%s（聚合 %d 个分享）" % (
        len(ex), len(cov), ", ".join(cov[:12]),
        ("；仍缺 %d 集" % len(miss)) if miss else "", len(tr))
    return {"ok": True, "dry": not apply, "target_name": tn,
            "shares": pz["picks_by_share"], "shares_count": len(pz["picks_by_share"]),
            "covered": cov, "missing": cov, "missing_count": len(cov),
            "still_missing": miss, "existing": ex, "existing_count": len(ex),
            "msg": msg, "ranking": ranking_pub, "via": "aliyun"}


def _copy_ali_group(t, picks, category, target_name):
    import services.transfer as _T
    """阿里分享文件 → 转存到自己阿里盘临时目录 → CD2 复制到 123 → 规范化 → 删临时。"""
    if not _T._src_allowed("aliyun"):
        return {"ok": False, "msg": "转存来源白名单未包含阿里（PAN_TRANSFER_SOURCES）", "moved": [], "skipped": [], "done": True}
    from services import episodes as _eps
    early, cat, picks, items = _T._copy_prelude(t, picks, category, check=True)
    if early is not None:
        return early
    picked_name, tgt = _T._ali_find_target(cat, target_name)
    try:
        ex = _T._cd2_existing(tgt)
        ex_keys = _eps.existing_fast(category, picked_name, names=[picked_name], file_names=ex)
    except Exception as e:
        return {"ok": False, "stage": "target_scan", "retry": True,
                "msg": "目标目录扫描失败，已中止本次转存：%s" % (e or "未知错误"),
                "moved": [], "skipped": []}
    bases = [p.split("/")[-1] for p in picks]
    other = _T.guards.cross_dir_dupes(category, picked_name, bases)
    todo, skipped = _T._copy_scan_existing(picks, items, picked_name, ex, ex_keys, other, "fileId")
    moved = []
    _strm_failed = []
    if not todo:
        return {"ok": True, "msg": "阿里云盘：%d 项均已存在" % len(skipped),
                "moved": [], "skipped": skipped, "target": tgt, "done": True}
    root = str(_T.config.g("PAN_ALI_ROOT", "SubHub") or "SubHub").strip("/")
    own_dir = "/".join([root, "EMBY", cat, picked_name])
    er = _T.aliyun.ensure_folder([x for x in own_dir.split("/") if x])
    if not er.get("ok"):
        return {"ok": False, "msg": "阿里云盘建目录失败：" + str(er.get("error")), "moved": moved, "skipped": skipped, "done": True}
    parent = er["file_id"]
    lr = _T.aliyun.list_dir(parent)
    own = {it.get("name"): it for it in (lr.get("items") or []) if it.get("type") != "folder"}
    tosave = [(rel, base, want) for rel, base, want in todo if base not in own]
    if tosave:
        sr = _T.aliyun.save_share(t["shareCode"][4:], t.get("receiveCode", ""),
                               [items[rel]["fileId"] for rel, _, _ in tosave], parent)
        if not sr.get("ok"):
            return {"ok": False, "msg": "阿里转存失败：" + str(sr.get("error")), "moved": moved, "skipped": skipped, "done": True}
        _t_save = time.time()
        deadline = time.time() + int(_T.config.g("PAN_ALI_SAVE_TIMEOUT", "180") or 180)
        while time.time() < deadline:
            if _T.is_cancelled():
                return {"ok": True, "stopped": True,
                        "msg": "已按请求停止（阿里转存等待中，已转存 %d 项）" % len(moved),
                        "moved": moved, "skipped": skipped, "target": tgt, "done": True}
            lr = _T.aliyun.list_dir(parent)
            names = {it.get("name") for it in (lr.get("items") or []) if it.get("type") != "folder"}
            if all(b in names for _, b, _ in tosave):
                break
            time.sleep(3)
        _T._observe_wait("ali_save_wait", _t_save)
        lr = _T.aliyun.list_dir(parent)
        own = {it.get("name"): it for it in (lr.get("items") or []) if it.get("type") != "folder"}
        missing = [b for _, b, _ in tosave if b not in own]
        if missing:
            return {"ok": False, "msg": "阿里转存后文件未出现：" + ", ".join(missing[:3]),
                    "moved": moved, "skipped": skipped, "done": False}
    src_prefix = "/阿里云盘Open/" + own_dir
    # 刚转存的文件在 CD2 侧需要一点索引时间，轮询确认可见再发起复制
    _t_idx = time.time()
    for _ in range(60):
        if _T.is_cancelled():
            return {"ok": True, "stopped": True,
                    "msg": "已按请求停止（等待 CD2 索引中，已转存 %d 项）" % len(moved),
                    "moved": moved, "skipped": skipped, "target": tgt, "done": True}
        try:
            _lr = _T.cd2.list_dir(src_prefix, force=True)
            if len(_lr.get("files") or []) >= len(todo):
                break
        except Exception:
            pass
        time.sleep(3)
    _T._observe_wait("cd2_index_ali", _t_idx)
    _chunk = max(1, int(_T.config.g("PAN_COPY_CHUNK", "8") or 8))
    for _i in range(0, len(todo), _chunk):
        if _T.is_cancelled():
            return {"ok": True, "stopped": True,
                    "msg": "已按请求停止（已复制 %d 项，未触发 strm）" % len(moved),
                    "moved": moved, "skipped": skipped, "target": tgt, "done": True}
        part = todo[_i:_i + _chunk]
        psrc = [src_prefix + "/" + base for _, base, _ in part]
        r = _T.cd2x.copy_files(psrc, tgt)
        if not r.get("ok"):
            return {"ok": False, "msg": "CD2 复制任务创建失败", "moved": moved, "skipped": skipped, "done": True}
        _tw = time.time()
        wr = _T._wait_copy_cancelable(tgt, [b for _, b, _ in part],
                                   int(_T.config.g("PAN_ALI_TIMEOUT", "10800") or 10800), stage="cd2_wait_ali")
        _T._observe_wait("cd2_wait_ali", _tw)
        if wr.get("stopped"):
            return {"ok": True, "stopped": True,
                    "msg": "已按请求停止（已复制 %d 项，未触发 strm）" % len(moved),
                    "moved": moved, "skipped": skipped, "target": tgt, "done": True}
        if not wr.get("ok"):
            return {"ok": False, "msg": "CD2 复制未完成：" + str(wr.get("last") or wr.get("msg") or ""),
                    "moved": moved, "skipped": skipped, "done": False}
        for rel, base, want in part:
            final = _T._copy_rename_one(tgt, base, want, "rename_ali")
            moved.append(final)
            # F-4：同步更新 ex_keys，防同批同集多画质重复转存（对齐 123 原生路径）
            _kf = _eps._leaf_key(items.get(rel) or {})
            if _kf is not None:
                ex_keys.add(_kf)
            try:
                fid = (own.get(base) or {}).get("file_id")
                if fid:
                    _T.aliyun.delete_file(fid)
            except Exception as _de:
                _T._tflog("[cleanup_ali] 删除临时文件失败 %s: %s" % (base, _de))
    if moved:
        _strm_failed = _T._copy_finalize_strm(category, picked_name, " ".join(bases), t, moved, "_ali")
    return _T._copy_result(moved, skipped, tgt, _strm_failed, "阿里云盘复制", expected=len(todo))


def _apply_ali(sub, target_name, need_labels=None):
    import services.transfer as _T
    """对 123/迅雷后仍缺的集，用阿里云盘分享 → 自己盘 → CD2 秒传 123。"""
    from services import episodes
    need = set(need_labels) if need_labels is not None else None
    if need is not None and not need:
        return {"ok": True, "moved": [], "skipped_count": 0, "still_missing": []}
    if not _T._ali_enabled():
        return {"ok": True, "moved": [], "skipped_count": 0, "still_missing": sorted(need or [])}
    trees = _T._ali_stage_trees(sub, target_name, need)
    if not trees:
        return {"ok": True, "moved": [], "skipped_count": 0, "still_missing": sorted(need or []),
                "msg": "阿里云盘源无可用分享"}
    pz = episodes.plan_puzzle(trees, sub["category"], target_name)
    bysc = {t["shareCode"]: t for t in trees}
    moved, skipped, done_labels, errors = [], 0, set(), []
    _strm_failed = []
    for g in pz["picks_by_share"]:
        t = bysc.get(g["shareCode"])
        g2 = _T._filter_group(t, g, need)
        if not g2 or not t:
            continue
        r = _T._clouds.get("aliyun").copy_group(t, g2["picks"], sub["category"], target_name)
        moved += r.get("moved") or []
        skipped += len(r.get("skipped") or [])
        _strm_failed += r.get("strm_failed") or []
        if r.get("ok"):
            done_labels |= set(g2["episodes"])
        else:
            errors.append(str(r.get("msg") or "")[:120])
    still = sorted((need if need is not None else set(pz["still_missing"])) - done_labels - set(pz.get("existing") or []))
    return {"ok": True, "moved": moved, "filled": sorted(done_labels),
            "skipped_count": skipped, "still_missing": still,
            "msg": "阿里云盘补 %d 集%s" % (len(moved), ("；" + "；".join(errors[:2])) if errors else ""),
            "strm_failed": _strm_failed}


def _quark_enabled():
    import services.transfer as _T
    if not _T._src_allowed("quark"):
        return False
    try:
        if not _T.quark.configured():
            return False
    except Exception:
        return False
    return str(_T.config.g("PAN_QUARK", "0")).lower() not in ("0", "false", "no", "off", "")


def _quark_primary():
    import services.transfer as _T
    """夸克仅作为 123 的补充：默认不优先；123 缺集时才用夸克秒传补齐。"""
    try:
        return _T._quark_enabled() and str(_T.config.g("PAN_QUARK_PRIMARY", "0")).lower() not in ("0", "false", "no", "off", "")
    except Exception:
        return False


def _quark_candidates(sub, limit=6):
    import services.transfer as _T
    """PanSou 夸克分类候选，按 全集/4K/1080/HDR 粗排。"""
    kw = _T._sub_keyword(sub)
    ck = (kw, int(limit))
    now = time.time()
    ce = _T._QK_CAND_CACHE.get(ck)
    if ce and now - ce[0] < 600:
        return list(ce[1])
    try:
        d = _T.pan.pansou_search(kw, cloud="quark")
    except Exception:
        d = {}
    lst = ((d.get("data") or {}).get("merged_by_type") or {}).get("quark") or []
    out, seen = [], set()
    for it in lst:
        u = it.get("url") or it.get("link") or ""
        m = _T._QUARK_RE.search(u)
        if not m:
            continue
        sid = m.group(1)
        if sid in seen:
            continue
        seen.add(sid)
        pwd = it.get("password") or it.get("pwd") or ""
        if not pwd and "?" in u:
            try:
                pwd = (urllib.parse.parse_qs(urllib.parse.urlparse(u).query).get("pwd") or [""])[0]
            except Exception:
                pwd = ""
        out.append({"shareId": sid, "pwd": pwd,
                    "note": it.get("note") or it.get("title") or "", "url": u})

    def _score(c):
        n = c.get("note") or ""
        v = 0
        if re.search(r"全\s*\d+\s*集|全集|完结", n):
            v += 40
        if "4K" in n or "2160" in n:
            v += 30
        elif "1080" in n:
            v += 20
        if "HDR" in n:
            v += 5
        return -v

    try:
        if str(_T.config.g("JIAOFU_ENABLED", "1")).lower() in ("0", "false", "no", "off"):
            _site = []
        else:
            _site = _T.jiaofu.search_links(kw, "quark", max_details=int(_T.config.g("JIAOFU_MAX_DETAILS", "4") or 4))
    except Exception:
        _site = []
    for c in _site:
        sid = c.get("shareId")
        if sid and sid not in seen:
            seen.add(sid)
            out.append(c)
    out.sort(key=_score)
    return out[:limit]


def _quark_stage_trees(sub, target_name, needed=None):
    import services.transfer as _T
    """匿名浏览夸克分享目录 + 用 Cookie 取 md5/直链，构建拼图树。"""
    from services import episodes
    if not _T._quark_enabled():
        return []
    try:
        n = int(_T.config.g("PAN_QUARK_N", "4") or 4)
    except Exception:
        n = 4
    need = set(needed or [])
    tk = (str(sub.get("keyword") or sub.get("name") or ""), tuple(sorted(need)), n)
    now = time.time()
    te = _T._QK_TREE_CACHE.get(tk)
    if te and now - te[0] < 600:
        return te[1]
    trees = []
    for c in _T._quark_candidates(sub, max(4, n))[:n]:
        pv = _T.quark.preview_share(c["shareId"], c.get("pwd", ""))
        tr = (pv.get("tree") or []) if pv.get("success") else []
        if not tr:
            continue
        vids = [x for x in tr if not x.get("isDir") and str(x.get("name") or "").lower().rsplit(".", 1)[-1] in ("mp4", "mkv", "ts", "avi", "mov", "wmv", "flv", "rmvb", "m2ts")]
        if not vids:
            continue
        try:
            links = _T.quark.get_file_links(c["shareId"], pv.get("stoken") or "", tr)
        except Exception:
            continue
        for x in tr:
            if x.get("isDir"):
                continue
            info = links.get(x.get("fid")) or {}
            if info.get("md5"):
                x["md5"] = info["md5"]
                x["downloadUrl"] = info.get("downloadUrl") or ""
        trees.append({"shareCode": "qu:" + c["shareId"], "receiveCode": c.get("pwd", ""),
                      "tree": tr, "quality": None, "channel": "夸克", "via": "quark",
                      "note": c.get("note", ""),
                      "items": {x.get("rel"): x for x in tr if not x.get("isDir")}})
        if need:
            pz = episodes.plan_puzzle(trees, sub["category"], target_name)
            if need <= set(pz.get("covered") or []):
                break
    _T._QK_TREE_CACHE[tk] = (now, trees)
    return trees


def _quark_find_target(cat, target_name):
    import services.transfer as _T
    """返回 123 目标剧目录的 (展示名, folder_id)。"""
    from services import normalize as _nz
    emby = _T.config.g("EMBY_CID", "6543013")
    cat_id = _T.pan123.ensure_folder_path(emby, _T.categories.rel(cat))
    tn = re.sub(r'[\\/:*?"<>|]', "_", (target_name or "未命名").strip() or "未命名")
    dirs = [i for i in (_T.pan123._list_dir(cat_id) or []) if int(i.get("Type") or 0) == 1]
    _pick = _nz.pick_existing_dir([i.get("FileName") or "" for i in dirs], tn)
    if _pick:
        for i in dirs:
            if (i.get("FileName") or "") == _pick:
                return _pick, str(i["FileId"])
    fid = _T.pan123.ensure_folder(cat_id, tn)
    return tn, str(fid)


def _quark_reuse_probe(sub, trees, pz, target_name):
    import services.transfer as _T
    """在 123 的临时目录里逐个调用 upload_request，预检夸克文件是否可秒传。"""
    from services import episodes
    cat = str(sub.get("category") or "未分类").strip("/")
    tn = re.sub(r'[\/:*?"<>|]', "_", (target_name or "未命名").strip() or "未命名")
    probe_id = None
    probe_name = "_qprobe_%d" % int(time.time())
    try:
        emby = _T.config.g("EMBY_CID", "6543013")
        cat_id = _T.pan123.ensure_folder_path(emby, _T.categories.rel(cat))
        probe_id = str(_T.pan123.ensure_folder(cat_id, probe_name))
    except Exception:
        return None, None
    try:
        bysc = {t.get("shareCode"): t for t in trees}
        reuse, not_reuse = [], []
        tasks = []
        for g in (pz.get("picks_by_share") or []):
            t = bysc.get(g.get("shareCode")) or {}
            items = t.get("items") or {}
            for rel, lab in zip(g.get("picks") or [], g.get("episodes") or []):
                node = items.get(rel) or {}
                md5 = _T.pan123.decode_md5(node.get("md5") or node.get("hash") or "")
                name = node.get("name") or os.path.basename(str(rel))
                size = int(node.get("size") or 0)
                if not md5:
                    not_reuse.append(lab)
                    continue
                tasks.append((lab, name, size, md5))

        def _one(t):
            lab, name, size, md5 = t
            try:
                d = _T.pan123.upload_request(probe_id, name, size, md5)
                fid = str(((d.get("Info") or {}).get("FileId")) or d.get("FileId") or "")
                if d.get("Reuse") and fid and fid != "0":
                    return (lab, True)
            except Exception:
                pass
            return (lab, False)

        for r in _T.parallel.pmap(_one, tasks):
            if not r:
                continue
            lab, ok = r
            (reuse if ok else not_reuse).append(lab)
        return sorted(set(reuse)), sorted(set(not_reuse))
    except Exception:
        return None, None
    finally:
        if probe_id:
            try:
                _T.pan123.trash_item({"FileId": probe_id, "Type": 1, "FileName": probe_name, "S3KeyFlag": "0"})
            except Exception:
                pass


def _quark_plan_payload(sub, tn, apply, ranking_pub):
    import services.transfer as _T
    from services import episodes
    if not _T._quark_enabled():
        return None
    tr = _T._quark_stage_trees(sub, tn, None)
    if not tr:
        return None
    pz = episodes.plan_puzzle(tr, sub["category"], tn)
    cov, miss, ex = pz["covered"], pz["still_missing"], pz["existing"]
    candidate = sorted(set(cov) - set(ex))
    if not candidate:
        msg = "夸克网盘源（仅秒传）· 已有 %d 集；无新增可补" % len(ex)
        return {"ok": True, "dry": not apply, "target_name": tn,
                "shares": pz["picks_by_share"], "shares_count": len(pz["picks_by_share"]),
                "covered": cov, "missing": [], "missing_count": 0,
                "still_missing": miss, "existing": ex, "existing_count": len(ex),
                "reuse": [], "not_reuse": [], "probe_ok": True,
                "msg": msg, "ranking": ranking_pub, "via": "quark"}
    reuse, not_reuse = _T._quark_reuse_probe(sub, tr, pz, tn)
    if reuse is None:
        return {"ok": False, "dry": not apply, "target_name": tn,
                "shares": pz["picks_by_share"], "shares_count": len(pz["picks_by_share"]),
                "covered": cov, "missing": [], "missing_count": 0,
                "still_missing": sorted(set(miss) | set(candidate)), "existing": ex, "existing_count": len(ex),
                "reuse": [], "not_reuse": [], "probe_ok": False,
                "msg": "夸克网盘源（仅秒传）· 已有 %d 集；秒传预检失败，不能确认可补" % len(ex),
                "ranking": ranking_pub, "via": "quark"}
    still = sorted(set(miss) | set(not_reuse) | (set(candidate) - set(reuse)))
    if not reuse:
        msg = "夸克网盘源（仅秒传）· 已有 %d 集；候选覆盖 %d 集，但没有可秒传的 123 哈希" % (len(ex), len(candidate))
        return {"ok": False, "dry": not apply, "target_name": tn,
                "shares": pz["picks_by_share"], "shares_count": len(pz["picks_by_share"]),
                "covered": cov, "missing": [], "missing_count": 0,
                "still_missing": still, "existing": ex, "existing_count": len(ex),
                "reuse": [], "not_reuse": not_reuse, "probe_ok": True,
                "no_reuse": True, "msg": msg, "ranking": ranking_pub, "via": "quark"}
    msg = "夸克网盘源（仅秒传）· 已有 %d 集；可秒传 %d 集（%s）%s（聚合 %d 个分享）" % (
        len(ex), len(reuse), ", ".join(reuse[:12]),
        ("；仍缺 %d 集" % len(still)) if still else "", len(tr))
    return {"ok": True, "dry": not apply, "target_name": tn,
            "shares": pz["picks_by_share"], "shares_count": len(pz["picks_by_share"]),
            "covered": cov, "missing": reuse, "missing_count": len(reuse),
            "still_missing": still, "existing": ex, "existing_count": len(ex),
            "reuse": reuse, "not_reuse": not_reuse, "probe_ok": True,
            "msg": msg, "ranking": ranking_pub, "via": "quark"}


def _copy_quark_group(t, picks, category, target_name):
    import services.transfer as _T
    """夸克分享文件：仅用 MD5 秒传 123；未命中 123 已有哈希则跳过，不下载上传。"""
    if not _T._src_allowed("quark"):
        return {"ok": False, "msg": "转存来源白名单未包含夸克（PAN_TRANSFER_SOURCES）", "moved": [], "skipped": [], "done": True}
    from services import episodes
    from services import normalize
    early, cat, picks, items = _T._copy_prelude(t, picks, category, check=False)
    if early is not None:
        return early
    picked_name, folder_id = _T._quark_find_target(cat, target_name)
    try:
        existing = {f.get("FileName") for f in (_T.pan123._list_dir(folder_id) or []) if int(f.get("Type") or 0) == 0}
        ex = episodes.existing_fast(cat, target_name, names=[target_name], file_names=existing)
    except Exception as e:
        return {"ok": False, "stage": "target_scan", "retry": True,
                "msg": "目标目录扫描失败，已中止本次转存：%s" % (e or "未知错误"),
                "moved": [], "skipped": []}
    todo = []
    for rel in picks:
        node = items.get(rel)
        if not node or node.get("isDir"):
            continue
        k = episodes._leaf_key(node)
        if k is not None and k in ex:
            continue
        todo.append((rel, node))
    moved, moved_labels, skipped, no_reuse = [], [], 0, 0
    no_reuse_labels = []
    # 先按 name 去重并跳过已存在（顺序语义不变），再并行探测秒传
    batch = []
    seen = set()
    for rel, node in todo:
        name = node.get("name") or os.path.basename(rel)
        if name in existing:
            skipped += 1
            continue
        if name in seen:
            skipped += 1
            continue
        seen.add(name)
        md5 = _T.pan123.decode_md5(node.get("md5") or node.get("hash") or "")
        size = int(node.get("size") or 0)
        batch.append((rel, node, name, size, md5))

    def _one(item):
        rel, node, name, size, md5 = item
        try:
            d = _T.pan123.upload_request(folder_id, name, size, md5)
            fid = str(((d.get("Info") or {}).get("FileId")) or d.get("FileId") or "")
            if d.get("Reuse") and fid and fid != "0":
                return (item, True)
        except Exception:
            pass
        return (item, False)

    for pair in _T.parallel.pmap(_one, batch):
        if not pair:
            continue
        if _T.is_cancelled():
            break
        item, ok = pair
        rel, node, name, size, md5 = item
        if ok:
            moved.append(name); existing.add(name)
            k = episodes._leaf_key(node)
            if k is not None:
                moved_labels.append(episodes._label(k))
        else:
            no_reuse += 1
            k = episodes._leaf_key(node)
            no_reuse_labels.append(episodes._label(k) if k is not None else name)
    if _T.is_cancelled():
        return {"ok": True, "stopped": True, "msg": "已按请求停止（未触发 strm）", "moved": moved, "moved_labels": moved_labels, "done": True}
    strm_res = None
    strm_failed = []
    if moved:
        try:
            normalize.reorganize_show(cat, picked_name, year=normalize._year_of(picked_name, target_name), apply=True)
        except Exception:
            pass
        try:
            strm_res = _T._strm.trigger_and_wait(cat, picked_name)
            if not strm_res.get("ok"):
                strm_failed.append(str(strm_res.get("error") or "strm 未增长"))
        except Exception as e:
            strm_failed.append(str(e)[:120])
    msg = "夸克秒传：%d 项" % len(moved)
    if skipped:
        msg += "，跳过 %d" % skipped
    if no_reuse:
        msg += "，%d 项无 123 哈希未转存（不下载上传）" % no_reuse
    if strm_failed:
        msg += "；strm 未验收：%s" % strm_failed[0]
    return {"ok": True, "msg": msg, "moved": moved, "moved_labels": moved_labels,
            "skipped": skipped + no_reuse, "no_reuse": no_reuse,
            "no_reuse_labels": no_reuse_labels, "strm_failed": strm_failed,
            "strm": strm_res, "done": True}


def _apply_quark(sub, target_name, need_labels=None):
    import services.transfer as _T
    from services import episodes
    need = set(need_labels) if need_labels is not None else None
    if need is not None and not need:
        return {"ok": True, "moved": [], "moved_labels": [], "skipped_count": 0, "still_missing": []}
    if not _T._quark_enabled():
        return {"ok": True, "moved": [], "moved_labels": [], "skipped_count": 0, "still_missing": sorted(need or [])}
    trees = _T._quark_stage_trees(sub, target_name, need)
    if not trees:
        return {"ok": True, "moved": [], "moved_labels": [], "skipped_count": 0, "still_missing": sorted(need or []),
                "msg": "夸克网盘源无可用分享"}
    pz = episodes.plan_puzzle(trees, sub["category"], target_name)
    bysc = {t["shareCode"]: t for t in trees}
    moved, moved_labels, skipped, done_labels, errors = [], [], 0, set(), []
    no_reuse = 0
    no_reuse_labels = []
    strm_failed = []
    for g in pz["picks_by_share"]:
        t = bysc.get(g["shareCode"])
        g2 = _T._filter_group(t, g, need)
        if not g2 or not t:
            continue
        r = _T._clouds.get("quark").copy_group(t, g2["picks"], sub["category"], target_name)
        moved += r.get("moved") or []
        moved_labels += r.get("moved_labels") or []
        skipped += int(r.get("skipped") or 0)
        no_reuse += int(r.get("no_reuse") or 0)
        no_reuse_labels += r.get("no_reuse_labels") or []
        strm_failed += r.get("strm_failed") or []
        for _lab in (r.get("moved_labels") or []):
            done_labels.add(_lab)
        if not r.get("ok") and not r.get("moved"):
            errors.append(str(r.get("msg") or "")[:120])
    still = sorted((need if need is not None else set(pz["still_missing"])) - done_labels - set(pz.get("existing") or []))
    ok = True
    no_reuse_flag = False
    if not moved and no_reuse > 0:
        ok = False
        no_reuse_flag = True
    msg = "夸克网盘补 %d 集%s" % (len(moved), ("；" + "；".join(errors[:2])) if errors else "")
    if no_reuse:
        msg += "；%d 项无 123 哈希" % no_reuse
    if strm_failed:
        msg += "；strm 未验收：%s" % strm_failed[0]
    return {"ok": ok, "moved": moved, "moved_labels": sorted(done_labels),
            "filled": sorted(done_labels), "skipped_count": skipped,
            "no_reuse": no_reuse, "no_reuse_labels": no_reuse_labels,
            "no_reuse_flag": no_reuse_flag, "strm_failed": strm_failed,
            "still_missing": still, "msg": msg}


def _try_cloud_fallbacks(sub, tn, ranking_pub, qr_fb):
    import services.transfer as _T
    """按 FALLBACK_ORDER 依次尝试云端适配器补集，供 _apply_best 三处兜底链共用。

    行为与原内联 fallback 链逐字段一致：quark / xunlei 仅在各自 enabled() 为真时调用
    （否则视作 {"moved": []}），阿里云 _apply_ali 保持无条件调用（其未启用时自身返回
    moved:[]）。返回 (成功 dict | None, 更新后的 qr_fb)；调用方需保留
    ``if qr_fb: return qr_fb`` 的兜底语义。
    """
    for ad in _T._clouds.fallback_adapters():
        if ad.key != "aliyun" and not ad.enabled():
            continue
        r = ad.apply(sub, tn, None) or {}
        if ad.key == "quark" and (r.get("no_reuse_flag") or r.get("no_reuse")):
            r = dict(r)
            r.setdefault("moved_count", 0)
            r.setdefault("skipped_count", 0)
            r["ranking"] = ranking_pub
            qr_fb = r
        if r.get("moved"):
            return {
                "ok": True,
                "moved": r["moved"],
                "moved_count": len(r["moved"]),
                "skipped_count": r.get("skipped_count") or 0,
                "missing_count": len(r["moved"]),
                "existing_count": None,
                "still_missing": r.get("still_missing") or [],
                "ranking": ranking_pub,
                "strm_failed": r.get("strm_failed") or [],
                "msg": "%s：移动 %d 集" % (ad.msg_prefix, len(r["moved"])),
                "via": ad.via,
            }, qr_fb
    return None, qr_fb
