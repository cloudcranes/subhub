"""迅雷本机下载 API：本机迅雷 App（SVIP）任务提交、进度与导入 123。

M-04：任务提交改为有界线程池 + 按 URL/任务键去重 + 可取消（/api/xunlei/stop）。
M-01：名称留空时用 xunlei_local.guess_name 兜底，不再调用缺失函数导致 500。
M-02：/api/xunlei/import 仅允许导入 spool 目录内的真实路径（realpath 前缀校验）。
"""
import os
import threading
import concurrent.futures

from core import config, db
from services import xunlei_local, cd2_offline, xunlei_trash, magnet_download, aria2_vps

_POOL = None
_POOL_LOCK = threading.Lock()
# dedup_key -> {"job_id": int, "event": threading.Event}
_ACTIVE = {}
_ACTIVE_LOCK = threading.Lock()


def _workers():
    try:
        n = int(config.g("SUBHUB_XUNLEI_WORKERS", "2") or 2)
    except Exception:
        n = 2
    return max(1, min(8, n))


def _local_download_enabled():
    """NAS 迅雷下载到本地 → CD2 上传 123 的总开关；默认关闭。"""
    return str(config.g("XUNLEI_LOCAL_DOWNLOAD_ENABLED", "0") or "0").strip() == "1"


def _cd2_offline_enabled():
    """Phase8：迅雷云盘 CD2 离线路径开关；默认停用（CD2_OFFLINE_ENABLED=0）。"""
    return str(config.g("CD2_OFFLINE_ENABLED", "0") or "0").strip() == "1"


_CD2_DISABLED_MSG = "迅雷云盘 CD2 离线路径已停用（CD2_OFFLINE_ENABLED=0）"


def _pool():
    global _POOL
    with _POOL_LOCK:
        if _POOL is None:
            _POOL = concurrent.futures.ThreadPoolExecutor(
                max_workers=_workers(), thread_name_prefix="xunlei")
        return _POOL


def _json(h, code, obj):
    h._json(code, obj)
    return True


def _err(h, code, msg):
    return _json(h, code, {"ok": False, "error": msg})


def _ok(h, **kw):
    d = {"ok": True}
    d.update(kw)
    return _json(h, 200, d)


def _launch(kind, target, dedup_key, runner):
    """提交一个有界后台任务。

    - dedup_key 非空且已有同名任务在跑：直接复用其 job_id（返回 reused=True）。
    - runner(jid, event) 返回 payload dict（ok/msg/error/detail）。
    - event 为取消令牌，runner 内可轮询 event.is_set()。
    """
    dedup_key = str(dedup_key or "").strip()
    if dedup_key:
        with _ACTIVE_LOCK:
            cur = _ACTIVE.get(dedup_key)
            if cur:
                return cur["job_id"], True
    jid = db.add_job(kind, str(target or "")[:200], "pending", "任务已提交，等待执行",
                     owner=db.current_owner())
    reg_key = dedup_key or ("job:%d" % jid)
    ev = threading.Event()
    with _ACTIVE_LOCK:
        if dedup_key and dedup_key in _ACTIVE:  # 双检，避免竞态重复登记
            # A-07/D-02：竞态下另一线程已登记同名任务，本线程刚建的 pending job 成为孤儿，
            # 必须删除，避免重复提交留下永久 pending 记录。
            try:
                db.delete_jobs([jid])
            except Exception:
                pass
            return _ACTIVE[dedup_key]["job_id"], True
        _ACTIVE[reg_key] = {"job_id": jid, "event": ev}

    def work():
        try:
            db.update_job(jid, "running", "执行中")
        except Exception:
            pass
        try:
            payload = runner(jid, ev) or {}
            ok = bool(payload.get("ok"))
            stopped = bool(payload.get("stopped") or payload.get("cancelled"))
            # D-04：用户主动停止的任务写 stopped，而非 fail，避免污染 jobs_failed 统计。
            status = "stopped" if stopped else ("done" if ok else "fail")
            msg = payload.get("msg") or payload.get("error") or (
                "已停止" if stopped else ("完成" if ok else "失败"))
            db.update_job(jid, status, str(msg)[:480], payload)
        except Exception as e:
            try:
                db.update_job(jid, "fail", str(e)[:480], {"ok": False, "error": str(e)})
            except Exception:
                pass
        finally:
            with _ACTIVE_LOCK:
                _ACTIVE.pop(reg_key, None)

    try:
        _pool().submit(work)
    except Exception as e:
        with _ACTIVE_LOCK:
            _ACTIVE.pop(reg_key, None)
        try:
            db.update_job(jid, "fail", "提交线程池失败：%s" % e, {"ok": False, "error": str(e)})
        except Exception:
            pass
        return jid, False
    return jid, False


def _find_event(job_id):
    with _ACTIVE_LOCK:
        for v in _ACTIVE.values():
            if str(v["job_id"]) == str(job_id):
                return v["event"]
    return None


def handle(h, path, method, q, body):
    if path == "/api/xunlei/status" and method == "GET":
        return _ok(h, **xunlei_local.status())
    if path == "/api/xunlei/tasks" and method == "GET":
        r = xunlei_local.tasks()
        return _json(h, 200, r) if not r.get("ok") else _ok(h, tasks=r.get("tasks") or [])
    if path == "/api/xunlei/download" and method == "POST":
        if not _local_download_enabled():
            return _err(h, 403, "NAS迅雷下载到本地链路已禁用，请使用 VPS qBittorrent 磁力下载")
        body = body or {}
        url = str(body.get("url") or "").strip()
        if not url:
            return _err(h, 400, "缺少 url")
        # M-01：名称留空时用 guess_name 兜底，最后再兜底默认名，避免空名触发 500。
        name = (str(body.get("name") or "").strip() or xunlei_local.guess_name(url) or "xunlei_download")
        name = str(name).strip() or "xunlei_download"
        category = str(body.get("category") or "动画电影").strip()
        mode = str(body.get("mode") or "local").strip()
        dry = bool(body.get("dry_run"))

        def runner(jid, ev):
            return xunlei_local.run_job(jid, url, name, category, dry_run=dry, cancel=ev.is_set)

        # M-04：同一 URL 的重复提交复用同一任务，避免无界并发。
        jid, reused = _launch("xunlei_dl", (name or url), "url:" + url, runner)
        return _ok(h, job_id=jid, name=name, category=category, mode=mode,
                   dry_run=dry, reused=reused)
    if path == "/api/xunlei/magnet" and method == "POST":
        body = body or {}
        url = str(body.get("url") or "").strip()
        # A-37：入口明确拒绝 ed2k://，只接受 magnet 链接（ed2k 不受支持，避免误报 500/静默失败）
        if url.lower().startswith("ed2k://"):
            return _err(h, 400, "不支持 ed2k 链接，请提供 magnet 链接")
        if not url.lower().startswith("magnet:?"):
            return _err(h, 400, "只支持 magnet 链接")
        name = (str(body.get("name") or "").strip() or xunlei_local.guess_name(url) or "磁力下载")
        name = str(name).strip() or "磁力下载"
        category = str(body.get("category") or "动画电影").strip()
        dry = bool(body.get("dry_run"))
        local_enabled = _local_download_enabled()
        qbt_enabled = str(config.g("QBT_VPS_ENABLED", "1") or "1").strip() == "1"
        # v2.27.0：aria2 与 qbt 同属 VPS 链路，但优先级更高（magnet_download 内先判）。
        aria2_enabled = aria2_vps.enabled()
        cd2_enabled = _cd2_offline_enabled()
        # Phase8：所有链路全关时不建任务，直接返回可读错误（避免建出必然失败的 job）。
        if not local_enabled and not qbt_enabled and not aria2_enabled and not cd2_enabled:
            return _err(h, 503, "磁力下载链路不可用：VPS qBittorrent/aria2 均未启用"
                                "（QBT_VPS_ENABLED=0、ARIA2_VPS_ENABLED=0），且%s" % _CD2_DISABLED_MSG)

        def runner(jid, ev):
            return magnet_download.run_job(jid, url, name, category, dry_run=dry, cancel=ev.is_set)

        # 默认走 VPS qBittorrent（下载 + 直传 123）；需要本机迅雷时由 magnet_download 内部按开关编排。
        jid, reused = _launch("xunlei_magnet", name, "magnet:" + url, runner)
        if local_enabled:
            mode = "nas_xunlei_then_cd2" if cd2_enabled else "nas_xunlei"
        elif aria2_enabled:
            # 默认优先 VPS aria2，其次 qBittorrent；aria2 失败不回退 CD2，故 mode 不出现 _then_cd2。
            mode = "aria2_vps"
        elif qbt_enabled:
            mode = "qbt_vps_then_cd2" if cd2_enabled else "qbt_vps"
        else:
            mode = "cd2_offline"
        return _ok(h, job_id=jid, name=name, category=category,
                   dry_run=dry, reused=reused, mode=mode)
    if path == "/api/xunlei/offline" and method == "POST":
        # Phase8：显式 CD2 离线路由同样受 CD2_OFFLINE_ENABLED 约束。
        if not _cd2_offline_enabled():
            return _err(h, 403, "%s，请使用 VPS qBittorrent 磁力下载" % _CD2_DISABLED_MSG)
        body = body or {}
        url = str(body.get("url") or "").strip()
        if not url:
            return _err(h, 400, "缺少 url")
        name = (str(body.get("name") or "").strip() or xunlei_local.guess_name(url) or "CD2离线下载")
        name = str(name).strip() or "CD2离线下载"
        category = str(body.get("category") or "动画电影").strip()
        dry = bool(body.get("dry_run"))

        def runner(jid, ev):
            return cd2_offline.run_job(jid, url, name, category, dry_run=dry, cancel=ev.is_set)

        jid, reused = _launch("xunlei_offline", name, "offline:" + url, runner)
        return _ok(h, job_id=jid, name=name, category=category,
                   dry_run=dry, reused=reused, mode="cd2_offline")
    if path == "/api/xunlei/import" and method == "POST":
        if not _local_download_enabled():
            return _err(h, 403, "NAS迅雷本地导入链路已禁用，请使用 VPS qBittorrent 磁力下载")
        body = body or {}
        p = str(body.get("path") or "").strip()
        if not p:
            return _err(h, 400, "缺少 path")
        # M-02：必须位于迅雷 spool 目录内（realpath 归一后前缀校验），杜绝任意路径导入。
        real = xunlei_local.resolve_spool_path(p)
        if not real:
            return _err(h, 403, "只允许导入迅雷 spool 目录内的文件")
        category = str(body.get("category") or "动画电影").strip()
        name = str(body.get("name") or os.path.basename(real.rstrip("/"))).strip()

        def runner(jid, ev):
            return xunlei_local.import_to_123(real, category=category, name=name)

        jid, reused = _launch("xunlei_import", name, "", runner)
        return _ok(h, job_id=jid, reused=reused)
    if path == "/api/xunlei/trash" and method == "GET":
        return _json(h, 200, xunlei_trash.stats())
    if path == "/api/xunlei/trash/clear" and method == "POST":
        body = body or {}
        if not bool(body.get("confirm")):
            return _err(h, 400, "清空回收站需要 confirm=true")
        r = xunlei_trash.clear(dry_run=bool(body.get("dry_run")))
        try:
            db.add_job("xunlei_trash_clean", "xunlei", "done" if r.get("ok") else "fail",
                       str(r.get("message") or r.get("error") or "")[:480])
        except Exception:
            pass
        return _json(h, 200, r)
    if path in ("/api/xunlei/stop", "/api/xunlei/cancel") and method == "POST":
        body = body or {}
        jid = body.get("job_id")
        if jid is None:
            return _err(h, 400, "缺少 job_id")
        ev = _find_event(jid)
        if ev is None:
            return _err(h, 404, "未找到可取消的运行中任务")
        ev.set()
        return _ok(h, job_id=jid, cancelled=True)
    return False
