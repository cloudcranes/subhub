"""磁力下载编排：默认 VPS qBittorrent（下载 + 直传 123）。

链路（Phase8 门控后的实际行为）：
1. `qbt_vps.run_job`：VPS qBittorrent 下载 magnet → VPS 直传 123 云盘 → 移动入库。
   全程不占家庭宽带上下行（实测下载 10–35 MiB/s，上传 14–27 MiB/s）。
   R2：QBT_VPS_ENABLED 默认 0（关闭），且 SSH 主机/用户/私钥/worker 必须显式配置，
   缺失时给出清晰错误（含缺失键名），不会连到别的主机。
2. qbt 失败后**不再默认回退** CD2 离线：仅当显式 `CD2_OFFLINE_ENABLED=1`
   才允许回退 `cd2_offline.run_job`（CD2 离线到迅雷云盘 → 复制到 123）；
   否则直接落失败并给出可读原因（CD2_OFFLINE_DISABLED_MSG）。
3. 本机迅雷链路默认关闭，仅在显式开启 `XUNLEI_LOCAL_DOWNLOAD_ENABLED=1` 时使用。
"""
import os
import re
import time

from core import config, db
from services import aria2_vps, cd2_offline, common, qbt_vps, xunlei_local


def _on(key, default="1"):
    # A-31：收敛到 services.common.on。
    return common.on(key, default)


def _num(key, default):
    # A-31：收敛到 services.common.num。
    return common.num(key, default)


# Phase8：迅雷云盘链路（CD2 离线到迅雷云盘 → 复制 123）默认停用。
CD2_OFFLINE_DISABLED_MSG = "迅雷云盘 CD2 离线路径已停用（CD2_OFFLINE_ENABLED=0）"


def cd2_offline_enabled():
    """CD2 离线路径开关；默认 0（停用），仅显式 CD2_OFFLINE_ENABLED=1 才允许回退。"""
    return _on("CD2_OFFLINE_ENABLED", "0")


# v2.27.0：aria2 链路的 123 登录态与命名计划。
def _aria2_token():
    """取 NAS 侧 123 登录态（token 只经 stdin 下发，不进 argv）。"""
    from integrations import pan123 as _p123
    tok = _p123.login()
    exp = float((_p123._TOKEN or {}).get("exp") or 0)
    if not tok:
        raise RuntimeError("123 登录态为空")
    return tok, exp


_GROUP_RE = re.compile(r"^\s*[\[【][^\]】]{1,40}[\]】]\s*")
_EP_CUT_RE = re.compile(r"(?i)(?:\bS\d{1,2}E\d{1,4}\b|第\s*\d{1,4}\s*[集话話回]|\s-\s*\d{1,4}(?:v\d)?\b)")
_QUAL_CUT_RE = re.compile(r"(?i)(?:[\[\(【]\s*(?:2160p|1080p|720p|480p|4k|8k)"
                          r"|(?<![a-z0-9])(?:2160p|1080p|720p|480p|4k|8k))")


def _show_name(raw):
    """从磁力文件名提取剧名：去组名/集号/清晰度，避免整串当剧名导致重复。"""
    stem = os.path.splitext(str(raw or ""))[0]
    s = _GROUP_RE.sub("", stem)
    m = _EP_CUT_RE.search(s)
    if m:
        s = s[:m.start()]
    m = _QUAL_CUT_RE.search(s)
    if m:
        s = s[:m.start()]
    s = re.sub(r"[\s\-_.]+$", "", s).strip()
    s = re.sub(r"\s+", " ", s)
    return s or stem or str(raw or "")


def _aria2_plan(name, category):
    """由磁力名称推导 show/year/season/episode/quality/ext/target_name。

    解析不出集号时 target_name 留空 → worker 保留原文件名（不做 SxxExx 重命名）。
    """
    from services import normalize as _nz
    raw = str(name or "").strip()
    ext = os.path.splitext(raw)[1].lstrip(".").lower() or "mkv"
    year = _nz._year_of(raw) or ""
    # D2-P2-12：严格季解析（保留 Season 0），不再用 `or 1` 把特别篇吞成 S01。
    _sn = _nz._season_or_none(raw)
    season = _sn if _sn is not None else 1
    ep = _nz._parse_episode(raw)
    quality = _nz._infer_quality(raw) or ""
    show = _show_name(raw)
    title = _nz._ep_title(raw) or ""
    # 解析不出集号时 _ep_title 会回退整串 → 与 show 重复，置空避免 target 里出现两遍剧名。
    _stem = os.path.splitext(raw)[0]
    if title and (title == show or title == _stem or title.startswith(show)
                  or (show and show in title and (title.startswith(("[", "【"))
                                                 or len(title) > len(show) + 10))):
        title = ""
    target = ""
    if ep:
        try:
            target = _nz._std_name(show, season, ep, title, quality, ext, year=year)
        except Exception:
            target = ""
    return {"show": show, "year": year, "season": int(season or 1),
            "episode": int(ep or 0), "quality": quality, "ext": ext,
            "target_name": target, "category": category}


def _fail_aria2(jid, detail, msg, extra=None):
    """aria2 失败落终态；不回退 CD2（fallback=False）。

    环境类失败（磁盘满/权限/网络）带 infra=True 向上传递：上层不计订阅
    fail_count，只做短冷却，避免一次磁盘满把所有订阅退避到 12 小时。
    """
    d = dict(detail or {})
    _infra = bool((extra or {}).get("infra"))
    d.update({"phase": "aria2_infra" if _infra else "aria2_failed",
              "aria2": extra or {}})
    try:
        db.update_job(jid, "fail", msg, d)
    except Exception:
        pass
    return {"ok": False, "infra": _infra, "error": msg, "detail": d, "fallback": False}


def _fail_cd2_disabled(jid, detail, prefix):
    """CD2 离线停用时统一落失败终态并返回可读错误（不触发任何迅雷云盘调用）。"""
    d = dict(detail or {})
    d.update({"phase": "cd2_disabled", "cd2_offline_enabled": False})
    try:
        db.update_job(jid, "fail", "%s；%s" % (prefix, CD2_OFFLINE_DISABLED_MSG), d)
    except Exception:
        pass
    return {"ok": False,
            "error": "%s；%s" % (prefix, CD2_OFFLINE_DISABLED_MSG),
            "detail": d}


def _override_plan(plan, show_dir=None, season=None, episode=None):
    """订阅磁力兜底：强制落到订阅既有剧目录与季号。

    磁力标题里的剧名/年份常常与库内目录不一致（「大理寺日志3」vs「大理寺日志 (2020)」），
    订阅侧已定位好真实目录时，用它覆盖 plan 的 show/year/season，避免建出平行目录。
    """
    p = dict(plan or {})
    if show_dir:
        m = re.match(r"^(.*?)\s*[（(]\s*(\d{4})\s*[)）]\s*$", str(show_dir).strip())
        if m:
            p["show"] = m.group(1).strip() or p.get("show") or ""
            p["year"] = m.group(2)
        else:
            p["show"] = str(show_dir).strip()
            p["year"] = ""
    if season is not None and int(season or 0) > 0:
        p["season"] = int(season)
    if episode is not None and int(episode or 0) > 0:
        p["episode"] = int(episode)
    return p


def run_job(job_id, url, name, category, dry_run=False, cancel=None,
            show_dir=None, season=None, episode=None, name_map=None, pack=False):
    """后台任务入口。返回 {ok,msg/error,detail}，由 API 层落任务终态。

    show_dir/season/episode/name_map/pack 仅由订阅磁力兜底（services.sub_magnet）传入：
    - show_dir：123 上已存在的剧目录名（含年份），覆盖按磁力标题推导的剧名；
    - name_map：整季包内「种子文件名 → 规范化目标名」映射，worker 逐个重命名上传；
    - pack：整季包模式（一个 magnet 含多集）。
    """
    jid = int(job_id)
    min_mbps = _num("XUNLEI_LOCAL_MIN_MBPS", 2)
    slow_after = _num("XUNLEI_LOCAL_SLOW_SEC", 300)
    expect_sec = _num("XUNLEI_LOCAL_EXPECT_SEC", 1800)
    detail = {"phase": "nas_xunlei", "url": url, "name": name, "category": category,
              "started": time.time(), "min_mbps": min_mbps,
              "slow_after": slow_after, "expect_sec": expect_sec}
    try:
        db.update_job(jid, "running", "NAS迅雷下载中", detail)
    except Exception:
        pass

    # v2.27.0：aria2 优先（ARIA2_VPS_ENABLED=1）。失败不回退 CD2。
    if not _on("XUNLEI_LOCAL_DOWNLOAD_ENABLED", "0") and aria2_vps.enabled():
        detail.update({"phase": "aria2_vps"})
        try:
            db.set_job_remote(jid, remote_id="aria2:job_%d" % jid)
        except Exception:
            pass
        try:
            db.update_job(jid, "running", "VPS aria2 下载中", detail)
        except Exception:
            pass
        plan = _override_plan(_aria2_plan(name, category), show_dir, season, episode)
        if pack:
            plan["target_name"] = ""
        detail.update({"pack": bool(pack), "name_map_n": len(name_map or [])})
        # 预演：只出命名/目录计划，不取 token、不调 aria2、不下载。
        if dry_run:
            detail.update({"phase": "aria2_dry_run", "plan": plan, "name_map": name_map or []})
            try:
                db.update_job(jid, "done", "VPS aria2 预演完成", detail)
            except Exception:
                pass
            return {"ok": True, "dry_run": True, "mode": "aria2_vps", "detail": detail}
        try:
            _tok, _exp = _aria2_token()
        except Exception as e:
            return _fail_aria2(jid, detail, "获取 123 登录态失败：%s" % e)
        ra = aria2_vps.run_job(jid, url, "magnet", category, plan["show"], plan["year"],
                               plan["season"], plan["episode"], plan["quality"],
                               plan["ext"], plan["target_name"], _tok, _exp,
                               cancel=cancel, name_map=name_map, pack=bool(pack))
        if ra.get("ok") or ra.get("stopped") or ra.get("skipped"):
            # skipped：同 info_hash 已在 aria2 队列（幂等命中），不是失败。
            # 保留 skipped 标记向上传递，由 sub_magnet 记台账、_run_pan 置 pending。
            if ra.get("skipped"):
                detail.update({"skipped": True, "reason": ra.get("error") or ""})
                try:
                    db.update_job(jid, "skipped", str(ra.get("error") or "已在下载队列，跳过"), detail)
                except Exception:
                    pass
                ra.setdefault("detail", detail)
            return ra
        return _fail_aria2(jid, detail, ra.get("error") or "VPS aria2 下载失败", ra)

    # 默认链路：VPS qBittorrent 下载 + 直传 123，不占家庭宽带。
    if not _on("XUNLEI_LOCAL_DOWNLOAD_ENABLED", "0") and qbt_vps.enabled():
        detail.update({"phase": "qbt_vps"})
        # D-07：记录远端标识，进程重启后 cleanup 可把该 job 标 orphaned（远端可能仍在跑），
        # 而不是误报 interrupted。
        try:
            db.set_job_remote(jid, remote_id="qbt:job_%d" % jid)
        except Exception:
            pass
        try:
            db.update_job(jid, "running", "VPS qBittorrent 下载中", detail)
        except Exception:
            pass
        rq = qbt_vps.run_job(jid, url, name, category, dry_run=dry_run, cancel=cancel)
        if rq.get("ok") or rq.get("stopped") or not rq.get("fallback"):
            return rq
        # Phase8：迅雷云盘链路默认停用 —— qbt 失败直接落失败，不再回退 CD2 离线。
        if not cd2_offline_enabled():
            detail.update({"fallback_from": "qbt_vps",
                           "fallback_error": str(rq.get("error") or "")[:480]})
            return _fail_cd2_disabled(jid, detail, "VPS qBittorrent 失败")
        detail.update({"phase": "cd2_fallback", "fallback_from": "qbt_vps",
                       "fallback_error": str(rq.get("error") or "")[:480],
                       "fallback_started": time.time()})
        try:
            db.set_job_remote(jid, remote_id="cd2:job_%d" % jid)
        except Exception:
            pass
        try:
            db.update_job(jid, "running", "VPS qBittorrent 失败，切换 CD2 离线", detail)
        except Exception:
            pass
        r2 = cd2_offline.run_job(jid, url, name, category, dry_run=dry_run, cancel=cancel)
        if r2.get("ok"):
            r2 = dict(r2)
            r2.update({"fallback_from": "qbt_vps",
                       "qbt_error": str(rq.get("error") or "")[:480]})
            return r2
        return {"ok": False, "error": "VPS qBittorrent 与 CD2 离线均失败：%s；%s" % (
                    rq.get("error") or "VPS qBittorrent 失败", r2.get("error") or "CD2 离线失败"),
                "detail": {"fallback_from": "qbt_vps",
                           "qbt_error": rq.get("error") or "",
                           "cd2_error": r2.get("error") or ""}}

    if not _on("XUNLEI_LOCAL_DOWNLOAD_ENABLED", "0"):
        # Phase8：qbt 未启用且 CD2 离线停用 → 直接可读错误，绝不调用 xunlei_local.run_job。
        if not cd2_offline_enabled():
            return _fail_cd2_disabled(
                jid, detail, "VPS qBittorrent 未启用（QBT_VPS_ENABLED=0）")
        detail.update({"phase": "cd2_offline"})
        try:
            db.update_job(jid, "running", "CD2 离线下载中", detail)
        except Exception:
            pass
        return cd2_offline.run_job(jid, url, name, category, dry_run=dry_run, cancel=cancel)

    r = xunlei_local.run_job(
        jid, url, name, category, dry_run=dry_run, cancel=cancel,
        fallback_on_slow=True, slow_after=slow_after, min_bps=min_mbps,
        expect_sec=expect_sec)
    if r.get("ok"):
        return r
    if not r.get("fallback"):
        return r

    reason = str(r.get("reason") or "local_failed")
    local_err = str(r.get("error") or "NAS迅雷下载失败")
    # Phase8：NAS 迅雷失败也不再回退迅雷云盘 CD2 离线（默认停用）。
    if not cd2_offline_enabled():
        detail = dict(detail)
        detail.update({"fallback_from": "nas_xunlei", "fallback_reason": reason,
                       "fallback_error": local_err[:480]})
        return _fail_cd2_disabled(jid, detail, "NAS迅雷下载失败（%s）" % local_err)
    detail = dict(detail)
    detail.update({"phase": "cd2_fallback", "fallback_from": "nas_xunlei",
                   "fallback_reason": reason, "fallback_error": local_err[:480],
                   "fallback_started": time.time()})
    try:
        db.update_job(jid, "running", "NAS迅雷不可用或过慢，切换 CD2 迅雷离线", detail)
    except Exception:
        pass

    r2 = cd2_offline.run_job(jid, url, name, category, dry_run=dry_run, cancel=cancel)
    if r2.get("ok"):
        r2 = dict(r2)
        r2.update({"fallback_from": "nas_xunlei", "fallback_reason": reason})
        return r2
    return {"ok": False,
            "error": "NAS迅雷与CD2离线均失败：%s；%s" % (
                local_err, r2.get("error") or "CD2离线失败"),
            "detail": {"fallback_from": "nas_xunlei", "fallback_reason": reason,
                       "local_error": local_err, "cd2_error": r2.get("error") or "",
                       "cd2_detail": r2.get("detail") or {}}}
