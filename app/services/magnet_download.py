"""磁力下载编排：本机 qBittorrent（services.qbt_local）为主后端，NAS 本机迅雷
（services.xunlei_local）为死磁力兜底。

- `QBT_LOCAL_ENABLED=0`：直接落失败并给出可读错误，不建任务、不回退任何链路。
- 预演（dry_run）：只算命名/目录计划并落 done，不连接 qB。
- 真实下载交给 `qbt_local.run_job`：下载到临时目录 → 停种 → 移入转移专用目录
  （由 CD2 监视并上传 123）。结果原样上抛；环境类失败带 infra=True，供订阅侧做短冷却。
- 死磁力兜底：`qbt_local.run_job` 判定死链（dead=True，如 qbt_meta_timeout）且
  `XUNLEI_LOCAL_ENABLED=1` 时，改由 `xunlei_local.run_job` 尝试下载；成功后同样移入
  转移专用目录。只调用 NAS 本机迅雷容器，不经迅雷云盘。
"""
import os
import re
import time

from core import db, log
from services import qbt_local, xunlei_local

DISABLED_MSG = "磁力下载链路未启用（QBT_LOCAL_ENABLED=0）；请先在设置中启用本机 qBittorrent"

# 环境类失败判定：qB 连接/鉴权、路径映射、磁盘/权限问题不应计入订阅内容失败，
# 否则一次 NAS 故障会让每条订阅 fail_count++ 并指数退避。qbt_local 已为已知失败
# 标 infra，这里再兜底识别它没覆盖到的错误文本。
_INFRA_RE = re.compile(
    r"no\s+space\s+left|disk\s+full|quota\s+exceeded|read-only\s+file\s+system|"
    r"permission\s+denied|connection\s+refused|connection\s+timed\s+out|"
    r"network\s+is\s+unreachable|name\s+or\s+service\s+not\s+known|getaddrinfo\s+failed|"
    r"no\s+such\s+file\s+or\s+directory|HTTP\s+40[13]|"
    r"磁盘|空间不足|只读|权限不足|连接失败|连接超时|无法连接|拒绝连接|"
    r"登录失败|鉴权失败|网络不可达|未配置|找不到|文件不存在", re.I)


def _infra_error(err):
    try:
        return bool(err) and bool(_INFRA_RE.search(str(err)))
    except Exception:
        return False

_GROUP_RE = re.compile(r"^\s*[\[【][^\]】]{1,40}[\]】]\s*")
_EP_CUT_RE = re.compile(r"(?i)(?:\bS\d{1,2}E\d{1,4}\b|第\s*\d{1,4}\s*[集话話回]|\s-\s*\d{1,4}(?:v\d)?\b)")
_QUAL_CUT_RE = re.compile(r"(?i)(?:[\[\(【]\s*(?:2160p|1080p|720p|480p|4k|8k)"
                          r"|(?<![a-z0-9])(?:2160p|1080p|720p|480p|4k|8k))")


def _update(jid, status, message, detail):
    try:
        db.update_job(jid, status, str(message)[:480], detail)
    except Exception:
        pass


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


def _magnet_plan(name, category):
    """由磁力名称推导 show/year/season/episode/quality/ext/target_name。

    解析不出集号时 target_name 留空 → 保留原文件名（不做 SxxExx 重命名）。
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
            "target_name": target, "title": title, "category": category}


def _override_plan(plan, show_dir=None, season=None, episode=None):
    """订阅磁力兜底：强制落到订阅既有剧目录与季号。

    磁力标题里的剧名/年份常常与库内目录不一致（「大理寺日志3」vs「大理寺日志 (2020)」），
    订阅侧已定位好真实目录时，用它覆盖 plan 的 show/year/season，避免建出平行目录。
    show_dir 同时保留原文：123 上若已有全角括号目录，转移目录必须同名，不能重拼成
    半角另建一份。
    """
    p = dict(plan or {})
    if show_dir:
        p["show_dir"] = str(show_dir).strip()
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


def _recompute_target(plan):
    """show_dir 覆盖 show/year/season/episode 后重算 target_name。

    target_name 在 _magnet_plan 里按磁力标题的剧名生成；若只覆盖 show/year
    不重算，单文件重命名仍会带磁力标题的旧剧名（与库内目录不一致）。
    """
    p = dict(plan or {})
    if not p.get("target_name"):
        return p
    try:
        from services import normalize as _nz
        p["target_name"] = _nz._std_name(
            str(p.get("show") or ""), int(p.get("season") or 1),
            int(p.get("episode") or 0), str(p.get("title") or ""),
            str(p.get("quality") or ""), str(p.get("ext") or "mkv"),
            year=str(p.get("year") or ""))
    except Exception:
        pass
    return p


def run_job(job_id, url, name, category, dry_run=False, cancel=None,
            show_dir=None, season=None, episode=None, name_map=None, pack=False):
    """后台任务入口。返回 {ok,msg/error,detail,...}，并把任务终态写入 job 行。

    show_dir/season/episode/name_map/pack 仅由订阅磁力兜底（services.sub_magnet）传入：
    - show_dir：123 上已存在的剧目录名（含年份），覆盖按磁力标题推导的剧名；
    - name_map：整季包内「种子文件名 → 规范化目标名」映射，逐个重命名后移入转移目录；
    - pack：整季包模式（一个 magnet 含多集）。
    """
    jid = int(job_id)
    detail = {"phase": "qbt_local", "url": url, "name": name, "category": category,
              "started": time.time(), "pack": bool(pack), "name_map_n": len(name_map or [])}
    _update(jid, "running", "本机 qBittorrent 任务开始", dict(detail))

    if not qbt_local.enabled():
        d = dict(detail, phase="qbt_disabled", infra=True)
        _update(jid, "fail", DISABLED_MSG, d)
        return {"ok": False, "error": DISABLED_MSG, "infra": True, "detail": d}

    plan = _recompute_target(
        _override_plan(_magnet_plan(name, category), show_dir, season, episode))
    if pack:
        plan["target_name"] = ""

    # 预演：只出命名/目录计划，不连接 qB、不下载。
    if dry_run:
        msg = "本机 qBittorrent 预演完成"
        d = dict(detail, phase="qbt_dry_run", plan=plan, name_map=list(name_map or []))
        _update(jid, "done", msg, d)
        return {"ok": True, "dry_run": True, "mode": "qbt_local", "msg": msg, "detail": d}

    r = dict(qbt_local.run_job(jid, url, name, category, plan=plan, name_map=name_map,
                               pack=bool(pack), cancel=cancel) or {})
    r["mode"] = "qbt_local"
    # 死磁力兜底：qB 判定死链（通常为 metaDL 超时）后，若迅雷兜底启用则改由 NAS 本机迅雷尝试。
    if (not r.get("ok") and not r.get("stopped") and not r.get("skipped")
            and r.get("dead") and not r.get("infra") and xunlei_local.enabled()):
        qb_err = str(r.get("error") or "qBittorrent 未获取到磁力元数据")
        qb_det = r.get("detail") if isinstance(r.get("detail"), dict) else {}
        qb_phase = str(qb_det.get("phase") or "")
        _update(jid, "running", "本机 qBittorrent 未获取到元数据，改用 NAS 迅雷兜底",
                dict(detail, phase="xunlei_fallback", qbt_phase=qb_phase, qbt_error=qb_err))
        try:
            xr = dict(xunlei_local.run_job(
                jid, url, name, category, plan=plan, name_map=name_map,
                pack=bool(pack), cancel=cancel) or {})
        except Exception as e:
            log.err("magnet_download.xunlei_fallback", e, "job=%s" % jid)
            xr = {"ok": False, "infra": False, "error": str(e),
                  "detail": {"phase": "xunlei_failed"}}
        xr["mode"] = "xunlei_local"
        xr["via"] = "xunlei_fallback"
        xdet = xr.get("detail") if isinstance(xr.get("detail"), dict) else {}
        xdet = dict(xdet, qbt_phase=qb_phase, qbt_error=qb_err)
        if xr.get("ok") or xr.get("stopped") or xr.get("skipped"):
            xr["detail"] = xdet
            r = xr
        else:
            xerr = str(xr.get("error") or "NAS 迅雷兜底失败")
            if xr.get("quota"):
                msg = "NAS 迅雷兜底额度受限：%s（qBittorrent：%s）" % (xerr, qb_err)
            else:
                msg = "%s；NAS 迅雷兜底失败：%s" % (qb_err, xerr)
            xr["error"] = msg
            xr["dead"] = True
            # 兜底失败不按「环境故障」中断订阅本批后续候选：qB 仍是主后端，其它候选可能存活。
            xr["infra"] = False
            xdet["phase"] = str(xdet.get("phase") or "xunlei_failed")
            xdet["dead"] = True
            xr["detail"] = xdet
            r = xr
    if r.get("ok"):
        status, msg = "done", (r.get("msg") or "完成")
    elif r.get("stopped"):
        status, msg = "stopped", (r.get("msg") or "已停止")
    elif r.get("skipped"):
        status, msg = "skipped", (r.get("error") or "已在下载队列，跳过")
    else:
        status, msg = "fail", (r.get("error") or "本机 qBittorrent 下载失败")
        if (not r.get("infra") and r.get("via") != "xunlei_fallback"
                and _infra_error(msg)):
            r["infra"] = True
    det = r.get("detail") or dict(detail, phase="qbt_done" if r.get("ok") else "qbt_failed")
    if r.get("infra") and isinstance(det, dict) and not det.get("infra"):
        det = dict(det, infra=True)
    r["detail"] = det
    _update(jid, status, msg, det)
    return r
