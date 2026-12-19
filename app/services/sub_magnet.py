"""订阅执行 · 教父磁力补集（v2.30.0，v2.31.0 增加整季包支持）。

定位：网盘分享链路的**最后兜底**。只有当 123 无可用分享（完全没查到，或查到的
分享全部不可用/无法覆盖缺失集）时，`services/transfer.py` 的 `_plan_compute` /
`_apply_best` 才会调用本模块，用教父磁力尝试补集；不改变既有网盘候选的优先级。

约束：
- 纯搜索/编排，不做真实下载逻辑（下载交给 `services.magnet_download.run_job`）；
- 任何异常都不向上抛，失败返回 None / 结果字典中的 errors；
- `MAGNET_SEARCH_ENABLED=0` 时直接返回 None（与 magnet_search 一致）；
- 网盘来源只有 123 云盘；本模块只用磁力，不接触任何其它网盘。

两种磁力形态：
1. **逐集磁力**（一个 magnet = 一集）：沿用原逻辑，按标题解析 SxxExx；
2. **整季包**（一个 magnet 含多集，`files` 给出种子内文件清单）：按文件名逐个
   解析集号，同一集有多个版本（.mkv/.mp4）时取体积最大的那个，生成
   `name_map`（种子内文件名 → 规范化目标名）交给 worker 逐个重命名上传。
"""
import os
import re

from core import config, db, log
from services import episode_numbering, episodes, magnet_download, magnet_search, normalize, qbt_local, source_pick

_YEAR_TAIL_RE = re.compile(r"\s*[（(]\s*(\d{4})\s*[)）]\s*$")
_PIX_RANK = {"480p": 1, "720p": 2, "1080p": 3, "2160p": 4}


def _quality_rank(name):
    try:
        q = normalize._parse_quality(str(name or ""))
    except Exception:
        q = ""
    return _PIX_RANK.get(q, 0)


def _quality_cap(sub):
    """订阅清晰度作为硬上限；auto/空表示不限制。"""
    q = str((sub or {}).get("quality") or "").strip().lower()
    if q in ("", "auto", "any", "all"):
        return 0
    try:
        q = normalize._parse_quality(q) or q
    except Exception:
        pass
    return _PIX_RANK.get(q, 0)


def _max_pack_bytes():
    """整季包体积上限；0/负数表示不限制。默认 20GB，避免把 50GB+ 4K 包塞进小盘。"""
    try:
        gb = float(config.g("MAGNET_MAX_PACK_GB", "20") or 20)
    except Exception:
        gb = 20.0
    return int(gb * 1024 ** 3) if gb > 0 else 0


def _retry_h():
    """同一 info_hash 的冷却窗口（小时）。0 表示不看时间，仅按台账状态判断。"""
    try:
        return max(0, int(config.g("MAGNET_RETRY_H", "24") or 24))
    except Exception:
        return 24


def _dead_retry_rounds():
    """候选失败（死链/无元数据等）后，同一轮内换源重试的额外轮数。"""
    try:
        return max(0, min(5, int(config.g("MAGNET_DEAD_RETRY_ROUNDS", "2") or 2)))
    except Exception:
        return 2


def _moved_ttl_h():
    """已移入转移目录后的等待窗口（小时）：CD2 上传失败时不能按 ok 的 720h 卡住。"""
    try:
        return max(1, int(config.g("MAGNET_MOVED_TTL_H", "12") or 12))
    except Exception:
        return 12


def _enabled():
    """磁力补集总开关：搜索开 + 本机 qBittorrent 执行端开。

    QBT_LOCAL_ENABLED 默认 0；若只看 MAGNET_SEARCH_ENABLED，预演会承诺
    「磁力源 · 教父 · 可补 N 集」，执行时每条都因「本机 qBittorrent 链路未启用
    （QBT_LOCAL_ENABLED=0）」失败，推失败通知并污染 fail_count / 台账。
    """
    try:
        if str(config.g("MAGNET_SEARCH_ENABLED", "1")).strip().lower() in (
                "0", "false", "no", "off", ""):
            return False
    except Exception:
        return False
    try:
        return bool(qbt_local.enabled())
    except Exception:
        return False


def _season_no(sub):
    try:
        return int(sub.get("season") or 0)
    except Exception:
        return 0


def _ex_pairs(existing, default_season):
    """把 existing_episodes 的返回（(season,ep) 元组或纯 ep）统一成 (s,e) 集合。"""
    out = set()
    for x in existing or ():
        try:
            if isinstance(x, tuple) and len(x) == 2:
                out.add((int(x[0]), int(x[1])))
            elif isinstance(x, (int, str)):
                out.add((int(default_season or 1), int(x)))
        except Exception:
            continue
    return out


def _label_sort_key(lb):
    """D2-P2-11：解析 SxxExx 标签排序，集号 >=100 也能正确排序（不再固定 6 字符切片）。"""
    m = re.match(r"(?i)S(\d+)E(\d+)", str(lb or ""))
    if m:
        return (int(m.group(1)), int(m.group(2)))
    return (10 ** 6, 10 ** 6)


def _item_season(title, season_no):
    # D2-P2-10：用严格季解析（保留 Season 0），避免 `0 or x` 把特别篇吞成正片 S01。
    try:
        iseason = normalize._season_or_none(title)
    except Exception:
        iseason = None
    if iseason is not None:
        return iseason
    try:
        return int(season_no) if season_no not in (None, "") else 1
    except Exception:
        return 1


def _tmdb_seasons(sub):
    """取 TMDB 各季集数 {季号: 集数}；不可用/异常返回 {}（fail-open 保持原集号）。"""
    title = str((sub or {}).get("keyword") or (sub or {}).get("name") or "").strip()
    try:
        tid = int((sub or {}).get("tmdb_id") or 0)
    except Exception:
        tid = 0
    if not title and not tid:
        return {}
    try:
        from services import tmdb
        detail = tmdb.details(
            title, (sub or {}).get("media_type") or "tv", tid) or {}
    except Exception as e:
        log.warn("sub_magnet.tmdb", e, title)
        return {}
    out = {}
    for s in detail.get("seasons") or []:
        if not isinstance(s, dict):
            continue
        try:
            sn = int(s.get("season_number") or 0)
            cnt = int(s.get("episode_count") or 0)
        except Exception:
            continue
        if sn > 0 and cnt > 0:
            out[sn] = cnt
    return out


def _episode_offset(sub):
    """订阅级手动集号偏移（绝对集号 → 季内集号，可为负）；缺省 0。"""
    try:
        return int((sub or {}).get("episode_offset") or 0)
    except Exception:
        return 0


def _normalize_episode(sub, season, ep, season_counts, ex_pairs=None):
    """把可能为全剧绝对集号的 ep 换算为季内集号（v2.42.0 委托统一编号模块）。

    返回 (episode, remap_from, skipped)：
    - 手动 episode_offset 非 0 时优先：new = ep + offset；
    - 记住的人工纠偏与订阅 season_map 优先于自动算术；
    - 否则当季节号 >0、TMDB 该季有集数、ep 超过该季集数，且
      ep - 前几季总集数 ∈ [1, 该季集数] 时换算为季内集号；
    - 库内同季已有超过 TMDB 季集数的集号 → 该库按绝对集号管理，保持原样；
    - 仍明显越界且无法换算 → skipped=True（调用方跳过，避免生成 S02E181）。
    """
    try:
        raw = int(ep)
    except Exception:
        return 0, 0, True
    if raw <= 0:
        return raw, 0, True
    try:
        s = int(season or 0)
    except Exception:
        s = 0
    try:
        rr = episode_numbering.Resolver(
            sub, counts=season_counts, ex_pairs=ex_pairs).resolve(s, raw)
    except Exception:
        return raw, 0, False
    if rr.get("skipped"):
        return raw, 0, True
    new_ep = int(rr.get("episode") or 0)
    rf = rr.get("remapped_from")
    remap_from = int(rf[1]) if rf else 0
    if remap_from == new_ep:
        remap_from = 0
    return new_ep, remap_from, False


def _keywords(sub):
    """按季扩展搜索词：教父的续季常以「剧名+季号」单独建条目。"""
    kw = str(sub.get("keyword") or sub.get("name") or "").strip()
    if len(kw) < 2:
        return []
    out = [kw]
    sn = _season_no(sub)
    if sn > 0:
        for extra in ("%s%d" % (kw, sn), "%s 第%d季" % (kw, sn), "%s S%02d" % (kw, sn)):
            if extra not in out:
                out.append(extra)
    return out


def _show_dir(sub):
    """定位 123 上该剧已有目录名（含年份），用于把磁力文件落进同一剧目录。

    优先用已有目录（避免按磁力标题推导出「大理寺日志3 (2026)」这种新目录），
    找不到时回退到规范订阅名 `剧名 (年份)`（无 tmdb_id/年份时即原名）。
    """
    _sub = sub if isinstance(sub, dict) else {}
    name = normalize.subscription_show_name(_sub, _sub.get("name")) or str(_sub.get("name") or "").strip()
    try:
        _fid, actual = episodes.resolve_show_dir(_sub.get("category"), name)
    except Exception:
        actual = ""
    if actual:
        return actual
    return name


def _year_of_show_dir(show_dir):
    m = _YEAR_TAIL_RE.search(str(show_dir or ""))
    return m.group(1) if m else ""


def _pack_files(it, quality_cap=0):
    """整季包：把种子内文件清单解析成 [{name,size_bytes,ext,eps}]（只留能解析出集号的视频）。

    eps 元素为 (season, episode, season_known)：显式 SxxExx（含显式 S00 特别篇）时
    season_known=True；仅靠「第01集/01/E01」兜底解析出集号时 season=0、season_known=False，
    由 plan_for_sub 归一到订阅季号。R5-G-01：旧实现用 season=0 同时表示两种情况，
    会把显式 S00E02 改写成 S02E02。
    """
    out = []
    for f in (it.get("files") or []):
        if not isinstance(f, dict):
            continue
        nm = str(f.get("name") or "").strip()
        if not nm:
            continue
        if quality_cap and _quality_rank(nm) > quality_cap:
            continue
        ext = os.path.splitext(nm)[1].lower()
        if ext not in magnet_search.VIDEO_EXTS:
            continue
        eps = [(int(s), int(e), True) for (s, e) in episodes.eps_from_filename(nm)]
        if not eps:
            # F-1：内层文件名无 SxxExx（如「第01集」「01」「E01」）时，兜底用 normalize._parse_episode
            # 解析集号，season 记为 0 且 season_known=False；plan_for_sub 消费时把 0 归一到订阅季号
            # （season_no or 1），否则会被 season_no>0 的过滤丢弃、且与 _ex_pairs 键对不上。
            try:
                from services import normalize as _nmz
                _ep = _nmz._parse_episode(nm)
            except Exception:
                _ep = None
            if _ep:
                eps = [(0, int(_ep), False)]
        if not eps:
            continue
        out.append({"name": nm, "size_bytes": int(f.get("size_bytes") or 0),
                    "ext": ext, "eps": eps})
    return out


def _target_name(sub, show_dir, season, episode, src_name):
    """把种子内文件名规范成 `剧名 (年份) - SxxExx [清晰度].ext`。

    不取单集标题：种子文件名里的「第三季 / S03E01 / 2026 / 组名」等片段经
    `normalize._ep_title` 抽取后常得到年份或组名这类噪声，直接落进目标名。
    """
    ext = os.path.splitext(src_name)[1].lstrip(".").lower()
    try:
        quality = normalize._infer_quality(src_name) or ""
    except Exception:
        quality = ""
    if not quality:
        q = str(sub.get("quality") or "").strip()
        quality = "" if q in ("", "auto") else q
    show = normalize.subscription_show_name(sub, sub.get("name")) or str(sub.get("name") or "").strip()
    try:
        return normalize._std_name(show, season, episode, "", quality, ext,
                                   year=_year_of_show_dir(show_dir))
    except Exception:
        return ""


def _rank_single(it):
    return (int(it.get("seeders") or 0), int(it.get("size_bytes") or 0))


def _search_items(kw, season):
    """搜索磁力条目；magnet_search 缓存/短超时返回空时，直接问教父一次。

    live 运行时曾出现 magnet_search 进程内缓存了空结果、而教父当下已有 7 个整季包
    的情况；这里保留原缓存优先，空结果再走直连，避免订阅因一次瞬时超时跳过整季包。
    """
    try:
        res = magnet_search.search(kw, limit=50, season=season)
        items = list((res or {}).get("items") or [])
        if items:
            return items
    except Exception as e:
        log.warn("sub_magnet.search", e, kw)
    try:
        from integrations import jiaofu
        rows = jiaofu.search_magnets(kw, limit=50, season=season) or []
    except Exception as e:
        log.warn("sub_magnet.jiaofu", e, kw)
        return []
    log.warn("sub_magnet.direct", "n=%d kw=%s" % (len(rows), kw))
    out = []
    for x in rows:
        mag = str(x.get("magnet") or "")
        if not mag:
            continue
        out.append({
            "title": x.get("title") or "",
            "magnet": mag,
            "info_hash": jiaofu._ih(mag),
            "size_bytes": int(x.get("size_bytes") or 0),
            "size_text": x.get("size") or "",
            "seeders": int(x.get("seeders") or 0),
            "files": list(x.get("files") or []),
        })
    return out


def _pending_plan(sub, apply, led_skipped, moved_wait=0):
    """台账全命中时的"已提交，等待落库/上传"计划（不是失败，也不是无源）。"""
    if moved_wait:
        msg = "磁力已下载并移入转移目录（%d 条），等待 CD2 上传 123 入库" % moved_wait
    else:
        msg = "磁力已提交过（%d 条在冷却窗口内），等待下载落库" % led_skipped
    return {"ok": True, "dry": not apply,
            "target_name": normalize.subscription_show_name(sub, sub.get("name")) or sub.get("name"),
            "show_dir": _show_dir(sub), "missing": [], "covered": [],
            "missing_count": 0, "still_missing": [], "existing": [],
            "existing_count": 0, "magnet": [], "shares": [], "shares_count": 0,
            "ranking": [], "via": "magnet", "ledger_skipped": led_skipped,
            "pending_ledger": True, "remapped": [],
            "msg": msg}


def plan_for_sub(sub, apply=False, exclude_hashes=None, exclude_labels=None):
    """只读规划：返回与 renderPlan 兼容的 dict，或 None（无结果/失败/关闭）。

    exclude_hashes / exclude_labels 供 apply_for_sub 在死链重试时排除本轮已失败的
    磁力与已下载完成的集，避免重复下载同一集或再次投递同一条死链。
    """
    if not sub or not _enabled():
        return None
    kws = _keywords(sub)
    if not kws:
        return None
    season_no = _season_no(sub)
    sid = int(sub.get("id") or 0)
    retry_h = _retry_h()
    excl_hashes = {str(x or "").strip().lower()
                   for x in (exclude_hashes or ()) if str(x or "").strip()}
    excl_pairs = set()
    for lb in (exclude_labels or ()):
        m = re.match(r"^S(\d+)E(\d+)$", str(lb or "").strip(), re.I)
        if m:
            excl_pairs.add((int(m.group(1)), int(m.group(2))))
    led_skipped = 0
    led_moved = 0
    items = []
    seen_hash = set()
    _led_hashes = set()
    for kw in kws:
        for it in _search_items(kw, season_no):
            if not isinstance(it, dict):
                continue
            h = str(it.get("info_hash") or "").lower()
            if h and h in excl_hashes:
                continue
            if h and h in seen_hash:
                continue
            if h:
                # 幂等台账：同一订阅在冷却窗口内提交过的 info_hash 不再重投，
                # 否则本机 qBittorrent 会判为种子已存在（重复投递无意义），
                # 被当成硬失败后 fail_count 单调上升，进入永久失败循环。
                _seen_led, _led_st = db.magnet_seen(
                    sid, h, retry_h, moved_ttl_hours=_moved_ttl_h())
                if _seen_led:
                    # 多个关键词会命中同一条磁力，按 info_hash 去重计数
                    if h not in _led_hashes:
                        _led_hashes.add(h)
                        led_skipped += 1
                        if _led_st == "moved":
                            led_moved += 1
                    continue
                seen_hash.add(h)
            items.append(it)
    if not items:
        log.warn("sub_magnet.plan", "no_items %s kws=%s led_skip=%d" % (
            sub.get("name") or "", kws, led_skipped))
        if led_skipped:
            # 所有候选都被台账拦下（上一轮已提交、正在下载/等待落库）
            return _pending_plan(sub, apply, led_skipped, moved_wait=led_moved)
        return None

    try:
        try:
            existing, existing_all = episodes._existing_both(
                sub.get("category"), sub.get("name"))
        except AttributeError:
            existing = episodes.existing_episodes(sub.get("category"), sub.get("name"))
            existing_all = existing
    except Exception as e:
        # 扫描失败不能当作“库内为空”，否则磁力计划会把整季重新下载。
        log.warn("sub_magnet.existing", e, str(sub.get("name") or ""))
        return None
    ex_pairs = _ex_pairs(existing_all, season_no)
    if excl_pairs:
        ex_pairs |= excl_pairs
    season_counts = _tmdb_seasons(sub)
    resolver = episode_numbering.Resolver(sub, counts=season_counts, ex_pairs=ex_pairs)
    remapped = []
    _remap_seen = set()
    log.warn("sub_magnet.plan", "items=%d existing=%d season=%d %s" % (
        len(items), len(ex_pairs), season_no, sub.get("name") or ""))
    show_dir = _show_dir(sub)

    # (season, ep) -> {"it": 磁力条目, "file": 种子内文件名或 None}
    best = {}
    quality_cap = _quality_cap(sub)
    max_pack = _max_pack_bytes()
    try:
        sp_settings = source_pick.get_settings()
    except Exception:
        sp_settings = dict(source_pick.DEFAULT_SETTINGS)
    sp_rows = []

    def _sp_row(it, sp, **extra):
        if len(sp_rows) >= 30:
            return
        row = {
            "title": it.get("title") or "",
            "info_hash": it.get("info_hash") or "",
            "channel": it.get("source") or "",
            "seeders": int(it.get("seeders") or 0),
            "score": sp.get("score", 0),
            "score_parts": sp.get("parts") or {},
            "reasons": sp.get("reasons") or [],
            "attrs": sp.get("attrs") or {},
            "blocked": bool(sp.get("blocked")),
        }
        row.update(extra)
        sp_rows.append(row)

    for it in items:
        title = str(it.get("title") or "")
        magnet = str(it.get("magnet") or "")
        if not magnet:
            continue
        # 清晰度高于订阅上限的整季包直接跳过，避免 4K 大包占满小磁盘。
        if quality_cap and _quality_rank(title) > quality_cap:
            continue
        try:
            sp = source_pick.score_magnet(it, sub, settings=sp_settings)
        except Exception:
            sp = {"score": 0, "parts": {}, "reasons": [], "attrs": {},
                  "blocked": False, "seeders_known": False}
        allowed, why = source_pick.magnet_allowed(it, sp, settings=sp_settings)
        if not allowed:
            _sp_row(it, sp, filtered=why)
            continue
        sp_score = float(sp.get("score") or 0)
        files = _pack_files(it, quality_cap)
        if files and max_pack and int(it.get("size_bytes") or 0) > max_pack:
            log.warn("sub_magnet.pack_skip", "too_large %s %s" % (
                it.get("size_bytes"), title))
            _sp_row(it, sp, filtered="整季包超过体积上限")
            continue
        _sp_row(it, sp)
        if files:
            for f in files:
                for (s, e, known) in f["eps"]:
                    rr = resolver.resolve(int(s) if known else None, int(e),
                                          season_known=bool(known))
                    if rr.get("skipped"):
                        continue
                    s = int(rr.get("season") or 0)
                    e = int(rr.get("episode") or 0)
                    if season_no > 0 and s != season_no:
                        # 显式 S00（特别篇）保留 0，不归一到订阅季号；限定季订阅只收当季。
                        continue
                    rf = rr.get("remapped_from")
                    remap_from = int(rf[1]) if rf else 0
                    remap_season = int(rf[0]) if rf else s
                    key = (s, e)
                    if key in ex_pairs:
                        continue
                    if remap_from and (remap_season, remap_from) not in _remap_seen:
                        _remap_seen.add((remap_season, remap_from))
                        remapped.append({
                            "from": episodes._label((remap_season, remap_from)),
                            "to": episodes._label((s, e)),
                        })
                    cur = best.get(key)
                    _better = (cur is None
                               or (sp_score, int(f["size_bytes"] or 0))
                               > (float(cur.get("score") or 0), int(cur.get("size") or 0)))
                    if _better:
                        best[key] = {"it": it, "file": f["name"],
                                     "size": int(f["size_bytes"] or 0),
                                     "score": sp_score}
            continue
        # 逐集磁力
        if not title:
            continue
        ext = ("." + title.rsplit(".", 1)[-1].lower()) if "." in title else ""
        if ext and ext not in magnet_search.VIDEO_EXTS:
            continue
        if ext in magnet_search.NONVIDEO_EXTS:
            continue
        try:
            ep = normalize._parse_episode(title)
        except Exception:
            ep = None
        if not ep:
            continue
        s_marker = normalize._season_or_none(title)
        rr = resolver.resolve(s_marker, ep, season_known=s_marker is not None)
        if rr.get("skipped"):
            continue
        s = int(rr.get("season") or 0)
        ep = int(rr.get("episode") or 0)
        if season_no > 0 and s != season_no:
            continue
        rf = rr.get("remapped_from")
        remap_from = int(rf[1]) if rf else 0
        remap_season = int(rf[0]) if rf else s
        key = (s, ep)
        if key in ex_pairs:
            continue
        if remap_from and (remap_season, remap_from) not in _remap_seen:
            _remap_seen.add((remap_season, remap_from))
            remapped.append({
                "from": episodes._label((remap_season, remap_from)),
                "to": episodes._label((s, ep)),
            })
        cur = best.get(key)
        _rank_new = (sp_score, int(it.get("seeders") or 0), int(it.get("size_bytes") or 0))
        _rank_old = ((float(cur.get("score") or 0),
                      int((cur.get("it") or {}).get("seeders") or 0),
                      int(cur.get("size") or 0)) if cur else None)
        if cur is None or _rank_new > _rank_old:
            best[key] = {"it": it, "file": None,
                         "size": int(it.get("size_bytes") or 0),
                         "score": sp_score}

    if not best:
        log.warn("sub_magnet.plan", "no_best items=%d existing=%d led_skip=%d %s" % (
            len(items), len(ex_pairs), led_skipped, sub.get("name") or ""))
        if led_skipped:
            # 有磁力被台账拦下：说明上一轮已提交、正在下载/等待落库。
            # 不能返回 None（会被上层当"无磁力源"记失败），改为"已提交，等待落库"。
            return _pending_plan(sub, apply, led_skipped, moved_wait=led_moved)
        return None

    groups = {}
    for (s, e) in sorted(best):
        c = best[(s, e)]
        it = c["it"]
        mag = str(it.get("magnet") or "")
        g = groups.get(mag)
        if g is None:
            g = {"title": it.get("title") or "", "magnet": mag,
                 "info_hash": it.get("info_hash") or "",
                 "size_bytes": int(it.get("size_bytes") or 0),
                 "size_text": it.get("size_text") or "",
                 "seeders": int(it.get("seeders") or 0),
                 "source": it.get("source") or "",
                 "season": int(s), "episode": int(e),
                 "episodes": [], "files": [], "pack": False}
            groups[mag] = g
        label = episodes._label((s, e))
        if label not in g["episodes"]:
            g["episodes"].append(label)
        if c["file"]:
            g["pack"] = True
            g["files"].append({"src": c["file"], "label": label,
                               "season": int(s), "episode": int(e),
                               "size_bytes": int(c["size"] or 0),
                               "dst": _target_name(sub, show_dir, s, e, c["file"])})
        if not g["pack"]:
            g["season"], g["episode"] = int(s), int(e)

    magnets = list(groups.values())
    covered = sorted({lb for g in magnets for lb in g["episodes"]},
                     key=_label_sort_key)
    existing_labels = sorted(episodes._label(p) for p in ex_pairs)
    _src_names = []
    for _g in magnets:
        _s = str(_g.get("source") or "").strip()
        if _s == "jiaofu":
            _s = "教父"
        if _s and _s not in _src_names:
            _src_names.append(_s)
    _src_txt = "/".join(_src_names) or "教父"
    return {
        "ok": True,
        "dry": not apply,
        "target_name": normalize.subscription_show_name(sub, sub.get("name")) or sub.get("name"),
        "show_dir": show_dir,
        "missing": covered,
        "covered": covered,
        "missing_count": len(covered),
        "still_missing": [],
        "existing": existing_labels,
        "existing_count": len(existing_labels),
        "magnet": magnets,
        "shares": [],
        "shares_count": 0,
        "ranking": sp_rows,
        "via": "magnet",
        "ledger_skipped": led_skipped,
        "remapped": sorted(remapped, key=lambda x: (
            _label_sort_key(x.get("to")), _label_sort_key(x.get("from")))),
        "msg": "磁力源 · %s · 可补 %d 集" % (_src_txt, len(covered)),
    }


def apply_for_sub(sub, job_id=None, cancel=None):
    """按规划创建子任务并下载（真实下载由 magnet_download 负责）。

    cancel：可选取消回调（transfer.is_cancelled 包装）。订阅停止后 qB 轮询
    据此删除种子并退出，不再出现「已停止却仍新起一次下载」。
    单条磁力失败（死链/无元数据/内容不匹配等非环境错误）时，标记台账并重新
    规划，自动换下一条候选重试；环境类失败仍中断本批后续磁力。
    """
    plan = plan_for_sub(sub, apply=True)
    if not plan:
        return None
    if plan.get("pending_ledger"):
        # 上一轮已提交、正在下载/等待落库：本轮不重复投递，交给上层置 pending 短退避。
        return {"ok": False, "pending_magnet": True, "dry": False,
                "target_name": normalize.subscription_show_name(sub, sub.get("name")) or sub.get("name"),
                "show_dir": plan.get("show_dir") or "",
                "moved": [], "moved_count": 0,
                "skipped_count": int(plan.get("ledger_skipped") or 0),
                "missing_count": 0, "still_missing": [], "existing_count": 0,
                "errors": [], "magnet": [], "via": "magnet",
                "msg": plan.get("msg") or "磁力已提交过，等待下载落库"}
    try:
        limit = max(0, int(sub.get("max_episodes_per_run") or 0))
    except Exception:
        limit = 0
    show_dir = plan.get("show_dir") or normalize.subscription_show_name(sub, sub.get("name")) or str(sub.get("name") or "")
    moved = []
    moved_labels = []
    errors = []
    skipped = 0
    stopped = False
    infra_err = 0
    infra_msg = ""
    sid = int(sub.get("id") or 0)
    attempted_hashes = set()
    attempted_magnets = []
    all_covered = []
    covered_seen = set()
    existing_count = int(plan.get("existing_count") or 0)
    missing_count = int(plan.get("missing_count") or 0)

    def _add_covered(pl):
        for lb in (pl.get("covered") or []):
            if lb not in covered_seen:
                covered_seen.add(lb)
                all_covered.append(lb)

    _add_covered(plan)
    retry_rounds = _dead_retry_rounds()
    round_no = 0
    while True:
        round_no += 1
        magnets = list(plan.get("magnet") or [])
        if limit:
            # 逐集磁力按集截断；整季包整体保留（截断会让包内缺集）。
            singles = [m for m in magnets if not m.get("pack")]
            packs = [m for m in magnets if m.get("pack")]
            keep = []
            for m in singles:
                if len(keep) >= limit:
                    break
                keep.append(m)
            magnets = keep + packs
        round_had_error = False
        for m in magnets:
            if cancel and cancel():
                stopped = True
                break
            labels = list(m.get("episodes") or [])
            title = m.get("title") or m.get("magnet") or (labels[0] if labels else "")
            attempted_magnets.append(m)
            _h = str(m.get("info_hash") or "").strip().lower()
            if _h:
                attempted_hashes.add(_h)
            try:
                child = db.add_job("magnet", title, "queued", "订阅磁力补集", sid=sid)
            except Exception as e:
                errors.append({"title": title, "error": "创建任务失败：%s" % e,
                               "_labels": labels})
                round_had_error = True
                continue
            _se = int(m.get("season") or 0)
            _ep = int(m.get("episode") or 0)
            if _h:
                try:
                    db.magnet_mark(sid, _h, title, "submitted", _se, _ep, job_id=child)
                except Exception as e:
                    log.warn("sub_magnet.ledger", e, title)
            name_map = [{"src": f.get("src"), "dst": f.get("dst"), "label": f.get("label")}
                        for f in (m.get("files") or [])]
            try:
                r = magnet_download.run_job(
                    child, m.get("magnet"), title, sub.get("category"),
                    cancel=cancel, show_dir=show_dir, season=int(m.get("season") or 0),
                    episode=int(m.get("episode") or 0),
                    name_map=name_map or None, pack=bool(m.get("pack")))
            except Exception as e:
                log.err("sub_magnet.run", e, title)
                r = {"ok": False, "error": str(e)}
            try:
                if _h:
                    if r and r.get("ok"):
                        source_pick.record_magnet(_h, m.get("source") or "未知", True)
                    elif not (r and (r.get("infra") or r.get("skipped") or r.get("stopped"))):
                        source_pick.record_magnet(
                            _h, m.get("source") or "未知", False,
                            str((r or {}).get("error") or "磁力下载失败"))
            except Exception:
                pass
            if r and r.get("stopped"):
                try:
                    db.update_job(child, "skipped", "已取消")
                except Exception:
                    pass
                if _h:
                    try:
                        # 用户停止时 qbt_local/xunlei_local 已删除种子与临时文件，
                        # 本次提交不会落库；台账显式记 cancelled，让 magnet_seen
                        # 立即放行，避免 submitted 的 24h 冷却把订阅卡住。
                        db.magnet_mark(sid, _h, title, "cancelled", _se, _ep, job_id=child)
                    except Exception:
                        pass
                stopped = True
                break
            if r and r.get("ok"):
                done = [x for x in (r.get("labels") or []) if x]
                # moved 记「集标签」而非磁力标题：整季包一个 magnet 覆盖多集，
                # 上层 _run_pan 用 len(moved) 当「新增 N 集」，记标题会把 12 集报成 1 集。
                moved.extend(done or labels)
                moved_labels.extend(done or labels)
                if _h:
                    try:
                        # 只记「已移入转移目录」，不记 ok：此刻文件还没经 CD2 上传到
                        # 123，若上传失败，ok 的 720h 冷却会让该磁力 30 天内不再重试。
                        # moved 用短冷却（MAGNET_MOVED_TTL_H，默认 12h），入库后由
                        # ex_pairs 过滤，不再重复下载。
                        db.magnet_mark(sid, _h, title, "moved", _se, _ep, job_id=child)
                    except Exception:
                        pass
                # 子任务必须落终态：qbt_local 正常会写，但异常路径下补充一次，
                # 避免任务中心常驻「运行中」、runtime 的 magnet 活动数一直虚高。
                try:
                    db.update_job(child, "done",
                                  str((r or {}).get("msg") or "磁力下载完成"),
                                  (r or {}).get("detail"))
                except Exception:
                    pass
            elif r and r.get("infra"):
                # 环境类失败（本机 qB 连接/路径/磁盘/权限）：不算订阅失败次数。
                # 记台账 infra（短冷却 1h 即可重试），并中断本批后续磁力——
                # 同一环境对后续磁力必然同样失败，继续投递只是徒增任务行。
                infra_err += 1
                infra_msg = str((r or {}).get("error") or "本机下载环境故障")
                if _h:
                    try:
                        db.magnet_mark(sid, _h, title, "infra", _se, _ep, job_id=child)
                    except Exception:
                        pass
                try:
                    db.update_job(child, "fail", infra_msg)
                except Exception:
                    pass
                break
            elif r and r.get("skipped"):
                # 幂等跳过（本机 qBittorrent 已有同种子等）：不算失败，
                # 不推进 fail_count，只记 skipped，避免订阅进入永久退避。
                skipped += 1
                if _h:
                    try:
                        db.magnet_mark(sid, _h, title, "skipped", _se, _ep, job_id=child)
                    except Exception:
                        pass
                try:
                    db.update_job(child, "skipped", str((r or {}).get("error") or "已在下载队列，跳过"))
                except Exception:
                    pass
            else:
                err = (r or {}).get("error") or "磁力下载失败"
                errors.append({"title": title, "error": err, "_labels": labels})
                round_had_error = True
                if (r or {}).get("dead"):
                    log.warn("sub_magnet.dead", "hash=%s %s" % (_h, title))
                if _h:
                    try:
                        db.magnet_mark(sid, _h, title, "fail", _se, _ep, job_id=child)
                    except Exception:
                        pass
                try:
                    db.update_job(child, "fail", str(err))
                except Exception:
                    pass

        if stopped or infra_err:
            break
        if cancel and cancel():
            stopped = True
            break
        if round_no > retry_rounds or not round_had_error:
            break
        still_missing_now = [x for x in all_covered if x not in moved_labels]
        if not still_missing_now:
            break
        failed_labels = set()
        for e in errors:
            for lb in (e.get("_labels") or []):
                if lb not in moved_labels:
                    failed_labels.add(lb)
        if not failed_labels:
            break
        log.warn("sub_magnet.retry", "round=%d failed=%s" % (
            round_no, ",".join(sorted(failed_labels)[:12])))
        try:
            plan2 = plan_for_sub(
                sub, apply=True, exclude_hashes=set(attempted_hashes),
                exclude_labels=set(moved_labels))
        except TypeError:
            # 兼容单测或旧调用方把 plan_for_sub 替换成两参函数。
            try:
                plan2 = plan_for_sub(sub, apply=True)
            except Exception as e:
                log.warn("sub_magnet.replan", e, str(sub.get("name") or ""))
                plan2 = None
        except Exception as e:
            log.warn("sub_magnet.replan", e, str(sub.get("name") or ""))
            plan2 = None
        if not plan2 or plan2.get("pending_ledger"):
            break
        retry_m = []
        for m in (plan2.get("magnet") or []):
            mh = str(m.get("info_hash") or "").strip().lower()
            if mh and mh in attempted_hashes:
                continue
            meps = [str(x) for x in (m.get("episodes") or [])]
            if meps and not any(lb in failed_labels for lb in meps):
                continue
            retry_m.append(m)
        if not retry_m:
            break
        plan = dict(plan2, magnet=retry_m)
        _add_covered(plan)

    covered = list(all_covered)
    still_missing = [x for x in covered if x not in moved_labels]
    final_errors = []
    for e in errors:
        lbs = list(e.get("_labels") or [])
        if lbs and not any(lb in still_missing for lb in lbs):
            continue
        final_errors.append({k: v for k, v in e.items() if k != "_labels"})
    # 部分成功不再算整轮失败：有成功集即 ok=True，混合结果由 partial 表达；
    # 否则一条磁力失败会让已下载的集也推「转存失败」并 fail_count++。
    ok = bool(moved_labels)
    # 全部命中幂等跳过（已在下载队列 / 冷却窗口内）：不算失败，交由上层置 pending。
    _pending = (not moved_labels) and (not final_errors) and skipped > 0 and not stopped
    if moved_labels:
        msg = "磁力补集：已下载 %d 集，等待 CD2 上传 123 入库" % len(moved_labels)
    elif _pending:
        msg = "磁力补集：本轮未新增下载"
    elif stopped:
        msg = "磁力补集：已停止"
    else:
        msg = "磁力补集：未下载任何集"
    if skipped:
        msg += "，已在队列跳过 %d 条" % skipped
    if final_errors:
        msg += "，失败 %d 条" % len(final_errors)
    if infra_err:
        msg += "，环境故障跳过 %d 条" % infra_err
    if stopped:
        msg += "（已停止）"
    return {
        "ok": ok,
        "stopped": stopped,
        "pending_magnet": _pending,
        "infra_error": bool(infra_err),
        "infra_msg": infra_msg,
        "partial": bool(moved_labels) and bool(final_errors),
        "dry": False,
        "target_name": normalize.subscription_show_name(sub, sub.get("name")) or sub.get("name"),
        "show_dir": show_dir,
        "moved": moved,
        "moved_count": len(moved_labels),
        "skipped_count": skipped,
        "missing_count": missing_count,
        "still_missing": still_missing,
        "existing_count": existing_count,
        "errors": final_errors,
        "magnet": attempted_magnets,
        "via": "magnet",
        "msg": msg,
    }
