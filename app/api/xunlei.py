"""磁力下载 API：本机 qBittorrent（services.qbt_local）为主后端，
NAS 本机迅雷（services.xunlei_local）为死磁力兜底（XUNLEI_LOCAL_ENABLED=1 时生效）。

只保留三个入口：
- `POST /api/xunlei/magnet`：提交 magnet（任务类型 `magnet`，mode=qbt_local）；
- `POST /api/xunlei/stop`、`POST /api/xunlei/cancel`：按 job_id 取消运行中的磁力任务。

迅雷本机下载 / CD2 离线 / 回收站清洗及其任务类型已删除，对应路由不再处理，
落到 app 层 404。历史任务行不迁移，页面按「其他任务」兜底显示。
"""
import concurrent.futures
import threading
import urllib.parse

from core import config, db
from services import magnet_download, qbt_local

_POOL = None
_POOL_LOCK = threading.Lock()
# dedup_key -> {"job_id": int, "event": threading.Event}
_ACTIVE = {}
_ACTIVE_LOCK = threading.Lock()

DISABLED_MSG = "磁力下载链路未启用（QBT_LOCAL_ENABLED=0）；请先在设置中启用本机 qBittorrent"


def _workers():
    try:
        n = int(config.g("SUBHUB_MAGNET_WORKERS", "2") or 2)
    except Exception:
        n = 2
    return max(1, min(8, n))


def _pool():
    global _POOL
    with _POOL_LOCK:
        if _POOL is None:
            _POOL = concurrent.futures.ThreadPoolExecutor(
                max_workers=_workers(), thread_name_prefix="magnet")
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


def _magnet_name(url):
    """名称留空时用 magnet 的 dn（显示名）兜底。"""
    try:
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(str(url or "")).query)
    except Exception:
        return ""
    return str((qs.get("dn") or [""])[0] or "").strip()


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
            if stopped:
                status = "stopped"
            elif ok:
                status = "done"
            elif payload.get("skipped"):
                # 已在 qBittorrent 队列里：幂等跳过，不是失败。
                status = "skipped"
            else:
                status = "fail"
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
    if path == "/api/xunlei/magnet" and method == "POST":
        body = body or {}
        url = str(body.get("url") or "").strip()
        # A-37：入口明确拒绝 ed2k://，只接受 magnet 链接（ed2k 不受支持，避免误报 500/静默失败）
        if url.lower().startswith("ed2k://"):
            return _err(h, 400, "不支持 ed2k 链接，请提供 magnet 链接")
        if not url.lower().startswith("magnet:?"):
            return _err(h, 400, "只支持 magnet 链接")
        # 未启用或配置缺失：返回可读错误，不建必然失败的任务。
        if not qbt_local.enabled():
            return _err(h, 503, DISABLED_MSG)
        missing = qbt_local.check_required_config()
        if missing:
            return _err(h, 503, "本机 qBittorrent 配置缺失：%s；请在设置页或 .env 中补齐后重试"
                        % "、".join(missing))
        name = (str(body.get("name") or "").strip() or _magnet_name(url) or "磁力下载")
        name = str(name).strip() or "磁力下载"
        category = str(body.get("category") or "动画电影").strip()
        dry = bool(body.get("dry_run"))

        def runner(jid, ev):
            return magnet_download.run_job(jid, url, name, category, dry_run=dry, cancel=ev.is_set)

        jid, reused = _launch("magnet_dl", name, "magnet:" + url, runner)
        return _ok(h, job_id=jid, name=name, category=category,
                   dry_run=dry, reused=reused, mode="qbt_local")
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
