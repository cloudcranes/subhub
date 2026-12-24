"""定时调度（P1）：每 60s 检查到期订阅；支持每订阅独立「间隔小时」或 cron；
并发执行（线程池+上限）；失败指数退避（next_retry 未到则跳过）。AUTO=1 才自动执行。

调度公平性：按 last_run 最早优先，而不是按 id 倒序；每轮只在有空闲 worker 时
提交新任务，避免一次把全部积压订阅塞进队列。运行租约用于跨进程防重复。
"""
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from core import config, db, quota, log
from core.state import AUTO_STATE, HERE
from services import transfer, schedule, guards, substat, release_calendar, inspection, mp_sync

try:
    _MAX = max(1, int(config.g("SCHED_MAX_WORKERS", "3") or 3))
except Exception:
    _MAX = 3
_EXEC = ThreadPoolExecutor(max_workers=_MAX)
_RUNNING = set()


def _log(msg):
    """A-26：调度层日志统一走 core.log（同一轮转/跨进程锁），禁止直接 open app.log。"""
    try:
        log.info("sched", msg)
    except Exception:
        pass
    try:
        print("sched " + str(msg), flush=True)
    except Exception:
        pass


def persist_metrics_tick(tick):
    """每 5 个 tick 把进程内指标快照落库一次（重启后仍可查看上次启动累计）。"""
    if tick % 5 != 1:
        return False
    try:
        from core import metrics as _mx
        return bool(_mx.persist())
    except Exception as e:
        _log("metrics persist error: %r" % (e,))
        return False


def _tick_seconds():
    try:
        return max(10, int(config.g("SCHED_TICK_SECONDS", "60") or 60))
    except Exception:
        return 60


def _done_interval():
    """完成态降频后的最小间隔（小时），可用 SUB_DONE_INTERVAL_HOURS 覆盖。"""
    try:
        return max(1, int(config.g("SUB_DONE_INTERVAL_HOURS", "12") or 12))
    except Exception:
        return 12


# completion_key -> last_run：completion 缓存 TTL 只有 120s，而调度每 60s 一轮。
# 若每次都依赖缓存命中，降频会时灵时不灵；按 last_run 记住已确认的完成态，
# 直到该订阅再跑一轮（last_run 变化）或名称/分类/季号被改（key 变化）才重新判定。
_DONE_MEMO = {}


def _effective_interval(sub):
    """已播集齐但仍有未播（或库内多集）时拉长有效间隔，避免每轮空转。

    只读 completion 缓存，不触发 TMDB/盘面扫描；缓存未命中且无记忆时用原周期。
    真完结（future=0 且 extra=0）不降频：下一轮成功运行后会自动归档。
    """
    try:
        base = int(sub.get("interval_hours", 3) or 3)
    except Exception:
        base = 3
    lr = str(sub.get("last_run") or "")
    try:
        ck = substat.completion_key(sub)
        if _DONE_MEMO.get(ck) == lr:
            return max(base, _done_interval())
        c = substat.get_cached_completion(ck) or {}
        if c.get("complete") and (int(c.get("future") or 0) > 0 or int(c.get("extra") or 0) > 0):
            if len(_DONE_MEMO) > 4096:
                _DONE_MEMO.clear()
            _DONE_MEMO[ck] = lr
            return max(base, _done_interval())
    except Exception:
        pass
    return base


def refresh_workers():
    global _EXEC, _MAX
    try:
        new = max(1, int(config.g("SCHED_MAX_WORKERS", "3") or 3))
    except Exception:
        return
    if new == _MAX:
        return
    running_before = len(_RUNNING)
    old_max = _MAX
    old_exec = _EXEC
    _EXEC = ThreadPoolExecutor(max_workers=new)
    _MAX = new
    # A-25：调小并发时旧池若 wait=True 会阻塞调用方（如 /api/settings 保存）直到所有长任务结束。
    # 改为 wait=False + cancel_futures：立即返回；丢弃尚未启动的排队任务（取消排队，避免与新池叠加超发），
    # 运行中的旧任务继续在旧池自然结束；_submit 用 len(_RUNNING)>=_MAX 判限，仍在跑的旧任务计入 _RUNNING，
    # 因此新旧池不会叠加超发。调用方（/api/settings）不再被长任务阻塞。
    try:
        old_exec.shutdown(wait=False, cancel_futures=True)
    except TypeError:
        # Python 3.8 及以下无 cancel_futures 参数，退化为非阻塞关闭（排队任务无法主动取消）。
        try:
            old_exec.shutdown(wait=False)
        except Exception:
            pass
    except Exception:
        pass
    _log("refresh_workers %d->%d running_before=%d running_after=%d"
         % (old_max, new, running_before, len(_RUNNING)))


def _submit(sid):
    if sid in _RUNNING or len(_RUNNING) >= _MAX:
        return False
    # （M-07）与 api/subs 共用活跃集判重：同一订阅已由手动/批量执行占位则跳过，
    # 避免调度与 API 在同一窗口对同一订阅双投递，导致一方预建 queued 行永久卡住。
    if not transfer.claim_active(sid):
        return False
    _RUNNING.add(sid)

    def _wrap():
        _t0 = time.time()
        # （M-06）先占进程级全局运行槽，避免调度与 API 手动执行叠加把系统打满。
        if not quota.acquire(timeout=0):
            _log("global slot acquire failed sid=%s, skip this round" % sid)
            _RUNNING.discard(sid)
            transfer.release_active(sid)
            return
        try:
            transfer._run_pan(sid, True)
        except Exception as e:
            _log("run error sid=%s: %r" % (sid, e))
        finally:
            try:
                quota.release()
            except Exception:
                pass
            # （M-03）记录派发总耗时并按上限告警：一次卡死/超长的运行会占用并发槽，
            # 这里把耗时暴露到指标，便于面板观察最长运行与超时趋势。
            try:
                _dur = (time.time() - _t0) * 1000.0
                try:
                    from core import metrics
                    metrics.observe("run_dispatch_ms", _dur)
                except Exception:
                    pass
                try:
                    _lim = transfer.run_max_seconds()
                except Exception:
                    _lim = 5400
                if _dur > _lim * 1000:
                    _log("run over limit sid=%s dur=%.0fms limit=%ss" % (sid, _dur, _lim))
            except Exception:
                pass
            _RUNNING.discard(sid)
            transfer.release_active(sid)

    try:
        _EXEC.submit(_wrap)
        return True
    except Exception as e:
        _RUNNING.discard(sid)  # 提交失败必须回滚占位，否则该 sid 永久卡在 _RUNNING
        transfer.release_active(sid)
        _log("submit failed sid=%s: %r" % (sid, e))
        return False


def _scheduler():
    # D1-P2-15：ttl_cleanup 内含 CD2 网络调用，可能阻塞数秒。放到独立后台线程做，
    # 绝不阻塞调度主循环（否则一次慢 CD2 会让整 tick 停滞、cron 漏跑）。
    def _ttl_loop():
        while True:
            try:
                guards.ttl_cleanup()
            except Exception as e:
                try:
                    _log("ttl_cleanup error: %r" % (e,))
                except Exception:
                    pass
            # 约每 10 分钟清理一次
            time.sleep(600)
    try:
        threading.Thread(target=_ttl_loop, name="ttl_cleanup", daemon=True).start()
    except Exception as e:
        _log("ttl_cleanup thread start failed: %r" % (e,))
    _tick = 0
    while True:
        try:
            _tick += 1
            # D1-P2-6：孤儿/残留租约清理不再只在启动期跑一次，改为周期性执行
            # （约每 10 分钟），及时回收崩溃进程遗留的 running 租约与僵尸 job。
            if _tick % 10 == 1:
                try:
                    db.cleanup_orphan_runs()
                except Exception as e:
                    _log("cleanup_orphan_runs error: %r" % (e,))

            # 可观测性：定期把进程内指标快照落库（service_meta），重启后保留上次启动累计
            persist_metrics_tick(_tick)

            # v2.45.0：定期订阅自愈检查（只生成计划，不自动改库；由用户在页面确认执行）
            try:
                from services import sub_heal as _heal
                _heal.maybe_run_scheduled()
            except Exception as e:
                _log("sub_heal tick error: %r" % (e,))

            # v2.47.0：追更日历后台刷新（TMDB 播出日期 + 库内已有集；不阻塞调度）
            try:
                release_calendar.maybe_refresh()
            except Exception as e:
                _log("calendar tick error: %r" % (e,))

            # v2.49.0：智能巡检摘要（只读已持久化状态，不阻塞调度）
            try:
                inspection.maybe_run_scheduled()
            except Exception as e:
                _log("inspection tick error: %r" % (e,))

            # v2.57.0：从 MoviePilot 同步订阅（唯一订阅来源；按间隔节流，不阻塞）
            try:
                mp_sync.maybe_run_scheduled()
            except Exception as e:
                _log("mp_sync tick error: %r" % (e,))

            if AUTO_STATE["auto"]:
                now = time.time()
                # 最早未运行优先；没有 last_run 的排在最前，避免新订阅饿死老订阅。
                for s in db.list_pan_subs(order="COALESCE(last_run,'') ASC, id ASC"):
                    if len(_RUNNING) >= _MAX:
                        break
                    if not s.get("enabled"):
                        continue
                    if int(s.get("archived") or 0):
                        # 归档 = 用户/自动归档已完结，不该再被调度（防御性：正常路径
                        # 归档时也会置 enabled=0，这里兜住"手工改库/旧数据"的组合）。
                        continue
                    try:
                        # 失败退避：未到 next_retry 直接跳过
                        nr = s.get("next_retry")
                        _ov_pre = None
                        if nr:
                            try:
                                if time.mktime(time.strptime(nr, "%Y-%m-%d %H:%M:%S")) > now:
                                    # v2.50.0：电影上映窗口守卫可能因覆盖/报告/设置变化提前到期，
                                    # 先让守卫判定；未到期或仍待上映则继续按 next_retry 休眠。
                                    if str(s.get("media_type") or "").strip().lower() == "movie":
                                        try:
                                            _ov_pre = release_calendar.sched_override(s, now)
                                        except Exception:
                                            _ov_pre = None
                                        if _ov_pre is not None:
                                            if not _ov_pre[0]:
                                                continue
                                            try:
                                                _woke = release_calendar.clear_pending_movie_wake(s, nr=nr)
                                            except Exception:
                                                _woke = False
                                            if not _woke:
                                                # next_retry 是失败退避/源站退避等普通退避，尊重它
                                                continue
                                            s["next_retry"] = ""
                                        elif release_calendar.is_movie_pending_wake(s, nr):
                                            # 守卫已不适用（已发行/已入库/报告异常/守卫关闭/改名）：
                                            # 清掉旧的待上映唤醒，交回常规调度与失败退避。
                                            try:
                                                release_calendar.clear_pending_movie_wake(s, nr=nr)
                                            except Exception:
                                                pass
                                            s["next_retry"] = ""
                                        else:
                                            continue
                                    else:
                                        continue
                            except Exception:
                                pass
                        # v2.47.0：开播感知调度优先（开播窗口加密轮询 / 停更休眠 / 开播到期）；
                        # 返回 None 时沿用既有 cron / 间隔 / 完成态降频逻辑。
                        _ov = _ov_pre
                        if _ov is None:
                            try:
                                _ov = release_calendar.sched_override(s, now)
                            except Exception:
                                _ov = None
                        if _ov is not None:
                            due, _reason = _ov
                        else:
                            due, _reason = schedule.is_due(s, now, interval=_effective_interval(s))
                        if due:
                            _submit(s["id"])
                    except Exception as e:
                        # 单条订阅出错只跳过这一条，不能中断当轮其余订阅
                        _log("tick error sid=%s: %r" % (s.get("id"), e))
        except Exception as e:
            _log("loop error: %r" % (e,))
        time.sleep(_tick_seconds())
