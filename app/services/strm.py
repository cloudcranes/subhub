"""strm 计数与等待：由 SubHub 直接调用 SmartStrm a_task webhook 增量出片（不依赖 CD2 事件）。"""
import os
import re
import time

from core import config, log
from core.state import STRM_ROOT, HERE


def _strm_observe(ms, ok):
    """（M-15）把一次 strm 等待耗时暴露到指标；超阈值时落 app.log 告警。"""
    try:
        from core import metrics
        metrics.observe("strm_wait_ms", ms)
    except Exception:
        pass
    try:
        lim = int(config.g("STRM_SLOW_MS", "40000") or 40000)
    except Exception:
        lim = 40000
    if ms > lim:
        # A-26：统一走 core.log（同一轮转/跨进程锁），不再直接 open app.log
        try:
            log.warn("strm.slow", None, "slow wait %.0fms ok=%s" % (ms, ok))
        except Exception:
            pass
        try:
            from core import metrics
            metrics.inc("strm_slow")
        except Exception:
            pass


def _split_year(s):
    """拆出「剧名 + 年份」：返回 (base, year_str)。year_str 为空表示无年份。"""
    s = str(s or "").strip()
    m = re.search(r"[（(]\s*(\d{4})\s*[)）]\s*$", s)
    if m:
        return (s[:m.start()].strip(), m.group(1))
    m = re.search(r"(?:^|[\s.])(\d{4})\s*$", s)
    if m:
        return (s[:m.start()].strip(), m.group(1))
    return (s, "")


def _count_strm_dir(d):
    """统计目录（含季子目录）下已有的 .strm 数；失败按 0。"""
    import glob
    try:
        return len(glob.glob(os.path.join(d, "**", "*.strm"), recursive=True))
    except Exception:
        return 0


def _strm_dir_for(category, name):
    """解析 strm 目标目录（D-21：年份精确匹配优先，避免同名不同年份串台）。

    - 精确 `name` 目录存在时作为候选之一。
    - 精确不存在时按年份归类：名称带年份的，只接受「同 base 且同年份」的目录（容忍中/英括号差异）；
      名称无年份的，才用别名/前缀兜底（兼容「剧名」与「剧名（年份）」不一致的历史命名）。
    - 候选不止一个时按「已有 .strm 数」优先，精确名只作并列时的优先项：同名空壳目录
      （如「奇遇」）不能遮蔽真实目录（如「奇遇 (2026)」），否则计数和 SmartStrm 目标
      都会指向空壳，永远「strm 未增长」。
    - 返回匹配到的目录绝对路径；未命中返回 None。
    """
    root = config.g("STRM_ROOT", STRM_ROOT)
    from core import categories
    rel = categories.rel(category)
    cat = rel[5:] if rel.startswith("EMBY/") else rel
    cat = cat.strip("/")
    name = str(name).strip("/")
    # D3-P2：拒绝路径穿越，避免异常剧名把 strm 写入 STRM_ROOT 之外。
    if not name or name in (".", "..") or ".." in name.replace("\\", "/").split("/"):
        return None
    # B-P2-8：分类派生路径（cat）同样拒 ..，防订阅/审计导入的异常分类把 strm 写到 STRM_ROOT 之外。
    if ".." in cat.replace("\\", "/").split("/"):
        return None
    d = os.path.join(root, cat, name)
    base, year = _split_year(name)
    cdir = os.path.join(root, cat)
    try:
        names = os.listdir(cdir)
    except Exception:
        names = []
    # (目录名, 精确度权重)：2=精确同名，1=去掉年份后同名，0=前缀别名
    cands = []
    if os.path.isdir(d):
        cands.append((name, 2))
    for nm in names:
        if nm == name or not os.path.isdir(os.path.join(cdir, nm)):
            continue
        nb, ny = _split_year(nm)
        if year:
            # 有年份：只接受同 base 且同年份，绝不跨年份前缀匹配。
            if nb == base and ny == year:
                cands.append((nm, 0))
        elif base and nb == base:
            cands.append((nm, 1))
        elif base and (nm.startswith(base + " ") or nm.startswith(base + "(")
                       or nm.startswith(base + "（")):
            cands.append((nm, 0))
    if not cands:
        return None
    if len(cands) == 1:
        return os.path.join(cdir, cands[0][0])
    best = None
    for nm, rank in cands:
        p = os.path.join(cdir, nm)
        key = (_count_strm_dir(p), rank)
        if best is None or key > best[0]:
            best = (key, p)
    return best[1] if best else None


def _strm_count_for(category, name, detail=None):
    """统计某分类/目录下已生成的 .strm 数量（用于判断 webhook 是否已增量出片）。

    detail 若为 dict，会写入 matched 目录路径（D-21 审计用）。
    """
    d = _strm_dir_for(category, name)
    if isinstance(detail, dict):
        detail["strm_dir"] = d or ""
    if not d or not os.path.isdir(d):
        return 0
    # D3-P2：递归统计必须限定在本剧集目录内（季子目录正常计入），不能扫到同级
    # 其它剧集/其它年份目录（同名不同年份、目录名互为前缀时会把别人的增量算进来）。
    # _strm_dir_for 已保证 d 精确到本剧集目录，故这里的递归不会跨剧集。
    return _count_strm_dir(d)


def _has_strm(category, name):
    """目标目录（或其季子目录）里是否存在任何 .strm —— 成功判据的兜底证据。"""
    import glob
    d = _strm_dir_for(category, name)
    if not d or not os.path.isdir(d):
        return False
    try:
        if glob.glob(os.path.join(d, "*.strm")):
            return True
        return bool(glob.glob(os.path.join(d, "**", "*.strm"), recursive=True))
    except Exception:
        return False


def _pick_name(cands, name):
    """在候选目录名里挑出与 name 对应的真实目录名（与 _strm_dir_for 同规则）。"""
    base, year = _split_year(name)
    for nm in cands:
        if nm == name:
            return nm
    if year:
        # 有年份：只接受同 base 且同年份，绝不跨年份前缀匹配
        for nm in cands:
            nb, ny = _split_year(nm)
            if nb == base and ny == year:
                return nm
        return None
    for nm in cands:
        nb, _ny = _split_year(nm)
        if base and (nm == base or nb == base
                     or nm.startswith(base + " ") or nm.startswith(base + "(")
                     or nm.startswith(base + "（")):
            return nm
    return None


def resolve_name(category, name):
    """把订阅名解析成库内真实目录名（带年份/别名）。解析不到返回 None。

    线上事故：订阅名是「李熊猫」，库内目录是「李熊猫 (2026)」，而 trigger() 直接用订阅名
    拼 `/EMBY/国漫/李熊猫` 推给 SmartStrm → 远端 not found → 生成 0 个 strm →
    SubHub 判定「库内齐全但 strm 缺失，补齐失败」，fail_count 一路涨。
    """
    nm = str(name or "").strip("/")
    if not nm:
        return None
    # 1) 本地 strm 树（最快，且与库内目录同名）
    try:
        d = _strm_dir_for(category, nm)
        if d and os.path.isdir(d):
            got = os.path.basename(d.rstrip("/"))
            if got and got != nm:
                return got
            if got:
                return got
    except Exception:
        pass
    # 2) 123 侧真实目录名
    try:
        from core import categories
        from integrations import pan123
        cid = pan123.ensure_folder_path(config.g("EMBY_CID", "6543013"), categories.rel(category))
        items = pan123._list_dir(str(cid)) or []
        dirs = [x.get("FileName") or "" for x in items if int(x.get("Type") or 0) == 1]
        got = _pick_name([x for x in dirs if x], nm)
        if got:
            return got
    except Exception as e:
        log.warn("strm.resolve", e, "解析目录名失败：%s/%s" % (category, nm))
    return None


def trigger(category, name):
    """直接调用 SmartStrm a_task webhook，按分类/剧名增量触发；返回响应。"""
    from integrations import pan
    from core import categories
    nm = str(name).strip("/")
    real = resolve_name(category, nm) or nm
    if real != nm:
        log.info("strm.trigger", "目录名解析：%s → %s" % (nm, real))
    path = "/EMBY/" + categories.rel(category) + "/" + real
    return pan.ss_trigger_a_task(path)


def trigger_and_wait(category, name, timeout=None):
    """触发 a_task 并验收 strm 增量：返回 {ok,before,after,delta,response,elapsed_ms}。

    只信任 strm 目录的实际增量，不把 webhook 的 HTTP 200 当作成功。
    M-15：记录本次等待耗时并暴露到指标（strm_wait_ms），超阈值落日志告警。
    D-09：超时改为可配置（STRM_WAIT_TIMEOUT，默认 300s），大库/首次生成/慢扫描不再
    被固定 60s 误判；失败时附 partial/retry 标记，供上层保留「仅重试 strm」入口。
    """
    t0 = time.time()
    if timeout is None:
        try:
            timeout = int(config.g("STRM_WAIT_TIMEOUT", "300") or 300)
        except Exception:
            timeout = 300
    _sdir = _strm_dir_for(category, name) or ""
    before = _strm_count_for(category, name)
    try:
        resp = trigger(category, name)
    except Exception as e:
        ms = (time.time() - t0) * 1000.0
        _strm_observe(ms, False)
        return {"ok": False, "before": before, "after": before, "delta": 0, "strm_dir": _sdir,
                "error": str(e), "response": None, "elapsed_ms": round(ms, 1)}
    deadline = time.time() + max(5, int(timeout or 300))
    after = before

    def _cancelled():
        # M-23：等待 strm 增量期间分段检查取消位，缩短「停止」响应延迟（不改变原超时）。
        try:
            from services import transfer as _t
            return bool(_t.is_cancelled())
        except Exception:
            return False

    while time.time() < deadline:
        time.sleep(2)  # （M-23）固定 2s 轮询一次，停止延迟 ≤2s（远小于 5s 目标）；总超时仍取 timeout
        if _cancelled():
            ms = (time.time() - t0) * 1000.0
            _strm_observe(ms, False)
            return {"ok": False, "stopped": True, "before": before, "after": after, "strm_dir": _sdir,
                    "delta": after - before, "response": resp, "elapsed_ms": round(ms, 1),
                    "error": "已取消"}
        after = _strm_count_for(category, name)
        # D3-P2：after > before 只说明「目录里 .strm 变多了」，若是别处（其它季/同名剧）增长，
        # 也会被当成本次成功。这里额外要求本目录/本季自身出现过 .strm，才算真的出片。
        if after > before and _has_strm(category, name):
            ms = (time.time() - t0) * 1000.0
            _strm_observe(ms, True)
            return {"ok": True, "before": before, "after": after, "strm_dir": _sdir,
                    "delta": after - before, "response": resp, "elapsed_ms": round(ms, 1)}
    ms = (time.time() - t0) * 1000.0
    _strm_observe(ms, False)
    return {"ok": False, "before": before, "after": after, "strm_dir": _sdir,
            "delta": after - before, "response": resp, "elapsed_ms": round(ms, 1),
            "partial": True, "retry": "strm",
            "error": "strm 未增长（%d → %d）" % (before, after)}


def _wait_strm(category, name, timeout=15):
    """兼容旧调用：轮询等待 strm 出现，返回最终计数。"""
    t = time.time()
    while time.time() - t < timeout:
        n = _strm_count_for(category, name)
        if n > 0:
            return n
        time.sleep(2)
    return _strm_count_for(category, name)
