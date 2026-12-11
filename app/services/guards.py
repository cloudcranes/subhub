"""P2 守卫：来源白名单、123 空间守卫、临时目录 TTL 清理、跨目录重复检测。"""
import re
import time

from core import config
from core import log
from integrations import cd2

EMBY_ROOT = "/123云盘/EMBY"


def _src_list():
    raw = config.g("PAN_SOURCES", "") or ""
    return [s.strip().lower() for s in re.split(r"[,;]", raw) if s.strip()]


def filter_candidates(cands):
    """按 PAN_SOURCES 白名单过滤候选（匹配 channel/title/note/desc）；白名单为空则全部放行。"""
    allow = _src_list()
    if not allow:
        return cands or []
    out = []
    for c in cands or []:
        hay = " ".join(str(c.get(k) or "") for k in ("channel", "title", "note", "desc")).lower()
        if any(a in hay for a in allow):
            out.append(c)
    return out


def check_space(need_bytes):
    """123 空间守卫：返回 (ok, msg)。need_bytes<=0 不检查。"""
    try:
        need = int(need_bytes or 0)
    except Exception:
        need = 0
    if need <= 0:
        return True, ""
    try:
        info = cd2.get_space_info("/123云盘")
    except Exception as e:
        return True, "空间检查跳过：" + str(e)[:60]
    if str(info.get("status")) != "0":
        # 原来静默跳过：CD2 token 失效后空间守卫等于不存在，只在返回串里留一句没人看的话
        log.warn("guards.space", None, "空间检查跳过：CD2 status=%s %s" % (
            info.get("status"), info.get("errmsg") or ""))
        return True, "空间检查跳过(status=%s %s)" % (info.get("status"), info.get("errmsg") or "")
    free = int(info.get("free") or 0)
    try:
        margin = int(config.g("SPACE_MIN_FREE_GB", "10") or 10) * (1024 ** 3)
    except Exception:
        margin = 10 * (1024 ** 3)
    if free and free - need < margin:
        msg = "123 空间不足：需 %.1fGB，剩余 %.1fGB（保留 %.0fGB）" % (
            need / 1024 ** 3, free / 1024 ** 3, margin / 1024 ** 3)
        # 空间不足此前只在返回值里带一句、调用方中止转存，无人知晓；补告警（带冷却）。
        try:
            from core import alert as _alert
            _alert.fire("space.123", "SubHub 123 云盘空间不足", msg)
        except Exception:
            pass
        return False, msg
    return True, ""


def _tmp_age_min(name):
    m = re.match(r"^_(?:preview|sv|qprobe)_(\d{9,})$", name or "")
    if not m:
        return None
    try:
        return (time.time() - int(m.group(1))) / 60.0
    except Exception:
        return None


def ttl_cleanup(max_age_min=None):
    """删除 /123云盘 下超过 TTL 的 _preview_<ts>/_sv_<ts> 残留临时目录。返回已删列表。"""
    try:
        ttl = int(max_age_min if max_age_min is not None else (config.g("TMP_TTL_MIN", "120") or 120))
    except Exception:
        ttl = 120
    deleted = []
    try:
        r = cd2.list_dir("/123云盘", force=True)
    except Exception as e:
        log.warn("guards.ttl", e, "临时目录清理跳过：CD2 不可达")
        return deleted
    if str(r.get("status")) != "0":
        log.warn("guards.ttl", None, "临时目录清理跳过：CD2 status=%s %s" % (
            r.get("status"), r.get("errmsg") or ""))
        return deleted
    for f in r.get("files", []):
        nm = f.get("name") or ""
        if not (f.get("isDirectory")
                and (nm.startswith("_preview_") or nm.startswith("_sv_") or nm.startswith("_qprobe_"))):
            continue
        age = _tmp_age_min(nm)
        if age is None:
            # 认不出时间戳的目录不能当"过期"删掉（可能不是我们建的），跳过
            log.warn("guards.ttl", None, "跳过无法判定年龄的临时目录：%s" % nm[:40])
            continue
        if age >= ttl:
            try:
                cd2.delete_path("/123云盘/" + nm)
                deleted.append(nm)
            except Exception:
                pass
    return deleted


def _dirs(path):
    try:
        r = cd2.list_dir(path, force=True)
    except Exception:
        return []
    return [f for f in r.get("files", []) if f.get("isDirectory")]


def cross_dir_dupes(category, target_name, basenames):
    """在其它分类目录下查找同名剧集目录中已存在的同名文件，返回需要跳过的文件名集合。"""
    base = re.sub(r"\s*[（(]\s*\d{4}\s*[)）]\s*$", "", (target_name or "")).strip()
    base = re.sub(r"\s*\(\d{4}\)\s*$", "", base).strip()
    wanted = set(basenames or [])
    found = set()
    if not base or not wanted:
        return found
    cur = str(category).strip("/")
    # D1-P2：并行列举各分类下的同名剧目录（原为串行 list_dir(force=True)，分类×剧目录
    # 全串行会把转存主流程拖到分钟级）。只在命中后立即收敛结果，其余线程尽快返回。
    _targets = []
    for cat in _dirs(EMBY_ROOT):
        cname = (cat.get("name") or "")
        if cat.get("fullPath", "").rstrip("/").endswith("/" + cur) or cname == cur:
            continue
        for show in _dirs(cat.get("fullPath") or (EMBY_ROOT + "/" + cname)):
            sn = show.get("name") or ""
            if sn == base or sn.startswith(base + " ") or sn.startswith(base + "(") or sn.startswith(base + "（"):
                _targets.append(show.get("fullPath") or "")
    if not _targets:
        return found

    def _scan(p):
        try:
            # F-3：normalize 已把文件整理进 Season N/ 子目录，仅扫顶层会漏；递归一层子目录收集
            # 同名文件（顶层文件也计入）。最多下探 2 层，避免误入更深的杂项目录。
            rr = cd2.list_dir(p, force=True)
            hits = {f.get("name") for f in rr.get("files", [])
                    if not f.get("isDirectory") and f.get("name") in wanted}
            for sub in rr.get("files", []):
                if not sub.get("isDirectory"):
                    continue
                try:
                    sr = cd2.list_dir((sub.get("fullPath") or (p.rstrip("/") + "/" + (sub.get("name") or ""))), force=True)
                    hits |= {f.get("name") for f in sr.get("files", [])
                             if not f.get("isDirectory") and f.get("name") in wanted}
                except Exception:
                    pass
            return hits
        except Exception:
            return set()

    try:
        from core import parallel
        _hits = parallel.pmap(_scan, _targets, workers=min(4, len(_targets)))
    except Exception:
        _hits = [_scan(p) for p in _targets]
    for h in _hits:
        if h:
            found |= h
    return found
