"""运行态中枢 API：单一只读快照 GET /api/runtime。

把分散在 boot.js 的多套轮询（2.5s /api/pan/progress、4s /api/tasks、3s loadTasks）
收敛为一份快照，前端通过 subhub:runtime 事件广播消费。仅新增只读端点，不改既有契约；
/api/pan/progress 端点保留兼容。

D-15：counts 聚合 transfer.get_progress()（pan_run 真实运行）与 xunlei_* 活动 job
（kind 前缀 xunlei 且 status=running），stopping 统一统计 pan_sub.last_status='stopping'
与 job.status='stopping'；D-16：额外输出 jobs_sig（最近 job 的 id:status:stage:msg 版本签名），
前端据此在 counts 不变但 status/message 变化时也能轻量刷新任务列表。
"""

import time
import hashlib

from core import db
from services import transfer

_START_TS = time.time()

_XUNLEI_KIND_PREFIX = "xunlei"


def _opt_int(v):
    try:
        return int(v)
    except Exception:
        return 0


def _names():
    """订阅 id → 名称映射（失败时返回空表，不影响快照）。"""
    try:
        return {int(s.get("id")): str(s.get("name") or "") for s in db.list_pan_subs()}
    except Exception:
        return {}


def _pan_running():
    """pan_run 真实运行数：以内存 progress 的 running 标记为准。"""
    try:
        prog = transfer.get_progress() or {}
    except Exception:
        return 0
    return sum(1 for v in prog.values() if (v or {}).get("running"))


def _xunlei_active():
    """xunlei_* 活动 job 数：kind 前缀 xunlei 且 status=running。"""
    try:
        rows = db.list_jobs(200, status="running")
    except Exception:
        return 0
    n = 0
    for j in rows or []:
        if str((j or {}).get("kind") or "").startswith(_XUNLEI_KIND_PREFIX):
            n += 1
    return n


def _stopping_count():
    """stopping 口径统一并按任务去重。

    同一订阅停止时，pan_sub.last_status='stopping' 与其 pan_run job 的 status='stopping'
    会指向同一 sid；以 ('sub', sid) 作为去重键，避免同一任务被双计。无 sid 的 stopping job
    （如 pan_transfer）按 ('job', id) 单独计。"""
    keys = set()
    try:
        for s in db.list_pan_subs():
            s = s or {}
            if str(s.get("last_status") or "").strip().lower() == "stopping":
                keys.add(("sub", s.get("id")))
    except Exception:
        pass
    try:
        for j in db.list_jobs(200, status="stopping"):
            j = j or {}
            sid = j.get("sid")
            keys.add(("sub", sid) if sid else ("job", j.get("id")))
    except Exception:
        pass
    return len(keys)


def _counts():
    """job/progress 聚合 → {running, queued, stopping}（pending 计入 queued）。

    running 取 job 计数与（pan 真实运行 + xunlei 活动）两者较大值，
    避免 job 行未及时刷新时漏计，同时不重复叠加同一批任务。
    """
    try:
        c = db.job_status_counts() or {}
    except Exception:
        c = {}
    job_running = _opt_int(c.get("running"))
    agg_running = _pan_running() + _xunlei_active()
    running = job_running if job_running >= agg_running else agg_running
    return {
        "running": running,
        "queued": _opt_int(c.get("queued")) + _opt_int(c.get("pending")),
        "stopping": _stopping_count(),
    }


def _jobs_sig():
    """最近 job 的轻量版本签名（id:status:stage:msg摘要），供前端变更检测。

    message 取内容摘要（md5 前 10 位）而非长度：同长度的内容变化也能触发 D-16 刷新。
    """
    try:
        rows = db.list_jobs(60)
    except Exception:
        return ""
    parts = []
    for j in rows or []:
        j = j or {}
        msg = str(j.get("message") or "")
        mdig = hashlib.md5(msg.encode("utf-8", "ignore")).hexdigest()[:10] if msg else "-"
        parts.append("%s:%s:%s:%s" % (
            j.get("id"), j.get("status") or "", j.get("stage") or "", mdig))
    return "|".join(parts)


def snapshot():
    """构造运行态快照（纯读，不抛异常）。"""
    names = _names()
    try:
        prog = transfer.get_progress() or {}
    except Exception:
        prog = {}
    progress = {}
    running = []
    for k, v in prog.items():
        sid = _opt_int(k)
        d = v or {}
        rec = {
            "phase": str(d.get("phase") or ""),
            "moved": _opt_int(d.get("moved")),
            "total": _opt_int(d.get("total")),
            "msg": str(d.get("msg") or ""),
            "running": bool(d.get("running")),
        }
        progress[str(sid)] = rec
        if rec["running"]:
            running.append({
                "sid": sid,
                "name": names.get(sid, ""),
                "phase": rec["phase"],
                "moved": rec["moved"],
                "total": rec["total"],
                "msg": rec["msg"],
            })
    # R4-D P1-9 / §6-9：暴露本地清理通道可用性，前端据此显式告警。
    try:
        from services import reap as _reap
        _ra = _reap.available() or {}
    except Exception:
        _ra = {"ok": False, "reason": "reap 模块不可用"}
    # R5E-02：运行态签名补 progress 摘要。jobs_sig 只看 job 行（status/stage/message），
    # 转存运行期只改 progress 不改 message，任务页行内进度条与「已运行 X」会一直不动。
    progress_sig = "|".join(
        "%s:%s/%s:%s" % (k, rec["moved"], rec["total"], rec["phase"])
        for k, rec in progress.items() if rec.get("running")
    )
    return {
        "ok": True,
        "ts": int(time.time()),
        "counts": _counts(),
        "jobs_sig": _jobs_sig(),
        "progress_sig": progress_sig,
        "running": running,
        "progress": progress,
        "reap": {"available": bool(_ra.get("ok")), "reason": str(_ra.get("reason") or "")},
    }


def health():
    """应用级健康快照：DB 可读即 ok。用于 cmd/main 启动就绪判定与外部监控（P1-8）。

    R4-D P2-14：附带 version（core.version.VERSION，单一事实源），便于部署后核对
    「线上跑的到底是哪一版」，不必再比对文件 mtime/size。
    """
    out = {"ok": True, "db": "ok", "uptime": 0}
    try:
        from core.version import VERSION as _ver
        out["version"] = str(_ver)
    except Exception:
        out["version"] = "unknown"
    try:
        out["uptime"] = int(time.time() - _START_TS)
    except Exception:
        pass
    try:
        with db.connx() as _c:  # C-P2-24：用上下文管理及时归还连接，不依赖 GC
            row = _c.execute("SELECT 1").fetchone()
        if not row:
            out["ok"] = False; out["db"] = "empty"
    except Exception as e:
        out["ok"] = False; out["db"] = "error"  # B-P2-13：不回显异常细节
    return out


def handle(h, path, method, q, body):
    if path == "/api/health" and method == "GET":
        # R5A-05：只调一次 health()。旧实现调用两次：两轮 DB 探测，且状态码与响应体
        # 可能来自不同结果，互相矛盾。
        _r = health()
        h._json(200 if _r.get("ok") else 503, _r)
        return True
    if path == "/api/runtime" and method == "GET":
        h._json(200, snapshot())
        return True
    return False
