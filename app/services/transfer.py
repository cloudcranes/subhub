"""转存编排：PanSou → CloudSaver 转存 → CD2 规范化 → SmartStrm 增量出片。"""
import os
import re
import json
import inspect
import functools
import hashlib
import random
import time
import threading
import urllib.parse
from concurrent.futures import ThreadPoolExecutor

from core import config, db, parallel, log
from core.state import DATA_DIR
from core.config import CATEGORY_CID, EMBY_CID
from core import categories


def _ensure_cat(cat):
    """确保分类目标目录存在（支持自定义位置的多级路径）。"""
    try:
        return categories.ensure(cat)
    except Exception:
        return None
from integrations import pan, cd2, pan123, aliyun, quark, jiaofu, btnull
from services import strm as _strm
from services import episodes as _episodes
from services import notify, guards
from services import substat as _substat
# A-21：这三个基础工具下沉到 services/naming.py，normalize/transfer 只单向依赖 naming，解除双向依赖。
from services.naming import _sub_keyword, _cd2_list_dirs, _cd2_list_dirs2, _cs_folder_items
from services import cd2x
from services.rename_manifest import RenameManifest
from services.clouds import registry as _clouds
from core.cache import LRUDict

# ── 运行取消（U4）───────────────────────────────────────────────────────────
# 每个订阅一个 Event；API 置位后，运行中的 _run_pan/_apply_best/_save_pan123_group
# 在检查点尽快退出，避免「点了停止却还在后台闷头转存」。
_CANCEL = {}
_CANCEL_LOCK = threading.Lock()
_CUR = threading.local()

# 实时进度登记（内存，单进程）：供前端轮询 /api/pan/progress 显示「聚合中 / 已移动 N / 剩余 M」。
# 结构：{ sid: {running, phase, moved, total, missing, msg, ts} }
_PROGRESS = {}
_PROGRESS_LK = threading.Lock()


def set_progress(sid, **kw):
    try:
        sid = int(sid)
    except Exception:
        return
    if not sid:
        return
    with _PROGRESS_LK:
        d = _PROGRESS.get(sid) or {}
        d.update(kw)
        d["ts"] = time.time()
        _PROGRESS[sid] = d


def clear_progress(sid):
    try:
        with _PROGRESS_LK:
            _PROGRESS.pop(int(sid), None)
    except Exception:
        pass


def get_progress(sid=None):
    with _PROGRESS_LK:
        if sid is None:
            return {k: dict(v) for k, v in _PROGRESS.items()}
        return dict(_PROGRESS.get(int(sid), {}))


def _tok_sid(sid):
    try:
        return "r:%d" % int(sid)
    except Exception:
        return ""


def _tok_job(jid):
    try:
        return "j:%d" % int(jid)
    except Exception:
        return ""


def _set_cur_sid(sid):
    try:
        _CUR.tok = _tok_sid(sid)
    except Exception:
        _CUR.tok = ""


def _set_cur_job(jid):
    try:
        _CUR.tok = _tok_job(jid)
    except Exception:
        _CUR.tok = ""


def _set_cur_jobid(jid):
    """在不改变取消键（tok）的前提下附加 job id，供订阅执行链路落账/流转使用。"""
    try:
        _CUR.jid = int(jid)
    except Exception:
        _CUR.jid = 0


def _cur_tok():
    return getattr(_CUR, "tok", "") or ""


def _cur_sid():
    t = _cur_tok()
    if t.startswith("r:"):
        try:
            return int(t[2:])
        except Exception:
            return 0
    return 0


# ── 跨层活跃集（M-07）：scheduler 与 api/subs 共用同一份按 sid 去重注册表 ──────
# 以前 scheduler._RUNNING 与 api/subs._ACTIVE_PAN 各自为阵，两处判重窗口不一致，
# 同一订阅可能同时被调度与手动执行各投递一次，最终只有一方抢到进程锁/租约，
# 另一方的 queued job 行永久卡住。统一到本注册表后，任一层占位成功，另一层即判 dup。
_ACTIVE_SIDS = set()
_ACTIVE_SIDS_LK = threading.Lock()


def claim_active(sid):
    """原子占位；成功 True，已活跃 False（sid 非法/为 0 时放行返回 True）。"""
    try:
        s = int(sid)
    except Exception:
        return True
    if not s:
        return True
    with _ACTIVE_SIDS_LK:
        if s in _ACTIVE_SIDS:
            return False
        _ACTIVE_SIDS.add(s)
        return True


def release_active(sid):
    try:
        with _ACTIVE_SIDS_LK:
            _ACTIVE_SIDS.discard(int(sid))
    except Exception:
        pass


def is_active(sid):
    try:
        with _ACTIVE_SIDS_LK:
            return int(sid) in _ACTIVE_SIDS
    except Exception:
        return False


def _cancel_ev(key):
    with _CANCEL_LOCK:
        ev = _CANCEL.get(key)
        if ev is None:
            ev = threading.Event()
            _CANCEL[key] = ev
        return ev


def request_cancel(sid):
    """请求停止某订阅的当前运行（键 r:<sid>）；运行线程在下一个检查点退出。

    M-02：返回 True 表示本次调用"新置"了取消位（此前未取消）。api 可据此判断
    是"排队/运行中首次取消"，重复点击则返回 False。取消位在排队等待期同样有效，
    不会在真正开始转存前被 clear_cancel 误清除。
    """
    k = _tok_sid(sid)
    newly = False
    if k:
        with _CANCEL_LOCK:
            ev = _CANCEL.get(k)
            if ev is None:
                ev = threading.Event()
                _CANCEL[k] = ev
            newly = not ev.is_set()
            ev.set()
    try:
        from core import metrics
        metrics.inc("cancel_requests")
    except Exception:
        pass
    return bool(newly)


def request_cancel_job(jid):
    """请求停止某个分享/选择性转存任务（键 j:<jid>）。返回 True=本次新置取消位。"""
    k = _tok_job(jid)
    newly = False
    if k:
        with _CANCEL_LOCK:
            ev = _CANCEL.get(k)
            if ev is None:
                ev = threading.Event()
                _CANCEL[k] = ev
            newly = not ev.is_set()
            ev.set()
    try:
        from core import metrics
        metrics.inc("cancel_requests")
    except Exception:
        pass
    return bool(newly)


def clear_cancel(sid):
    """清除订阅取消位。返回 True 表示「清除时取消位已被置位」——即有停止请求落在收尾窗口里。

    R4-C-09：原先无论是否置位都静默 pop，用户看到「停止无效」且没有任何日志。返回置位
    状态让收尾方能留痕（写 notif / 日志），不再无声吞掉。
    """
    k = _tok_sid(sid)
    with _CANCEL_LOCK:
        ev = _CANCEL.pop(k, None)
        was_set = bool(ev is not None and ev.is_set())
        if ev is not None:
            ev.clear()
    if was_set:
        try:
            log.warn("transfer.cancel_late", "sid=%s 收尾时丢弃了一个未处理的停止请求" % sid)
        except Exception:
            pass
    return was_set


def clear_cancel_job(jid):
    """清除 job 取消位。返回 True 表示清除时取消位已被置位（R4-C-09，同 clear_cancel）。"""
    k = _tok_job(jid)
    with _CANCEL_LOCK:
        ev = _CANCEL.pop(k, None)
        was_set = bool(ev is not None and ev.is_set())
        if ev is not None:
            ev.clear()
    if was_set:
        try:
            log.warn("transfer.cancel_late", "jid=%s 收尾时丢弃了一个未处理的停止请求" % jid)
        except Exception:
            pass
    return was_set


def is_cancelled(key=None):
    if key is None:
        k = _cur_tok()
    elif isinstance(key, str):
        k = key
    else:
        try:
            iv = int(key)
        except Exception:
            return False
        k = _tok_sid(iv) if iv >= 0 else _tok_job(-iv)
    if not k:
        return False
    with _CANCEL_LOCK:
        ev = _CANCEL.get(k)
    return bool(ev and ev.is_set())

_CNET = {"123": "123云盘", "quark": "夸克", "xunlei": "迅雷", "baidu": "百度网盘",
         "aliyun": "阿里云盘", "115": "115", "uc": "UC", "tianyi": "天翼",
         "mobile": "移动云盘", "139": "移动云盘"}


def _source_advice(kw):
    """按允许的转存来源统计资源量；通知里只展示白名单来源（如 quark/123）。"""
    try:
        st = pan.link_type_stats(kw) or {}
    except Exception:
        st = {}
    allow = []
    for k in _transfer_sources():
        if k in _CNET and k not in allow:
            allow.append(k)
    # 只允许 123 时保持原行为：不额外提示其它云盘，避免误导换源。
    if not any(k != "123" for k in allow):
        return ("", st)
    order = [k for k in ("123", "quark", "xunlei", "aliyun") if k in allow]
    order += [k for k in allow if k not in order]
    parts = ["%s %d条" % (_CNET[k], int(st.get(k) or 0)) for k in order]
    return ("、".join(parts), st)


def _chan_report(cands_n, stats, qp, xt_n, ap):
    """无源时输出各通道侦察/可用明细，供前端任务卡「跳过原因」展示。"""
    st = stats or {}

    def _g(*ks):
        for k in ks:
            try:
                v = int(st.get(k) or 0)
            except Exception:
                v = 0
            if v:
                return v
        return 0
    q_ok = bool(qp and qp.get("ok"))
    q_cov = len(qp.get("missing") or []) if q_ok else 0
    q_note = ("可秒传 %d 集" % q_cov) if q_ok else ((qp or {}).get("msg") or "无可秒传哈希")
    a_ok = bool(ap and ap.get("ok"))
    a_cov = len(ap.get("missing") or []) if a_ok else 0
    a_note = ("可补 %d 集" % a_cov) if a_ok else ((ap or {}).get("msg") or "未配置或无有效分享")
    cn = int(cands_n or 0)
    xn = int(xt_n or 0)
    return [
        {"key": "123", "label": "123 云盘", "searched": None, "usable": cn,
         "note": ("候选 %d 条" % cn) if cn else "无 123 分享候选"},
        {"key": "quark", "label": "夸克", "searched": _g("quark"), "usable": q_cov, "note": q_note},
        {"key": "xunlei", "label": "迅雷", "searched": _g("xunlei", "xl"), "usable": xn,
         "note": ("目录树 %d 个" % xn) if xn else "无有效分享目录"},
        {"key": "aliyun", "label": "阿里云盘", "searched": _g("aliyun", "ali"), "usable": a_cov, "note": a_note},
    ]


class _LockTable(LRUDict):
    """R4-A P1-4：有界锁表，但**绝不淘汰正在被持有的锁**。

    原实现直接用 LRUDict(2048)（按最久未访问淘汰）。C-1 把 dir 锁的持有时长从「主线程返回」
    拉长到「daemon 线程真正结束」（可达数小时）后，持锁键在持有期间被淘汰的概率显著上升；
    同 key 再 _sub_lock 会新建锁对象并 acquire 成功 → 并发保护失效（放大已知 C-P2-11）。
    这里淘汰时跳过 `locked()` 的锁对象；全都在持有中时宁可不淘汰（内存换正确性）。
    """

    def __setitem__(self, k, v):
        with self._lk:
            self._d[k] = v
            self._d.move_to_end(k)
            while len(self._d) > self._max:
                victim = None
                for kk in list(self._d.keys()):
                    lk = self._d[kk]
                    try:
                        if lk.locked():
                            continue
                    except Exception:
                        pass
                    victim = kk
                    break
                if victim is None:
                    break
                self._d.pop(victim, None)


_RUN_LOCKS = _LockTable(2048)  # P2-12：sid -> Lock，有界（原无界 dict 会随订阅数增长）
_SUBLOCKS_GUARD = threading.Lock()
# R4-A P1-4：dir 锁持有起始时间，用于「同一目标正在转存中」时给出可操作信息
# （持有多久 / 是否疑似 daemon 线程永久挂起），不再只回一句无法定位的 skip。
_LOCK_HELD_AT = {}


def _lock_stale_seconds():
    try:
        return max(600, int(float(str(config.g("SUBHUB_LOCK_STALE_SECONDS", 21600) or 21600))))
    except Exception:
        return 21600


def _lock_mark(key):
    with _SUBLOCKS_GUARD:
        _LOCK_HELD_AT[key] = time.time()


def _lock_unmark(key):
    with _SUBLOCKS_GUARD:
        _LOCK_HELD_AT.pop(key, None)


def _lock_busy_note(key):
    """锁被占用时的补充说明；超阈值时写一条 err 日志（每 key 每次 skip 各一次，不刷屏）。"""
    with _SUBLOCKS_GUARD:
        at = _LOCK_HELD_AT.get(key)
    if not at:
        return ""
    held = int(time.time() - at)
    if held >= _lock_stale_seconds():
        try:
            log.err("transfer.lock_stale",
                    "key=%s held=%ds（后台 daemon 线程疑似永久挂起，该目标后续转存会一直 skip；重启应用可解除）"
                    % (key, held))
        except Exception:
            pass
        return "（已持有 %ds，疑似后台线程挂起；重启应用可解除）" % held
    return "（已持有 %ds）" % held


def _transfer_sources():
    """允许作为「转存来源」的云盘白名单（PAN_TRANSFER_SOURCES，逗号分隔：quark/123/aliyun/xunlei）。
    默认只允许 123（迅雷云盘链路已废弃，见 core/config.py 注释）；空值同样回退到 123，
    不再默认放开已废弃的 xunlei。"""
    raw = str(config.g("PAN_TRANSFER_SOURCES", "") or "").strip()
    if not raw:
        raw = "123"
    return [s.strip().lower() for s in re.split(r"[,;]", raw) if s.strip()]


def _src_allowed(key):
    allow = _transfer_sources()
    if not allow:
        return True
    return str(key or "").strip().lower() in allow


def _sub_lock(sid):
    # M-07：全局 guard 下原子 get-or-create，避免并发首建两条锁导致同一订阅并行执行。
    lk = _RUN_LOCKS.get(sid)
    if lk is None:
        with _SUBLOCKS_GUARD:
            lk = _RUN_LOCKS.get(sid)
            if lk is None:
                lk = threading.Lock()
                _RUN_LOCKS[sid] = lk
    return lk


def _dir_lock_key(category, target_name, share_code=""):
    """目标维度派生稳定锁键（供 _dir_lock 与持有时长标记共用）。

    R5C-09：share_code 不再计入键。旧键含分享码，同一部剧的两个候选分享并发提交会
    拿到两把不同的锁 → 同时写同一目标目录（与「按分类+目标剧名互斥」的契约矛盾）。
    share_code 参数保留仅为兼容调用点。
    """
    try:
        key = "%s|%s" % (str(category or "").strip(), str(target_name or "").strip())
    except Exception:
        key = str(category or "")
    return "dir:" + key


def _dir_lock(category, target_name, share_code=""):
    """按「分类 + 目标剧名」对整包/选择性转存做互斥。

    同一部剧可能同时被整包转存与选择性转存、或被手动/调度并发触发；两条路径过去都
    不持 _sub_lock，导致对同一目标目录并发写、重复建目录、重名检查失效与重复入库。
    这里用目标维度派生一个稳定的 sid 键复用 _sub_lock 的原子 get-or-create。
    """
    return _sub_lock(_dir_lock_key(category, target_name, share_code))


def _strm_show_dir(category, name):
    """解析某分类/剧名对应的 strm 目录（兼容「剧名（年份）」与「剧名」不一致）。找不到返回 ""。"""
    try:
        root = config.g("STRM_ROOT", "")
        cat = str(category).strip("/")
        name = str(name).strip("/")
        d = os.path.join(root, cat, name)
        if os.path.isdir(d):
            return d
        base = re.sub(r"\s*[（(]\s*\d{4}\s*[)）]\s*$", "", name).strip()
        cdir = os.path.join(root, cat)
        try:
            names = os.listdir(cdir)
        except Exception:
            names = []
        for nm in names:
            if nm == name:
                return os.path.join(cdir, nm)
            if base and (nm == base or nm.startswith(base + " ") or nm.startswith(base + "(") or nm.startswith(base + "（")):
                return os.path.join(cdir, nm)
    except Exception:
        pass
    return ""


_STRM_VIDEO_EXTS = ("mkv", "mp4", "ts", "avi", "m4v", "mov", "flv", "wmv", "rmvb", "webm", "mpg", "mpeg")


def _strm_spot_check(category, name, moved, before=None, sample=3, wait_s=None):
    """P2-11：整包转存后对目标分类做一次轻量 STRM 存在性抽检（非阻断，仅记录）。

    fire-and-forget 触发 webhook 后，有界短轮询等待 strm 目录实际增量；抽样若干已移动
    视频文件做 stem 存在性核对。缺失/无增量仅 log.err 记录，绝不影响主流程、不抛异常。
    返回 {ok, before, after, missing}（调用方可忽略）。
    """
    try:
        if wait_s is None:
            try:
                wait_s = float(config.g("STRM_SPOT_WAIT", "5") or 5)
            except Exception:
                wait_s = 5.0
        try:
            sample = max(1, int(sample))
        except Exception:
            sample = 3
        # 抽样：取已移动视频文件的 stem
        stems = []
        for b in (moved or []):
            base = str(b).rsplit("/", 1)[-1]
            if "." in base:
                stem, ext = base.rsplit(".", 1)
                if ext.lower() in _STRM_VIDEO_EXTS:
                    stems.append(stem)
        pick = stems[:sample]
        # 有界轮询：等 strm 目录出现增量（before→after）即提前结束
        t0 = time.time()
        after = before
        while True:
            try:
                after = _strm._strm_count_for(category, name)
            except Exception:
                after = before
            if before is not None and after is not None and after > before:
                break
            if (time.time() - t0) >= max(0.0, wait_s):
                break
            time.sleep(1.5)
        # 抽样 stem 核对（仅用于日志细节，不作为硬性判定：strm 文件名可能已重命名）
        missing = []
        try:
            import glob as _g
            d = _strm_show_dir(category, name)
            have = set()
            if d and os.path.isdir(d):
                for p in _g.glob(os.path.join(d, "**", "*.strm"), recursive=True):
                    have.add(os.path.basename(p)[:-5].lower())
            for s in pick:
                if s.lower() not in have:
                    missing.append(s)
        except Exception:
            missing = list(pick)
        # 判定：有基准时以「目录实际增量」为准，无基准时以「存在任意 strm」为准
        if before is not None and after is not None:
            ok = after > before
        else:
            ok = (after or 0) > 0
        if not ok:
            log.err("strm_spot_check",
                    extra="cat=%s name=%s before=%s after=%s missing=%d/%d sample=%s"
                          % (category, name, before, after, len(missing), len(pick), pick[:3]))
        return {"ok": ok, "before": before, "after": after, "missing": missing}
    except Exception as e:
        try:
            log.err("strm_spot_check", e, extra="cat=%s name=%s" % (category, name))
        except Exception:
            pass
        return {"ok": False, "error": str(e)}


_CAND_CACHE = LRUDict(512)  # R-15 有界化（原无界 dict）


def _match_switch(key, default):
    """读取布尔开关：0/false/no/off/空 视为关闭，其余视为开启。"""
    v = str(config.g(key, default)).strip().lower()
    return v not in ("0", "false", "no", "off", "")


def _match_annotate(sub, cands):
    """P0-1 影子接入：给候选追加匹配注解（_mi/_score/_match/_passed/_reasons）+ 计指标。

    默认影子（PAN_MATCH_SHADOW=1）只注解、不改变任何取舍与顺序；
    仅当 SHADOW=0 且 STRICT=1 时按分数降序，DROP=1 时剔除未通过（且低于 MIN_SCORE）者，
    否则未通过者仅排到队尾。任何异常都兜底为原样返回，绝不影响候选搜索主流程。
    """
    try:
        if not _match_switch("PAN_MATCH_ENABLED", "1"):
            return cands
        from core import metrics as _mx
        from services import match as _match

        shadow = _match_switch("PAN_MATCH_SHADOW", "1")
        strict = _match_switch("PAN_MATCH_STRICT", "0")
        drop = _match_switch("PAN_MATCH_DROP", "0")
        require_cnsub = _match_switch("PAN_REQUIRE_CNSUB", "0")
        try:
            min_score = float(config.g("PAN_MATCH_MIN_SCORE", "0.0") or 0.0)
        except Exception:
            min_score = 0.0
        opts = {"require_cnsub": require_cnsub}

        for cand in cands:
            if not isinstance(cand, dict):
                continue
            try:
                res = _match.score_candidate(cand, sub, existing_eps=None, opts=opts)
            except Exception:
                continue
            cand["_mi"] = res.get("mi")
            cand["_score"] = res.get("score")
            cand["_match"] = res.get("match")
            cand["_passed"] = res.get("passed")
            cand["_reasons"] = res.get("reasons")
            try:
                _mx.inc("match_annotate")
                if res.get("passed"):
                    _mx.inc("match_pass")
                else:
                    _mx.inc("match_fail")
            except Exception:
                pass

        if (not shadow) and strict:
            cands.sort(
                key=lambda c: (1 if c.get("_passed") else 0,
                               c.get("_score") if isinstance(c.get("_score"), (int, float)) else 0.0),
                reverse=True,
            )
            if drop:
                kept = []
                for c in cands:
                    if "_passed" not in c:  # 注解失败的候选保留，不因匹配层异常误删
                        kept.append(c)
                    elif c.get("_passed") and (c.get("_score") or 0.0) >= min_score:
                        kept.append(c)
                cands = kept
        return cands
    except Exception:
        return cands


def _apply_layers(sub, cands):
    """按当前 sub 逐层施加「匹配注解 → 规则过滤」。

    关键：该层每次调用都基于传入的原始候选副本重新施加，绝不写回 _CAND_CACHE，
    从而保证同一 keyword 下不同订阅（quality / filter_expr 不同）互不污染。
    """
    cands = _match_annotate(sub, cands)
    cands = _rule_filter(sub, cands)
    return cands


def _rule_filter(sub, cands):
    """P0-2 影子接入：按订阅 filter_expr 对候选做布尔规则过滤。

    - expr 为空：原样返回，不加任何私有键。
    - 解析异常（eval_expr 抛 ParseError 等）：inc rule_expr_error 后整批原样返回、不剔除。
    - 正常：逐条 eval_expr 写 cand["_rule_ok"]，inc rule_pass / rule_fail。
    - 开关 PAN_RULE_SHADOW 默认 1（影子只注解不剔）；仅 =0（严格）时剔除 _rule_ok=False。
    任何异常兜底为原样返回，绝不影响候选搜索主流程。
    """
    expr = str(sub.get("filter_expr") or "").strip()
    if not expr:
        return cands
    try:
        from services import rulesets
        from core import metrics as _mx
        shadow = _match_switch("PAN_RULE_SHADOW", "1")
        kept = []
        for cand in cands:
            if not isinstance(cand, dict):
                if not shadow:
                    kept.append(cand)
                continue
            try:
                ok = bool(rulesets.eval_expr(expr, cand))
            except Exception:
                # 语法错误：解析异常 → 整批原样返回，不剔除、不误伤。
                try:
                    _mx.inc("rule_expr_error")
                except Exception:
                    pass
                return cands
            cand["_rule_ok"] = ok
            try:
                _mx.inc("rule_pass" if ok else "rule_fail")
            except Exception:
                pass
            if (not shadow) and not ok:
                continue
            kept.append(cand)
        return cands if shadow else kept
    except Exception:
        return cands


# ───────────────────── D-11：上游源状态（区分 no_source / source_error） ─────────────────────
# 原实现把 cs_search_links / jiaofu / pansou 的异常全部吞成 cands=[]，最终统一落到
# no_source（12h 退避），上游挂掉与「确实没资源」无法区分。这里用线程局部记录每个源的
# 成功/失败与异常文本，供 _plan_compute / _apply_best / run_pan 读取。
_SRC_CTX = threading.local()


def _src_state():
    st = getattr(_SRC_CTX, "st", None)
    if not isinstance(st, dict):
        st = {"errors": [], "sources": {}, "attempted": 0, "failed": 0}
        _SRC_CTX.st = st
    return st


def _src_reset():
    _SRC_CTX.st = {"errors": [], "sources": {}, "attempted": 0, "failed": 0}
    return _SRC_CTX.st


def _src_ok(name, n=0):
    st = _src_state()
    st["sources"][name] = {"ok": True, "n": int(n or 0)}
    st["attempted"] += 1


def _src_skip(name):
    _src_state()["sources"][name] = {"ok": True, "skipped": True}


def _src_fail(name, exc):
    st = _src_state()
    msg = "%s: %s" % (name, exc)
    st["sources"][name] = {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}
    st["errors"].append(msg)
    st["attempted"] += 1
    st["failed"] += 1


def _flush_info_errors(tag):
    """把 ranking 收集到的上游异常补记进源状态，避免"上游挂了"被记成 no_source。"""
    from services import ranking as _rk   # transfer 顶层不 import ranking（避免循环依赖）
    try:
        errs = _rk.info_errors()
    except Exception:
        errs = []
    for _e in errs:
        _src_fail(tag, RuntimeError(_e))
    if errs:
        try:
            _rk.clear_info_errors()
        except Exception:
            pass


def last_source_status():
    """当前线程最近一次 _candidates 的源状态快照（errors/sources/attempted/failed）。"""
    st = getattr(_SRC_CTX, "st", None) or {}
    return {"errors": list(st.get("errors") or []),
            "sources": dict(st.get("sources") or {}),
            "attempted": int(st.get("attempted") or 0),
            "failed": int(st.get("failed") or 0)}


def source_error_result(base):
    """D-11：把「无候选」结果按上游异常与否改写为 source_error / no_source。

    - 所有源都成功（errors 为空）→ 保持 no_source=True。
    - 任一上游抛异常 → no_source=False + source_error=True，并带上 errors/source_status，
      让 run_pan 走 5–15 分钟短退避而不是 12h。
    """
    st = last_source_status()
    errs = st.get("errors") or []
    out = dict(base or {})
    out.setdefault("source_status", st.get("sources") or {})
    if not errs:
        out["no_source"] = True
        out["source_error"] = False
        return out
    out["no_source"] = False
    out["source_error"] = True
    out["errors"] = errs[:20]
    old = str(out.get("msg") or "")
    out["msg"] = "上游源异常（%s）%s" % ("；".join(errs[:3]), ("；" + old) if old else "")
    return out


# 候选自身失效的原因（123 直连给出）：文本来自 pan123.preview_share 的业务错误。
# 不含泛化的「HTTP 500」「分享列表失败」——那可能是上游真的故障。
_DEAD_CAND_MARKS = ("无 list", "分享为空", "分享已过期", "分享不存在", "提取码错误")


def _has_dead_candidate(reasons):
    try:
        return any(any(k in str(x or "") for k in _DEAD_CAND_MARKS) for x in (reasons or ()))
    except Exception:
        return False


def _candidates(sub):
    """优先 CloudSaver 聚合搜索(cs_search_links)，失败回退 PanSou 直连。"""
    kw = _sub_keyword(sub)
    ck = (kw, str(config.g("PAN_SOURCES", "") or ""),
          str(config.g("PAN_CHAN_BUDGET", "1.8") or "1.8"))
    now = time.time()
    try:
        _ttl = max(30, int(config.g("PAN_CAND_TTL", "300") or 300))
    except Exception:
        _ttl = 300
    _src_reset()
    ce = _CAND_CACHE.get(ck)
    if ce and now - ce[0] < _ttl:
        # 命中：缓存只存原始候选副本；注解/过滤按当前 sub 每次重新施加。
        _src_ok("cache", len(ce[1]))
        return _apply_layers(sub, [dict(c) for c in ce[1]])
    cands = []
    try:
        try:
            _budget = max(0.2, float(config.g("PAN_CHAN_BUDGET", "1.8") or 1.8))
        except Exception:
            _budget = 1.8
        cands = pan.cs_search_links(kw, chan_budget=_budget) or []
        _src_ok("cloudsaver", len(cands))
    except Exception as e:
        cands = []
        _src_fail("cloudsaver", e)
    try:
        if str(config.g("JIAOFU_ENABLED", "1")).lower() in ("0", "false", "no", "off"):
            _site = []
            _src_skip("jiaofu")
        else:
            _site = jiaofu.search_links(kw, "123", max_details=4) or []
            _src_ok("jiaofu", len(_site))
    except Exception as e:
        _site = []
        _src_fail("jiaofu", e)
    if _site:
        _seen = {c.get("shareCode") for c in cands if c.get("shareCode")}
        _extra = []
        for c in _site:
            if c.get("shareCode") and c["shareCode"] not in _seen:
                _seen.add(c["shareCode"]); _extra.append(c)
        cands = _extra + cands
    if not cands:
        try:
            d = pan.pansou_search(kw)
            _n = 0
            for l in pan.extract_123_links(d):
                ps = pan.parse_share(l.get("url", ""), l.get("pwd"))
                if ps:
                    _n += 1
                    cands.append({"url": l.get("url"), "pwd": l.get("pwd", ""), "note": l.get("note", ""),
                                  "shareCode": ps["shareCode"], "receiveCode": ps["receiveCode"],
                                  "title": l.get("note", ""), "channel": "PanSou"})
            _src_ok("pansou", _n)
        except Exception as e:
            _src_fail("pansou", e)
    try:
        cands = _btn_apply(kw, cands)
    except Exception as e:
        _src_fail("btnull", e)
    try:
        out = guards.filter_candidates(cands)
    except Exception as e:
        _src_fail("guards", e)
        out = cands
    # D-11：任一上游异常都不写候选缓存，避免把「上游挂掉」固化 5 分钟。
    if not last_source_status()["errors"]:
        # 缓存只存「未注解未过滤的原始候选副本」，避免不同订阅互相污染。
        _CAND_CACHE[ck] = (now, [dict(c) for c in out])
    return _apply_layers(sub, out)


def _btn_apply(kw, cands):
    """BTNull 第三源接入（默认 off；开启后默认影子模式只统计不入队）。

    - 影子模式：不把 BTNull 结果并入候选，只记录"若提权会新增多少、其中多少与现有重复"
      用于评估命中率/有效率；写到 metrics（btn_shadow_new / btn_shadow_dup / btn_shadow_valid）。
    - 提权模式（BTNULL_SHADOW=0）：按 shareCode 去重合并进候选池。
    任何异常都被 btnull 内部吞掉并降级为无结果；这里再兜一层 try，绝不影响主聚合。
    """
    try:
        if not btnull.enabled():
            return cands
    except Exception:
        return cands
    try:
        links = btnull.search_links(kw) or []
    except Exception:
        return cands
    if not links:
        return cands
    try:
        from core import metrics as _mx
    except Exception:
        _mx = None
    seen = {c.get("shareCode") for c in cands if c.get("shareCode")}
    fresh = []
    dup = 0
    for l in links:
        sc = l.get("shareCode")
        if not sc:
            continue
        if sc in seen:
            dup += 1
            continue
        seen.add(sc)
        fresh.append(l)
    if _mx:
        try:
            _mx.inc("btn_shadow_valid", len(links))
            _mx.inc("btn_shadow_new", len(fresh))
            _mx.inc("btn_shadow_dup", dup)
        except Exception:
            pass
    try:
        _shadow = btnull.shadow_mode()
    except Exception:
        _shadow = True
    if _shadow:
        # 影子模式：只统计，不合并
        return cands
    # 提权模式：合并进候选池
    for l in fresh:
        cands.append({
            "url": l.get("url"), "pwd": l.get("pwd", ""), "note": l.get("note", kw),
            "shareCode": l.get("shareCode"), "receiveCode": l.get("receiveCode", ""),
            "title": l.get("note", kw), "channel": "BTNull", "pan": l.get("pan", ""),
        })
    return cands


# ---- 预演结果缓存（内存 + 磁盘，命中即秒开；冷态在后台计算，前端轮询）----
_PLAN_CACHE = LRUDict(512)  # R-15 有界化
_PLAN_KEY_REV = "2"  # 预演语义变更时递增，避免旧缓存继续返回错误候选
_PLAN_BUSY = set()
_PLAN_BUSY_LK = threading.Lock()  # A-11：保护 _PLAN_BUSY 的 check-add，避免并发重复起后台计算
_PLAN_DISK = None
_PLAN_FILE = os.path.join(DATA_DIR, "plan_cache.json")
# A-17：_PLAN_DISK 的读-改-写全部在 _PLAN_LK 内完成（RLock，允许 load/store 嵌套）。
_PLAN_LK = threading.RLock()
# A-17：后台预演刷新改用固定大小线程池，避免每个 key 无上限起线程。
_PLAN_POOL = None
_PLAN_POOL_LK = threading.Lock()


def _plan_pool():
    global _PLAN_POOL
    with _PLAN_POOL_LK:
        if _PLAN_POOL is None:
            try:
                _n = max(1, int(config.g("PAN_PLAN_WORKERS", "2") or 2))
            except Exception:
                _n = 2
            _PLAN_POOL = ThreadPoolExecutor(max_workers=_n, thread_name_prefix="planbg")
        return _PLAN_POOL

# 交互式预演（用户点「预演」）单独一个池：周期性 meta 预热会把 _PLAN_POOL 长期占满，
# 交互请求排在后面要等几分钟甚至更久（线上实测 >10 分钟仍「正在聚合候选」）。
_PLAN_API_POOL = None


def _plan_api_pool():
    global _PLAN_API_POOL
    with _PLAN_POOL_LK:
        if _PLAN_API_POOL is None:
            try:
                _n = max(1, int(config.g("PAN_PLAN_API_WORKERS", "3") or 3))
            except Exception:
                _n = 3
            _PLAN_API_POOL = ThreadPoolExecutor(max_workers=_n, thread_name_prefix="planapi")
        return _PLAN_API_POOL


# A-32 Phase A：预演缓存/后台刷新逻辑迁到 services.transfer_plan；
# 可变全局与 _plan_pool 仍在本模块（facade），旧名字在此重新导出，调用方/测试不受影响。
from services.transfer_plan import (  # noqa: E402
    _plan_key, _plan_ttl, _plan_disk_load, _plan_disk_bound,
    _plan_cache_get, _plan_store, _plan_bg, _plan, _plan_invalidate,
)



def _sub_target_name(sub, fallback="未命名"):
    """订阅目标目录名：`剧名 (年份)`（已有尾部年份保留，缺失时按 tmdb_id 补全）。"""
    sub = sub if isinstance(sub, dict) else {}
    nm = str(sub.get("name") or "").strip()
    if not nm:
        return str(fallback or "").strip()
    try:
        from services import normalize
        return normalize.subscription_show_name(sub, nm) or nm
    except Exception:
        return nm


def _plan_compute(sub, apply=False):
    """拼图式预演：聚合多个候选分享的每集文件，按(季,集)比对库中已有，算可补/仍缺。"""
    from services import ranking, episodes
    try:
        _episodes.set_plan_context(sub, int(sub.get("season") or 0))
    except Exception:
        pass
    _qp_fb = None
    if _quark_primary():
        _tn0 = _sub_target_name(sub)
        _qp0 = _clouds.get("quark").plan_payload(sub, _tn0, apply, [])
        if _qp0 and _qp0.get("ok") and int(_qp0.get("missing_count") or 0) > 0:
            return _qp0
        if _qp0:
            # 夸克只能秒传：本次无可搬的哈希（或一集都认不出），先留作兜底，继续尝试迅雷/阿里源
            _qp_fb = _qp0
    cands = _clouds.dest().candidates(sub)
    if not cands:
        _tn = _sub_target_name(sub)
        _qp = _clouds.get("quark").plan_payload(sub, _tn, apply, [])
        if _qp and _qp.get("ok") and int(_qp.get("missing_count") or 0) > 0:
            return _qp
        if _qp:
            _qp_fb = _qp
        _xt, _xs = _xl_stage_trees(sub, _tn, None)
        try:
            if _xt:
                _pz = episodes.plan_puzzle(_xt, sub["category"], _tn)
                _cov, _miss, _ex = _pz["covered"], _pz["still_missing"], _pz["existing"]
                _msg = "迅雷源 · 已有 %d 集；本次可补 %d 集（%s）%s（聚合 %d 个分享）" % (
                    len(_ex), len(_cov), ", ".join(_cov[:12]),
                    ("；仍缺 %d 集" % len(_miss)) if _miss else "", len(_xt))
                return {"ok": True, "dry": not apply, "target_name": _tn,
                        "shares": _pz["picks_by_share"], "shares_count": len(_pz["picks_by_share"]),
                        "covered": _cov, "missing": _cov, "missing_count": len(_cov),
                        "still_missing": _miss, "existing": _ex, "existing_count": len(_ex),
                        "msg": _msg, "ranking": [], "via": "xunlei"}
        finally:
            for _s in _xs:
                try: cd2x.cleanup(_s)
                except Exception: pass
        _ap = _clouds.get("aliyun").plan_payload(sub, _tn, apply, [])
        adv, _st = _source_advice(_sub_keyword(sub))
        _chn = _chan_report(0, _st, _qp_fb or _qp, len(_xt or []), _ap)
        if _ap:
            _ap.setdefault("channels", _chn)
            return _ap
        _mp = _magnet_plan(sub)
        if _mp:
            return _mp
        if _qp_fb:
            _qp_fb.setdefault("channels", _chn)
            return _qp_fb
        msg = "123 无可用候选"
        if adv:
            msg += "；来源统计：" + adv
        return source_error_result({"msg": msg, "stats": _st, "channels": _chn, "ranking": []})
    topk = int(config.g("PAN_TOP_K", "8") or 8)
    pref = config.g("PAN_PREF", "quality") or "quality"
    qpref = str(sub.get("quality") or "2160p").strip()
    valid, scored = ranking.rank_candidates(cands, topk=topk, pref=pref, prefer_quality=qpref, query=_sub_keyword(sub))
    # share-info 探测期的上游异常（CloudSaver 500 / 123 超时等）在 ranking 内部被吞掉，
    # 这里补记到源状态：否则"上游挂了"会被当成"候选都失效"记 12 小时 no_source 退避。
    _flush_info_errors("shareinfo")
    ranking_pub = [{k: v for k, v in r.items() if k != "lst"} for r in scored]
    if not valid:
        _tn = _sub_target_name(sub)
        _qp = _clouds.get("quark").plan_payload(sub, _tn, apply, ranking_pub)
        if _qp and _qp.get("ok") and int(_qp.get("missing_count") or 0) > 0:
            return _qp
        if _qp:
            _qp_fb = _qp
        _xt, _xs = _xl_stage_trees(sub, _tn, None)
        try:
            if _xt:
                _pz = episodes.plan_puzzle(_xt, sub["category"], _tn)
                _cov, _miss, _ex = _pz["covered"], _pz["still_missing"], _pz["existing"]
                _msg = "迅雷源 · 已有 %d 集；本次可补 %d 集（%s）%s（聚合 %d 个分享）" % (
                    len(_ex), len(_cov), ", ".join(_cov[:12]),
                    ("；仍缺 %d 集" % len(_miss)) if _miss else "", len(_xt))
                return {"ok": True, "dry": not apply, "target_name": _tn,
                        "shares": _pz["picks_by_share"], "shares_count": len(_pz["picks_by_share"]),
                        "covered": _cov, "missing": _cov, "missing_count": len(_cov),
                        "still_missing": _miss, "existing": _ex, "existing_count": len(_ex),
                        "msg": _msg, "ranking": ranking_pub, "via": "xunlei"}
        finally:
            for _s in _xs:
                try: cd2x.cleanup(_s)
                except Exception: pass
        _ap = _clouds.get("aliyun").plan_payload(sub, _tn, apply, ranking_pub)
        adv, _st = _source_advice(_sub_keyword(sub))
        _chn = _chan_report(len(cands), _st, _qp_fb or _qp, len(_xt or []), _ap)
        if _ap:
            _ap.setdefault("channels", _chn)
            return _ap
        _mp = _magnet_plan(sub)
        if _mp:
            return _mp
        if _qp_fb:
            _qp_fb.setdefault("channels", _chn)
            return _qp_fb
        reasons = sorted({(r.get("err") or "") for r in scored})
        msg = "123 无可用源"
        if _has_dead_candidate(reasons):
            msg += "（候选多为空分享或已失效）"
        if adv:
            msg += "；来源统计：" + adv
        return source_error_result({"msg": msg, "stats": _st, "channels": _chn, "ranking": ranking_pub})
    target_name = _sub_target_name(sub, (valid[0].get("title") if valid else "") or "未命名")
    n_scan = int(config.g("PAN_SCAN_N", "5") or 5)
    if valid and all((not v.get("is_pack")) and int(v.get("episodes") or 1) <= 1 for v in valid[:n_scan]):
        n_scan = max(n_scan, int(config.g("PAN_SCAN_SINGLE", "24") or 24))
    trees = []
    for c in valid[:n_scan]:
        pv, via = _preview_candidate(c, keep=False)
        if pv.get("success") and pv.get("tree"):
            trees.append({"shareCode": c["shareCode"], "receiveCode": c.get("receiveCode", ""),
                          "tree": pv.get("tree", []), "quality": c.get("quality"),
                          "channel": c.get("channel"), "via": via,
                          "items": {n.get("rel"): n for n in pv.get("tree", []) if not n.get("isDir")}})
    trees = _mark_non_episode_trees(trees, ranking_pub, sub.get("media_type"))
    if not trees:
        _qp = _clouds.get("quark").plan_payload(sub, target_name, apply, ranking_pub)
        if _qp and _qp.get("ok") and int(_qp.get("missing_count") or 0) > 0:
            return _qp
        if _qp:
            _qp_fb = _qp
        _xt2, _xs2 = _xl_stage_trees(sub, target_name, None)
        try:
            if _xt2:
                _pz = episodes.plan_puzzle(_xt2, sub["category"], target_name)
                _cov, _miss, _ex = _pz["covered"], _pz["still_missing"], _pz["existing"]
                _msg = "迅雷源 · 已有 %d 集；本次可补 %d 集（%s）%s（聚合 %d 个分享）" % (
                    len(_ex), len(_cov), ", ".join(_cov[:12]),
                    ("；仍缺 %d 集" % len(_miss)) if _miss else "", len(_xt2))
                return {"ok": True, "dry": not apply, "target_name": target_name,
                        "shares": _pz["picks_by_share"], "shares_count": len(_pz["picks_by_share"]),
                        "covered": _cov, "missing": _cov, "missing_count": len(_cov),
                        "still_missing": _miss, "existing": _ex, "existing_count": len(_ex),
                        "msg": _msg, "ranking": ranking_pub, "via": "xunlei"}
        finally:
            for _s in _xs2:
                try: cd2x.cleanup(_s)
                except Exception: pass
        _ap = _clouds.get("aliyun").plan_payload(sub, target_name, apply, ranking_pub)
        adv, _st = _source_advice(_sub_keyword(sub))
        _chn = _chan_report(len(cands), _st, _qp_fb or _qp, len(_xt2 or []), _ap)
        if _ap:
            _ap.setdefault("channels", _chn)
            return _ap
        if not _qp_fb:
            _flush_info_errors("preview")
        _mp = _magnet_plan(sub)
        if _mp:
            return _mp
        if _qp_fb:
            _qp_fb.setdefault("channels", _chn)
            return _qp_fb
        msg = "预览失败：候选分享均不可用"
        if adv:
            msg += "；来源统计：" + adv
        return source_error_result({"msg": msg, "stats": _st, "channels": _chn, "ranking": ranking_pub})
    if _is_movie_sub(sub):
        _mpv = _movie_plan_payload(sub, trees, target_name, ranking_pub, apply)
        if _mpv:
            return _mpv
    pz = episodes.plan_puzzle(trees, sub["category"], target_name)
    cov, miss, ex = pz["covered"], pz["still_missing"], pz["existing"]
    shares = list(pz["picks_by_share"])
    quark_note = ""
    if miss and _quark_enabled():
        try:
            q_trees = _quark_stage_trees(sub, target_name, miss)
            if q_trees:
                pzq = episodes.plan_puzzle(q_trees, sub["category"], target_name)
                need = set(miss)
                qreuse, _qnr = _quark_reuse_probe(sub, q_trees, pzq, target_name)
                qset = set(qreuse or [])
                qcov = [x for x in pzq["covered"] if x in need and x in qset]
                for g in pzq["picks_by_share"]:
                    g2 = _filter_group(None, g, set(qcov))
                    if g2:
                        shares.append(g2)
                if qcov:
                    cov = sorted(set(cov) | set(qcov))
                    miss = sorted(need - set(qcov))
                    quark_note = "；夸克源可秒传补 %d 集" % len(qcov)
                else:
                    quark_note = "；夸克源无可秒传"
        except Exception as e:
            # F-P2-9：补缺阶段上游失败不再静默吞掉，note 里记录，便于排障（不臆造为成功）
            from core import errtext as _et
            quark_note = "；夸克源补缺异常(%s)" % _et.safe_err(e, 80)
    xl_note, xl_slots = "", []
    if miss and _xl_enabled():
        try:
            xl_trees, xl_slots = _xl_stage_trees(sub, target_name, miss)
            if xl_trees:
                pzx = episodes.plan_puzzle(xl_trees, sub["category"], target_name)
                need = set(miss)
                xcov = [x for x in pzx["covered"] if x in need]
                for g in pzx["picks_by_share"]:
                    g2 = _filter_group(None, g, need)
                    if g2:
                        shares.append(g2)
                if xcov:
                    cov = sorted(set(cov) | set(xcov))
                    miss = sorted(need - set(xcov))
                    xl_note = "；迅雷源补 %d 集" % len(xcov)
        except Exception as e:
            from core import errtext as _et
            xl_note = "；迅雷源补缺异常(%s)" % _et.safe_err(e, 80)
        finally:
            for _s in xl_slots:
                try: cd2x.cleanup(_s)
                except Exception: pass
    ali_note = ""
    if miss and _ali_enabled():
        try:
            ali_trees = _ali_stage_trees(sub, target_name, miss)
            if ali_trees:
                pza = episodes.plan_puzzle(ali_trees, sub["category"], target_name)
                need = set(miss)
                acov = [x for x in pza["covered"] if x in need]
                for g in pza["picks_by_share"]:
                    g2 = _filter_group(None, g, need)
                    if g2:
                        shares.append(g2)
                if acov:
                    cov = sorted(set(cov) | set(acov))
                    miss = sorted(need - set(acov))
                    ali_note = "；阿里云盘补 %d 集" % len(acov)
        except Exception as e:
            from core import errtext as _et
            ali_note = "；阿里云盘补缺异常(%s)" % _et.safe_err(e, 80)
    if not cov:
        # task-92：有分享链接但本次一集都补不了（认不出 SxxExx / 全都已存在）→ 磁力兜底
        _mp = _magnet_plan(sub)
        if _mp:
            return _mp
    rng = ", ".join(cov[:12]) + (" …" if len(cov) > 12 else "")
    mrng = ", ".join(miss[:12]) + (" …" if len(miss) > 12 else "")
    parts = ["已有 %d 集" % len(ex)]
    parts.append(("本次可补 %d 集（%s）" % (len(cov), rng)) if cov else "本次无可补")
    if miss:
        parts.append("仍缺 %d 集（%s）" % (len(miss), mrng))
    msg = "拼图 · " + "；".join(parts) + "（聚合 %d 个分享%s%s%s）" % (len(trees), quark_note, xl_note, ali_note)
    return {"ok": True, "dry": not apply, "target_name": target_name,
            "shares": shares, "shares_count": len(shares),
            "covered": cov, "missing": cov, "missing_count": len(cov),
            "still_missing": miss, "existing": ex, "existing_count": len(ex),
            "msg": msg, "ranking": ranking_pub,
            "remapped": pz.get("remapped") or [],
            "candidate": {"shareCode": trees[0]["shareCode"] if trees else None}}


def _enter_season_ctx(season, sub=None):
    """A-03：把订阅季号/订阅上下文显式写入当前线程的补全上下文。

    episodes 的 _PLAN_CTX 是 threading.local，必须在真正执行 _apply_best 的 worker
    线程里设置；否则子线程读到的永远是默认季 0，「限定季」订阅会把其它季一起转存。"""
    try:
        if isinstance(sub, dict):
            _episodes.set_plan_context(sub, int(season or 0))
        else:
            _episodes.set_plan_season(int(season or 0))
    except Exception:
        pass


def _transfer(sub, apply, season=None, job_id=None):
    try:
        if is_cancelled(sub.get("id")):
            return {"ok": False, "stopped": True, "msg": "已请求停止"}
        if season is not None:
            _enter_season_ctx(season, sub)
        if apply:
            # 合并 preview+selective：单次秒传完成算缺集与移动
            r = _apply_best(sub, season=season, job_id=job_id)
            # F-P2-2：执行改变了库内集数，预演缓存必须失效，否则 TTL 内仍显示执行前的缺集。
            try:
                _plan_invalidate(sub)
            except Exception:
                pass
            return r
        plan = _plan(sub, apply=False, blocking=True, fresh=True)
        if not plan.get("ok"):
            return plan
        return {"ok": True, "dry": True, "msg": "预演：" + plan["msg"],
                "candidate": plan.get("candidate"), "missing": plan["missing"],
                "missing_count": plan["missing_count"], "existing": plan["existing"],
                "ranking": plan.get("ranking")}
    finally:
        try:
            _episodes.clear_plan_context()
        except Exception:
            pass


def _backoff_next(fail_count):
    """失败指数退避：第 n 次失败后等待 min(base*2^(n-1), cap) 分钟再重试。"""
    try:
        base = int(config.g("RETRY_BASE_MIN", "30") or 30)
    except Exception:
        base = 30
    try:
        cap = int(config.g("RETRY_CAP_MIN", "720") or 720)
    except Exception:
        cap = 720
    n = max(1, int(fail_count or 1))
    import random as _rnd
    jitter = 0.85 + _rnd.random() * 0.30  # ±15% 抖动，避免大量订阅同一时刻集中重试
    mins = min(base * (2 ** (n - 1)), cap) * jitter
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() + mins * 60))


def _alert_sub_fail(sub, fc, msg):
    """连续失败升级告警：单次失败已有 notify，但「同一订阅反复失败」是系统性故障信号，
    混在每次失败通知里容易被淹掉。达到 ALERT_SUB_FAILS 阈值后按订阅维度单独升级（带冷却）。"""
    try:
        from core import alert as _alert
        if int(fc or 0) < _alert.sub_fail_threshold():
            return
        # A-15：id 与 name 都缺时所有订阅共用 "sub.fail.?"，3600s 冷却内互相抑制。
        # 退化为按 name/分类 兜底，最终才用固定 '?'。
        _ak = sub.get("id") or sub.get("name") or sub.get("keyword") or sub.get("category") or "anon"
        _alert.fire("sub.fail.%s" % _ak,
                    "SubHub 订阅连续失败 %d 次 · %s" % (int(fc or 0), sub.get("name") or ""),
                    "%s\n最近错误：%s" % (
                        "该订阅已连续失败 %d 次（阈值 %d），可能是源/凭据/空间问题而非偶发。" % (
                            int(fc or 0), _alert.sub_fail_threshold()),
                        str(msg or "")[:200]))
    except Exception:
        pass


def _sub_poster(sub):
    """任务通知海报：复用订阅卡同一条 TMDB 查询（12h 缓存），失败不影响通知。"""
    try:
        from services import tmdb
        name = str((sub or {}).get("name") or (sub or {}).get("keyword") or "").strip()
        return tmdb.poster_url(name, (sub or {}).get("media_type") or "tv",
                               int((sub or {}).get("tmdb_id") or 0))
    except Exception:
        return ""


def _hold_retry(sid):
    """暂缓归档的订阅降低重试频率，避免按基础间隔反复空跑。"""
    try:
        h = max(1, int(config.g("SUB_DONE_INTERVAL_HOURS", "12") or 12))
    except Exception:
        h = 12
    try:
        nr = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() + h * 3600))
        db.set_pan_sched(sid, next_retry=nr)
    except Exception:
        pass


def _auto_archive(sid, now=None, detail=None):
    """完成后自动归档：该季已播集齐全且无未播集时，停用并归档（记录保留）。

    v2.48.0：归档前交 season_renew 判定是否应自动续订下一季或暂缓归档。
    """
    try:
        sub = db.get_pan_sub(sid)
        if not sub:
            return
        # force=True：跳过 120s 缓存读，避免拿本轮补齐之前的旧 completion 判定
        r = _substat.describe(sub, force=True).get("completion") or {}
        if r.get("complete") and int(r.get("future") or 0) == 0 and int(r.get("extra") or 0) == 0:
            ren = {}
            try:
                from services import season_renew
                ren = season_renew.before_archive(sub, r, detail=detail, now=now) or {}
            except Exception as e:
                try:
                    log.warn("transfer.season_renew", e, str(sub.get("name") or sid))
                except Exception:
                    pass
                # 防提前归档开启时异常也保守暂缓，避免 TMDB/续订判定故障导致误归档。
                try:
                    from services import season_renew as _sr
                    _st = _sr.get_settings()
                    if _st.get("enabled") and _st.get("prevent_early_archive"):
                        _hold_retry(sid)
                        return
                except Exception:
                    pass
            if isinstance(ren, dict) and ren.get("allow_archive") is False:
                try:
                    log.info("transfer.auto_archive", "hold sid=%s reason=%s"
                             % (sid, ren.get("reason") or ""))
                except Exception:
                    pass
                _hold_retry(sid)
                return
            db.update_pan_sub(sid, enabled=0, archived=1)
            detail_txt = "剧集已全部补齐，已自动停用并归档。"
            stats = [("进度", "%s/%s 集" % (r.get("existing"), r.get("expected")))]
            if isinstance(ren, dict) and ren.get("next_sid"):
                _ns = int(ren.get("next_season") or 0)
                _nid = ren.get("next_sid")
                if ren.get("created"):
                    detail_txt = "本季已补齐并自动归档；已自动创建第 %d 季订阅 #%s。" % (_ns, _nid)
                    stats.append(("续订", "第 %d 季 #%s" % (_ns, _nid)))
                elif ren.get("next_status") == "all_seasons":
                    detail_txt = "本季已补齐并自动归档；下一季由全部季订阅 #%s 覆盖。" % _nid
                    stats.append(("续订", "全部季 #%s" % _nid))
                elif ren.get("next_status") == "existing":
                    detail_txt = "本季已补齐并自动归档；下一季订阅 #%s 已存在。" % _nid
                    stats.append(("续订", "第 %d 季 #%s" % (_ns, _nid)))
            try:
                notify.send_task(
                    "archive", sub.get("name"),
                    detail_txt,
                    title_suffix="（%s/%s）" % (r.get("existing"), r.get("expected")),
                    stats=stats,
                    poster=_sub_poster(sub))
            except Exception:
                pass
            try:
                db.add_notif("ok", "已归档 · %s（%s/%s）" % (sub.get("name"), r.get("existing"), r.get("expected")),
                             kind="pan_archive", target=sub.get("name") or "")
            except Exception:
                pass
    except Exception:
        pass


# ── M-03 / M-05 / M-15：运行可观测性、超时看门狗与错误上报辅助 ────────────────
_APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_TF_LOG = os.path.join(_APP_DIR, "app.log")
# 同一订阅超时被放弃后，其孤儿线程仍可能在跑；用此表阻止同订阅并发双跑，
# 孤儿线程结束时自行移除；陈旧标记按 2×上限清理（防止 C 层阻塞永不返回时永久卡死）。
_ORPHAN = {}
_ORPHAN_LOCK = threading.Lock()
# A-05：超时放弃时，主线程不再释放租约，改由仍在运行的孤儿线程在真正退出时释放；
# 此表标记「租约由谁负责释放」，防止主线程 finally 误放导致跨进程可双跑。
_LEASE_KEEP = {}
# A-02/D-08：超时放弃后孤儿线程收尾期设冷却时间戳，期间 new run 早退并在 job 写 fail；
# 孤儿线程真正退出时清除。仅进程内可观测，跨进程仍由租约兜底。
_COOLDOWN = {}
# P3：记录每个 sid 的孤儿线程对象。_ORPHAN 的 2×上限时间戳清理只是兜底；正常情况
# 应先看线程是否还活着——线程已退出就不该继续阻挡新运行（否则时间戳窗口内会误判
# 仍在收尾，白等最多 2×RUN_MAX_SECONDS 且每轮写 fail job）。
_ORPHAN_THREAD = {}


def run_max_seconds():
    """（M-03）单次运行墙钟上限（秒），默认 21600（6 小时，覆盖大磁力整季包下载+上传），可由 RUN_MAX_SECONDS 覆盖。"""
    try:
        return max(60, int(config.g("RUN_MAX_SECONDS", "21600") or 21600))
    except Exception:
        return 21600


def _fail_prebuilt_job(job_id, msg):
    """A-02/D-02：_run_pan 早退（抢锁/孤儿冷却/租约失败）时，把调用方预建的 queued job
    回写为 fail 并给出原因，避免 job 永久卡 queued、UI 显示"已启动"却无任何记录。"""
    try:
        if job_id:
            _final_job_status(int(job_id), "fail", str(msg)[:480])
    except Exception:
        pass


def _cooldown_left(sid):
    """A-02/D-08：返回该订阅剩余冷却秒数（>0 表示超时孤儿仍在收尾，禁止重跑）。"""
    try:
        with _ORPHAN_LOCK:
            return max(0.0, float(_COOLDOWN.get(sid) or 0) - time.time())
    except Exception:
        return 0.0


def _tflog(msg):
    """最小日志：走 core.log 统一日志接口（含轮转/级别/进程锁），避免直接 open(app.log)
    与 core.log 的轮转互相踩踏（A-26）。"""
    try:
        from core import log as _log
        _log.info("transfer", str(msg))
    except Exception:
        pass
    try:
        print(msg, flush=True)
    except Exception:
        pass


def _magnet_plan(sub):
    """教父磁力补集规划（最后兜底）：仅在网盘链路全部无源时调用，失败返回 None。"""
    try:
        from services import sub_magnet
        for _i in range(2):
            _r = sub_magnet.plan_for_sub(sub, apply=False)
            if _r:
                return _r
            _tflog("magnet plan: empty attempt %d" % (_i + 1))
            time.sleep(1.2)
        return None
    except Exception as _e:
        _tflog("magnet plan: %s" % _e)
        return None


def _magnet_apply(sub, job_id=None):
    """教父磁力补集执行（最后兜底）：逐集建子任务并下载，失败返回 None。"""
    try:
        from services import sub_magnet
        # 停止请求可能落在转存循环中途（循环 break 后 moved==0 仍会走到这里）；
        # 已在取消态时不得再新起一次最长数小时的磁力下载。
        if is_cancelled(sub.get("id")):
            return None
        for _i in range(2):
            _r = sub_magnet.apply_for_sub(
                sub, job_id=job_id, cancel=lambda: is_cancelled(sub.get("id")))
            if _r:
                return _r
            _tflog("magnet apply: empty attempt %d" % (_i + 1))
            time.sleep(1.5)
        return None
    except Exception as _e:
        _tflog("magnet apply: %s" % _e)
        return None


def _tferr(stage, exc):
    """（M-05）记录一处此前被 `except: pass` 吞掉的转存/落盘/strm 失败。

    写 app.log + 指标 transfer_errors:<stage> + 返回短消息；调用方据此把失败
    反映到结果 msg / strm_failed，避免"实际缺集却显示 done"的假成功。
    """
    msg = (str(exc)[:160] or exc.__class__.__name__)
    _tflog("[transfer_error] stage=%s: %s" % (stage, msg))
    try:
        from core import metrics
        metrics.inc("transfer_errors:" + str(stage))
    except Exception:
        pass
    return msg


def _observe_wait(stage, t0):
    """（M-15）观测一次长等待耗时；超阈值（SLOW_STAGE_MS 默认 600s）额外计数告警。"""
    try:
        ms = (time.time() - t0) * 1000.0
        try:
            from core import metrics
            metrics.observe(str(stage) + "_ms", ms)
        except Exception:
            pass
        try:
            lim = int(config.g("SLOW_STAGE_MS", "600000") or 600000)
        except Exception:
            lim = 600000
        if ms > lim:
            _tflog("[slow_stage] %s 耗时 %.0fms 超过阈值 %dms" % (stage, ms, lim))
            try:
                from core import metrics
                metrics.inc(str(stage) + "_slow")
            except Exception:
                pass
    except Exception:
        pass


def _wait_copy_cancelable(dest, names, total_timeout, stage="cd2_wait"):
    """（M-23）CD2 复制等待分段轮询：每段 SEG 秒复查 is_cancelled，保留原超时总上限。

    分段间隔 SEG 默认 5s（原 15s，fix5 缩短以加快“停止”响应），可用 env/config
    `COPY_POLL_SEG` 覆盖，并 clamp 到 [2, 60] 秒。缩短分段只降低停止延迟，
    不改变 total_timeout 总上限、也不改变重试次数。

    - 复制完成 → 返回 cd2x.wait_copy 的 ok dict；
    - 用户请求停止 → 返回 {"ok": False, "stopped": True, ...}；
    - 超过 total_timeout → 返回最后一次 {"ok": False, "msg": "CD2 复制超时", "last": ...}。
    """
    # D3-P2：超时来自调用方配置（PAN_XL_TIMEOUT/PAN_ALI_TIMEOUT）；None/非法才用默认，
    # 显式传 0 不再被悄悄放大成 5400s（原先 `or 5400` 会把 0 变成 5400）。
    if total_timeout is None:
        total_timeout = 5400
    try:
        total_timeout = int(total_timeout)
    except Exception:
        total_timeout = 5400
    if total_timeout <= 0:
        total_timeout = 5400
    # （M-23/fix5）默认分段 15s → 5s，env `COPY_POLL_SEG` 可覆盖，clamp 2..60s。
    try:
        seg = int(config.g("COPY_POLL_SEG", "5") or 5)
    except Exception:
        seg = 5
    seg = max(2, min(60, seg))
    t0 = time.time()
    last = None
    while True:
        remain = total_timeout - (time.time() - t0)
        if remain <= 0:
            return {"ok": False, "msg": "CD2 复制超时", "last": last}
        st = int(min(seg, remain))
        wr = cd2x.wait_copy(dest, names, timeout=st)
        if wr.get("ok"):
            return wr
        last = wr.get("last")
        if is_cancelled():
            return {"ok": False, "stopped": True,
                    "msg": "已按请求停止（等待 CD2 复制中，已复制未确认）", "last": last}


def _run_pan(sid, apply, job_id=None):
    """返回执行权：True=真正获得锁+租约并执行（或已按排队取消处理）；
    False=未获得执行权（无订阅/抢锁失败/孤儿在跑/租约被占），调用方应据此回写
    fail 而非让预建 queued 行永久卡住（M-07）。"""
    sub = db.get_pan_sub(sid)
    if not sub:
        return False
    _season = int(sub.get("season") or 0)
    try:
        _episodes.set_plan_context(sub, _season)
    except Exception:
        pass
    lk = _sub_lock(sid)
    if not lk.acquire(blocking=False):
        # A-07/D-02：抢锁失败不再静默，把预建 job 回写 fail。
        _fail_prebuilt_job(job_id, "未获得运行锁：该订阅正在运行或刚结束，请稍后重试")
        return False
    # （M-03）若上一次运行已超时被放弃、其孤儿线程仍在跑，则本次直接让出，避免同一
    # 订阅并发双跑；孤儿线程结束后会自行移除标记。陈旧标记按 2×上限清理。
    _nowt = time.time()
    _limit0 = run_max_seconds()
    _orphan_alive = False
    with _ORPHAN_LOCK:
        _ots = _ORPHAN.get(sid)
        if _ots is not None:
            # P3：先看孤儿线程是否还活着。线程已退出（或从未记录）即便时间戳仍在窗口内，
            # 也应立即清理标记，不再白等最多 2×上限、也不再把 job 误写 fail。
            _oth = _ORPHAN_THREAD.get(sid)
            _dead = (_oth is not None and not _oth.is_alive())
            _expired = (_nowt - _ots) > 2 * _limit0
            if _dead or (_oth is None and _expired):
                _ORPHAN.pop(sid, None)
                _LEASE_KEEP.pop(sid, None)
                _COOLDOWN.pop(sid, None)
                _ORPHAN_THREAD.pop(sid, None)
                _ots = None
            elif _expired:
                # R4-C-07：孤儿线程仍存活但已超 2×上限 —— 绝不按时间强制清除。
                # 超时后主线程已释放 _sub_lock，若此刻清掉 _ORPHAN / _LEASE_KEEP，
                # 而 claim_pan_sub_run 允许同 owner 重入 → 同一订阅两个线程同时转存、
                # 双写台账与目标目录。保持让出本次运行（走下方 fail 分支）。
                _orphan_alive = True
                _tflog("[orphan_alive] sid=%s 孤儿线程仍存活且已超 2×上限(%.0fs)，本次让出；"
                       "如需强制解除请重启应用" % (sid, _nowt - _ots))
                try:
                    log.err("transfer.orphan_alive",
                            "sid=%s age=%.0fs thread_alive=1" % (sid, _nowt - _ots))
                except Exception:
                    pass
    if _ots is not None:
        # A-02/D-08：孤儿仍在收尾（冷却中），写 job fail 说明原因，而非静默 False。
        _cd = _cooldown_left(sid)
        lk.release()
        if _orphan_alive:
            _fail_prebuilt_job(job_id, "上一次运行的孤儿线程仍在执行（已超 2× 上限），"
                                       "为避免同一订阅并发双跑本次让出；如需强制解除请重启应用")
        else:
            _fail_prebuilt_job(job_id, "上一次运行正在收尾（冷却约 %ds），请稍后重试" % int(_cd))
        return False
    owner = db.current_owner()
    try:
        lease = int(config.g("RUN_LEASE_SECONDS", "7200") or 7200)
    except Exception:
        lease = 7200
    try:
        claimed = db.claim_pan_sub_run(sid, owner, lease)
    except Exception as e:
        # fail-closed：DB 异常时不放行，避免无租约双进程重复转存（R-09）
        print("claim_pan_sub_run error, skip run sid=%s: %s" % (sid, e), flush=True)
        claimed = False
    if not claimed:
        lk.release()
        _fail_prebuilt_job(job_id, "未获得订阅租约（可能被其它进程占用或租约冲突），请稍后重试")
        return False
    # （M-02）排队期取消：claim 成功之后、clear_cancel 之前若已存在取消位，说明用户
    # 在"排队等待 / 尚未真正开始"时点了停止。此时绝不执行转存：清取消位、释放租约与锁、
    # 写 job/进度为 stopped 后直接返回。（正常路径下每次运行结束都会清掉残留取消位，
    # 所以此处只可能是本次排队期间新置的取消，不会误伤下轮调度。）
    if is_cancelled(sid):
        clear_cancel(sid)
        try:
            db.release_pan_sub_run(sid, owner)
        except Exception:
            pass
        try:
            db.set_pan_sched(sid, last_run=db.now(), last_status="stopped")
        except Exception:
            pass
        try:
            if job_id:
                _final_job_status(job_id, "stopped", "排队期已取消（未执行转存）")
            else:
                db.add_job("pan_run", sub["name"], "stopped", "排队期已取消（未执行转存）", sid=sid)
        except Exception:
            pass
        set_progress(sid, running=False, phase="stopped", moved=0, msg="排队期已取消")
        lk.release()
        return True
    # 取消状态在成功拿到锁与租约之后再初始化：重复运行因抢不到锁会提前 return，
    # 若在抢锁前就 clear_cancel，会把正在运行实例的"停止"请求清掉（R-02）。
    clear_cancel(sid)
    _set_cur_sid(sid)
    set_progress(sid, running=True, phase="plan", msg=("执行中：聚合候选中…" if apply else "预演中：聚合候选中…"),
                 moved=0, total=None, missing=None)
    # 心跳续约：运行期间每 60s 刷新租约，长任务不会因租约过期被其它进程抢占
    _hb_stop = threading.Event()

    def _heartbeat():
        _fail = 0
        while not _hb_stop.wait(60):
            try:
                db.touch_pan_sub_run(sid, owner)
                _fail = 0
            except Exception as _he:
                # （M-03）心跳续约失败不再静默：计数 + 指标 + 连续 2 次告警
                _fail += 1
                _tflog("[heartbeat] 续约失败 sid=%s 连续=%d: %s" % (sid, _fail, _he))
                try:
                    from core import metrics
                    metrics.inc("heartbeat_fail")
                except Exception:
                    pass
                if _fail >= 2:
                    try:
                        notify.send_task(
                            "heartbeat", sub.get("name"),
                            "租约续约连续失败 %d 次：%s" % (_fail, _he),
                            title_suffix="（连续失败 %d 次）" % _fail,
                            poster=_sub_poster(sub))
                    except Exception:
                        pass

    try:
        threading.Thread(target=_heartbeat, daemon=True).start()
    except Exception:
        pass
    jid = job_id or 0  # A-12：进入 try 前先初始化，避免 add_job 抛异常时外层 except 引用未定义 jid
    try:
        try:
            db.set_pan_sched(sid, last_status="running")
        except Exception:
            pass
        if job_id:
            db.update_job(job_id, "running", "开始 (apply=%s)" % apply)
            jid = job_id
        else:
            try:
                jid = db.add_job("pan_run", sub["name"], "running", "开始 (apply=%s)" % apply, sid=sid)
            except Exception:
                jid = 0  # A-12：建 job 失败不中断本次执行，也不掩盖后续真实错误
        _set_cur_jobid(jid)
        try:
            # （M-03）把真正的 _transfer 放进可等待超时的子线程里跑：一旦超过
            # RUN_MAX_SECONDS 仍未返回，则置取消位让其在检查点协作退出，并把本次
            # 运行标记为 timeout、释放租约 / 心跳 / 并发槽，避免一个卡死任务永久占坑
            # 拖垮整个调度（默认仅 3 个 worker）。
            _limit = run_max_seconds()
            _t_run0 = time.time()
            _box = {}
            _timed_out = False

            def _worker():
                try:
                    _CUR.tok = _tok_sid(sid)   # 子线程内继承取消键，is_cancelled() 才可见
                    _CUR.jid = int(jid or 0)   # A-03：子线程内同步 job 上下文
                    _episodes.set_plan_context(sub, _season)  # A-03：限定季/订阅上下文在本 worker 线程内生效
                    # A-14：job_id 显式贯穿 _run_pan→_worker→_transfer→_apply_best/stage/ledger。
                    # 兼容既有 2 参签名/测试桩：仅当目标函数接受 job_id 时才传入。
                    try:
                        _tf_params = inspect.signature(_transfer).parameters
                    except (TypeError, ValueError):
                        _tf_params = {}
                    if "job_id" in _tf_params:
                        _box["res"] = _transfer(sub, apply, job_id=jid)
                    else:
                        _box["res"] = _transfer(sub, apply)
                except Exception as _we:
                    _box["err"] = _we
                finally:
                    with _ORPHAN_LOCK:
                        _keep = _LEASE_KEEP.pop(sid, False)
                        # D1-P2-5：先清取消位，再摘除孤儿标记，避免「摘除后新任务已启动、
                        # 本线程随后 clear_cancel 误清新任务取消位」的窗口。
                        try:
                            if clear_cancel(sid):
                                # R4-C-09：停止请求落在 worker 收尾窗口 → 任务已实际跑完，
                                # 终态以实际结果为准，但必须留痕（否则用户只看到「停止无效」）。
                                _box["late_cancel"] = True
                                try:
                                    db.add_notif("warn", "停止请求到达时任务已在收尾，结果以实际为准 · %s"
                                                 % (sub.get("name") or ""), kind="pan_run",
                                                 target=sub.get("name") or "")
                                except Exception:
                                    pass
                        except Exception:
                            pass
                        # A-02/D-08：无论 keep 与否都清除孤儿标记，否则超时一次后
                        # 该订阅会被 _ORPHAN 阻挡最长 2×run_max_seconds 无法重跑。
                        _ORPHAN.pop(sid, None)
                        _ORPHAN_THREAD.pop(sid, None)   # P3：孤儿线程已退出，清线程引用
                        if _keep:
                            _COOLDOWN.pop(sid, None)   # 孤儿真正退出，解除冷却
                    if _keep:
                        # A-05：本次是「超时放弃后仍在收尾」的孤儿线程，退出时由它释放租约，
                        # 避免主线程提前释放造成跨进程可双跑。
                        try:
                            db.release_pan_sub_run(sid, owner)
                        except Exception:
                            pass
                    try:
                        _set_cur_jobid(0)   # A-14：worker 结束时清理线程级 job 上下文
                    except Exception:
                        pass
                    try:
                        _episodes.clear_plan_context()   # 清理线程级订阅/季上下文，避免线程复用串剧
                    except Exception:
                        pass

            _w = threading.Thread(target=_worker, daemon=True)
            _w.start()
            _w.join(_limit)
            if _w.is_alive():
                _timed_out = True
                try:
                    _cancel_ev(_tok_sid(sid)).set()   # 协作式叫停孤儿线程
                except Exception:
                    pass
                with _ORPHAN_LOCK:
                    _ORPHAN[sid] = time.time()
                    _LEASE_KEEP[sid] = True   # 租约交由孤儿线程退出时释放
                    _COOLDOWN[sid] = time.time() + _limit   # A-02/D-08：收尾期冷却可观测
                    _ORPHAN_THREAD[sid] = _w   # P3：记录孤儿线程，后续按存活状态判定
                try:
                    db.touch_pan_sub_run(sid, owner)   # 刷新租约窗口，覆盖孤儿线程收尾期
                except Exception:
                    pass
                res = {"ok": False, "timeout": True,
                       "msg": "运行超时（%ds）已中止，进入冷却收尾（约 %ds），稍后重试" % (_limit, _limit)}
            elif _box.get("err") is not None:
                raise _box["err"]
            else:
                res = _box.get("res") or {}
            if _timed_out:
                _dur_ms = (time.time() - _t_run0) * 1000.0
                try:
                    from core import metrics
                    metrics.inc("run_timeouts")
                    metrics.observe("run_duration_ms", _dur_ms)
                except Exception:
                    pass
                try:
                    fc = db.bump_fail_count(sid)
                except Exception:
                    fc = int(sub.get("fail_count") or 0) + 1
                nr = _backoff_next(fc)
                _alert_sub_fail(sub, fc, res.get("msg", ""))
                try:
                    _final_job_status(jid, "timeout", res["msg"], res)
                except Exception:
                    pass
                try:
                    db.set_pan_sched(sid, last_run=db.now(), last_status="timeout",
                                     fail_count=fc, next_retry=nr)
                except Exception:
                    pass
                set_progress(sid, running=False, phase="timeout", moved=0, msg=res["msg"])
                try:
                    notify.send_task(
                        "timeout", sub.get("name"), res["msg"],
                        title_suffix="（第 %d 次，%s 后重试）" % (fc, nr),
                        attempt=fc, retry=nr,
                        stats=[("超时", "%ds" % _limit)],
                        poster=_sub_poster(sub))
                except Exception:
                    pass
                try:
                    db.add_notif("err", "运行超时 · %s：超过 %ds 未完成" % (sub.get("name"), _limit),
                                 kind="pan_run", target=sub.get("name") or "")
                except Exception:
                    pass
                return True
            if res.get("stopped") or is_cancelled(sid):
                try:
                    from core import metrics
                    metrics.inc("cancel_hits")
                except Exception:
                    pass
                _mv = res.get("moved")
                _nmv = len(_mv) if isinstance(_mv, list) else int(res.get("moved_count") or 0)
                _mmsg = res.get("msg") or "已按请求停止"
                _final_job_status(jid, "stopped", _mmsg, res)
                db.set_pan_sched(sid, last_run=db.now(), last_status="stopped", last_moved=_nmv)
                set_progress(sid, running=False, phase="stopped", moved=_nmv, msg=_mmsg)
                try:
                    notify.send_task(
                        "stopped", sub.get("name"), _mmsg,
                        title_suffix="（已转存 %d 集）" % _nmv,
                        stats=[("已转存", "%d 集" % _nmv)],
                        poster=_sub_poster(sub))
                except Exception:
                    pass
                return True
            ok = bool(res.get("ok"))
            moved = res.get("moved")
            nmoved = len(moved) if isinstance(moved, list) else int(res.get("moved_count") or 0)
            skip_kind = res.get("no_source") or res.get("no_reuse") or res.get("no_episode")
            pending = bool(res.get("pending_magnet"))
            infra = bool(res.get("infra_error"))
            partial = ok and apply and (res.get("still_missing") or res.get("coverage_missing") or res.get("strm_failed"))
            _jst = "done" if (ok and not partial) else ("skip" if (not ok and (skip_kind or pending or infra)) else ("partial" if partial else "fail"))
            try:
                _final_job_status(jid, _jst, res.get("msg", ""), res)
            except Exception as _e:
                # C-P2-8：主状态写失败只记日志，不让成功运行被外层 except 记为 error+退避。
                log.warn("transfer.state_write", _e)
            if ok:
                if apply:
                    up = bool(res.get("up_to_date"))
                    st = "uptodate" if up else ("partial" if partial else "ok")
                    try:
                        db.set_pan_sched(sid, last_run=db.now(), last_status=st,
                                         last_moved=nmoved, fail_count=0, next_retry=None)
                    except Exception as _e:
                        log.warn("transfer.state_write", _e)
                    _miss = res.get("missing_count")
                    if _miss is None:
                        _miss = len(res.get("still_missing") or res.get("coverage_missing") or [])
                    set_progress(sid, running=False, phase="done", moved=nmoved,
                                 missing=_miss, msg=res.get("msg", ""))
                    if nmoved > 0:
                        # 磁力只是「已下载并移入转移目录」，还要等 CD2 上传 123 才算入库，
                        # 通知标题不能报「转存完成 / 已新增」，否则上传失败也会显示成功。
                        _errs = res.get("errors") if isinstance(res.get("errors"), list) else None
                        if res.get("via") == "magnet":
                            _st = "magnet"
                            _sfx = "（%d 集等待 CD2 上传）" % nmoved
                        else:
                            _st = "partial" if (partial or _errs) else "ok"
                            _sfx = "（新增 %d 集）" % nmoved
                        _stats = [("新增", "%d 集" % nmoved)]
                        try:
                            _miss_n = int(_miss or 0)
                        except Exception:
                            _miss_n = 0
                        if _miss_n > 0:
                            _stats.append(("仍缺", "%d 集" % _miss_n))
                        _nt = notify.task_title(_st, sub.get("name"), _sfx)
                        notify.send_task(
                            _st, sub.get("name"), res.get("msg", ""),
                            title_suffix=_sfx, stats=_stats,
                            target=res.get("target") or res.get("show_dir") or "",
                            errors=_errs, poster=_sub_poster(sub))
                        try:
                            db.add_notif("warn" if _st == "partial" else "ok", _nt,
                                         kind="pan_run", target=sub.get("name") or "")
                        except Exception:
                            pass
                    _auto_archive(sid)
                else:
                    try:
                        db.set_pan_sched(sid, last_status="dry")
                    except Exception as _e:
                        log.warn("transfer.state_write", _e)
                    set_progress(sid, running=False, phase="done", moved=0, msg=res.get("msg", ""))
            elif pending:
                # 磁力已提交过（台账命中）：在冷却窗口内等待下载落库，不算失败。
                # 用短退避而不是 nosource 的 12h，落库后下一轮即可被 existing 识别。
                try:
                    _ph = int(config.g("MAGNET_PENDING_RETRY_MIN", "60") or 60)
                except Exception:
                    _ph = 60
                nr = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() + _ph * 60))
                db.set_pan_sched(sid, last_run=db.now(), last_status="pending", fail_count=0, next_retry=nr)
                set_progress(sid, running=False, phase="pending", moved=0, msg=res.get("msg", ""))
            elif infra:
                # 环境类失败（本机 qB 不可达/磁盘满/权限/网络）：不是内容失败，不计 fail_count。
                # 用 MAGNET_INFRA_RETRY_MIN（默认 30 分钟）短退避，环境恢复后即可重试。
                try:
                    _ih = int(config.g("MAGNET_INFRA_RETRY_MIN", "30") or 30)
                except Exception:
                    _ih = 30
                nr = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() + _ih * 60))
                _prev = str(sub.get("last_status") or "")
                db.set_pan_sched(sid, last_run=db.now(), last_status="infra",
                                 fail_count=0, next_retry=nr)
                set_progress(sid, running=False, phase="infra", moved=0, msg=res.get("msg", ""))
                if _prev != "infra":
                    notify.send_task(
                        "infra", sub.get("name"),
                        res.get("infra_msg") or res.get("msg", ""),
                        title_suffix="（磁盘/权限/网络，%d 分钟后重试）" % _ih,
                        retry=nr, poster=_sub_poster(sub))
            elif skip_kind:
                hrs = int(config.g("NOSOURCE_RETRY_H", "12") or 12)
                # v2.47.0：开播窗口内的 no_source 不退避 12h，改为窗口内加密重试；
                # 即将开播时提前到开播可检索时刻，避免退避跨过首播窗口。
                try:
                    from services import release_calendar as _cal
                    _retry_at = _cal.retry_ts(sub, time.time(), default_hours=hrs)
                except Exception:
                    _retry_at = time.time() + hrs * 3600
                nr = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(_retry_at))
                st = "noreuse" if res.get("no_reuse") else ("noepisode" if res.get("no_episode") else "nosource")
                _prev = str(sub.get("last_status") or "")
                db.set_pan_sched(sid, last_run=db.now(), last_status=st, fail_count=0, next_retry=nr)
                set_progress(sid, running=False, phase="skip", moved=0, msg=res.get("msg", ""))
                # 状态未变时不重复推送：nosource 每 12h 重试一次，33 条订阅会刷出
                # 每天 ~66 条同样内容的通知（线上实测），只保留"首次进入该状态"。
                if _prev != st:
                    notify.send_task(
                        "skip", sub.get("name"), res.get("msg", ""),
                        title_suffix="（%s 后重试）" % nr, retry=nr,
                        poster=_sub_poster(sub))
            elif res.get("source_error"):
                # D-11：上游源异常（任一搜索源抛错）→ 5–15 分钟短退避，区别于 no_source 的 12h。
                try:
                    _lo = int(config.g("SOURCE_ERROR_RETRY_MIN_MIN", "5") or 5)
                except Exception:
                    _lo = 5
                try:
                    _hi = int(config.g("SOURCE_ERROR_RETRY_MAX_MIN", "15") or 15)
                except Exception:
                    _hi = 15
                if _hi < _lo:
                    _hi = _lo
                _mins = _lo if _hi == _lo else random.randint(_lo, _hi)
                nr = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() + _mins * 60))
                db.set_pan_sched(sid, last_run=db.now(), last_status="sourceerror", fail_count=0, next_retry=nr)
                set_progress(sid, running=False, phase="source_error", moved=0, msg=res.get("msg", ""))
                notify.send_task(
                    "sourceerror", sub.get("name"), res.get("msg", ""),
                    title_suffix="（%d 分钟后重试）" % _mins, retry=nr,
                    poster=_sub_poster(sub))
            else:
                try:
                    fc = db.bump_fail_count(sid)
                except Exception:
                    fc = int(sub.get("fail_count") or 0) + 1
                nr = _backoff_next(fc)
                _alert_sub_fail(sub, fc, res.get("msg", ""))
                db.set_pan_sched(sid, last_run=db.now(), last_status="fail", fail_count=fc, next_retry=nr)
                set_progress(sid, running=False, phase="fail", moved=0, msg=res.get("msg", ""))
                notify.send_task(
                    "fail", sub.get("name"), res.get("msg", ""),
                    title_suffix="（第 %d 次，%s 后重试）" % (fc, nr),
                    attempt=fc, retry=nr, poster=_sub_poster(sub))
                try:
                    db.add_notif("err", "转存失败 · %s：%s" % (sub.get("name"), (res.get("msg") or "")[:120]),
                                 kind="pan_run", target=sub.get("name") or "")
                except Exception:
                    pass
        except Exception as e:
            log.err("transfer.run_pan", e, "sid=%s" % sid)
            try:
                fc = db.bump_fail_count(sid)
            except Exception:
                fc = int(sub.get("fail_count") or 0) + 1
            nr = _backoff_next(fc)
            _alert_sub_fail(sub, fc, str(e)[:200])
            # P3：异常收口的状态写每一步独立 try。此前 update_job / set_pan_sched 若因
            # DB 锁(如 SQLITE_BUSY)抛错，会让 except 分支本身再抛，异常从 except 逃逸到
            # finally，job 永久停在 running、订阅无 fail/退避——最坏情况永久卡死不再重试。
            if jid:
                try:
                    _final_job_status(jid, "error", str(e))
                except Exception:
                    pass
            try:
                db.set_pan_sched(sid, last_run=db.now(), last_status="error", fail_count=fc, next_retry=nr)
            except Exception:
                pass
            try:
                set_progress(sid, running=False, phase="error", moved=0, msg=str(e))
            except Exception:
                pass
            try:
                notify.send_task(
                    "error", sub.get("name"), str(e),
                    title_suffix="（第 %d 次，%s 后重试）" % (fc, nr),
                    attempt=fc, retry=nr, poster=_sub_poster(sub))
            except Exception:
                pass
            try:
                db.add_notif("err", "运行异常 · %s：%s" % (sub.get("name"), str(e)[:120]),
                             kind="pan_run", target=sub.get("name") or "")
            except Exception:
                pass
    finally:
        try:
            _hb_stop.set()
        except Exception:
            pass
        _keep_lease = False
        try:
            with _ORPHAN_LOCK:
                _keep_lease = bool(_LEASE_KEEP.get(sid))
        except Exception:
            _keep_lease = False
        if not _keep_lease:
            try:
                db.release_pan_sub_run(sid, owner)
            except Exception:
                pass
        try:
            _set_cur_jobid(0)   # A-14：主线程结束清理 job 上下文，避免残留影响后续
        except Exception:
            pass
        lk.release()


def _enrich_links(links, limit=6):
    """把 PanSou 候选预览前 N 条：解析 shareCode + 查 share-info 拿文件名/大小。"""
    out = []
    for l in links[:limit]:
        item = {"url": l.get("url"), "pwd": l.get("pwd", ""), "note": l.get("note", "")}
        ps = pan.parse_share(l.get("url", ""), l.get("pwd"))
        if ps:
            item["shareCode"] = ps["shareCode"]
            item["receiveCode"] = ps["receiveCode"]
            try:
                info = pan.cs_share_info(ps["shareCode"], ps["receiveCode"])
                data = info.get("data") if isinstance(info, dict) else None
                lst = data.get("list") if isinstance(data, dict) else None
                if lst:
                    item["files"] = [{"fileName": x.get("fileName"), "fileSize": x.get("fileSize"),
                                      "isFolder": x.get("isFolder")} for x in lst[:5]]
                    item["totalSize"] = sum(int(x.get("fileSize") or 0) for x in lst)
            except Exception as e:
                item["err"] = str(e)[:80]
        out.append(item)
    return out


def _season_for(picked_name, base, rel=None, default=None):
    """季号来源：文件名 → 来源相对路径 → 目标剧名 → 订阅季号 → 1。

    来源相对路径必须参与判定：`Show/Season 3/01.mkv` 这类目录里的季号只存在于 rel，
    只看文件名会把只有裸集号的 S3 包误判成 S01。default 供调用方传入订阅自带的季号。
    """
    from services import normalize
    try:
        for probe in (base or "", rel or "", picked_name or ""):
            s = normalize._season_or_none(probe)
            if s is not None:
                return s
        # 订阅 season=0 表示「不限季/全季」，不是特别篇，不能当季号用。
        d = int(default or 0)
        return d if d > 0 else 1
    except Exception:
        return 1


def _cur_job():
    """当前线程绑定的 job id（0 表示无）。优先读 _CUR.jid，其次解析 tok（j:<jid>）。"""
    j = getattr(_CUR, "jid", 0)
    if j:
        try:
            return int(j)
        except Exception:
            return 0
    t = _cur_tok()
    if t.startswith("j:"):
        try:
            return int(t[2:])
        except Exception:
            return 0
    return 0


def _share_hash(t):
    """分享级幂等键：<via>:<shareCode>:<receiveCode> 的 sha1 前 16 位。

    与文件级规范名组合成 transferred_item 的唯一键；同一分享重复聚合不会重复落账。
    """
    try:
        t = t or {}
        via = str(t.get("via") or "123").strip()
        sc = str(t.get("shareCode") or t.get("shareId") or "").strip()
        rc = str(t.get("receiveCode") or t.get("pwd") or "").strip()
        if not sc:
            return ""
        return hashlib.sha1(("%s:%s:%s" % (via, sc, rc)).encode("utf-8")).hexdigest()[:16]
    except Exception:
        return ""


def _ledger(share_hash, category, target_name, final, raw_base, path="", file_id="", source="", job_id=None):
    """把一次成功落盘写入 transferred_item，并识别需要人工复核的文件。

    规则：
      - 台账只做审计/跨分类查重，跳过的判定仍以目标目录 stat 为准。
      - final 与 raw_base 相同且是视频扩展名 → 说明规范名未生成，标记 manual_review（不阻断其它文件）。
    返回 True 表示已落账、False 表示被标记复核或落账失败（均不抛出）。
    """
    try:
        from core import metrics
    except Exception:
        metrics = None
    try:
        from services import normalize as _norm
    except Exception:
        _norm = None
    raw_base = str(raw_base or "")
    final = str(final or "") or raw_base
    ext = raw_base.rsplit(".", 1)[-1].lower() if "." in raw_base else ""
    is_video = bool(_norm and ext in _norm.VIDEO_EXTS)
    want_ok = bool(final) and final != raw_base
    season = 0
    try:
        _s = _season_for(target_name, raw_base)
        season = 0 if _s is None else int(_s)
    except Exception:
        season = 0
    episode = 0
    try:
        episode = int((_norm._parse_episode(raw_base) if _norm else None) or 0)
    except Exception:
        episode = 0
    try:
        if share_hash:
            new = db.record_item(share_hash, final, source=source, sid=_cur_sid(),
                                 raw_name=raw_base, season=season, episode=episode,
                                 category=category, cd2_path=path, file_id=file_id,
                                 job_id=(job_id if job_id is not None else _cur_job()))
            if metrics:
                metrics.inc("item_recorded" if new else "item_refreshed")
    except Exception as e:
        # D1-P2-21：台账写失败不再静默——记日志并可观测，否则审计/跨分类查重会漏。
        _tflog("ledger.record_item 失败 share=%s final=%s: %r" % (share_hash, final, e))
        try:
            if metrics:
                metrics.inc("ledger_fail")
        except Exception:
            pass
    if is_video and not want_ok:
        jid = _cur_job()
        if jid > 0:
            try:
                db.flag_review(jid, "待人工复核：%s 未生成规范名（集号解析失败）" % raw_base,
                               {"raw_name": raw_base, "category": category, "path": path})
                if metrics:
                    metrics.inc("manual_review")
            except Exception:
                pass
        return False
    return True


def _transfer_share(share_code, receive_code, category, target_name, apply=False):
    """把指定 123 分享整包转存到分类目录 → 规范化重命名 → 验收 strm（123 原生）。"""
    if not apply:
        try:
            pv = pan123.preview_share(share_code, receive_code, depth=10, max_nodes=5000)
            if pv.get("truncated"):
                return {"ok": False, "msg": "123 分享预览被截断（目录过大），请缩小范围"}
            tree = (pv.get("tree") or []) if pv.get("success") else []
            files = [x.get("name") for x in tree if not x.get("isDir")]
            return {"ok": True, "dry": True, "msg": "dry-run：将转存 %d 个文件 → %s" % (len(files), category), "files": files}
        except Exception as e:
            return {"ok": False, "msg": "预览失败：" + str(e)}
    pv = pan123.preview_share(share_code, receive_code, depth=10, max_nodes=5000)
    if pv.get("truncated"):
        return {"ok": False, "msg": "123 分享预览被截断（目录过大），已中止而不是漏转"}
    if not pv.get("success") or not pv.get("tree"):
        return {"ok": False, "msg": "123 分享预览失败：" + str(pv.get("error") or "无文件")}
    tree = pv["tree"]
    items = {x.get("rel"): x for x in tree if not x.get("isDir")}
    picks = list(items.keys())
    if not picks:
        return {"ok": False, "msg": "分享内没有文件"}
    t = {"shareCode": share_code, "receiveCode": receive_code, "tree": tree, "items": items, "via": "123"}
    return _clouds.dest().save_group(t, picks, category, target_name or picks[0])

# R4-C P1-11：终态集合（db._TERMINAL_STATUSES 的超集，补 error / partial / skipped）。
# job 一旦落到其中任一状态，就不该被「迟到的另一个终态写」改掉。
_FINAL_STATUSES = frozenset((
    "done", "fail", "error", "skip", "skipped", "partial",
    "timeout", "stopped", "interrupted", "orphaned",
))
# 「中断类」终态：既不能被后台收尾线程的 done/fail 覆盖，也不能覆盖已落定的其它终态。
_INTERRUPT_STATUSES = frozenset(("timeout", "stopped"))


def _final_job_status(jid, status, message, detail=None):
    """C-2 / R4-C P1-11：写 job 状态前先读当前 status，双向保护终态不被覆盖。

    - 正向（C-2）：已被主线程标记 timeout/stopped 时，后台仍在收尾的 daemon 线程不得把 job
      改回 done/fail/error——否则掩盖真实超时，前端误以为转存成功。
    - 反向（R4-C P1-11）：job 已落定为其它终态（done/fail/error/skip/partial/interrupted/
      orphaned）时，迟到的 timeout/stopped 也不得覆盖——主线程 join 超时与子线程收尾存在竞态，
      on_timeout 可能晚于 impl 的终态写，把「其实已完成」改写成超时并触发退避重试。
    - jid 为空（0/None/非数字）直接返回，不去 db.get_job(0) 误读。
    - R5C-01：判定与写交给 db.update_job(guard=) 在同一把 _lock 内完成。旧实现先 get_job
      再 update_job，两个写者都读到 running、判定都放行，后取锁者覆盖前者。
    """
    try:
        jid = int(jid)
    except Exception:
        return
    if jid <= 0:
        return
    _kept = []

    def _guard(cur, new):
        if cur == new:
            return False
        if cur in _INTERRUPT_STATUSES and new not in _INTERRUPT_STATUSES:
            _kept.append(cur)
            return True
        if new in _INTERRUPT_STATUSES and cur in _FINAL_STATUSES:
            _kept.append(cur)
            return True
        return False

    try:
        _wrote = db.update_job(jid, status, message, detail, guard=_guard)
    except Exception as e:
        try:
            _tflog("[job] update_job 失败 job=%s status=%s: %s" % (jid, status, e))
        except Exception:
            pass
        return
    if _wrote is False and _kept:
        try:
            _tflog("[job] 保留终态 %s，忽略 %s（job=%s）" % (_kept[0], status, jid))
        except Exception:
            pass


def _run_with_timeout(fn, args, limit, msg_tpl, on_timeout=None, on_finish=None):
    """P3：在子线程里跑 fn(*args) 并最多等 limit 秒。

    超时后：调用 on_timeout(消息) 记录超时结果，主线程立即返回超时字典并释放并发槽，
    fn 所在 daemon 线程继续收尾（不阻塞调度/接口）。非超时场景原样返回 fn 的返回值或抛出
    其异常。limit<=0 视为不限时，直接同步调用。

    C-1：on_finish 在 fn *真正结束时*（无论主线程是否已超时返回）回调一次。调用方据此把
    「目标互斥锁的释放」绑定到 fn 的实际生命周期，而不是主线程的返回时刻——否则超时后主线程
    立即释放 _dir_lock，还在子线程写目标目录的任务就失去了并发保护。
    """
    try:
        limit = int(limit)
    except Exception:
        limit = 0
    if limit <= 0:
        try:
            return fn(*args)
        finally:
            if on_finish:
                try:
                    on_finish()
                except Exception:
                    pass
    box = {}

    def _w():
        try:
            box["res"] = fn(*args)
        except Exception as e:
            box["err"] = e
        finally:
            if on_finish:
                try:
                    on_finish()
                except Exception:
                    pass

    t = threading.Thread(target=_w, daemon=True)
    t.start()
    t.join(limit)
    if t.is_alive():
        msg = msg_tpl % limit
        try:
            if on_timeout:
                on_timeout(msg)
        except Exception:
            pass
        try:
            log.err("transfer.run_timeout", None, "%s args=%r" % (msg, args[:3]))
        except Exception:
            pass
        return {"ok": False, "timeout": True, "msg": msg}
    if box.get("err") is not None:
        raise box["err"]
    return box.get("res")


def _run_share_transfer(share_code, receive_code, category, target_name, apply, job_id=None):
    _lkey = _dir_lock_key(category, target_name, share_code)
    _lk = _sub_lock(_lkey)
    if not _lk.acquire(blocking=False):
        if job_id:
            _final_job_status(int(job_id), "skip",
                              "同一目标正在转存中，跳过重复提交" + _lock_busy_note(_lkey))
        return
    _lock_mark(_lkey)
    # C-1：锁的释放交给 _run_with_timeout 的 on_finish（fn 真正结束时回调），而非主线程返回即释放。
    # 否则整包转存墙钟超时后主线程先 release，daemon 子线程仍在写目标目录 → 并发保护失效。
    _rel_once = {"done": False}

    def _release():
        if not _rel_once["done"]:
            _rel_once["done"] = True
            _lock_unmark(_lkey)
            try:
                _lk.release()
            except Exception:
                pass

    try:
        return _run_share_transfer_locked(share_code, receive_code, category, target_name, apply, job_id,
                                          on_finish=_release)
    except Exception:
        _release()
        raise


def _run_share_transfer_locked(share_code, receive_code, category, target_name, apply, job_id=None, on_finish=None):
    """P3：整包转存加墙钟上限，避免卡死（网络挂起/大包）永久占用 runpool 并发槽
    （槽位耗尽后所有请求 429）。超时后在子线程继续跑（daemon），主线程先返回超时结果
    并释放并发槽；真正的写操作仍由子线程收尾，重复提交由 _dir_lock 挡住（C-1：锁由 on_finish
    在实际结束时释放）。"""
    return _run_with_timeout(
        _run_share_transfer_impl,
        (share_code, receive_code, category, target_name, apply, job_id),
        run_max_seconds(),
        "整包转存超时（%ds）",
        lambda _msg: _final_job_status(int(job_id), "timeout", _msg, {"ok": False, "timeout": True})
        if job_id else None,
        on_finish=on_finish)


def _run_share_transfer_impl(share_code, receive_code, category, target_name, apply, job_id=None):
    # P1-09：优先复用接口层预建的 queued job 行（job_id），否则自建（兼容旧调用）。
    try:
        jid = int(job_id) if job_id else 0
    except Exception:
        jid = 0
    if jid:
        # C-P2-9：running 状态写在 try 内，DB 异常不致预建 queued job 永久卡 queued。
        try:
            db.update_job(jid, "running", "开始 (apply=%s)" % apply)
        except Exception as _e:
            log.warn("transfer.mark_running", _e)
    else:
        jid = db.add_job("pan_transfer", target_name or share_code, "running", "开始 (apply=%s)" % apply)
    # 分享整包转存也接入统一取消机制：以 -jid 作为线程级 sid，使 _save_pan123_group
    # 内部的 is_cancelled() 检查点生效。每次 jid 唯一，事件键天然新鲜，无需预清（R-04）。
    _set_cur_job(int(jid))
    try:
        res = _transfer_share(share_code, receive_code, category, target_name, apply)
        if res.get("stopped") or is_cancelled():
            try:
                from core import metrics
                metrics.inc("cancel_hits")
            except Exception:
                pass
            _final_job_status(jid, "stopped", res.get("msg") or "已按请求停止")
            return
        _final_job_status(jid, "done" if res.get("ok") else "fail", res.get("msg", ""), res)
    except Exception as e:
        _final_job_status(jid, "error", str(e))
    finally:
        if clear_cancel_job(int(jid)):
            # R4-C-09：停止请求落在收尾窗口（最后一次 is_cancelled() 之后、清理之前），
            # 转存已实际结束 → 终态以实际结果为准，但留痕让用户知道「停止」为何无效。
            try:
                db.add_notif("warn", "停止请求到达时转存已在收尾，结果以实际为准（job %s）" % jid,
                             kind="pan_transfer", target=str(jid))
            except Exception:
                pass


def _cd2_existing(tgt):
    """列 CD2 目标目录；status 非 0 时抛错，不能返回空集合。"""
    r = cd2.list_dir(tgt, force=True)
    status = str(r.get("status") or "")
    if status not in ("", "0"):
        raise RuntimeError("CD2 列举失败 status=%s %s" % (status, r.get("errmsg") or ""))
    return {f.get("name") for f in (r.get("files") or []) if not f.get("isDirectory")}


def _move_picks_from_tmp(tmp_path, category, target_name, picks, apply, needed_bytes=0, share_hash="", source="cloudsaver"):
    """把临时目录 tmp_path 中勾选的 rel 移动到 /123云盘/EMBY/<cat>/<剧名>，重名/跨目录重复跳过，规范化并出 strm。"""
    from services import normalize
    from services import episodes as _eps_mod
    cat = str(category).strip("/")
    catpath = categories.base(cat)
    picks = [str(p).strip("/") for p in (picks or []) if str(p).strip()]
    if not picks:
        return {"ok": False, "msg": "未选择任何内容"}
    if not apply:
        return {"ok": True, "dry": True, "msg": "dry-run：选择性转存 %d 项 → %s" % (len(picks), catpath)}
    ok, smsg = guards.check_space(needed_bytes)
    if not ok:
        return {"ok": False, "msg": smsg}
    tgt_name = re.sub(r'[\\/:*?"<>|]', '_', (target_name or "未命名").strip() or "未命名")
    _dirs, _derr = _cd2_list_dirs2(catpath, retries=1)
    if _derr:
        # CD2 鉴权/网络失败时原来会当成「目录为空」，进而重复建目录、重名检查失效、
        # 移动全部失败却只报「移动失败」。这里直接暴露真实原因。
        return {"ok": False, "stage": "cd2", "cd2_error": True,
                "msg": "CD2 目录列举失败：%s（请检查 CD2 token / CD2_BASE）" % _derr}
    dirs = {d["name"]: d.get("path") for d in _dirs}
    tgt_path = None; picked_name = tgt_name
    _pick = normalize.pick_existing_dir(list(dirs.keys()), tgt_name)
    if _pick:
        tgt_path = dirs.get(_pick) or (catpath + "/" + _pick)
        picked_name = _pick
    if not tgt_path:
        cd2.create_folder(catpath, picked_name)
        tgt_path = catpath + "/" + picked_name
    tr = cd2.list_dir(tgt_path, force=True)
    if tr.get("status") != "0":
        return {"ok": False, "stage": "cd2", "cd2_error": True,
                "msg": "CD2 列举目标目录失败：status=%s %s" % (tr.get("status"), tr.get("errmsg") or "")}
    ex = {f.get("name") for f in tr.get("files", [])}
    _title = (_sub_keyword({"name": picked_name, "category": category}) or picked_name)
    _title = re.sub(r"\s*[（(]\s*\d{4}\s*[)）]\s*$", "", _title).strip() or _title
    _resolver = None
    def _want_name(base, rel=None):
        ext = base.rsplit(".", 1)[-1].lower() if "." in base else ""
        if ext not in normalize.VIDEO_EXTS:
            return None, False
        raw_s, raw_e, known = _eps_mod.parse_season_episode(base, rel)
        if not raw_e:
            return None, False
        if not known:
            _ps = normalize._season_or_none(picked_name)
            if _ps is not None:
                raw_s, known = _ps, True
        ep = raw_e
        season = 0
        if _resolver is not None:
            rr = _resolver.resolve(raw_s, raw_e, season_known=known)
            if rr.get("skipped") or int(rr.get("episode") or 0) <= 0:
                return None, True
            season = int(rr.get("season") or 0)
            ep = int(rr["episode"])
        else:
            season = _season_for(picked_name, base, rel)
            season = 0 if season is None else season
        quality = normalize._parse_quality(base)
        try:
            return normalize._ep_newname(_title, season, ep, quality, ext, None), False
        except Exception:
            return None, False
    bases = [p.split("/")[-1] for p in picks]
    _j0 = _cur_job()
    if _j0 > 0:
        try:
            db.set_job_stage(_j0, "organizing")
        except Exception:
            pass
    _mf = RenameManifest(kind="auto_transfer", title="%s/%s" % (cat, picked_name),
                         category=cat, target=picked_name, job_id=_j0)
    other = guards.cross_dir_dupes(category, picked_name, bases)
    # 集级去重：库内文件都躺在 Season N/ 子目录且已规范化为「剧名 (年) - SxxExx [画质].mkv」，
    # 而 ex 只取目标目录顶层名字 —— 于是「同一集再来一次」永远不命中，搬进去再规范化后
    # 就变成重复集（历史 duplicate_episode 就是这么来的）。这里按 (季,集) 实际扫描一次。
    _tgt_eps = set()
    try:
        _tid, _tnm = _eps_mod.resolve_show_dir_multi(category, [picked_name, tgt_name])
        if _tid:
            _tgt_eps = _eps_mod._scan_eps_strict(_tid)
    except Exception as e:
        return {"ok": False, "stage": "target_scan",
                "msg": "目标剧集目录扫描失败，已中止本次转存：%s" % (e or "未知错误"),
                "retry": True}
    try:
        _ctx_sub = _eps_mod.plan_sub()
        if _ctx_sub:
            from services import episode_numbering as _numbering
            _resolver = _numbering.Resolver(_ctx_sub, ex_pairs=_tgt_eps)
            _eps_mod.set_plan_existing(_tgt_eps)
    except Exception:
        _resolver = None
    moved = []; skipped = []; _mv_meta = []
    for rel in picks:
        base = rel.split("/")[-1]
        src = tmp_path + "/" + rel
        want, _skip_ep = _want_name(base, rel)
        if _skip_ep:
            skipped.append(base + "（集号越界或无法换算，已跳过）"); continue
        try:
            _k = _eps_mod._leaf_key({"name": want or base})
        except Exception:
            _k = None
        if _k is not None and _k in _tgt_eps:
            skipped.append(base + "（该集已存在）"); continue
        if base in ex or (want and want in ex):
            skipped.append(base + "（已存在）"); continue
        if base in other:
            skipped.append(base + "（其它分类已存在）"); continue
        mv = cd2.move_file([src], tgt_path)
        if mv.get("status") == "0" and mv.get("success") is not False:
            # 先把来源路径里的季号写进文件名，再做目录级 reorganize：
            # 裸集号文件搬进剧目录后只剩剧名作线索，会丢掉 `Season 3/` 这类季号。
            final = base
            if want and want != base:
                try:
                    rn = cd2.rename_file(tgt_path + "/" + base, want)
                    if isinstance(rn, dict) and rn.get("success"):
                        final = want
                        _mf.record("rename_path",
                                   old_path=tgt_path + "/" + base,
                                   new_path=tgt_path + "/" + want)
                except Exception:
                    pass
            moved.append(final); ex.add(final); ex.add(base)
            if want:
                ex.add(want)
            _mv_meta.append((base, final))
        else:
            skipped.append(base + "（移动失败：" + str(mv.get("errmsg") or mv.get("error") or "") + "）")
    ep_desc = ""
    try:
        _yp = normalize._year_of(picked_name, " ".join(bases))
        _rr = normalize.reorganize_show(category, picked_name, year=_yp, apply=True,
                                        recorder=_mf.record)
        ep_desc = _rr.get("msg") or ""
    except Exception as e:
        ep_desc = "集名规范化异常:" + str(e)
    # 阶段 A：整理完成后再落账（reorganize 可能把 want 改成实际入库名，以目录为准）
    if _mv_meta:
        try:
            tr2 = cd2.list_dir(tgt_path, force=True)
            _names = {f.get("name") for f in tr2.get("files", [])} if tr2.get("status") == "0" else set()
        except Exception:
            _names = set()
        for _b, _w in _mv_meta:
            _nm = _w if (_w in _names or _b not in _names) else _b
            _ledger(share_hash, cat, picked_name, _nm, _b,
                    path=tgt_path + "/" + _nm, source=source)
    try:
        _strm_before = _strm._strm_count_for(cat, picked_name)
    except Exception:
        _strm_before = None
    try:
        _strm.trigger(cat, picked_name); trigger = "webhook-a_task"; strm_msg = "已用 a_task webhook 增量触发"
    except Exception as e:
        trigger = "ss_run-error"; strm_msg = "兜底失败：" + str(e)
    # P2-11：整包转存后做一次轻量 STRM 存在性抽检（非阻断，仅记录；缺失只 log.err）
    try:
        _strm_spot_check(cat, picked_name, moved, before=_strm_before)
    except Exception:
        pass
    # A-15：原实现末尾固定返回 ok=True，即使 moved 为空、skipped 全部为 cd2.move_file 失败
    # 仍按成功处理，导致"选择性转存任务 done 但一个文件都没移动"。改为：
    # ok = moved>0 或 所有 skip 均为已存在类原因；只要存在"移动失败"且无成功项则 ok=False。
    _failed = [s for s in skipped if "移动失败" in s]
    _ok = bool(moved) or (len(_failed) == 0)
    _msg = "选择性转存：移动 %d 项%s；%s；%s" % (
        len(moved), ("，跳过 %d 项" % len(skipped)) if skipped else "",
        ep_desc or "集名未变", strm_msg)
    _mf.finish(ok=_ok)
    _res = {"ok": _ok, "msg": _msg,
            "moved": moved, "skipped": skipped, "target": tgt_path, "trigger": trigger,
            "moved_count": len(moved), "failed_count": len(_failed),
            "manifest_id": _mf.id}
    if not _ok:
        _res["stage"] = "move"
        _res["msg"] = "选择性转存失败：0 项成功，%d 项移动失败" % len(_failed)
    return _res


def _selective_transfer(share_code, receive_code, category, target_name, picks, apply=False):
    """选择性转存：123 原生预览 → 仅转存勾选文件并触发 strm。"""
    picks = [str(p).strip("/") for p in (picks or []) if str(p).strip()]
    if not picks:
        return {"ok": False, "msg": "未选择任何内容"}
    if not apply:
        return {"ok": True, "dry": True, "msg": "dry-run：选择性转存 %d 项" % len(picks)}
    if _need_default_target_name(target_name):
        target_name = _default_target_name(picks)
    pv = pan123.preview_share(share_code, receive_code, depth=10, max_nodes=5000)
    if pv.get("truncated"):
        return {"ok": False, "msg": "123 分享预览被截断（目录过大），已中止而不是漏转"}
    if not pv.get("success") or not pv.get("tree"):
        return {"ok": False, "msg": "123 分享预览失败：" + str(pv.get("error") or "无文件")}
    tree = pv["tree"]
    items = {x.get("rel"): x for x in tree if not x.get("isDir")}
    missing = [x for x in picks if x not in items]
    if missing:
        return {"ok": False, "msg": "分享中找不到：%s" % ", ".join(missing[:3])}
    t = {"shareCode": share_code, "receiveCode": receive_code, "tree": tree,
         "items": items, "via": "123"}
    return _clouds.dest().save_group(t, picks, category, target_name)

def _preview_candidate(c, keep=False):
    """优先 123 原生 API 预览（文件夹/单文件分享均支持）；失败才回退 CloudSaver。返回 (pv, via)。"""
    try:
        pv0 = pan123.preview_share(c["shareCode"], c.get("receiveCode", ""), depth=10, max_nodes=5000)
        if pv0.get("success") and pv0.get("tree") and not pv0.get("truncated"):
            return pv0, "123"
    except Exception:
        pass
    try:
        pv = pan.preview_share(c["shareCode"], c.get("receiveCode", ""), keep=keep)
    except Exception as e:
        pv = {"success": False, "error": str(e)}
        try:
            from services import ranking as _rk
            _rk._info_fail(e)
        except Exception:
            pass
    if pv.get("success") and pv.get("tree") and not pv.get("truncated"):
        return pv, "cs"
    if pv.get("truncated"):
        pv = {"success": False, "error": "CloudSaver 预览被截断，已中止" }
    if keep and pv.get("tmp_path"):
        try:
            cd2.delete_path(pv["tmp_path"])
        except Exception:
            pass
    try:
        pv2 = pan123.preview_share(c["shareCode"], c.get("receiveCode", ""), depth=10, max_nodes=5000)
    except Exception as e:
        pv2 = {"success": False, "error": str(e)}
        try:
            from services import ranking as _rk
            _rk._info_fail(e)
        except Exception:
            pass
    if pv2.get("success") and pv2.get("tree") and not pv2.get("truncated"):
        return pv2, "123"
    return {"success": False, "error": (pv.get("error") or pv2.get("error") or "预览失败")}, ""


def _mark_non_episode_trees(trees, ranking_pub, media_type):
    """TV 订阅不能把电影合集/单部电影当作可用剧集源。

    ranking 只基于分享标题，无法识别标题相同但内容是剧场版的分享；预览拿到真实 tree
    后再做一次内容级校验，未识别到 SxxExx/集号的树不进入拼图，同时把 ranking 标为无效。
    """
    if str(media_type or "tv").strip().lower() != "tv":
        return trees
    from services import episodes
    kept, bad = [], set()
    for t in (trees or []):
        if episodes.tree_has_episode(t.get("tree") or []):
            kept.append(t)
        else:
            bad.add(t.get("shareCode"))
    if bad:
        for r in (ranking_pub or []):
            if r.get("shareCode") in bad:
                r["valid"] = False
                r["err"] = "非剧集资源：未识别到 SxxExx 集号"
    return kept


_TARGET_NAME_SENTINELS = ("", "未命名", "未命名文件夹", "unnamed")


def _is_movie_sub(sub):
    """F-P1-1：电影订阅走整片转存，不参与 SxxExx 拼图。"""
    return str((sub or {}).get("media_type") or "tv").strip().lower() == "movie"


_MOVIE_SKIP_WORDS = ("sample", "trailer", "预告", "花絮", "特典")


def _movie_pick(t):
    """从候选 tree 中挑电影主视频：排除样片/花絮/字幕，取体积最大者。

    返回相对路径列表（0 或 1 项）。多 CD 电影暂按单片处理，避免把花絮一并转存。
    """
    from services import normalize as _nz
    best = None
    for nd in (t or {}).get("tree") or []:
        if not isinstance(nd, dict) or nd.get("isDir"):
            continue
        rel = str(nd.get("rel") or "").strip("/")
        base = rel.rsplit("/", 1)[-1]
        ext = base.rsplit(".", 1)[-1].lower() if "." in base else ""
        if ext not in _nz.VIDEO_EXTS:
            continue
        low = base.lower()
        if any(w in low for w in _MOVIE_SKIP_WORDS):
            continue
        try:
            sz = int(nd.get("size") or ((t.get("items") or {}).get(rel) or {}).get("size") or 0)
        except Exception:
            sz = 0
        if best is None or sz > best[0]:
            best = (sz, rel)
    return [best[1]] if best else []


def _movie_shape(r, target_name, ranking_pub):
    """把 _save_pan123_group 的结果补齐为 _apply_best 的统一形状。"""
    r = dict(r or {})
    moved = r.get("moved") or []
    r.setdefault("ok", bool(moved))
    r["moved_count"] = len(moved)
    r["skipped_count"] = len(r.get("skipped") or [])
    r["missing_count"] = 0 if moved else 1
    r["still_missing"] = [] if moved else [target_name]
    r["ranking"] = ranking_pub
    r["via"] = "123-movie"
    return r


def _sp_record_share(t, r):
    """v2.46.0：把 123 分享转存结果写入片源健康记忆（失败不阻断主流程）。"""
    try:
        from services import source_pick
        sc = str((t or {}).get("shareCode") or "")
        if not sc:
            return
        r = r if isinstance(r, dict) else {}
        moved = len(r.get("moved") or [])
        skipped = len(r.get("skipped") or [])
        no_reuse = int(r.get("no_reuse") or 0)
        if moved > 0 or (skipped > 0 and not no_reuse):
            ok, err = True, ""
        elif no_reuse or r.get("error") or r.get("strm_failed") or r.get("msg"):
            ok = False
            err = str(r.get("msg") or r.get("error")
                      or ("无 123 哈希" if no_reuse else "转存失败"))
        else:
            return
        source_pick.record_share(sc, (t or {}).get("channel") or "未知", ok, err)
    except Exception:
        pass


def _apply_movie(sub, trees, target_name, ranking_pub, job_id=None):
    """F-P1-1：电影订阅按整片转存；逐候选尝试，成功一部即止。"""
    dest = _clouds.dest()
    last = None
    tgt = target_name or (sub.get("name") or "").strip()
    try:
        from services import normalize as _nz
        tgt = _nz.subscription_show_name(sub, tgt) or tgt
    except Exception:
        pass
    cat = sub.get("category") or ""
    for t in trees or []:
        if is_cancelled(sub.get("id")):
            break
        picks = _movie_pick(t)
        if not picks:
            continue
        if t.get("via") == "123":
            last = dest.save_group(t, picks, cat, tgt)
        elif t.get("tmp"):
            last = dest.move_group(t["tmp"], cat, tgt, picks, True)
        else:
            continue
        _sp_record_share(t, last)
        if (last or {}).get("moved"):
            return _movie_shape(last, tgt, ranking_pub)
    if last is not None:
        return _movie_shape(last, tgt, ranking_pub)
    ma = _magnet_apply(sub, job_id)
    if ma:
        return ma
    return {"ok": False, "no_episode": True, "msg": "电影资源未找到可转存的视频文件",
            "moved": [], "moved_count": 0, "skipped_count": 0, "missing_count": 1,
            "still_missing": [tgt], "ranking": ranking_pub}


def _movie_plan_payload(sub, trees, target_name, ranking_pub, apply):
    """F-P1-1：电影预演——每个候选最多贡献一个整片。"""
    shares = []
    for t in trees or []:
        picks = _movie_pick(t)
        if picks:
            shares.append({"shareCode": t.get("shareCode", ""),
                           "receiveCode": t.get("receiveCode", ""),
                           "picks": picks, "episodes": []})
    if not shares:
        return None
    _lbl = target_name or "电影"
    return {"ok": True, "dry": not apply, "target_name": target_name,
            "shares": shares, "shares_count": len(shares),
            "covered": [_lbl], "missing": [_lbl], "missing_count": 1,
            "still_missing": [], "existing": [], "existing_count": 0,
            "msg": "电影 · 可转存 1 部（%d 个候选）" % len(shares),
            "ranking": ranking_pub, "via": "123-movie"}


def _need_default_target_name(target_name):
    """判定目标名是否需要按所选路径兜底推导（空 / 未命名 等占位值）。

    T-05：把原先散落在 _selective_transfer / _save_pan123_group 两处的同一段
    sentinel 判断收敛为一个 helper，语义逐字节等价（同样的哨兵集合、同样的
    strip 后比较），避免多处复制漂移。
    """
    return str(target_name or "").strip() in _TARGET_NAME_SENTINELS


def _default_target_name(picks):
    """目标名为空时按所选路径推导：优先取顶层目录名，单文件取文件名去扩展。"""
    try:
        p0 = str((picks or [""])[0]).strip("/")
    except Exception:
        return ""
    if not p0:
        return ""
    parts = p0.split("/")
    nm = parts[0] if len(parts) > 1 else os.path.splitext(parts[0])[0]
    nm = re.sub(r"^[A-Za-z]{1,3}\s+(?=[\u4e00-\u9fff])", "", nm)
    nm = re.sub(r'[\\/:*?"<>|]', "_", nm).strip()
    return nm


def _post_save_reorganize(category, picked_name, bases, sub, moved, recorder=None):
    """123 转存后的命名整理。返回 (rename_failed, rzo)。

    失败必须暴露给上层：旧实现 `except Exception: pass` 让「转存成功但文件名永远不标准」
    完全无痕。moved 为空时（没有真正落盘的文件）整理失败属正常，不算失败。
    recorder 用于把 reorganize 的移动/改名写进 manifest，支持事后回滚。
    """
    from services import normalize as _nz
    _sub = sub or {}
    try:
        _yp = _nz._year_of(picked_name, " ".join(bases or []))
        _rzo = _nz.reorganize_show(category, picked_name, year=_yp, apply=True,
                                   template=_sub.get("ep_template") or None,
                                   rename_regex=_sub.get("rename_regex") or None,
                                   rename_repl=_sub.get("rename_repl"),
                                   recorder=recorder) or {}
    except Exception as e:
        _rzo = {"ok": False, "msg": "命名整理异常：%s" % e}
    if moved and not _rzo.get("ok"):
        _rm = str(_rzo.get("msg") or "命名整理失败")
        try:
            log.err("transfer.reorganize", None, "%s/%s: %s" % (category, picked_name, _rm))
        except Exception:
            pass
        return [_rm], _rzo
    return [], _rzo


def _save_pan123_group(t, picks, category, target_name):
    """单文件分享直转：123 mshare copy/save → 目标目录 → 集名规范化 → 出 strm。"""
    if not _src_allowed("123"):
        return {"ok": False, "msg": "转存来源白名单未包含 123（PAN_TRANSFER_SOURCES）", "moved": [], "skipped": [], "done": True}
    from services import normalize, episodes
    # R2：订阅里的命名模板/正则随 tree 的 "sub" 键传下来（无订阅的手动整包转存为 None，走默认格式）。
    _sub = t.get("sub") or {}
    cat = str(category).strip("/")
    catpath = categories.base(cat)
    picks = [str(p).strip("/") for p in (picks or []) if str(p).strip()]
    if not picks:
        return {"ok": False, "msg": "未选择任何内容", "moved": [], "skipped": []}
    if _need_default_target_name(target_name):
        target_name = _default_target_name(picks)
    items = t.get("items") or {}
    need = sum(int((items.get(p) or {}).get("size") or 0) for p in picks)
    ok, smsg = guards.check_space(need)
    if not ok:
        return {"ok": False, "msg": smsg, "moved": [], "skipped": []}
    try:
        emby = config.g("EMBY_CID", "6543013")
        cat_id = pan123.ensure_folder_path(emby, categories.rel(cat))
        dirs = [i for i in pan123._list_dir(cat_id) if int(i.get("Type") or 0) == 1]
        tn = re.sub(r'[\\/:*?"<>|]', "_", (target_name or "未命名").strip() or "未命名")
        picked_name = tn
        tgt_id = None
        _pick = normalize.pick_existing_dir([i.get("FileName") or "" for i in dirs], tn)
        if _pick:
            picked_name = _pick
            for i in dirs:
                if (i.get("FileName") or "") == _pick:
                    tgt_id = str(i["FileId"]); break
        if not tgt_id:
            tgt_id = pan123.create_folder(cat_id, picked_name)
    except Exception as e:
        return {"ok": False, "msg": "目标目录解析失败：" + str(e), "moved": [], "skipped": []}
    # 目标目录列举失败必须中止本次转存：空集会被误判成「目标一集都没有」，
    # 从而把整季重新转存一遍（123 限流时尤其容易发生）。
    try:
        ex = {i.get("FileName") for i in pan123._list_dir(tgt_id)}
        target_eps = episodes._scan_eps_strict(tgt_id)
    except Exception as e:
        return {"ok": False, "stage": "target_scan",
                "msg": "目标目录扫描失败，已中止本次转存：%s" % (e or "未知错误"),
                "moved": [], "skipped": [], "retry": True}
    _title = (_sub_keyword({"name": picked_name, "category": category}) or picked_name)
    _title = re.sub(r"\s*[（(]\s*\d{4}\s*[)）]\s*$", "", _title).strip() or _title
    _resolver = None
    try:
        from services import episode_numbering as _numbering
        _resolver = _numbering.Resolver(_sub, ex_pairs=target_eps)
    except Exception:
        _resolver = None

    def _want_name(base, rel=None):
        # F-P1-1：电影不做集号改名（否则《007》《12怒汉》会被当成 S00E07/S01E12）。
        if _is_movie_sub(_sub):
            return None, False
        ext = base.rsplit(".", 1)[-1].lower() if "." in base else ""
        if ext not in normalize.VIDEO_EXTS:
            return None, False
        raw_s, raw_e, known = episodes.parse_season_episode(base, rel)
        if not raw_e:
            return None, False
        if not known:
            _ps = normalize._season_or_none(picked_name)
            if _ps is not None:
                raw_s, known = _ps, True
        ep = raw_e
        season = 0
        if _resolver is not None:
            rr = _resolver.resolve(raw_s, raw_e, season_known=known)
            if rr.get("skipped") or int(rr.get("episode") or 0) <= 0:
                return None, True
            season = int(rr.get("season") or 0)
            ep = int(rr["episode"])
        else:
            ep = normalize._parse_episode(base)
            if ep is None:
                return None, False
            season = _season_for(picked_name, base, rel, _sub.get("season"))
            season = 0 if season is None else season
        quality = normalize._parse_quality(base)
        try:
            return normalize._ep_newname(_title, season, ep, quality, ext, None), False
        except Exception:
            return None, False

    bases = [p.split("/")[-1] for p in picks]
    _j1 = _cur_job()
    if _j1 > 0:
        try:
            db.set_job_stage(_j1, "organizing")
        except Exception:
            pass
    _mf = RenameManifest(kind="auto_transfer", title="%s/%s" % (cat, picked_name),
                         category=cat, target=picked_name, job_id=_j1)
    other = guards.cross_dir_dupes(category, picked_name, bases)
    moved, moved_labels, skipped = [], [], []
    pick_keys = set(); _sv_meta = []
    _pg_sid = _cur_sid()
    if _pg_sid > 0:
        set_progress(_pg_sid, phase="move", moved=0, total=len(picks), msg="转存中 0/%d" % len(picks))
    for rel in picks:
        if is_cancelled():
            break
        base = rel.split("/")[-1]
        it = items.get(rel) or {}
        want, _skip_ep = _want_name(base, rel)
        if _skip_ep:
            skipped.append(base + "（集号越界或无法换算，已跳过）"); continue
        _k = None
        try:
            _k = episodes._leaf_key({"name": want or base})
        except Exception:
            _k = None
        if _k is not None:
            pick_keys.add(_k)
            if _k in target_eps:
                skipped.append(base + "（该集已存在）"); continue
        if base in ex or (want and want in ex):
            skipped.append(base + "（已存在）"); continue
        if base in other:
            skipped.append(base + "（其它分类已存在）"); continue
        ok2, fid, msg = pan123.save_share(t["shareCode"], t.get("receiveCode", ""), it, tgt_id)
        if not ok2:
            skipped.append(base + "（转存失败：" + msg + "）"); continue
        final = want or base
        if final and final != base:
            try:
                if pan123.rename(fid, final):
                    _mf.record("rename", file_id=fid, old=base, new=final)
                else:
                    final = base
            except Exception:
                final = base
        moved.append(final); ex.add(final); ex.add(base)
        # 关键：把刚成功的集同步进 target_eps，否则同一批里同集的另一个画质
        # （如 1080p 与 2160p 两个 rel）会因 target_eps 未更新而被重复转存。
        try:
            _kf = episodes._leaf_key({"name": final})
            if _kf is not None:
                target_eps.add(_kf)
        except Exception:
            pass
        _sv_meta.append((base, final, fid))
        if _pg_sid > 0:
            set_progress(_pg_sid, moved=len(moved), msg="转存中 %d/%d" % (len(moved), len(picks)))
        try:
            _k = episodes._leaf_key({"name": final})
            if _k is not None:
                moved_labels.append(episodes._label(_k))
        except Exception:
            pass
    if is_cancelled():
        _mf.finish(ok=False)
        return {"ok": False, "stopped": True,
                "msg": "已按请求停止（已转存 %d 项，未触发 strm）" % len(moved),
                "moved": moved, "skipped": skipped, "target": catpath + "/" + picked_name,
                "manifest_id": _mf.id}
    rename_failed, _rzo = _post_save_reorganize(category, picked_name, bases, _sub, moved,
                                                recorder=_mf.record)
    # 阶段 A：整理完成后落账（以整理后的目录名为准，避免记录已被改名的中间名）
    if _sv_meta:
        try:
            _names_after = {i.get("FileName") for i in pan123._list_dir(tgt_id)}
        except Exception:
            _names_after = set()
        for _b, _f, _fid in _sv_meta:
            _nm = _f if (_f in _names_after or _b not in _names_after) else _b
            _ledger(_share_hash(t), cat, picked_name, _nm, _b,
                    path=catpath + "/" + picked_name + "/" + _nm, file_id=_fid, source="123")
    # Post-transfer coverage is measured from the target folder after moves;
    # a job can no longer report "done" while quietly missing episodes.
    # F-2：用严格扫描度量转存后覆盖度——宽松版会把 123 限流/网络异常吞成空目录，
    # 导致 coverage 误判缺集（反复重试）或掩盖真实结果。严格版失败时保守回退到入参目标集并留痕。
    try:
        actual_after = episodes._scan_eps_strict(tgt_id)
    except Exception as _e:
        _tflog("[coverage] 严格扫描目标目录失败，回退已知集：%s" % (_e,))
        actual_after = set(target_eps)
    coverage_after = [episodes._label(k) for k in sorted(actual_after)]
    coverage_missing = [episodes._label(k) for k in sorted(pick_keys - actual_after)]
    if is_cancelled():
        _mf.finish(ok=False)
        return {"ok": True, "stopped": True, "msg": "已按请求停止（未触发 strm）", "moved": moved, "skipped": skipped, "done": True,
                "manifest_id": _mf.id}
    strm_res = None
    strm_failed = []
    try:
        strm_res = _strm.trigger_and_wait(cat, picked_name)
        trigger = "webhook-a_task"
        if strm_res.get("ok"):
            strm_msg = "strm 已增长 %d 个" % int(strm_res.get("delta") or 0)
        else:
            # A-08 旧链：delta=0 不代表 strm 缺失——若此前轮次已生成 strm（目标目录已有 .strm），
            # 视为 strm_ok，避免「视频齐全 + strm 已存在」被误判失败而反复重试。
            try:
                _cnt = _strm._strm_count_for(cat, picked_name)
            except Exception:
                _cnt = 0
            if _cnt > 0:
                strm_res = dict(strm_res or {})
                strm_res["ok"] = True
                strm_res["existed"] = _cnt
                strm_msg = "strm 已存在 %d 个（无需新增）" % _cnt
            else:
                strm_msg = "strm 未验收：%s" % (strm_res.get("error") or "未增长")
                strm_failed.append(str(strm_res.get("error") or "未增长"))
    except Exception as e:
        log.err("transfer.save_pan123_group.strm", e, "%s/%s" % (cat, picked_name))
        trigger = "ss_run-error"; strm_msg = "兜底失败：" + str(e); strm_failed.append(str(e)[:120])
    # A-13：单文件直转同样按实际结果计算 ok——本次有 strm 未验收或目标目录仍缺所选集，
    # 都算未完成（ok=False），不再无视 strm_failed / coverage_missing 恒返回 ok=True。
    _ok_save = (not strm_failed) and (not coverage_missing) and (not rename_failed)
    _msg = "单文件直转：移动 %d 项%s；%s" % (len(moved), ("，跳过 %d 项" % len(skipped)) if skipped else "", strm_msg)
    if rename_failed:
        _msg += "；命名整理失败：" + "；".join(rename_failed[:3])
    _mf.finish(ok=_ok_save)
    return {"ok": _ok_save,
            "msg": _msg,
            "moved": moved, "moved_labels": moved_labels, "skipped": skipped,
            "strm_failed": strm_failed, "strm": strm_res,
            "rename_failed": rename_failed,
            "coverage_after": coverage_after, "coverage_missing": coverage_missing,
            "target_episode_count": len(coverage_after),
            "target": catpath + "/" + picked_name, "trigger": trigger,
            "manifest_id": _mf.id}


# A-32 Phase C：网盘后端层（xl / ali / quark + copy 辅助 + fallback）迁出到
# services/transfer_backends.py；此处显式 re-export，保持 transfer.<name> 的旧调用
# 点（services/clouds/*）与 monkeypatch 语义完全不变。
from services.transfer_backends import (
    _xl_enabled,
    _want_name_for,
    _xl_stage_trees,
    _filter_group,
    _copy_prelude,
    _copy_scan_existing,
    _copy_rename_one,
    _copy_rename_part,
    _copy_finalize_strm,
    _copy_result,
    _copy_xl_group,
    _apply_xl,
    _ali_enabled,
    _ali_candidates,
    _ali_stage_trees,
    _ali_find_target,
    _ali_plan_payload,
    _copy_ali_group,
    _apply_ali,
    _quark_enabled,
    _quark_primary,
    _quark_candidates,
    _quark_stage_trees,
    _quark_find_target,
    _quark_reuse_probe,
    _quark_plan_payload,
    _copy_quark_group,
    _apply_quark,
    _try_cloud_fallbacks,
)


_ALI_RE = re.compile(r"https?://(?:www\.)?(?:alipan|aliyundrive)\.com/s/([A-Za-z0-9]+)")
_QUARK_RE = re.compile(r"https?://(?:www\.)?(?:pan\.quark\.cn|drive\.quark\.cn)/s/([A-Za-z0-9]+)")
_QK_CAND_CACHE = LRUDict(512)  # R-15 有界化
_QK_TREE_CACHE = LRUDict(256)  # R-15 有界化


def _apply_best(sub, season=None, job_id=None):
    """拼图式执行：逐个候选秒传(keep)，跨分享聚合每集最优，逐集移动缺失集，能补几集补几集。"""
    from services import ranking, episodes
    _ctx_prev = episodes.snapshot_plan_context()
    try:
        # A-03：显式季号优先，否则回落订阅自身 season；在本（worker）线程设置 threading.local，
        # 保证下面 plan_puzzle / existing_episodes 的「限定季」过滤生效，不再因子线程丢失而串季。
        try:
            _season_v = int(season if season is not None else (sub.get("season") or 0))
        except Exception:
            _season_v = 0
        try:
            episodes.set_plan_context(sub, _season_v)
        except Exception:
            pass
        if job_id:
            try:
                _set_cur_jobid(int(job_id))
            except Exception:
                pass
            # A-14：断言 job 上下文已贯通到执行线程，避免 stage/ledger 落到 job_id=0
            try:
                assert _cur_job() == int(job_id), "A-14 job_id 未贯通: %s != %s" % (_cur_job(), job_id)
            except AssertionError:
                raise
        # 前置：库内已齐全则直接跳过，避免每轮无谓的候选搜索 / 临时转存 / 秒传探测。
        # （连载剧随着新集播出 expected 会增长，届时 missing>0 自然重新进入转存。）
        try:
            _c = (_substat.describe(sub).get("completion") or {})
            if _c.get("scan_error"):
                # 123 列目录失败（限流/网络）时 existing 会被当成空集，若继续走转存会把
                # 整部剧重新搬一遍（重复集）。这里按「上游源异常」短退避重试。
                return {"ok": False, "source_error": True, "moved": [], "moved_count": 0,
                        "skipped_count": 0, "missing_count": 0, "still_missing": [],
                        "ranking": [], "via": "scan_error",
                        "msg": "123 列目录失败（可能触发限流），本轮跳过"}
            if bool(_c.get("complete")) and int(_c.get("missing") or 0) == 0:
                # A-08：complete 仅表示「视频集已齐」，与「strm 已生成」分离。只有当 strm 也齐全
                #（source=strm）时才可安全跳过；若视频在库但 strm 缺失，必须补触发 strm，
                # 否则会出现「complete 却永远没有 strm 可播」的静默缺陷。
                if _c.get("strm_ok"):
                    return {"ok": True, "up_to_date": True, "moved": [], "moved_count": 0,
                            "skipped_count": 0, "missing_count": 0, "still_missing": [],
                            "ranking": [], "via": "skip",
                            "msg": "库内已齐全（%s/%s 集），无需转存，跳过" % (_c.get("existing"), _c.get("expected"))}
                _sname = (sub.get("name") or "").strip()
                # 完成度扫描已解析出真实库内目录名时优先用它触发：订阅名与目录不一致
                #（如「奇遇」vs「奇遇 (2026)」、本地同名空壳目录）时，按订阅名触发会让
                # SmartStrm 扫描空目录/不存在的路径，永远「strm 未增长」。
                _sfolder = str(_c.get("folder") or "").strip()
                try:
                    _sr = _strm.trigger_and_wait(sub.get("category"), _sfolder or _sname)
                except Exception as _se:
                    _sr = {"ok": False, "error": str(_se)}
                if _sr.get("ok"):
                    return {"ok": True, "up_to_date": True, "moved": [], "moved_count": 0,
                            "skipped_count": 0, "missing_count": 0, "still_missing": [],
                            "ranking": [], "via": "strm_backfill", "strm_backfilled": True,
                            "msg": "库内视频齐全，已补齐 strm（+%d）" % int(_sr.get("delta") or 0)}
                _serr = str(_sr.get("error") or "strm 未增长")
                return {"ok": False, "strm_missing": True, "moved": [], "moved_count": 0,
                        "skipped_count": 0, "missing_count": 0, "still_missing": [],
                        "ranking": [], "strm_failed": [_serr], "via": "strm_backfill",
                        "msg": "库内视频齐全但 strm 缺失，补齐失败：%s" % _serr}
        except Exception:
            pass
        _qr_fb = None
        if _quark_primary():
            _tn0 = _sub_target_name(sub)
            _qr0 = _clouds.get("quark").apply(sub, _tn0, None)
            if _qr0.get("no_reuse_flag") or _qr0.get("no_reuse"):
                _qr0 = dict(_qr0); _qr0.setdefault("moved_count", 0); _qr0.setdefault("skipped_count", 0)
                # 夸克无可秒传哈希：留作兜底，继续尝试迅雷源
                _qr_fb = _qr0
            if (not _qr_fb) and (_qr0.get("moved") or (_qr0.get("ok") and "无可用分享" not in str(_qr0.get("msg") or "") and not _qr0.get("still_missing"))):
                return {"ok": True, "moved": _qr0.get("moved") or [], "moved_count": len(_qr0.get("moved") or []),
                        "skipped_count": _qr0.get("skipped_count") or 0,
                        "missing_count": len(_qr0.get("moved") or []), "existing_count": None,
                        "still_missing": _qr0.get("still_missing") or [], "ranking": [],
                        "strm_failed": _qr0.get("strm_failed") or [],
                        "msg": _qr0.get("msg") or "夸克网盘转存", "via": "quark"}
        cands = _clouds.dest().candidates(sub)

        def _deco(res):
            """给无源结果补「分通道明细」，供任务卡展示跳过原因。"""
            if isinstance(res, dict) and not res.get("ok") and not res.get("channels"):
                try:
                    _st = res.get("stats") or _source_advice(_sub_keyword(sub))[1]
                    _q = res if ("夸克" in str(res.get("msg") or "")) else None
                    res["channels"] = _chan_report(len(cands), _st, _q, 0, None)
                except Exception:
                    pass
            return res

        if not cands:
            _tn = _sub_target_name(sub)
            _r, _qf = _try_cloud_fallbacks(sub, _tn, [], _qr_fb)
            if _r:
                return _r
            _qr_fb = _qf
            _ma = _magnet_apply(sub, job_id)
            if _ma:
                return _deco(_ma)
            if _qr_fb:
                return _deco(_qr_fb)
            adv, _st = _source_advice(_sub_keyword(sub))
            msg = "123 无可用候选"
            if adv:
                msg += "；来源统计：" + adv
            return _deco(source_error_result({"msg": msg, "stats": _st, "ranking": []}))
        topk = int(config.g("PAN_TOP_K", "8") or 8)
        pref = config.g("PAN_PREF", "quality") or "quality"
        qpref = str(sub.get("quality") or "2160p").strip()
        valid, scored = ranking.rank_candidates(cands, topk=topk, pref=pref, prefer_quality=qpref, query=_sub_keyword(sub))
        # share-info 探测期的上游异常（CloudSaver 500 / 123 超时等）在 ranking 内部被吞掉，
        # 这里补记到源状态：否则"上游挂了"会被当成"候选都失效"记 12 小时 no_source 退避。
        _flush_info_errors("shareinfo")
        ranking_pub = [{k: v for k, v in r.items() if k != "lst"} for r in scored]
        if not valid:
            _tn = _sub_target_name(sub)
            _r, _qf = _try_cloud_fallbacks(sub, _tn, ranking_pub, _qr_fb)
            if _r:
                return _r
            _qr_fb = _qf
            _ma = _magnet_apply(sub, job_id)
            if _ma:
                return _deco(_ma)
            if _qr_fb:
                return _deco(_qr_fb)
            reasons = sorted({(r.get("err") or "") for r in scored})
            adv, _st = _source_advice(_sub_keyword(sub))
            msg = "123 无可用源"
            if _has_dead_candidate(reasons):
                msg += "（候选多为空分享或已失效）"
            if adv:
                msg += "；来源统计：" + adv
            return _deco(source_error_result({"msg": msg, "stats": _st, "ranking": ranking_pub}))
        target_name = _sub_target_name(sub, (valid[0].get("title") if valid else "") or "未命名")
        n_scan = int(config.g("PAN_SCAN_N", "5") or 5)
        if valid and all((not v.get("is_pack")) and int(v.get("episodes") or 1) <= 1 for v in valid[:n_scan]):
            n_scan = max(n_scan, int(config.g("PAN_SCAN_SINGLE", "24") or 24))
        tmps, trees = [], []
        for c in valid[:n_scan]:
            if is_cancelled(sub.get("id")):
                break
            pv, via = _preview_candidate(c, keep=True)
            tmp = pv.get("tmp_path")
            if pv.get("success") and pv.get("tree") and (tmp or via == "123"):
                if tmp:
                    tmps.append(tmp)
                trees.append({"shareCode": c["shareCode"], "receiveCode": c.get("receiveCode", ""),
                              "tree": pv.get("tree", []), "quality": c.get("quality"),
                              "channel": c.get("channel"), "tmp": tmp, "via": via,
                              # R2：订阅的命名模板/正则随 tree 下传到 _save_pan123_group（其它后端忽略）
                              "sub": sub,
                              "items": {n.get("rel"): n for n in pv.get("tree", []) if not n.get("isDir")}})
            elif tmp:
                try: cd2.delete_path(tmp)
                except Exception: pass
        trees = _mark_non_episode_trees(trees, ranking_pub, sub.get("media_type"))
        try:
            if not trees:
                _r, _qf = _try_cloud_fallbacks(sub, target_name, ranking_pub, _qr_fb)
                if _r:
                    return _r
                _qr_fb = _qf
                _ma = _magnet_apply(sub, job_id)
                if _ma:
                    return _deco(_ma)
                if _qr_fb:
                    return _deco(_qr_fb)
                adv, _st = _source_advice(_sub_keyword(sub))
                msg = "预览失败：候选分享均不可用"
                if adv:
                    msg += "；来源统计：" + adv
                return _deco(source_error_result({"msg": msg, "stats": _st, "ranking": ranking_pub}))
            if _is_movie_sub(sub):
                return _deco(_apply_movie(sub, trees, target_name, ranking_pub, job_id))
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
            moved = skipped = 0
            moved_labels = []
            no_reuse_count = 0
            no_reuse_labels = []
            strm_failed = []
            for sh in pz["picks_by_share"]:
                if is_cancelled(sub.get("id")):
                    break
                t = bysc.get(sh["shareCode"])
                if not t:
                    continue
                pickset = set(sh["picks"]); need = 0
                for nd in t["tree"]:
                    if nd.get("rel") in pickset:
                        need += int(nd.get("size") or 0)
                if t.get("via") == "123":
                    r = _clouds.dest().save_group(t, sh["picks"], sub["category"], target_name)
                else:
                    r = _clouds.dest().move_group(t["tmp"], sub["category"], target_name, sh["picks"], True, needed_bytes=need,
                                             share_hash=_share_hash(sh.get("cand") or sh), source="cloudsaver")
                _sp_record_share(t, r)
                moved += len(r.get("moved") or [])
                skipped += len(r.get("skipped") or [])
                moved_labels += r.get("moved_labels") or []
                no_reuse_count += int(r.get("no_reuse") or 0)
                no_reuse_labels += r.get("no_reuse_labels") or []
                strm_failed += r.get("strm_failed") or []
            cov, miss, ex = pz["covered"], pz["still_missing"], pz["existing"]
            quark_msg = ""
            if miss and _quark_enabled():
                rem = sorted(set(miss) - set(moved_labels))
                if rem:
                    try:
                        qr = _clouds.get("quark").apply(sub, target_name, rem)
                        nm = len(qr.get("moved") or [])
                        moved += nm
                        moved_labels += qr.get("filled") or []
                        skipped += int(qr.get("skipped_count") or 0)
                        no_reuse_count += int(qr.get("no_reuse") or 0)
                        no_reuse_labels += qr.get("no_reuse_labels") or []
                        strm_failed += qr.get("strm_failed") or []
                        if nm:
                            quark_msg = "；夸克源补 %d 集" % nm
                    except Exception as e:
                        quark_msg = "；夸克源异常：" + str(e)[:80]
            xl_msg = ""
            if miss and _xl_enabled():
                rem = sorted(set(miss) - set(moved_labels))
                if rem:
                    try:
                        xr = _clouds.get("xunlei").apply(sub, target_name, rem)
                        nm = len(xr.get("moved") or [])
                        moved += nm
                        moved_labels += xr.get("moved_labels") or xr.get("filled") or []
                        skipped += int(xr.get("skipped_count") or 0)
                        no_reuse_count += int(xr.get("no_reuse") or 0)
                        strm_failed += xr.get("strm_failed") or []
                        if nm:
                            xl_msg = "；迅雷源补 %d 集" % nm
                    except Exception as e:
                        xl_msg = "；迅雷源异常：" + str(e)[:80]
            ali_msg = ""
            if miss:
                rem = sorted(set(miss) - set(moved_labels))
                if rem and _ali_enabled():
                    try:
                        ar = _clouds.get("aliyun").apply(sub, target_name, rem)
                        nm = len(ar.get("moved") or [])
                        moved += nm
                        moved_labels += ar.get("moved_labels") or ar.get("filled") or []
                        skipped += int(ar.get("skipped_count") or 0)
                        no_reuse_count += int(ar.get("no_reuse") or 0)
                        strm_failed += ar.get("strm_failed") or []
                        if nm:
                            ali_msg = "；阿里云盘补 %d 集" % nm
                    except Exception as e:
                        ali_msg = "；阿里云盘异常：" + str(e)[:80]
            miss = sorted(set(miss) - set(moved_labels))
            # Final authoritative scan after all providers have moved files.
            try:
                _actual_final = episodes.existing_episodes(sub["category"], target_name)
                _actual_labels = {episodes._label(k) for k in _actual_final}
                miss = [m for m in miss if m not in _actual_labels]
                existing_total = len(_actual_final)
                coverage_missing = list(miss)
            except Exception:
                existing_total = len(ex) + moved
                coverage_missing = list(miss)
            if moved == 0 and no_reuse_count > 0:
                _ma = _magnet_apply(sub, job_id)
                if _ma:
                    return _deco(_ma)
                msg = "未转存：%d 项无 123 哈希" % no_reuse_count
                return {"ok": False, "no_reuse": True, "no_reuse_count": no_reuse_count,
                        "no_reuse_labels": sorted(set(no_reuse_labels)), "moved": [],
                        "moved_count": 0, "skipped_count": skipped, "still_missing": miss,
                        "existing_count": len(ex), "ranking": ranking_pub, "msg": msg}
            if moved == 0 and skipped > 0 and not miss and not strm_failed:
                msg = "已是最新（本次待补 %d 集均已存在）· 已有 %d 集" % (len(cov), len(ex))
                return {"ok": True, "up_to_date": True, "msg": msg, "moved": [], "moved_count": 0,
                        "skipped_count": skipped, "missing_count": 0, "existing_count": len(ex), "ranking": ranking_pub}
            # 有分享但本次一集都没补成（转存全失败 / 全被 no_reuse / 无识别集号）：
            # 统一再尝试一次教父磁力兜底（up_to_date 分支已在上方返回，不受影响；moved>0 不走这里）。
            if moved == 0:
                _ma = _magnet_apply(sub, job_id)
                if _ma:
                    return _deco(_ma)
            if moved == 0 and not pz.get("picks_by_share") and not ex:
                _ma = _magnet_apply(sub, job_id)
                if _ma:
                    return _deco(_ma)
                return {"ok": False, "no_episode": True, "msg": "未识别到任何 SxxExx 集号",
                        "moved": [], "moved_count": 0, "skipped_count": skipped, "ranking": ranking_pub}
            mrng = ", ".join(miss[:12]) + (" …" if len(miss) > 12 else "")
            msg = "拼图转存：移动 %d 集，跳过已存在 %d 集；库中现有 %d 集%s%s%s%s" % (
                moved, skipped, existing_total, quark_msg, xl_msg, ali_msg,
                ("；仍缺 %d 集（%s）" % (len(miss), mrng)) if miss else "")
            if strm_failed:
                msg += "；strm 未增长 %d 项" % len(strm_failed)
            # A-13：ok 不再恒为 True——本次转存后仍有缺集（coverage_missing）或 strm 未验收
            #（strm_failed）都属未完成，置 ok=False 交由 _run_pan 标记 partial/失败并触发重试闭环。
            _ok_final = (not strm_failed) and (not coverage_missing)
            return {"ok": _ok_final, "moved": moved_labels[:60], "moved_labels": moved_labels[:60],
                    "moved_count": moved, "skipped_count": skipped,
                    "missing_count": len(miss), "existing_count": existing_total,
                    "still_missing": miss, "coverage_missing": coverage_missing,
                    "strm_failed": strm_failed,
                    "msg": msg, "ranking": ranking_pub,
                    "shares_count": len(pz["picks_by_share"])}
        finally:
            for tmp in tmps:
                try: cd2.delete_path(tmp)
                except Exception: pass

    finally:
        try:
            episodes.restore_plan_context(_ctx_prev)
        except Exception:
            pass


def _run_selective_transfer(share_code, receive_code, category, target_name, picks, apply, job_id=None):
    _lkey = _dir_lock_key(category, target_name, share_code)
    _lk = _sub_lock(_lkey)
    if not _lk.acquire(blocking=False):
        if job_id:
            _final_job_status(int(job_id), "skip",
                              "同一目标正在转存中，跳过重复提交" + _lock_busy_note(_lkey))
        return
    _lock_mark(_lkey)
    # C-1：锁释放交给 on_finish（fn 真正结束时回调），理由同 _run_share_transfer。
    _rel_once = {"done": False}

    def _release():
        if not _rel_once["done"]:
            _rel_once["done"] = True
            _lock_unmark(_lkey)
            try:
                _lk.release()
            except Exception:
                pass

    try:
        return _run_selective_transfer_locked(share_code, receive_code, category, target_name, picks, apply,
                                              job_id, on_finish=_release)
    except Exception:
        _release()
        raise


def _run_selective_transfer_locked(share_code, receive_code, category, target_name, picks, apply, job_id=None, on_finish=None):
    """P3：选择性转存同样加墙钟上限，理由同整包转存。"""
    return _run_with_timeout(
        _run_selective_transfer_impl,
        (share_code, receive_code, category, target_name, picks, apply, job_id),
        run_max_seconds(),
        "选择性转存超时（%ds）",
        lambda _msg: _final_job_status(int(job_id), "timeout", _msg, {"ok": False, "timeout": True})
        if job_id else None,
        on_finish=on_finish)


def _run_selective_transfer_impl(share_code, receive_code, category, target_name, picks, apply, job_id=None):
    if _need_default_target_name(target_name):
        target_name = _default_target_name(picks)
    # P1-09：优先复用接口层预建的 queued job 行（job_id），否则自建（兼容旧调用）。
    try:
        jid = int(job_id) if job_id else 0
    except Exception:
        jid = 0
    if jid:
        try:
            db.update_job(jid, "running",
                          "选择性转存开始 (apply=%s, %d picks)" % (apply, len(picks or [])))
        except Exception as _e:
            log.warn("transfer.mark_running", _e)
    else:
        jid = db.add_job("pan_transfer", target_name or share_code, "running",
                         "选择性转存开始 (apply=%s, %d picks)" % (apply, len(picks or [])))
    # 同 _run_share_transfer：用 -jid 作为线程级 sid，接入统一取消检查点（R-04）。
    _set_cur_job(int(jid))
    try:
        res = _selective_transfer(share_code, receive_code, category, target_name, picks, apply)
        if res.get("stopped") or is_cancelled():
            try:
                from core import metrics
                metrics.inc("cancel_hits")
            except Exception:
                pass
            _final_job_status(jid, "stopped", res.get("msg") or "已按请求停止")
            return
        _final_job_status(jid, "done" if res.get("ok") else "fail", res.get("msg", ""), res)
    except Exception as e:
        _final_job_status(jid, "error", str(e))
    finally:
        if clear_cancel_job(int(jid)):
            # R4-C-09：停止请求落在收尾窗口（最后一次 is_cancelled() 之后、清理之前），
            # 转存已实际结束 → 终态以实际结果为准，但留痕让用户知道「停止」为何无效。
            try:
                db.add_notif("warn", "停止请求到达时转存已在收尾，结果以实际为准（job %s）" % jid,
                             kind="pan_transfer", target=str(jid))
            except Exception:
                pass


def _plan_ctx_scoped(fn):
    """让 _plan_compute/_run_pan 使用的 threading.local 订阅上下文在退出时恢复。

    线程池线程/测试复用同一线程时，上一部剧的 season_map / 季号 / 已有集上下文
    不得泄漏到下一次规划或命名；functools.wraps 保留原函数名/签名与
    inspect.getsource（既有源码断言测试依赖）。
    """
    @functools.wraps(fn)
    def _wrapped(*args, **kwargs):
        try:
            snap = _episodes.snapshot_plan_context()
        except Exception:
            snap = None
        try:
            return fn(*args, **kwargs)
        finally:
            if snap is not None:
                try:
                    _episodes.restore_plan_context(snap)
                except Exception:
                    pass
    return _wrapped


_plan_compute = _plan_ctx_scoped(_plan_compute)
_run_pan = _plan_ctx_scoped(_run_pan)
