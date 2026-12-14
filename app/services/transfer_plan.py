"""预演结果缓存 / 后台刷新（A-32 facade 拆分 Phase A）。

本模块只迁入函数逻辑；全部可变全局（_PLAN_CACHE/_PLAN_DISK/_PLAN_FILE/_PLAN_LK/
_PLAN_POOL/_PLAN_BUSY/_PLAN_KEY_REV 等）仍留在 services.transfer，测试 monkeypatch
transfer 上的这些名字/函数必须继续生效。因此这里统一通过函数内 `import
services.transfer as _T` 访问 facade，且跨函数调用一律走 `_T.<name>`，不复制缓存、
不持有独立状态。模块顶层不 import transfer，避免 transfer ↔ transfer_plan 循环导入。
"""

import json
import os
import tempfile
import time


def _plan_key(sub):
    import services.transfer as _T
    # D2-P2-2：缓存键纳入 quality/keyword/enabled —— 订阅改清晰度或关键词后，
    # TTL 内的旧预演结果不应再被复用。
    return "|".join(str(x) for x in (
        _T._PLAN_KEY_REV, sub.get("id"), (sub.get("name") or "").strip(), sub.get("category") or "",
        sub.get("media_type") or "", int(sub.get("season") or 0), int(sub.get("tmdb_id") or 0),
        (sub.get("quality") or "").strip().lower(), (sub.get("keyword") or "").strip(),
        int(sub.get("enabled") if sub.get("enabled") is not None else 1),
        int(sub.get("episode_offset") or 0), (sub.get("season_map") or "").strip()))


def _plan_ttl():
    import services.transfer as _T
    try:
        return max(30, int(_T.config.g("PAN_PLAN_TTL", "900") or 900))
    except Exception:
        return 900


def _plan_disk_load():
    import services.transfer as _T
    with _T._PLAN_LK:
        if _T._PLAN_DISK is not None:
            return _T._PLAN_DISK
        try:
            with open(_T._PLAN_FILE, "r", encoding="utf-8") as f:
                _T._PLAN_DISK = json.load(f) or {}
        except Exception:
            _T._PLAN_DISK = {}
        return _T._PLAN_DISK


def _plan_disk_bound(d, maxn):
    """按条目 `_ts` 淘汰最旧的预演磁盘缓存，把条目数压到 maxn 以内（maxn<=0 不限制）。"""
    try:
        if not maxn or maxn <= 0 or len(d) <= maxn:
            return
        items = []
        for k, ent in d.items():
            ts = ent.get("_ts") if isinstance(ent, dict) else None
            try:
                ts = float(ts or 0)
            except Exception:
                ts = 0.0
            items.append((ts, k))
        items.sort(key=lambda x: x[0])
        for _ts, k in items[:len(d) - maxn]:
            d.pop(k, None)
    except Exception:
        pass


def _plan_disk_save(snapshot):
    """原子落盘快照。R5C-03：每次独立 mkstemp，避免并发写共用固定 `.tmp`。"""
    import services.transfer as _T
    try:
        _d = os.path.dirname(_T._PLAN_FILE) or "."
        os.makedirs(_d, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=_d, prefix=".plan.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(snapshot, f, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, _T._PLAN_FILE)
        except Exception:
            try:
                os.unlink(tmp)
            except Exception:
                pass
            raise
    except Exception:
        pass


def _plan_cache_get(key):
    import services.transfer as _T
    ent = _T._PLAN_CACHE.get(key)
    if not ent:
        with _T._PLAN_LK:
            de = _T._plan_disk_load().get(key)
        if de and isinstance(de, dict) and "v" in de:
            ent = (float(de.get("_ts") or 0), de.get("v"))
            _T._PLAN_CACHE[key] = ent
    if ent and ent[1] is not None:
        # D2-P2-3：瞬时失败态只在其短负缓存窗口内有效。
        _v = ent[1]
        if isinstance(_v, dict):
            _nt = _v.get("_neg_ttl")
            if _nt and time.time() - ent[0] >= float(_nt):
                return None
        return ent
    return None


def _plan_store(key, res):
    import services.transfer as _T
    try:
        # 无源/无候选/无识别集号/全是无哈希/上游异常……都是**终态**结果，一律缓存：
        # 只跳过「还没算完」的占位结果。原实现只缓存 ok 与 no_source，其它失败态每次
        # 轮询都会重新触发后台计算，前端永远停在「正在聚合候选（首次约需数十秒）」，
        # 同时把候选聚合+预览重跑一遍（线上 noepisode 的订阅就这样无限转圈）。
        if not isinstance(res, dict) or res.get("preparing"):
            return
        # D2-P2-3：瞬时失败态（上游异常/限流/无源等可能很快恢复）不长期缓存，
        # 只做很短的负缓存，避免上游恢复后预演仍返回旧失败结果；确定性终态仍正常缓存。
        _code = str(res.get("code") or "")
        _transient = bool(res.get("error")) and _code in (
            "source_error", "no_source", "no_candidate", "rate_limited", "upstream_error", "timeout")
        now = time.time()
        _T._PLAN_CACHE[key] = (now, res)
        # A-17：dict 的读-改-写（含淘汰）全程持锁；写完在锁内拷贝快照，落盘放到锁外，
        # 避免慢磁盘 IO 阻塞其它预览读取。
        # D2-P2-3：瞬时失败态只做短负缓存（PAN_PLAN_NEG_TTL，默认 60s），不落长 TTL。
        _neg = 60
        try:
            _neg = max(10, int(_T.config.g("PAN_PLAN_NEG_TTL", "60") or 60))
        except Exception:
            _neg = 60
        _v = dict(res)
        if _transient:
            _v["_neg_ttl"] = _neg
        with _T._PLAN_LK:
            d = _T._plan_disk_load()
            d[key] = {"_ts": now, "v": _v}
            try:
                _maxd = int(_T.config.g("PAN_PLAN_DISK_MAX", "512") or 512)
            except Exception:
                _maxd = 512
            _T._plan_disk_bound(d, _maxd)
            snapshot = dict(d)
        # R5C-03：并发 _plan_store 曾共用固定 `plan_cache.json.tmp`，两写者会截断/
        # 交叉写同一 inode（先 replace 的线程改名后另一线程仍在写）。改用独立 mkstemp。
        _plan_disk_save(snapshot)
    except Exception:
        pass


def _plan_invalidate(sub):
    """执行成功后失效该订阅的预演缓存（内存 + 磁盘）。

    F-P2-2：旧实现执行完不失效缓存，预演在 PAN_PLAN_TTL（默认 900s）内继续返回执行前
    的「可补 N 集」，与刚完成的结果长期不一致，用户容易重复点执行。
    """
    import services.transfer as _T
    try:
        key = _plan_key(sub)
    except Exception:
        return
    try:
        with _T._PLAN_LK:
            _T._PLAN_CACHE.pop(key, None)
            d = _T._plan_disk_load()
            if isinstance(d, dict) and key in d:
                d.pop(key, None)
                _plan_disk_save(dict(d))
    except Exception:
        pass


def _plan_bg(sub, key, api=False):
    import services.transfer as _T
    # A-11：check-add 在锁内完成，保证同一 key 只有一个后台计算在跑（并发请求不会重复起线程）。
    with _T._PLAN_BUSY_LK:
        if key in _T._PLAN_BUSY:
            return
        ent = _T._plan_cache_get(key)
        if ent and time.time() - ent[0] < _T._plan_ttl():
            return  # 已有新鲜缓存，无需后台重算
        _T._PLAN_BUSY.add(key)

    def _w():
        try:
            r = _T._plan_compute(sub, apply=False)
            _T._plan_store(key, r)
        except Exception as e:
            _T.log.err("transfer.plan_bg", e, "key=%s" % key[:80])
        finally:
            with _T._PLAN_BUSY_LK:
                _T._PLAN_BUSY.discard(key)

    # A-17：投递到固定大小线程池（默认 2，PAN_PLAN_WORKERS），而非每个 key 新建 daemon 线程，
    # 避免大量订阅同时刷新时瞬间创建大量线程。
    try:
        (_T._plan_api_pool() if api else _T._plan_pool()).submit(_w)
    except Exception as e:
        _T.log.err("transfer.plan_bg.submit", e, "key=%s" % key[:80])
        with _T._PLAN_BUSY_LK:
            _T._PLAN_BUSY.discard(key)


def _plan(sub, apply=False, blocking=True, fresh=False, api=False):
    """预演入口（带缓存）。

    - apply=True：执行，直接现算并回写缓存。
    - 预览：命中新鲜缓存→秒返回；有过期缓存→先返回旧的并后台刷新（stale-while-revalidate）；
      无缓存且 blocking=False → 立即返回 {preparing:True} 并后台计算（前端轮询）；
      无缓存且 blocking=True → 同步现算（内部调用如 _transfer 使用）。
    """
    import services.transfer as _T
    key = _T._plan_key(sub)
    if apply:
        r = _T._plan_compute(sub, apply=True)
        _T._plan_store(key, r)
        return r
    if not fresh:
        ent = _T._plan_cache_get(key)
        now = time.time()
        if ent and now - ent[0] < _T._plan_ttl():
            r = dict(ent[1]); r["cached"] = True
            return r
        if ent:
            r = dict(ent[1]); r["cached"] = True; r["stale"] = True
            _T._plan_bg(sub, key)
            return r
        if not blocking:
            _T._plan_bg(sub, key, api=api)
            return {"ok": True, "preparing": True, "id": sub.get("id"),
                    "msg": "正在聚合候选（首次约需数十秒），请稍候…"}
    r = _T._plan_compute(sub, apply=False)
    _T._plan_store(key, r)
    return r
