"""网盘订阅管理 / 转存 / 剧集预览 / 分享列目录 API。"""

import re
import json
import os
import sys
import time
import uuid
import atexit
import threading
from concurrent.futures import ThreadPoolExecutor, wait as _cf_wait
from concurrent.futures import ThreadPoolExecutor as _TPE
from concurrent.futures import as_completed as _cf_as_completed

from core import db, log, config, categories
from core.errtext import safe_err
from core.cache import LRUDict
from integrations import pan, pan123
from services import transfer, normalize, tmdb, substat, schedule, rulesets
from services import episode_numbering, episode_learning, season_diagnosis, release_calendar

# ── 有界运行池（R-10 / 线程建池 + M-06 全局配额）──────────────────────────────
# 手动「执行」、批量执行、手动分享转存都不再裸起 threading.Thread（无上限）。
# 改为：全局作业配额(core.quota,若提供) → 本进程有界池/队列 → 429 兜底。
_RUN_WORKERS = config.safe_int("SUBHUB_RUN_WORKERS", 4, 1, 64)
_RUN_QUEUE = config.safe_int("SUBHUB_RUN_QUEUE", 32, 0, 4096)
_RUNPOOL = ThreadPoolExecutor(max_workers=_RUN_WORKERS, thread_name_prefix="runpool")
_RUN_SLOTS = threading.BoundedSemaphore(_RUN_WORKERS + _RUN_QUEUE)

# M-06：与 scheduler 共享的全局作业配额。impl-core 提供 core.quota 时直接复用其信号量，
# 否则退化为无全局上限（仅靠本进程 _RUN_SLOTS 约束），保证模块可独立导入/测试。
try:  # pragma: no cover - 依赖 core 侧实现
    from core import quota as _quota
except Exception:  # ImportError / 任何异常都回退
    _quota = None


def _quota_acquire():
    """尝试占用全局配额。返回 True=已占用或无配额限制；False=全局已满。"""
    if _quota is None:
        return True
    try:
        qs = getattr(_quota, "RUN_SLOTS", None)
        if qs is not None:
            return bool(qs.acquire(blocking=False))
        if hasattr(_quota, "acquire"):
            return bool(_quota.acquire())
    except Exception:
        return True
    return True


def _quota_release():
    if _quota is None:
        return
    try:
        qs = getattr(_quota, "RUN_SLOTS", None)
        if qs is not None:
            qs.release()
        elif hasattr(_quota, "release"):
            _quota.release()
    except Exception:
        pass


# ── M-07/M-02：按 sid 的活跃去重 + 排队/运行区分 ─────────────────────────────
# 一个订阅从"投递入池"到"运行结束"整段生命周期保持活跃占位：
#   · 重复提交同一 sid → 直接判重（already running），避免双击并发重复转存；
#   · 停止时若 sid 活跃但尚未 claim(run_started_at 为空) → 视为 queued 语义。
# M-07：活跃集与 scheduler 共用 transfer._ACTIVE_SIDS（同一 set 对象），
# 使「调度自动运行」与「手动/批量执行」跨层互斥，杜绝同一订阅双投递。
_ACTIVE_PAN = transfer._ACTIVE_SIDS
_ACTIVE_LK = transfer._ACTIVE_SIDS_LK  # 与 transfer 共用同一把锁（M-07 跨层一致）


def _claim_active(sid):
    """原子占位（委托 transfer.claim_active）；已存在返回 False（=重复提交）。"""
    return transfer.claim_active(sid)


def _untrack_pending(sid):
    transfer.release_active(sid)


def _is_pending(sid):
    return transfer.is_active(sid)


def _submit_run(fn, *args, **kwargs):
    """投递一次转存/运行任务到有界池。

    返回：True=已投递；False=队列/配额饱和（调用方回 429）；"dup"=同一 sid 已在跑。
    可选 kwarg ``sid``：提供则做按 sid 活跃去重（完成/失败/异常都会移出活跃集）。
    """
    sid = kwargs.pop("sid", None)
    if sid is not None and not _claim_active(sid):
        return "dup"
    if not _quota_acquire():
        if sid is not None:
            _untrack_pending(sid)
        return False
    if not _RUN_SLOTS.acquire(blocking=False):
        _quota_release()
        if sid is not None:
            _untrack_pending(sid)
        return False

    def _done(_f):
        try:
            _RUN_SLOTS.release()
        except Exception:
            pass
        if sid is not None:
            _untrack_pending(sid)
        _quota_release()

    try:
        _RUNPOOL.submit(fn, *args, **kwargs).add_done_callback(_done)
        return True
    except Exception:
        try:
            _RUN_SLOTS.release()
        except Exception:
            pass
        _quota_release()
        if sid is not None:
            _untrack_pending(sid)
        return False


def _submit_pan(sid, apply_):
    """投递订阅运行到有界池（按 sid 去重；运行结束由 done 回调清理活跃/配额）。"""
    sid = int(sid)

    def _runner():
        return transfer._run_pan(sid, apply_)

    return _submit_run(_runner, sid=sid)


def _reserve_slots(n):
    """为 n 个任务预占 _RUN_SLOTS + 全局配额，返回实际 grant 数(0..n)。

    逐个非阻塞获取；不足即停（已获取的保留给调用方后续消费或 _release_slots 回滚）。
    供批量执行「先一次性判定容量、再建行投递」使用。
    """
    granted = 0
    try:
        n = int(n or 0)
    except Exception:
        n = 0
    for _ in range(n):
        if not _quota_acquire():
            break
        if not _RUN_SLOTS.acquire(blocking=False):
            _quota_release()
            break
        granted += 1
    return granted


def _release_slots(n):
    """释放 n 个由 _reserve_slots 预占的 _RUN_SLOTS + 全局配额（回滚用）。"""
    try:
        n = int(n or 0)
    except Exception:
        n = 0
    for _ in range(n):
        try:
            _RUN_SLOTS.release()
        except Exception:
            pass
        _quota_release()


def _submit_prepared(fn, sid):
    """投递一个「已 claim、已预占 slot+quota」的任务到有界池。

    完成回调释放 slot+quota+活跃；投递异常时自行释放并 untrack，返回 False
    （调用方据此补偿 job 行并入 skipped_full）。
    """
    try:
        sid_i = int(sid)
    except Exception:
        sid_i = None

    def _done(_f):
        try:
            _RUN_SLOTS.release()
        except Exception:
            pass
        if sid_i is not None:
            _untrack_pending(sid_i)
        _quota_release()

    try:
        _RUNPOOL.submit(fn).add_done_callback(_done)
        return True
    except Exception:
        try:
            _RUN_SLOTS.release()
        except Exception:
            pass
        _quota_release()
        if sid_i is not None:
            _untrack_pending(sid_i)
        return False


# ── M-08：detail 计算单飞（同 sid 复用 in-flight future）+ 有界 + 退出收缩 ─────
# A-21：workers 可配（SUBHUB_DETAIL_WORKERS，默认 8，clamp 2..16）。
_DETAIL_EX = ThreadPoolExecutor(
    max_workers=min(16, max(2, int(os.environ.get("SUBHUB_DETAIL_WORKERS", "8") or 8))),
    thread_name_prefix="detail")
_DETAIL_CAP = threading.BoundedSemaphore(int(os.environ.get("SUBHUB_DETAIL_MAX", "8") or 8))
_DETAIL_INFLIGHT = {}
_DETAIL_LK = threading.Lock()
# A-21：detail 结果短缓存，避免请求线程阻塞等待（前台轮询拿到上次算好的结果）。
_DETAIL_LAST = {}
_DETAIL_LAST_TTL = 300


def _detail_cache_get(sid):
    try:
        sid = int(sid)
    except Exception:
        return None
    with _DETAIL_LK:
        ent = _DETAIL_LAST.get(sid)
        if not ent:
            return None
        ts, comp = ent
        if time.time() - ts > _DETAIL_LAST_TTL:
            _DETAIL_LAST.pop(sid, None)
            return None
        return comp


def _detail_cache_put(sid, comp):
    if not comp:
        return
    try:
        sid = int(sid)
    except Exception:
        return
    with _DETAIL_LK:
        _DETAIL_LAST[sid] = (time.time(), comp)
        if len(_DETAIL_LAST) > 512:
            try:
                _old = min(_DETAIL_LAST, key=lambda k: _DETAIL_LAST[k][0])
                _DETAIL_LAST.pop(_old, None)
            except Exception:
                pass


def _detail_future(sid, sub_):
    """返回 (future|None)。同一 sid 复用同一在途 future（单飞）；池满返回 None(计算中)。"""
    sid = int(sid)
    with _DETAIL_LK:
        fut = _DETAIL_INFLIGHT.get(sid)
        if fut is not None and not fut.done():
            return fut
        if not _DETAIL_CAP.acquire(blocking=False):
            return None
        try:
            fut = _DETAIL_EX.submit(substat.describe, sub_)
        except Exception:
            try:
                _DETAIL_CAP.release()
            except Exception:
                pass
            return None
        _DETAIL_INFLIGHT[sid] = fut

    def _clean(_f):
        with _DETAIL_LK:
            if _DETAIL_INFLIGHT.get(sid) is _f:
                _DETAIL_INFLIGHT.pop(sid, None)
        try:
            _DETAIL_CAP.release()
        except Exception:
            pass

    fut.add_done_callback(_clean)
    return fut


# ── M-09：列表 meta 后台化（先返缓存/计算中，节流后台刷新）────────────────────
# 并发可配：SUBHUB_META_WORKERS（默认 8，clamp 2..16），后台 meta 计算与预热共用此池。
_META_WORKERS = min(16, max(2, int(os.environ.get("SUBHUB_META_WORKERS", "8") or 8)))
_META_POOL = ThreadPoolExecutor(max_workers=_META_WORKERS, thread_name_prefix="meta")

# ── 模块级共享池：批量预演（后台 worker + 同步分支）与海报抓取 ──────────────────
# 原先 batch/plan 每个请求自建 _TPE、posters 每请求 `with ThreadPoolExecutor(8)`，
# 高并发下会重复建/毁线程池。收敛为模块级常驻池，随进程退出统一 shutdown（见 _shutdown_pools）。
_BPLAN_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="bplan")
_POSTER_POOL = ThreadPoolExecutor(max_workers=16, thread_name_prefix="poster")
# sync 预演分支专用池：恢复 8 并发（后台 job 仍用 _BPLAN_POOL(4)），可经 PAN_SYNC_PLAN_WORKERS 覆盖
_SYNC_PLAN_POOL = ThreadPoolExecutor(
    max_workers=int(config.g("PAN_SYNC_PLAN_WORKERS", "8") or 8), thread_name_prefix="splan")
_META_LK = threading.Lock()
_META_LAST = LRUDict(2048)  # P2-12：sid -> 上次触发后台计算的时间（节流），有界
_META_EVERY = float(os.environ.get("SUBHUB_META_REFRESH", "60") or 60)

# 启动/空闲预热：SUBHUB_META_WARM（默认 1）→ daemon 线程分批把 enabled & archived=0
# 的订阅 meta 缓存填热；复用 _schedule_meta 的节流逻辑，避免与请求触发重复。
_META_WARM = os.environ.get("SUBHUB_META_WARM", "1").strip().lower() not in (
    "0", "false", "no", "off", "")
_META_WARM_BATCH = 10
_META_WARM_DELAY = float(os.environ.get("SUBHUB_META_WARM_DELAY", "2") or 2)
_META_WARM_THREAD = None


def _meta_cached(sub):
    """只读 substat 缓存（不触发计算）：命中返回完整 meta dict，否则 None。"""
    try:
        title = (sub.get("name") or sub.get("keyword") or "").strip()
        try:
            ws = int(sub.get("season") or 0)
        except Exception:
            ws = 0
        ck = (int(sub.get("id") or 0), title, sub.get("category") or "",
              sub.get("media_type") or "tv", ws)
        hit = substat._CACHE.get(ck)
        if hit and (time.time() - hit[1]) < substat._TTL:
            return hit[0]
    except Exception:
        pass
    return None


def _schedule_meta(sub):
    """节流地把单个订阅的 meta（含预演缓存）丢到后台计算，不阻塞请求线程。"""
    try:
        sid = int(sub.get("id") or 0)
    except Exception:
        return
    now = time.time()
    with _META_LK:
        if now - _META_LAST.get(sid, 0) < _META_EVERY:
            return
        _META_LAST[sid] = now

    def _w():
        try:
            substat.check_many([sub])
        except Exception:
            pass
        try:
            if int(sub.get("archived") or 0) == 0 and (sub.get("media_type") or "tv") == "tv":
                transfer._plan_bg(sub, transfer._plan_key(sub))
        except Exception:
            pass

    try:
        _META_POOL.submit(_w)
    except Exception:
        pass


def _meta_warm_loop():
    """D-29：单一 meta 预热/刷新调度（已与 app._warm_meta_loop 合并，避免双预热）。

    周期性（默认 600s，SUBHUB_META_WARM_INTERVAL）分批（≤10）预热 enabled & archived=0
    订阅的 meta 缓存：
    - 按 sid 去重（复用 _schedule_meta 的按 sid 节流）；
    - 优先级：next_retry 较早者优先，其次最近运行/访问（last_run/last_access）更新者优先；
    - 进度暴露到 metrics（meta_warm_cycles / meta_warm_subs）并落统一日志。
    上游 123 列目录失败由 substat/_plan_bg 内部按 source_error 处理，不在本循环吞成 no_source。
    """
    try:
        interval = float(config.g("SUBHUB_META_WARM_INTERVAL", "600") or 600)
    except Exception:
        interval = 600.0
    delay = _META_WARM_DELAY
    while True:
        try:
            time.sleep(max(1.0, delay))
        except Exception:
            pass
        delay = max(30.0, interval)
        try:
            subs = db.list_pan_subs() or []
        except Exception as e:
            try:
                sys.stderr.write("[meta-warm] list_pan_subs failed: %s\n" % e)
            except Exception:
                pass
            continue
        hot = []
        for s in subs:
            try:
                if int(s.get("archived") or 0) != 0:
                    continue
                if int(s.get("enabled", 1) if s.get("enabled") is not None else 1) != 1:
                    continue
                hot.append(s)
            except Exception:
                continue

        def _prio(s):
            try:
                nr = int(s.get("next_retry") or 0) or (1 << 62)
            except Exception:
                nr = 1 << 62
            try:
                lr = -int(s.get("last_run") or s.get("last_access") or 0)
            except Exception:
                lr = 0
            return (nr, lr)

        hot.sort(key=_prio)
        n = len(hot)
        for i in range(0, n, _META_WARM_BATCH):
            for sub in hot[i:i + _META_WARM_BATCH]:
                try:
                    _schedule_meta(sub)
                except Exception:
                    pass
            try:
                time.sleep(0.5)
            except Exception:
                pass
        try:
            from core import metrics
            metrics.inc("meta_warm_cycles")
            metrics.inc("meta_warm_subs", n)
        except Exception:
            pass
        try:
            log.info("meta.warm", "cycle scheduled %d subs" % n)
        except Exception:
            pass


def _start_meta_warm():
    """幂等启动预热 daemon 线程（SUBHUB_META_WARM=0 时不启动）。"""
    global _META_WARM_THREAD
    if not _META_WARM:
        return None
    if _META_WARM_THREAD is not None and _META_WARM_THREAD.is_alive():
        return _META_WARM_THREAD
    t = threading.Thread(target=_meta_warm_loop, name="meta-warm", daemon=True)
    t.start()
    _META_WARM_THREAD = t
    return t


def _shutdown_pools():
    for ex in (_DETAIL_EX, _META_POOL, _RUNPOOL, _BPLAN_POOL, _POSTER_POOL, _SYNC_PLAN_POOL):
        try:
            ex.shutdown(wait=False, cancel_futures=True)
        except Exception:
            try:
                ex.shutdown(wait=False)
            except Exception:
                pass


atexit.register(_shutdown_pools)

# 启动预热：仅在非测试环境自动拉起（pytest 下由 smoke/用例显式调用），不阻塞 import。
if not (os.environ.get("PYTEST_CURRENT_TEST") or "pytest" in sys.modules):
    try:
        _start_meta_warm()
    except Exception:
        pass


# ── M-10：从近期失败 jobs 派生通知（仅展示，不写 notif 表）──────────────────
_DERIVED_STATUS = {"fail", "error", "timeout", "interrupted"}
_DERIVED_WINDOW_H = 24
_NOTIF_READ_DDL = "CREATE TABLE IF NOT EXISTS notif_read (key TEXT PRIMARY KEY, ts TEXT)"


from api.subs_notify import (  # A-32 Phase D：通知/派生通知/概要层迁出，facade 保留旧名字
    _notif_read_set, _mark_derived_read, _derived_notifs,
    _h_notifications, _h_notif_read, _h_posters, _h_summary,
)


# ── P2-10 真后台：批量预演任务化 ──────────────────────────────────────────────
# 每个 batch 预演任务在独立 daemon 线程里跑（并发<=4），前端拿到 job 后轮询 /status。
# 有界：_BATCH_JOBS 最多保留 32 个任务（LRU 自动淘汰最旧），并定期清理超过 1h 的旧任务。
_BATCH_JOBS = LRUDict(32)          # 轻量进程内缓存（仅用于有界观测/兼容）；权威状态在 DB job 表
_BATCH_LK = threading.Lock()
_BATCH_TTL = 3600                  # 秒；超过则视为过期任务
_BATCH_JOB_KIND = "subs_batch_plan"


from api.subs_batch import (  # A-32 Phase B：批量预演 job 层迁出，facade 保留旧名字
    _batch_plan_summary, _bp_detail, _bp_load, _bp_save, _bp_cleanup,
    _batch_plan_worker, _h_batch_plan, _h_batch_plan_status, _h_batch_plan_cancel,
)


_RE_SUB_ID = re.compile(r"^/api/pan/subscriptions/(\d+)$")
_RE_SUB_RUN = re.compile(r"^/api/pan/subscriptions/(\d+)/run$")
_RE_SUB_PLAN = re.compile(r"^/api/pan/subscriptions/(\d+)/plan$")
_RE_SUB_DETAIL = re.compile(r"^/api/pan/subscriptions/(\d+)/detail$")
_RE_SUB_PREVIEW = re.compile(r"^/api/pan/subscriptions/(\d+)/rename_preview$")


def _h_progress(h, path, method, q, body, mg):
    try:
        one = (q.get("id") or [""])[0]
    except Exception:
        one = ""
    if one:
        try:
            h._json(200, transfer.get_progress(int(one)))
        except Exception:
            h._json(200, {})
    else:
        h._json(200, {"progress": transfer.get_progress(), "now": db.now()})
    return True


def _h_sub_list(h, path, method, q, body, mg):
    subs = db.list_pan_subs()
    want_meta = (q.get("meta") or ["0"])[0] in ("1", "true", "yes")
    if (q.get("enabled") or ["0"])[0] in ("1", "true", "yes"):
        subs = [s for s in subs if int(s.get("enabled") or 0) == 1]
    _arch = (q.get("archived") or [""])[0]
    if _arch in ("0", "false", "no"):
        subs = [s for s in subs if int(s.get("archived") or 0) == 0]
    elif _arch in ("1", "true", "yes"):
        subs = [s for s in subs if int(s.get("archived") or 0) == 1]
    try:
        _limit = max(0, int((q.get("limit") or ["0"])[0] or 0))
        _offset = max(0, int((q.get("offset") or ["0"])[0] or 0))
    except Exception:
        _limit, _offset = 0, 0
    if not _arch and want_meta and _limit:
        # Progressive meta pages share the active-list offset. Without an
        # explicit filter the newest archived rows occupy offset 0 and the
        # enabled subscriptions never receive completion.
        subs = [s for s in subs if int(s.get("archived") or 0) == 0]
    if _limit:
        subs = subs[_offset:_offset + _limit]
    if want_meta and subs:
        # M-09：meta 全后台化——请求线程只读缓存，命中即返回；未命中标记 computing
        # 并节流触发后台计算（含预演缓存），首屏不再同步等 TMDB/全盘扫描。
        _todo = []
        for s in subs:
            _m = _meta_cached(s)
            if _m is not None:
                s.update(_m)
            else:
                s["computing"] = True
                _todo.append(s)
        for s in _todo:
            _schedule_meta(s)
    for s in subs:
        detail = s.get("tmdb") or {}
        # Lazy posters: the lightweight list must not trigger 70+ TMDB
        # searches.  The meta pass below fills posters from full details.
        s["poster"] = detail.get("poster") or (s.get("poster") or "")
        # A-02/D-08：暴露超时收尾冷却，前端可显示"收尾中，约 Ns 后可重试"。
        try:
            _cdt = transfer._cooldown_left(int(s.get("id") or 0))
        except Exception:
            _cdt = 0.0
        if _cdt > 0:
            s["cooldown_left"] = int(_cdt)
            s["cooldown_until"] = int(time.time() + _cdt)
            s["cooldown_msg"] = "上一次运行收尾中，约 %d 秒后可重试" % int(_cdt)
        if str(s.get("media_type") or "tv").strip().lower() == "movie":
            try:
                _rel = release_calendar.movie_entry_for(s)
                s["release"] = _rel
                if not s.get("poster") and isinstance(_rel, dict) and _rel.get("poster"):
                    s["poster"] = _rel.get("poster")
            except Exception:
                s["release"] = None
    h._json(200, subs)
    return True


def _int_field(body, name, default, lo, hi):
    """A-15：安全解析整数字段。空/缺省→default；非法/越界→(None, 错误信息)。"""
    raw = body.get(name, None)
    if raw is None or (isinstance(raw, str) and raw.strip() == ""):
        return int(default), None
    if isinstance(raw, bool):
        # JSON true/false 也接受：int(True)=1 / int(False)=0（str(True) 走 float() 会失败）
        return int(raw), None
    try:
        v = int(float(str(raw).strip()))
    except (TypeError, ValueError):
        return None, "参数 %s 必须是整数：%r" % (name, raw)
    if v < lo or v > hi:
        return None, "参数 %s 超出允许范围 [%d, %d]：%d" % (name, lo, hi, v)
    return v, None


def _category_field(body, name="category", default="未分类"):
    """A-15：分类必须属于 core.categories.CATEGORIES（历史别名经 categories._key 归一）。"""
    raw = body.get(name, default)
    key = categories._key(raw if raw not in (None, "") else default)
    if key in categories.CATEGORIES or key == "未分类":
        return key, None
    return None, "无效分类：%r（可选：%s）" % (raw, "、".join(categories.CATEGORIES))


_EP_TMPL_KEYS = ("show", "year", "season", "episode", "title", "quality", "ext")


def _media_type_field(body, name="media_type", default="tv"):
    """F-P2-4：媒体类型只允许 tv/movie（空值用默认）。

    旧实现创建/更新/导入都直接透传：`media_type=""`/`Movie` 会让
    `_mark_non_episode_trees` 不再走 tv 分支（电影合集可进拼图），substat 也按 TV 计算。
    """
    raw = body.get(name, default)
    v = str(raw if raw not in (None, "") else default).strip().lower()
    if v in ("tv", "movie"):
        return v, None
    return None, "无效媒体类型：%r（可选：tv、movie）" % (raw,)


def _validate_rename_regex(v):
    """空值允许；非法正则返回错误文本，合法返回 ""。"""
    s = (v or "").strip()
    if not s:
        return ""
    try:
        re.compile(s)
    except re.error as e:
        return "rename_regex 无效: %s" % e
    return ""


def _validate_ep_template(v):
    """空值允许；用全部占位符试 format 一次，未知键/格式错误返回错误文本。"""
    s = (v or "").strip()
    if not s:
        return ""
    try:
        s.format(show="剧名 (2024)", year="2024", season=1, episode=1,
                 title="标题", quality="2160p", ext="mkv")
    except KeyError as e:
        return "ep_template 含未知占位符 %s（可用 %s）" % (e, "/".join(_EP_TMPL_KEYS))
    except (ValueError, IndexError) as e:
        return "ep_template 格式无效: %s" % e
    return ""


def _flag(v):
    """宽松布尔：True/1/"1"/"true"/"yes"/"on" 视为真。"""
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return v != 0
    return str(v or "").strip().lower() in ("1", "true", "yes", "on", "y", "t")


def _season_map_field(v):
    """校验并规范化季集数覆盖；返回 (normalized, error)。"""
    try:
        return episode_numbering.normalize_season_map(v), ""
    except ValueError as e:
        return "", "season_map 无效：%s" % e


def _h_sub_create(h, path, method, q, body, mg):
    name = (body.get("name") or "").strip()
    keyword = (body.get("keyword") or "").strip()
    if not name or not keyword:
        h._json(400, {"ok": False, "error": "name/keyword 必填"})
        return True
    quality = (body.get("quality") or "2160p").strip()
    if quality not in ("2160p", "1080p", "auto"):
        quality = "2160p"
    cron = (body.get("cron") or "").strip()
    if cron and not schedule.cron_valid(cron):
        h._json(400, {"ok": False, "error": "cron 语法无效: " + cron})
        return True
    filter_expr = (body.get("filter_expr") or "").strip()
    if filter_expr:
        _ok, _err = rulesets.validate(filter_expr)
        if not _ok:
            h._json(400, {"ok": False, "error": "filter_expr 语法错误: " + _err})
            return True
    # A-15：分类白名单 + 数值字段安全校验（不再直接 int()）
    for _f, _fn in (("rename_regex", _validate_rename_regex),
                    ("ep_template", _validate_ep_template)):
        _verr = _fn(body.get(_f))
        if _verr:
            h._json(400, {"ok": False, "error": _verr})
            return True
    cat, _e = _category_field(body)
    if _e:
        h._json(400, {"ok": False, "error": _e})
        return True
    mt, _e = _media_type_field(body)
    if _e:
        h._json(400, {"ok": False, "error": _e})
        return True
    rel_ovr = ""
    if "release_override" in body:
        rel_ovr, _re = release_calendar.validate_movie_date(body.get("release_override"))
        if _re:
            h._json(400, {"ok": False, "error": _re})
            return True
    interval, _e = _int_field(body, "interval_hours", 3, 1, 8760)
    if _e:
        h._json(400, {"ok": False, "error": _e})
        return True
    max_ep, _e = _int_field(body, "max_episodes_per_run", 0, 0, 100000)
    if _e:
        h._json(400, {"ok": False, "error": _e})
        return True
    season, _e = _int_field(body, "season", 0, 0, 10000)
    if _e:
        h._json(400, {"ok": False, "error": _e})
        return True
    archived, _e = _int_field(body, "archived", 0, 0, 1)
    if _e:
        h._json(400, {"ok": False, "error": _e})
        return True
    tmdb_id, _e = _int_field(body, "tmdb_id", 0, 0, 2147483647)
    if _e:
        h._json(400, {"ok": False, "error": _e})
        return True
    episode_offset, _e = _int_field(body, "episode_offset", 0, -100000, 100000)
    if _e:
        h._json(400, {"ok": False, "error": _e})
        return True
    season_map, _e = _season_map_field(body.get("season_map"))
    if _e:
        h._json(400, {"ok": False, "error": _e})
        return True
    # P0-2：创建期去重。同名同季/同 tmdb_id 同季的订阅会让调度把同一批集反复投递。
    # 注意按季拆分的多条订阅（银魂 season 3..11）不算重复：season 必须参与比较，
    # 否则新建第 4 季会被第 3 季那条 409 挡掉。
    # allow_duplicate=true 可显式放行（用于多清晰度并行等真实需求）。
    if not _flag(body.get("allow_duplicate")):
        _dups = db.find_pan_sub_dups(name=name, category=cat,
                                     media_type=mt,
                                     tmdb_id=tmdb_id,
                                     season=(body.get("season") if body.get("season") is not None else 0))
        if _dups:
            h._json(409, {"ok": False,
                          "error": "已存在相同订阅：#%d %s" % (
                              int(_dups[0].get("id") or 0), _dups[0].get("name") or ""),
                          "existing_id": int(_dups[0].get("id") or 0),
                          "duplicates": [{"id": int(d.get("id") or 0),
                                          "name": d.get("name") or "",
                                          "category": d.get("category") or "",
                                          "media_type": d.get("media_type") or "",
                                          "enabled": int(d.get("enabled") or 0),
                                          "archived": int(d.get("archived") or 0),
                                          "last_run": d.get("last_run") or ""}
                                         for d in _dups[:20]],
                          "hint": "确需并行可传 allow_duplicate=true"})
            return True
    sid = db.add_pan_sub(name, keyword, cat,
                         mt, interval,
                         (body.get("rename_regex") or None), (body.get("rename_repl") or None),
                         (body.get("ep_template") or None), (cron or None),
                         quality, max_ep, season, archived, tmdb_id, filter_expr,
                         episode_offset, season_map)
    if rel_ovr and mt == "movie":
        _d, _oe = release_calendar.set_movie_override(sid, rel_ovr)
        if _oe:
            try:
                db.del_pan_sub(int(sid))
            except Exception:
                pass
            h._json(500, {"ok": False, "error": _oe})
            return True
    h._json(200, {"id": sid})
    return True


def _h_sub_delete(h, path, method, q, body, mg):
    db.del_pan_sub(int(mg.group(1)))
    h._json(200, {"ok": True})
    return True


def _h_sub_update(h, path, method, q, body, mg):
    fields = {k: body[k] for k in
              ("name", "keyword", "category", "media_type", "enabled", "archived",
               "interval_hours", "rename_regex", "rename_repl", "ep_template", "cron", "quality",
               "max_episodes_per_run", "season", "tmdb_id", "filter_expr",
               "episode_offset", "season_map") if k in body}
    # A-15：数值字段安全校验（不再直接 int()）
    _numfields = {"interval_hours": (3, 1, 8760),
                  "max_episodes_per_run": (0, 0, 100000),
                  "episode_offset": (0, -100000, 100000),
                  "season": (0, 0, 10000),
                  "archived": (0, 0, 1),
                  # enabled 也必须夹成 0/1：此前直接透传，前端传 "false"/2 时会以字符串
                  # 落库，调度侧 `if not s.get("enabled")` 对 "false" 判为真 → 停用失效。
                  "enabled": (1, 0, 1),
                  "tmdb_id": (0, 0, 2147483647)}
    for _f, (_d, _lo, _hi) in _numfields.items():
        if _f in fields:
            _v, _e = _int_field(fields, _f, _d, _lo, _hi)
            if _e:
                h._json(400, {"ok": False, "error": _e})
                return True
            fields[_f] = _v
    if "category" in fields:
        _cat, _e = _category_field(fields)
        if _e:
            h._json(400, {"ok": False, "error": _e})
            return True
        fields["category"] = _cat
    if "media_type" in fields:
        _mt, _e = _media_type_field(fields)
        if _e:
            h._json(400, {"ok": False, "error": _e})
            return True
        fields["media_type"] = _mt
    has_rel_ovr = "release_override" in body
    rel_ovr = ""
    if has_rel_ovr:
        rel_ovr, _re = release_calendar.validate_movie_date(body.get("release_override"))
        if _re:
            h._json(400, {"ok": False, "error": _re})
            return True
    if "quality" in fields:
        fields["quality"] = fields["quality"] if fields["quality"] in ("2160p", "1080p", "auto") else "2160p"
    if "cron" in fields and not fields["cron"]:
        fields["cron"] = None
    if "season_map" in fields:
        _sm, _sme = _season_map_field(fields.get("season_map"))
        if _sme:
            h._json(400, {"ok": False, "error": _sme})
            return True
        fields["season_map"] = _sm
    if "filter_expr" in fields:
        _fe = (fields.get("filter_expr") or "").strip()
        if _fe:
            _ok, _err = rulesets.validate(_fe)
            if not _ok:
                h._json(400, {"ok": False, "error": "filter_expr 语法错误: " + _err})
                return True
        fields["filter_expr"] = _fe
    for _f, _fn in (("rename_regex", _validate_rename_regex),
                    ("ep_template", _validate_ep_template)):
        if _f in fields:
            _verr = _fn(fields.get(_f))
            if _verr:
                h._json(400, {"ok": False, "error": _verr})
                return True
            fields[_f] = (fields.get(_f) or None)
    if "name" in fields and not (fields.get("name") or "").strip():
        h._json(400, {"ok": False, "error": "name 不能为空"})
        return True
    if fields.get("cron") and not schedule.cron_valid(fields["cron"]):
        h._json(400, {"ok": False, "error": "cron 语法无效: " + fields["cron"]})
        return True
    _sid = int(mg.group(1))
    _cur_sub = db.get_pan_sub(_sid) or {}
    _final_mt = str(fields.get("media_type") or _cur_sub.get("media_type") or "tv").strip().lower()
    if _cur_sub:
        try:
            if str(_cur_sub.get("media_type") or "").strip().lower() == "movie":
                release_calendar.clear_pending_movie_wake(_cur_sub)
        except Exception:
            pass
        if has_rel_ovr:
            if _final_mt == "movie":
                _d, _oe = release_calendar.set_movie_override(_sid, rel_ovr)
                if _oe:
                    h._json(500, {"ok": False, "error": _oe})
                    return True
            elif release_calendar.get_movie_override(_sid):
                _d, _oe = release_calendar.set_movie_override(_sid, "")
                if _oe:
                    h._json(500, {"ok": False, "error": _oe})
                    return True
        elif _final_mt != "movie" and str(_cur_sub.get("media_type") or "").strip().lower() == "movie":
            _d, _oe = release_calendar.set_movie_override(_sid, "")
            if _oe:
                h._json(500, {"ok": False, "error": _oe})
                return True
    db.update_pan_sub(_sid, **fields)
    h._json(200, {"ok": True})
    return True


# A-32 Phase E：运行/预演/转存/批量/停止 handler 迁出，facade 保留旧名字
from api.subs_run import (
    _h_sub_run, _h_sub_plan, _precreate_transfer_job, _h_transfer,
    _h_batch_run, _h_batch_enable, _h_batch_delete,
    _h_sub_stop, _h_transfer_stop,
)


def _h_ep_preview(h, path, method, q, body, mg):
    p_ = (q.get("path") or [""])[0]
    title_ = (q.get("title") or [""])[0]
    tmpl_ = (q.get("template") or [""])[0]
    if not p_:
        h._json(400, {"error": "path 必填"})
        return True
    d_, det_ = normalize._normalize_episodes({"name": title_, "keyword": title_, "ep_template": tmpl_ or None}, p_, apply=False)
    h._json(200, {"desc": d_, "plans": det_})
    return True


def _h_guess_category(h, path, method, q, body, mg):
    name_ = (q.get("name") or [""])[0]
    mt_ = (q.get("media_type") or [""])[0]
    try:
        tid_ = int((q.get("tmdb_id") or ["0"])[0] or 0)
    except Exception:
        tid_ = 0
    try:
        cat_ = tmdb.guess_category(name_, mt_, tid_)
    except Exception:
        cat_ = ""
    h._json(200, {"ok": True, "category": cat_, "name": name_})
    return True


def _h_share_parse(h, path, method, q, body, mg):
    url_ = (body.get("url") or "").strip()
    pwd_ = (body.get("pwd") or "").strip()
    ps_ = pan.parse_share(url_, pwd_)
    if not ps_:
        h._json(400, {"error": "无法识别 123 分享链接"})
        return True
    h._json(200, {"ok": True, **ps_})
    return True


def _h_share_list(h, path, method, q, body, mg):
    sc_ = (q.get("shareCode") or [""])[0]
    rc_ = (q.get("receiveCode") or [""])[0]
    try:
        _dp_raw = int((q.get("depth") or ["3"])[0] or 3)
    except Exception:
        h._json(400, {"error": "depth 参数非法"})
        return True
    # D4-P2：depth 限定在合理区间，防止超大深度造成递归遍历资源耗尽。
    dp_ = max(1, min(10, _dp_raw))
    if not sc_:
        h._json(400, {"error": "shareCode 必填"})
        return True
    try:
        res_ = pan123.preview_share(sc_, rc_, depth=dp_)
    except Exception as e:
        res_ = {"success": False, "error": str(e), "tree": []}
    h._json(200, res_)
    return True


def _h_export(h, path, method, q, body, mg):
    keys = ("name", "keyword", "category", "media_type", "enabled", "archived",
            "interval_hours", "rename_regex", "rename_repl", "ep_template", "cron",
            "quality", "max_episodes_per_run", "season", "tmdb_id", "filter_expr",
            "episode_offset", "season_map")
    items = []
    for s in db.list_pan_subs():
        it = {k: s.get(k) for k in keys}
        try:
            it["release_override"] = release_calendar.get_movie_override(s.get("id")) or None
        except Exception:
            it["release_override"] = None
        items.append(it)
    h._json(200, {"ok": True, "count": len(items), "items": items})
    return True


def _h_import(h, path, method, q, body, mg):
    items = body.get("items")
    if not isinstance(items, list) or not items:
        h._json(400, {"ok": False, "error": "items 为空"})
        return True
    if len(items) > 500:
        h._json(400, {"ok": False, "error": "单次最多导入 500 条"})
        return True
    existing = set()
    try:
        for s in db.list_pan_subs():
            existing.add(((s.get("name") or "").strip(), str(s.get("category") or ""),
                          int(s.get("season") or 0), int(s.get("tmdb_id") or 0)))
    except Exception:
        pass
    created, skipped, errors, adjusted = 0, 0, [], []
    pending_ovr = []
    # M-24：整批写入包在单个 connx() 事务里（一次提交/回滚），不再逐条独立提交；
    # 顶层 ok 反映"零失败"——任一校验/写入出错即 ok=false，自动化不会误判成功。
    _SQL = ("INSERT INTO pan_sub(name,keyword,category,media_type,interval_hours,created,"
            "rename_regex,rename_repl,ep_template,cron,quality,max_episodes_per_run,"
            "season,archived,tmdb_id,filter_expr,enabled,episode_offset,season_map) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)")
    try:
        with db.connx() as _c:
            for idx, it in enumerate(items):
                if not isinstance(it, dict):
                    errors.append({"index": idx, "msg": "非对象条目，已跳过"})
                    continue
                nm = (it.get("name") or "").strip()
                kw = (it.get("keyword") or "").strip()
                if not nm or not kw:
                    errors.append({"name": nm, "msg": "缺少 name/keyword"})
                    continue
                try:
                    # F-P2-4：导入逐条复用创建接口的校验（分类/媒体类型/数值范围/模板），
                    # 非法条目记入 errors 并跳过——旧实现原样入库会生成 EMBY/<非法分类>
                    # 目标目录，archived=2 等值也会让调度语义失真。
                    category, _ce = _category_field(it)
                    if _ce:
                        errors.append({"name": nm, "msg": _ce})
                        continue
                    media_type, _me = _media_type_field(it)
                    if _me:
                        errors.append({"name": nm, "msg": _me})
                        continue
                    rel_ovr, _roe = release_calendar.validate_movie_date(
                        it.get("release_override"))
                    if _roe:
                        errors.append({"name": nm, "msg": _roe})
                        continue
                    season, _se = _int_field(it, "season", 0, 0, 10000)
                    if _se:
                        errors.append({"name": nm, "msg": _se})
                        continue
                    tmdb_id, _te = _int_field(it, "tmdb_id", 0, 0, 2147483647)
                    if _te:
                        errors.append({"name": nm, "msg": _te})
                        continue
                    max_ep_v, _mpe = _int_field(it, "max_episodes_per_run", 0, 0, 100000)
                    if _mpe:
                        errors.append({"name": nm, "msg": _mpe})
                        continue
                    archived_v, _ar = _int_field(it, "archived", 0, 0, 1)
                    if _ar:
                        errors.append({"name": nm, "msg": _ar})
                        continue
                    episode_offset_v, _eo = _int_field(
                        it, "episode_offset", 0, -100000, 100000)
                    if _eo:
                        errors.append({"name": nm, "msg": _eo})
                        continue
                    season_map_v, _sme = _season_map_field(it.get("season_map"))
                    if _sme:
                        errors.append({"name": nm, "msg": _sme})
                        continue
                    _rerr = _validate_rename_regex(it.get("rename_regex"))
                    if _rerr:
                        errors.append({"name": nm, "msg": _rerr})
                        continue
                    _eerr = _validate_ep_template(it.get("ep_template"))
                    if _eerr:
                        errors.append({"name": nm, "msg": _eerr})
                        continue
                    # 与单条创建同口径夹取：0/负值会让 is_due 恒真（每 tick 都跑），
                    # 超大值等于永不重跑，都会让调度语义失真。
                    try:
                        _iv_val = it.get("interval_hours", 3)
                        # 注意不要写成 `or 3`：0 是"非法值"需要被夹到 1 并上报，
                        # 先被 or 吞成 3 就静默改了用户配置。
                        _iv_raw = 3 if _iv_val is None or _iv_val == "" else int(_iv_val)
                    except Exception:
                        _iv_raw = 3
                    interval_h = max(1, min(8760, _iv_raw))
                    if _iv_raw != interval_h:
                        adjusted.append({"name": nm, "field": "interval_hours",
                                         "from": _iv_raw, "to": interval_h})
                    key = (nm, str(category), season, tmdb_id)
                    if key in existing:
                        skipped += 1
                        continue
                    quality = it.get("quality") or "2160p"
                    if quality not in ("2160p", "1080p", "auto"):
                        quality = "2160p"
                    cron = (it.get("cron") or "").strip()
                    if cron and not schedule.cron_valid(cron):
                        errors.append({"name": nm, "msg": "cron 语法无效: " + cron})
                        continue
                    _fe = (it.get("filter_expr") or "").strip()
                    if _fe:
                        _ok, _err = rulesets.validate(_fe)
                        if not _ok:
                            errors.append({"name": nm, "msg": "filter_expr 语法错误: " + _err})
                            continue
                    try:
                        _enabled = 1 if int(it.get("enabled", 1)) else 0
                    except Exception:
                        _enabled = 1
                    _cur = _c.execute(_SQL, (
                        nm, kw, category, media_type,
                        interval_h, db.now(),
                        (it.get("rename_regex") or None), (it.get("rename_repl") or None),
                        (it.get("ep_template") or None), (cron or None),
                        quality, max_ep_v,
                        season, archived_v, tmdb_id,
                        _fe, _enabled, episode_offset_v, season_map_v))
                    if media_type == "movie" and rel_ovr:
                        try:
                            _new_id = int(_cur.lastrowid or 0)
                        except Exception:
                            _new_id = 0
                        if _new_id > 0:
                            pending_ovr.append((_new_id, rel_ovr, nm))
                    existing.add(key)
                    created += 1
                except Exception as e:
                    errors.append({"name": nm, "msg": str(e)})
    except Exception as e:
        # 事务级失败：connx 已整体回滚，顶层 ok=false。
        errors.append({"msg": "import transaction failed: %s" % e})
    else:
        for _osid, _odate, _oname in pending_ovr:
            _d, _oe = release_calendar.set_movie_override(_osid, _odate)
            if _oe:
                # 覆盖写入失败时回滚新建的订阅，避免重复导入被去重跳过而永久丢失覆盖。
                try:
                    db.del_pan_sub(int(_osid))
                    created -= 1
                except Exception:
                    pass
                errors.append({"name": _oname, "msg": "release_override: " + _oe})
    h._json(200, {"ok": len(errors) == 0, "created": created,
                  "skipped": skipped, "adjusted": adjusted, "errors": errors})
    return True


def _h_sub_detail(h, path, method, q, body, mg):
    sid = int(mg.group(1))
    sub_ = db.get_pan_sub(sid)
    if not sub_:
        h._json(404, {"ok": False, "error": "not found"})
        return True
    completion = {}
    computing = False
    # M-08 / A-21：detail 单飞；请求线程不再阻塞等待结果——
    #   · future 未完成 → computing=True（有缓存则先回缓存），前端轮询；
    #   · future 已完成 → 取结果并写短缓存；
    #   · 池满(fut=None) → computing=True（有缓存回缓存）。
    try:
        fut = _detail_future(sid, sub_)
    except Exception:
        fut = None
    if fut is None:
        computing = True
        _cached = _detail_cache_get(sid)
        if _cached is not None:
            completion = _cached
    elif fut.done():
        try:
            _d = fut.result(timeout=0) or {}
            completion = _d.get("completion") or {}
            _detail_cache_put(sid, completion)
        except Exception:
            computing = True
            _cached = _detail_cache_get(sid)
            if _cached is not None:
                completion = _cached
    else:
        computing = True
        _cached = _detail_cache_get(sid)
        if _cached is not None:
            completion = _cached
    jobs = []
    try:
        rows = db.list_jobs_by_sid(sid, 12)
        if not rows:
            rows = [r for r in db.list_jobs(300)
                    if r.get("kind") == "pan_run" and (r.get("target") or "") == (sub_.get("name") or "")]
        for r in rows[:8]:
            jobs.append({"id": r.get("id"), "ts": r.get("ts"), "status": r.get("status"),
                         "message": r.get("message")})
    except Exception:
        pass
    _release = None
    if str(sub_.get("media_type") or "tv").strip().lower() == "movie":
        try:
            _release = release_calendar.movie_entry_for(sub_)
        except Exception:
            _release = None
    h._json(200, {"ok": True, "sub": sub_, "completion": completion,
                  "release": _release,
                  "computing": computing, "jobs": jobs})
    return True


def _q_override(q, key, cur):
    """查询参数覆盖：key 不存在回退 cur；显式空串表示清空该规则（None）。"""
    if not isinstance(q, dict) or key not in q:
        return cur
    v = q.get(key)
    if isinstance(v, (list, tuple)):
        v = v[0] if v else ""
    v = "" if v is None else str(v)
    return v or None


def _h_sub_rename_preview(h, path, method, q, body, mg):
    """只读预览某订阅在 123 上的重命名结果（apply=False：不建目录/不改名/不移动/不删除）。

    查询参数 ep_template/rename_regex/rename_repl 可覆盖库中未保存的编辑值：
    覆盖优先于 DB；key 不存在回退 DB；显式空串表示清空。
    """
    sid = int(mg.group(1))
    sub_ = db.get_pan_sub(sid)
    if not sub_:
        h._json(404, {"ok": False, "error": "not found"})
        return True
    _tpl = _q_override(q, "ep_template", sub_.get("ep_template") or None)
    _rx = _q_override(q, "rename_regex", sub_.get("rename_regex") or None)
    _repl = _q_override(q, "rename_repl", sub_.get("rename_repl"))
    for _f, _v, _fn in (("rename_regex", _rx, _validate_rename_regex),
                        ("ep_template", _tpl, _validate_ep_template)):
        _verr = _fn(_v)
        if _verr:
            h._json(400, {"ok": False, "error": _verr})
            return True
    try:
        r = normalize.reorganize_show(
            sub_.get("category") or "剧集", sub_.get("name") or "",
            year=None, apply=False,
            template=_tpl,
            rename_regex=_rx,
            rename_repl=_repl,
            sub=sub_)
        h._json(200, {"ok": bool(r.get("ok")), "msg": r.get("msg") or "",
                      "plans": r.get("plans") or []})
    except Exception as e:
        log.err("subs.rename_preview", e, "sid=%s" % sid)
        h._json(500, {"ok": False, "error": safe_err(e)})
    return True


def _h_cron_preview(h, path, method, q, body, mg):
    expr = str((body.get("cron") if method == "POST" else (q.get("cron") or [""])[0]) or "").strip()
    try:
        cnt = int(body.get("count") if method == "POST" else (q.get("count") or ["5"])[0])
    except Exception:
        cnt = 5
    cnt = max(1, min(10, cnt))
    valid = schedule.cron_valid(expr)
    runs = schedule.next_runs(expr, cnt) if valid else []
    resp = {"ok": True, "valid": valid, "cron": expr, "runs": runs}
    if valid and not runs:
        resp["note"] = "未来数年内无命中或已超出预览范围"
    h._json(200, resp)
    return True


def _h_discover(h, path, method, q, body, mg):
    kind = (q.get("kind") or ["trending"])[0]
    if kind not in ("trending", "on_the_air", "popular"):
        kind = "trending"
    media = (q.get("media") or ["all"])[0]
    if media not in ("all", "movie", "tv"):
        media = "all"
    try:
        page = int((q.get("page") or ["1"])[0])
    except Exception:
        page = 1
    page = max(1, min(500, page))
    try:
        data = tmdb.discover(kind, page, media)
    except Exception:
        data = {"results": [], "page": page, "total_pages": 0, "note": "发现服务暂不可用"}
    h._json(200, data)
    return True


def _h_tmdb_detail(h, path, method, q, body, mg):
    try:
        tmdb_id = int((q.get("tmdb_id") or ["0"])[0] or 0)
    except Exception:
        tmdb_id = 0
    mt = (q.get("media_type") or ["tv"])[0]
    if mt not in ("movie", "tv"):
        mt = "tv"
    title = (q.get("title") or [""])[0]
    try:
        d = tmdb.details(title, mt, tmdb_id)
    except Exception:
        d = {}
    h._json(200, {"ok": bool(d), "detail": d})
    return True


# ── P0-2：重复订阅盘点与整理 ────────────────────────────────────────────────
# 背景：创建期去重上线前，同一部剧可被重复创建（线上曾出现银魂 ×9、史莱姆 ×2）。
# 这些订阅抢同一份全局并发槽（SCHED_MAX_WORKERS=3），互相拖慢甚至超时。
def _dup_groups(subs):
    """按「同 name+category+media_type+season」分组，只返回 >1 条的组。

    两个必须纠正的口径问题：
    1. **season 必须参与比较**。同一部剧常按季拆成多条订阅（银魂 season 1..11 各一条）。
       只按剧名分组会把它们全部判成"重复"，dedupe 一执行就把后面几季的补集停掉 ——
       那是覆盖范围损失，不是清理。season=0（不限季/全季）与具体季号视为不同订阅。
    2. **不能只按 tmdb_id 分组**。线上大量订阅 tmdb_id=0（未匹配），同一部剧会出现
       "一条带 tmdb、一条不带"的组合，按 tmdb 分组会把它们拆到两个组里而漏判。
       因此以 name+category+media_type+season 为主键；只有当同组内出现 ≥2 个不同的
       非零 tmdb_id（同名不同剧）时才按 tmdb_id 再拆一次。
    """
    buckets = {}
    for s in subs:
        nm = str(s.get("name") or "").strip()
        cat = str(s.get("category") or "").strip()
        mt = str(s.get("media_type") or "").strip()
        try:
            tid = int(s.get("tmdb_id") or 0)
        except Exception:
            tid = 0
        try:
            sn = int(s.get("season") or 0)
        except Exception:
            sn = 0
        key = (nm, cat, mt, sn) if nm else ("#tmdb", str(tid), "", sn)
        buckets.setdefault(key, []).append(s)
    groups = {}
    for key, rows in buckets.items():
        if len(rows) < 2:
            continue
        real = set()
        for r in rows:
            try:
                _t = int(r.get("tmdb_id") or 0)
            except Exception:
                _t = 0
            if _t:
                real.add(_t)
        if len(real) <= 1:
            groups[key] = rows
            continue
        for t in sorted(real):
            part = []
            for r in rows:
                try:
                    _t = int(r.get("tmdb_id") or 0)
                except Exception:
                    _t = 0
                if _t == t:
                    part.append(r)
            if len(part) > 1:
                groups[key + ("#tmdb", str(t))] = part
    return groups


def _dup_row(s):
    """单条订阅的整理视图：带 completion 缓存快照（只读，不触发扫描）。"""
    try:
        comp = substat.get_cached_completion(substat.completion_key(s)) or {}
    except Exception:
        comp = {}
    return {"id": int(s.get("id") or 0), "name": s.get("name") or "",
            "category": s.get("category") or "", "media_type": s.get("media_type") or "",
            "tmdb_id": int(s.get("tmdb_id") or 0),
            "season": int(s.get("season") or 0),
            "enabled": int(s.get("enabled") or 0), "archived": int(s.get("archived") or 0),
            "interval_hours": int(s.get("interval_hours") or 0),
            "last_run": s.get("last_run") or "", "last_status": s.get("last_status") or "",
            "fail_count": int(s.get("fail_count") or 0),
            "existing": int(comp.get("existing") or 0),
            "expected": int(comp.get("expected") or 0),
            "complete": bool(comp.get("complete"))}


def _dup_keep_rank(row):
    """保留优先级：库内集数多 → last_run 新 → id 小（越小越靠前）。"""
    return (-int(row.get("existing") or 0),
            -int((row.get("last_run") or "").replace("-", "").replace(":", "").replace(" ", "") or 0),
            int(row.get("id") or 0))


def _h_sub_dups(h, path, method, q, body, mg):
    """GET /api/pan/subscriptions/duplicates：只读盘点重复订阅。"""
    subs = db.list_pan_subs(order="id DESC")
    out = []
    for key, rows in _dup_groups(subs).items():
        items = sorted((_dup_row(s) for s in rows), key=_dup_keep_rank)
        out.append({"key": "|".join(str(x) for x in key),
                    "name": items[0].get("name") or "",
                    "season": items[0].get("season") or 0,
                    "count": len(items),
                    "active": len([x for x in items if not x.get("archived")]),
                    "keep_id": items[0].get("id"),
                    "items": items})
    out.sort(key=lambda g: (-int(g.get("count") or 0), g.get("name") or ""))
    h._json(200, {"ok": True, "groups": out, "total_groups": len(out),
                  "total_subs": sum(int(g.get("count") or 0) for g in out)})
    return True


def _h_sub_dedupe(h, path, method, q, body, mg):
    """POST /api/pan/subscriptions/dedupe：每组只留一条，其余归档（enabled=0, archived=1）。

    默认 dry_run=true 只返回计划；真实执行需 confirm=true。
    可用 body.ids 限定只处理这些订阅所在的组。
    """
    _dry = body.get("dry_run")
    dry = True if _dry is None else _flag(_dry)
    if not dry and not _flag(body.get("confirm")):
        h._json(400, {"ok": False, "error": "执行写操作必须 confirm=true"})
        return True
    _ids = body.get("ids")
    only = set()
    if isinstance(_ids, list):
        for x in _ids:
            try:
                only.add(int(x))
            except Exception:
                pass
    subs = db.list_pan_subs(order="id DESC")
    plans = []
    for key, rows in _dup_groups(subs).items():
        items = sorted((_dup_row(s) for s in rows), key=_dup_keep_rank)
        if only and not (only & {int(x.get("id") or 0) for x in items}):
            continue
        keep = items[0]
        drop = [x for x in items[1:] if not x.get("archived")]
        plans.append({"name": keep.get("name") or "", "keep_id": keep.get("id"),
                      "keep_existing": keep.get("existing"),
                      "archive_ids": [x.get("id") for x in drop],
                      "skipped_archived": [x.get("id") for x in items[1:] if x.get("archived")]})
    done = []
    if not dry:
        for p in plans:
            for sid_ in p["archive_ids"]:
                try:
                    db.update_pan_sub(int(sid_), enabled=0, archived=1)
                    done.append(int(sid_))
                except Exception as e:
                    log.err("subs.dedupe", e, "sid=%s" % sid_)
    h._json(200, {"ok": True, "dry_run": dry, "groups": len(plans),
                  "archived": done if not dry else [],
                  "planned": sum(len(p["archive_ids"]) for p in plans),
                  "plans": plans})
    return True


def _h_episode_corrections(h, path, method, q, body, mg):
    """列出已学习的人工集号纠偏（可按剧名/来源/启停筛选）。"""
    try:
        limit = max(1, min(1000, int((q.get("limit") or ["200"])[0] or 200)))
    except Exception:
        limit = 200
    raw_enabled = str((q.get("enabled") or ["all"])[0] or "all").strip().lower()
    enabled = None
    if raw_enabled in ("1", "true", "yes", "on"):
        enabled = True
    elif raw_enabled in ("0", "false", "no", "off"):
        enabled = False
    items = db.list_episode_corrections(
        limit=limit,
        query=str((q.get("q") or [""])[0] or ""),
        source=str((q.get("source") or [""])[0] or ""),
        enabled=enabled,
        show_key=str((q.get("show_key") or [""])[0] or ""))
    h._json(200, {"ok": True, "items": items, "count": len(items),
                  "facets": db.episode_correction_facets()})
    return True


def _h_episode_correction_update(h, path, method, q, body, mg):
    """启用/停用一条纠偏；停用后 Resolver 不再读取它。"""
    try:
        cid = int(mg.group(1))
    except Exception:
        h._json(400, {"ok": False, "error": "纠偏 id 无效"})
        return True
    if "enabled" not in body:
        h._json(400, {"ok": False, "error": "enabled 必填"})
        return True
    enabled = str(body.get("enabled")).strip().lower() in ("1", "true", "yes", "on")
    ok = db.set_episode_correction_enabled(cid, enabled)
    h._json(200, {"ok": bool(ok), "enabled": 1 if enabled else 0})
    return True


def _h_episode_correction_delete(h, path, method, q, body, mg):
    ok = db.del_episode_correction(int(mg.group(1)))
    h._json(200, {"ok": bool(ok)})
    return True


def _ec_base_counts(sub):
    """订阅当前季集数基线：现有 season_map 优先，其次 TMDB。"""
    base = episode_numbering.effective_season_map(sub)
    if base:
        return base, "现有季图"
    base = episode_numbering.tmdb_counts(sub)
    if base:
        return base, "TMDB"
    return {}, ""


def _h_episode_correction_suggestions(h, path, method, q, body, mg):
    """按纠偏记录反推 season_map，并匹配同剧订阅给出可应用的候选。"""
    try:
        limit = max(1, min(1000, int((q.get("limit") or ["200"])[0] or 200)))
    except Exception:
        limit = 200
    show_key = str((q.get("show_key") or [""])[0] or "").strip()
    rules = db.list_episode_corrections(limit=1000, enabled=True, show_key=show_key)
    groups = {}
    for r in rules:
        groups.setdefault(str(r.get("show_key") or ""), []).append(r)
    subs = [s for s in db.list_pan_subs() if not int(s.get("archived") or 0)]
    out, seen = [], set()
    for key, group in groups.items():
        if not key:
            continue
        show_name = next((str(r.get("show_name") or "") for r in group
                          if str(r.get("show_name") or "").strip()), key)
        for sub in subs:
            try:
                if key not in episode_numbering.show_keys(sub):
                    continue
            except Exception:
                continue
            target = int(sub.get("season") or 0)
            if target < 2 or str(sub.get("media_type") or "tv") == "movie":
                continue
            base, base_src = _ec_base_counts(sub)
            got = episode_learning.infer_season_map(
                group, target, base_counts=base, base_source=base_src)
            if not got:
                continue
            sig = (int(sub.get("id") or 0), got["season_map"])
            if sig in seen:
                continue
            seen.add(sig)
            try:
                existing = episode_numbering.normalize_season_map(
                    sub.get("season_map") or "")
            except Exception:
                existing = ""
            out.append({
                "show_key": key,
                "show_name": show_name or str(sub.get("name") or ""),
                "subscription_id": int(sub.get("id") or 0),
                "subscription_name": str(sub.get("name") or ""),
                "category": str(sub.get("category") or ""),
                "season": target,
                "current_season_map": str(sub.get("season_map") or ""),
                "season_map": got["season_map"],
                "season_map_text": got["season_map_text"],
                "counts": {str(k): v for k, v in sorted(got["counts"].items())},
                "confidence": got["confidence"],
                "support": got["support"],
                "hits": got["hits"],
                "reason": got["reason"],
                "evidence": got["evidence"],
                "current_source": got["current_source"],
                "already": bool(existing and existing == got["season_map"]),
            })
    out.sort(key=lambda x: (x.get("already") is True, -int(x.get("hits") or 0),
                            x.get("show_name") or "", x.get("subscription_id") or 0))
    h._json(200, {"ok": True, "items": out[:limit], "count": min(len(out), limit)})
    return True


def _h_episode_correction_apply(h, path, method, q, body, mg):
    """把反推/手改的 season_map 应用到指定订阅。"""
    try:
        sid = int(body.get("subscription_id") or 0)
    except Exception:
        sid = 0
    sub = db.get_pan_sub(sid) if sid > 0 else None
    if not sub:
        h._json(404, {"ok": False, "error": "订阅不存在"})
        return True
    raw = body.get("season_map")
    if "season_map" not in body:
        key = str(body.get("show_key") or "").strip()
        rules = db.list_episode_corrections(limit=1000, enabled=True, show_key=key)
        base, base_src = _ec_base_counts(sub)
        got = episode_learning.infer_season_map(
            rules, int(sub.get("season") or 0), base_counts=base,
            base_source=base_src)
        if not got:
            h._json(400, {"ok": False, "error": "纠偏证据不足，无法反推 season_map"})
            return True
        raw = got["season_map"]
    elif not str(raw).strip():
        h._json(400, {"ok": False, "error": "season_map 不能为空"})
        return True
    sm, err = _season_map_field(raw)
    if err:
        h._json(400, {"ok": False, "error": err})
        return True
    db.update_pan_sub(sid, season_map=sm)
    h._json(200, {"ok": True, "subscription_id": sid,
                  "name": str(sub.get("name") or ""), "season_map": sm})
    return True


def _h_season_diagnosis(h, path, method, q, body, mg):
    """诊断单个订阅的 TMDB/库内季结构（只读）。"""
    try:
        sid = int((q.get("sid") or ["0"])[0] or 0)
    except Exception:
        sid = 0
    sub = db.get_pan_sub(sid) if sid > 0 else None
    if not sub:
        h._json(404, {"ok": False, "error": "订阅不存在"})
        return True
    h._json(200, {"ok": True, "result": season_diagnosis.diagnose(sub)})
    return True


def _h_season_diagnosis_apply(h, path, method, q, body, mg):
    """把诊断建议的 season_map 写入订阅（需显式传 season_map，不在后端猜测）。"""
    try:
        sid = int(body.get("subscription_id") or 0)
    except Exception:
        sid = 0
    sub = db.get_pan_sub(sid) if sid > 0 else None
    if not sub:
        h._json(404, {"ok": False, "error": "订阅不存在"})
        return True
    if "season_map" not in body:
        h._json(400, {"ok": False, "error": "season_map 必填"})
        return True
    raw = body.get("season_map")
    if not str(raw).strip():
        h._json(400, {"ok": False, "error": "season_map 不能为空"})
        return True
    sm, err = _season_map_field(raw)
    if err:
        h._json(400, {"ok": False, "error": err})
        return True
    db.update_pan_sub(sid, season_map=sm)
    h._json(200, {"ok": True, "subscription_id": sid,
                  "name": str(sub.get("name") or ""), "season_map": sm})
    return True


_RE_EC_ID = re.compile(r"^/api/pan/episode_corrections/(\d+)$")
_ROUTES = [
    ("GET", "/api/pan/episode_corrections", _h_episode_corrections),
    ("GET", "/api/pan/episode_corrections/suggestions", _h_episode_correction_suggestions),
    ("POST", "/api/pan/episode_corrections/apply", _h_episode_correction_apply),
    ("POST", _RE_EC_ID, _h_episode_correction_update),
    ("DELETE", _RE_EC_ID, _h_episode_correction_delete),
    ("GET", "/api/pan/season_diagnosis", _h_season_diagnosis),
    ("POST", "/api/pan/season_diagnosis/apply", _h_season_diagnosis_apply),
    ("GET", "/api/pan/progress", _h_progress),
    ("GET", "/api/notifications", _h_notifications),
    ("POST", "/api/notifications/read", _h_notif_read),
    ("GET", "/api/pan/subscriptions/posters", _h_posters),
    ("GET", "/api/pan/subscriptions/summary", _h_summary),
    ("GET", "/api/pan/subscriptions/duplicates", _h_sub_dups),
    ("POST", "/api/pan/subscriptions/dedupe", _h_sub_dedupe),
    ("GET", "/api/pan/subscriptions", _h_sub_list),
    ("POST", "/api/pan/subscriptions", _h_sub_create),
    ("DELETE", _RE_SUB_ID, _h_sub_delete),
    (("POST", "PUT"), _RE_SUB_ID, _h_sub_update),
    ("POST", _RE_SUB_RUN, _h_sub_run),
    ("GET", _RE_SUB_PLAN, _h_sub_plan),
    ("POST", "/api/pan/transfer", _h_transfer),
    ("GET", "/api/pan/ep_preview", _h_ep_preview),
    ("GET", "/api/pan/guess_category", _h_guess_category),
    ("POST", "/api/pan/share/parse", _h_share_parse),
    ("GET", "/api/pan/share/list", _h_share_list),
    ("POST", "/api/pan/subscriptions/batch/plan", _h_batch_plan),
    ("GET", "/api/pan/subscriptions/batch/plan/status", _h_batch_plan_status),
    ("POST", "/api/pan/subscriptions/batch/plan/cancel", _h_batch_plan_cancel),
    ("POST", "/api/pan/subscriptions/batch/run", _h_batch_run),
    ("POST", "/api/pan/subscriptions/batch/enable", _h_batch_enable),
    ("POST", "/api/pan/subscriptions/batch/delete", _h_batch_delete),
    ("POST", ("/api/pan/subscriptions/stop", "/api/pan/subscriptions/cancel"), _h_sub_stop),
    ("POST", ("/api/pan/transfer/stop", "/api/pan/transfer/cancel"), _h_transfer_stop),
    ("GET", "/api/pan/subscriptions/export", _h_export),
    ("POST", "/api/pan/subscriptions/import", _h_import),
    ("GET", _RE_SUB_DETAIL, _h_sub_detail),
    ("GET", _RE_SUB_PREVIEW, _h_sub_rename_preview),
    (("GET", "POST"), "/api/cron/preview", _h_cron_preview),
    ("GET", "/api/discover", _h_discover),
    ("GET", "/api/tmdb/detail", _h_tmdb_detail),
]


def _route_match(matcher, path):
    """匹配器：str 精确路径 / tuple(str) 多精确路径 / 编译正则(fullmatch)。
    命中返回 (True, match|None)，否则 (False, None)。"""
    if isinstance(matcher, str):
        return (path == matcher), None
    if isinstance(matcher, tuple):
        return (path in matcher), None
    m = matcher.fullmatch(path)
    return (m is not None), m


def handle(h, path, method, q, body):
    """遍历有序路由表：首个 method+path 命中即调用并返回 True；全不命中返回 False（交由上层 404）。"""
    for _methods, _matcher, _fn in _ROUTES:
        if isinstance(_methods, str):
            if method != _methods:
                continue
        else:
            if method not in _methods:
                continue
        _hit, _mg = _route_match(_matcher, path)
        if not _hit:
            continue
        _fn(h, path, method, q, body, _mg)
        return True
    return False
