"""库级整理执行器：按审计结果分批移动/改名，并生成可回滚 manifest。

原则：
- 默认 dry_run；只有 confirm=True 且 item_ids 非空才写入；
- 单次最多 10 个条目 / 200 个文件；
- 不永久删除，只把空目录移入 123 回收站；
- 每一步写 manifest，rollback 按逆序恢复 move/rename；
- 同名不同媒介/不同年份的 parallel_versions 永远不进入 duplicate 合并。
"""
import json
import os
import re
import tempfile
import threading
import time
import uuid
from collections import defaultdict

from core import categories, config, db, log
from core.state import DATA_DIR, HERE, VIDEO_EXTS
from integrations import pan123
from services import library_audit, normalize, strm

_DATA_DIR = DATA_DIR
MANIFEST_DIR = os.path.join(_DATA_DIR, "library_manifests")
_MAX_ITEMS = 10
_MAX_FILES = 200
_MAX_FILES_SINGLE = 1200  # 单条目大批量（超长剧集）上限
_APPLY_LOCK = threading.Lock()


def _atomic_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".libapply.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=2, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        return True
    except Exception:
        try:
            os.unlink(tmp)
        except Exception:
            pass
        raise


def _read_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, type(default)) else default
    except Exception:
        return default


def _now():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _manifest_path(mid):
    # manifest_id 只允许时间戳 + 短 uuid；禁止路径分隔符/../ 读取任意 JSON。
    mid = str(mid or "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", mid):
        raise ValueError("非法 manifest_id")
    return os.path.join(MANIFEST_DIR, "%s.json" % mid)


def recover_stale_manifests():
    """R4-C P1-12：进程启动期把仍标 running 的 manifest 改写为 interrupted。

    单进程部署（cmd/* 不导入 db，apply 只在本进程线程内跑，_APPLY_LOCK 是进程内锁），
    因此启动时仍为 running 的 manifest 必然是上一次进程崩溃/被杀遗留：apply 中断但 manifest
    停在 running，而 rollback 见到 running 会永久拒绝（"仍处 running，暂不能回滚"），
    用户无法收拾残局。本函数只在进程启动时调用一次，不在 apply/rollback 期间调用，
    避免误伤本进程正在跑的 manifest。
    返回被改写的 manifest id 列表。
    """
    out = []
    try:
        if not os.path.isdir(MANIFEST_DIR):
            return out
        for fn in sorted(os.listdir(MANIFEST_DIR)):
            if not fn.endswith(".json") or fn.startswith("."):
                continue
            p = os.path.join(MANIFEST_DIR, fn)
            try:
                man = _read_json(p, {})
            except Exception:
                continue
            if not isinstance(man, dict) or str(man.get("status") or "") != "running":
                continue
            mid = str(man.get("id") or fn[:-5])
            man["status"] = "interrupted"
            man["interrupted_at"] = _now()
            man["recovered"] = "startup"
            try:
                _atomic_json(p, man)
                out.append(mid)
                try:
                    log.warn("library.apply.stale",
                             "manifest %s 启动时仍为 running，已标记 interrupted（可回滚）" % mid)
                except Exception:
                    pass
            except Exception as e:
                try:
                    log.err("library.apply.recover", e, mid)
                except Exception:
                    pass
    except Exception as e:
        try:
            log.err("library.apply.recover", e)
        except Exception:
            pass
    return out


def _new_manifest(items):
    mid = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:8]
    return mid, {
        "id": mid,
        "created_at": _now(),
        "items": [{"id": x.get("id"), "folder_id": x.get("folder_id"),
                   "name": x.get("current_name"), "category": x.get("category")}
                  for x in items],
        "ops": [],
        "status": "running",
    }


# D2-P2：manifest 落盘节流。原实现每条 op 都全量重写 + fsync（上限 1200 op →
# 1200 次全量写盘）。改为「距上次落盘超过 _MANIFEST_FLUSH_SEC 才写」，
# 关键节点（新建/收尾/异常）仍强制 flush，进程崩溃最多丢几秒的 op 记录，
# 不影响 123 侧已执行的真实操作（撤销以 ops 为线索，允许少量缺失）。
_MANIFEST_FLUSH_SEC = 2.0
_MANIFEST_LAST = {}


def _flush_manifest(manifest, force=False):
    mid = manifest.get("id")
    now = time.time()
    if not force and (now - _MANIFEST_LAST.get(mid, 0)) < _MANIFEST_FLUSH_SEC:
        return False
    _MANIFEST_LAST[mid] = now
    try:
        _atomic_json(_manifest_path(mid), manifest)
        return True
    except Exception as e:
        log.err("library.apply.manifest", e, mid)
        return False


def _record(manifest, op, **kw):
    rec = {"op": op, "ts": _now()}
    rec.update({k: v for k, v in kw.items() if v is not None})
    manifest.setdefault("ops", []).append(rec)
    _flush_manifest(manifest)
    return rec


def begin_manifest(kind="library_apply", title="", items=None, extra=None):
    """新建一份可回滚 manifest（库整理与自动转存共用同一目录/回滚器）。"""
    mid, man = _new_manifest(items or [])
    man["kind"] = str(kind or "library_apply")
    if title:
        man["title"] = str(title)
    if isinstance(extra, dict):
        man.update(extra)
    try:
        _atomic_json(_manifest_path(mid), man)
    except Exception as e:
        # 留痕失败不能反过来打断转存；后续 record 仍会尝试写。
        log.err("library.apply.manifest.begin", e, mid)
    return mid, man


def record_op(manifest, op, **kw):
    """向 manifest 追加一条操作；调用方负责在结束时 finish_manifest。"""
    return _record(manifest, op, **kw)


def finish_manifest(manifest, ok=True, status=None):
    """收尾：正常 done，否则 partial；随后可被回滚。"""
    if not isinstance(manifest, dict):
        return
    manifest["status"] = status or ("done" if ok else "partial")
    manifest["finished_at"] = _now()
    _flush_manifest(manifest, force=True)
    _MANIFEST_LAST.pop(manifest.get("id"), None)


def _cat_id(cat, pan=None):
    p = pan or pan123
    emby = config.g("EMBY_CID", "6543013")
    return str(p.ensure_folder_path(emby, categories.rel(cat)))


def _find_item(audit, item_id):
    for it in (audit or {}).get("items") or []:
        if str(it.get("id")) == str(item_id):
            return it
    return None


def _find_canonical(audit, folder_id):
    for it in (audit or {}).get("items") or []:
        if str(it.get("folder_id")) == str(folder_id):
            return it
    return None


def _action_types(entry):
    return {a.get("type") for a in (entry.get("actions") or [])}


def _preview_one(entry, actions=None, reorganize_fn=None, pan=None):
    m = entry.get("match") or {}
    if m.get("status") != "matched":
        return {"ok": False, "item_id": entry.get("id"), "error": "未匹配 TMDB，不能执行",
                "current": entry.get("current_name"), "actions": []}
    target_cat = m.get("target_category") or entry.get("category")
    target_name = m.get("target_name") or entry.get("current_name")
    year = m.get("year") or entry.get("year_hint") or None
    acts = actions if actions is not None else entry.get("actions") or []
    types = {a.get("type") for a in acts}
    out = {"ok": True, "item_id": entry.get("id"), "current": entry.get("current_name"),
           "target_category": target_cat, "target_name": target_name, "actions": acts,
           "plans": [], "warnings": []}
    if "manual_review" in types:
        out["ok"] = False
        out["error"] = "该条目需要人工确认 TMDB/文件，不能自动执行"
        return out
    if "merge_folder" in types:
        out["warnings"].append("重复目录合并会先移动文件到规范目录，再整理规范目录")
    if "move_folder" in types:
        out["warnings"].append("会先把目录移动到分类：%s" % target_cat)
    if "dedup_files" in types:
        dups = entry.get("duplicate_same") or []
        out["dedup"] = [{"file_id": x.get("file_id"), "name": x.get("name"),
                         "size": x.get("size")} for x in dups]
        out["warnings"].append("将回收 %d 个同尺寸重复副本（进 123 回收站，可手动恢复）" % len(dups))
    # 目录尚未移动/合并时，预览必须针对当前分类与当前目录名；否则会误报“未找到剧集目录”。
    preview_cat, preview_name = target_cat, target_name
    if "move_folder" in types or "merge_folder" in types:
        preview_cat = entry.get("category") or target_cat
        preview_name = entry.get("current_name") or target_name
    try:
        fn = reorganize_fn or normalize.reorganize_show
        r = fn(preview_cat, preview_name, year=year, apply=False,
               source_name=entry.get("current_name") or preview_name)
        out["plans"] = r.get("plans") or []
        out["reorganize_ok"] = bool(r.get("ok"))
        out["reorganize_msg"] = r.get("msg") or ""
    except Exception as e:
        out["ok"] = False
        out["error"] = "预览整理失败：%s" % e
    return out


def _merge_sidecars(p, src_id, dst_root, recorder, errors):
    """把重复目录里的元数据（nfo/海报/字幕/bif）搬到规范目录。

    只搬视频的话，重复目录里会残留元数据，既清不空也回收不掉；
    搬过去之后由 reorganize_show 统一改名对齐视频。
    """
    moved = 0
    known = {}
    stack = [(str(src_id or ""), None)]
    while stack:
        did, season_hint = stack.pop()
        try:
            items = p._list_dir(did) or []
        except Exception as ex:
            errors.append("读取目录失败 %s：%s" % (did, ex))
            continue
        for it in items:
            if int(it.get("Type") or 0) == 1:
                nm = it.get("FileName") or ""
                m = re.match(r"(?i)^season\s*(\d+)\s*$", nm)
                stack.append((str(it.get("FileId")), int(m.group(1)) if m else season_hint))
                continue
            nm = it.get("FileName") or ""
            ext = nm.rsplit(".", 1)[-1].lower() if "." in nm else ""
            if ext in VIDEO_EXTS or ext == "strm":
                continue
            season = season_hint
            se = normalize._sidecar_episode(nm)
            if se:
                season = se[0]
            if season is None:
                target = str(dst_root)
            else:
                try:
                    target = str(p.ensure_folder(dst_root, "Season %d" % season))
                except Exception as ex:
                    errors.append("建季目录失败 S%02d：%s" % (season, ex))
                    continue
            fid = str(it.get("FileId") or "")
            if not fid:
                continue
            # 目标目录已有同名文件时保留规范目录那份，重复目录这份直接进回收站，
            # 否则会出现两份同名元数据（123 移动重名会自动加后缀，反而更乱）。
            if target not in known:
                try:
                    known[target] = set(x.get("FileName") or "" for x in (p._list_dir(target) or []))
                except Exception:
                    known[target] = set()
            if nm in known[target]:
                try:
                    recorder("trash", file_id=fid, name=nm)
                    p.trash_item({"FileId": fid, "FileName": nm, "Type": 0})
                except Exception as ex:
                    errors.append("回收重复元数据失败 %s：%s" % (nm, ex))
                continue
            try:
                if not p.move_files([fid], target):
                    errors.append("移动元数据失败：%s" % nm)
                    continue
                recorder("move", file_id=fid, old_parent=did, new_parent=target, name=nm)
                known[target].add(nm)
                moved += 1
            except Exception as ex:
                errors.append("移动元数据异常 %s：%s" % (nm, ex))
    return moved


def _dedup_files(entry, actions, p, recorder, errors):
    """回收同尺寸重复副本（size 完全相同的多份只留一份）。

    审计条目只存 file_id/name/size/parent_id，而回收站接口需要 Size/S3KeyFlag/Etag，
    因此必须按 parent_id 重新列目录取完整 item；取不到就报错跳过，绝不盲删。
    """
    ids = []
    for a in (actions or []):
        if a.get("type") == "dedup_files":
            ids.extend(str(x) for x in (a.get("file_ids") or []) if str(x))
    if not ids:
        ids = [str(x.get("file_id")) for x in (entry.get("duplicate_same") or [])
               if x.get("file_id")]
    if not ids:
        return 0
    want = set(ids)
    by_parent = defaultdict(list)
    for f in (entry.get("files") or []):
        fid = str(f.get("file_id") or "")
        if fid in want:
            by_parent[str(f.get("parent_id") or "")].append(fid)
    trashed = 0
    for parent, fids in by_parent.items():
        try:
            items = p._list_dir(parent) or []
        except Exception as ex:
            errors.append("读取目录失败 %s：%s" % (parent, ex))
            continue
        real = {str(it.get("FileId")): it for it in items}
        for fid in fids:
            it = real.get(fid)
            if not it:
                errors.append("找不到重复文件：%s" % fid)
                continue
            try:
                if not p.trash_item(it):
                    errors.append("回收重复文件失败：%s" % (it.get("FileName") or fid))
                    continue
                recorder("trash_file", file_id=fid, name=it.get("FileName"), parent=parent)
                trashed += 1
            except Exception as ex:
                errors.append("回收重复文件异常 %s：%s" % (fid, ex))
    return trashed


def _merge_duplicate(entry, canonical, manifest, recorder, pan=None, reorganize_fn=None):
    """把 duplicate 目录中的视频与元数据移到 canonical 的 Season N，再整理 canonical。"""
    p = pan or pan123
    moved = 0
    moved_meta = 0
    errors = []
    canon_id = str(canonical.get("folder_id") or "")
    if not canon_id:
        return {"ok": False, "error": "规范目录不存在", "moved": 0, "errors": ["no canonical"]}
    for e in entry.get("episodes") or []:
        # season 0（特别篇）合法，不能用 `or 1` 把 0 兜底成 1
        season = int(e["season"]) if e.get("season") is not None else 1
        try:
            sid = str(p.ensure_folder(canon_id, "Season %d" % season))
        except Exception as ex:
            errors.append("建季目录失败 S%02d：%s" % (season, ex))
            continue
        fid = str(e.get("file_id") or "")
        if not fid:
            continue
        if str(e.get("parent_id") or "") == sid:
            continue
        try:
            if not p.move_files([fid], sid):
                errors.append("移动失败：%s" % e.get("name"))
                continue
            recorder("move", file_id=fid, old_parent=e.get("parent_id"),
                     new_parent=sid, name=e.get("name"))
            moved += 1
        except Exception as ex:
            errors.append("移动异常 %s：%s" % (e.get("name"), ex))
    # 元数据（nfo/海报/字幕/bif）跟着视频一起搬，否则重复目录清不空、回收不掉
    try:
        moved_meta = _merge_sidecars(p, entry.get("folder_id"), canon_id, recorder, errors)
    except Exception as ex:
        errors.append("迁移元数据异常：%s" % ex)
    # 清理空 duplicate 目录（先空的季子目录，再目录本身；目录回收必须带 Type=1）
    try:
        for sub in (p._list_dir(entry.get("folder_id")) or []):
            if int(sub.get("Type") or 0) != 1:
                continue
            sub_id = str(sub.get("FileId"))
            if not (p._list_dir(sub_id) or []):
                recorder("trash", file_id=sub_id, name=sub.get("FileName"))
                p.trash_item({"FileId": sub_id, "FileName": sub.get("FileName"), "Type": 1})
        if not (p._list_dir(entry.get("folder_id")) or []):
            recorder("trash", file_id=entry.get("folder_id"), name=entry.get("current_name"))
            p.trash_item({"FileId": entry.get("folder_id"),
                          "FileName": entry.get("current_name"), "Type": 1})
    except Exception as ex:
        errors.append("清理空目录失败：%s" % ex)
    m = canonical.get("match") or {}
    try:
        fn = reorganize_fn or normalize.reorganize_show
        r = fn(m.get("target_category") or canonical.get("category"),
               m.get("target_name") or canonical.get("current_name"),
               year=m.get("year") or canonical.get("year_hint") or None,
               apply=True, recorder=recorder,
               source_name=canonical.get("current_name"))
        if not r.get("ok"):
            errors.append("规范目录整理失败：%s" % (r.get("msg") or ""))
    except Exception as ex:
        errors.append("规范目录整理异常：%s" % ex)
    return {"ok": not errors, "moved": moved, "moved_meta": moved_meta, "errors": errors}


def _apply_items_impl(item_ids, action_ids=None, dry_run=True, confirm=False, max_items=_MAX_ITEMS,
                      audit=None, pan=None, reorganize_fn=None, strm_fn=None, trigger_strm=True):
    """执行一批审计条目。返回 preview/result；dry_run=True 时绝不写 123。"""
    ids = [str(x) for x in (item_ids or []) if str(x)]
    if not ids:
        return {"ok": False, "error": "item_ids 不能为空", "items": []}
    if len(ids) > int(max_items or _MAX_ITEMS):
        return {"ok": False, "error": "单批最多 %d 个条目" % int(max_items or _MAX_ITEMS), "items": []}
    if not dry_run and not confirm:
        return {"ok": False, "error": "执行写操作必须 confirm=true", "items": []}
    audit = audit if isinstance(audit, dict) else library_audit.load_audit()
    selected = []
    missing = []
    for i in ids:
        e = _find_item(audit, i)
        if e:
            selected.append(e)
        else:
            missing.append(i)
    if missing:
        return {"ok": False, "error": "审计结果中找不到条目：%s" % ",".join(missing), "items": []}
    total_files = sum(len(e.get("files") or []) for e in selected)
    # 单条目时允许更大的文件量（超长剧集），多条目仍受 200 文件上限约束。
    file_cap = _MAX_FILES_SINGLE if len(selected) == 1 else _MAX_FILES
    if total_files > file_cap:
        return {"ok": False, "error": "单批最多 %d 个文件（当前 %d）" % (file_cap, total_files), "items": []}
    acts = set(str(x) for x in (action_ids or []))
    previews = []
    for e in selected:
        chosen = [a for a in (e.get("actions") or [])
                  if not acts or str(a.get("id")) in acts or str(a.get("type")) in acts]
        previews.append(_preview_one(e, chosen, reorganize_fn=reorganize_fn, pan=pan))
    if dry_run:
        return {"ok": all(p.get("ok") for p in previews), "dry_run": True,
                "items": previews, "total_items": len(selected), "total_files": total_files}
    manifest_id, manifest = _new_manifest(selected)
    _atomic_json(_manifest_path(manifest_id), manifest)

    def recorder(op, **kw):
        _record(manifest, op, **kw)

    results = []
    processed = set()
    for e, preview in zip(selected, previews):
        if not preview.get("ok"):
            results.append({"item_id": e.get("id"), "ok": False, "error": preview.get("error"),
                            "skipped": True})
            continue
        m = e.get("match") or {}
        target_cat = m.get("target_category") or e.get("category")
        target_name = m.get("target_name") or e.get("current_name")
        year = m.get("year") or e.get("year_hint") or None
        chosen = [a for a in (e.get("actions") or [])
                  if not acts or str(a.get("id")) in acts or str(a.get("type")) in acts]
        types = {a.get("type") for a in chosen}
        item_res = {"item_id": e.get("id"), "name": e.get("current_name"),
                    "target_name": target_name, "target_category": target_cat,
                    "ok": True, "errors": [], "moved_files": 0}
        try:
            if "dedup_files" in types:
                # 去重必须先于整理：副本进了回收站，reorganize_show 就不会再给它派 (v2) 目标名
                item_res["dedup_files"] = _dedup_files(e, chosen, pan or pan123,
                                                       recorder, item_res["errors"])
            if "merge_folder" in types:
                aid = next((a for a in chosen if a.get("type") == "merge_folder"), {})
                canonical = _find_canonical(audit, aid.get("merge_into"))
                if not canonical:
                    item_res["ok"] = False
                    item_res["errors"].append("找不到规范目录")
                else:
                    mr = _merge_duplicate(e, canonical, manifest, recorder, pan=pan,
                                          reorganize_fn=reorganize_fn)
                    item_res["moved_files"] += int(mr.get("moved") or 0)
                    item_res["moved_meta"] = int(mr.get("moved_meta") or 0)
                    item_res["errors"].extend(mr.get("errors") or [])
                    if not mr.get("ok"):
                        item_res["ok"] = False
                    processed.add(str(canonical.get("folder_id")))
                    # 重复目录已经被搬空并回收，它本身不再单独整理一次
                    processed.add(str(e.get("folder_id")))
            if "move_folder" in types and str(e.get("folder_id")) not in processed:
                tid = _cat_id(target_cat, pan=pan)
                if not (pan or pan123).move_files([e.get("folder_id")], tid):
                    item_res["ok"] = False
                    item_res["errors"].append("移动分类失败：%s" % target_cat)
                else:
                    recorder("move_folder", file_id=e.get("folder_id"),
                             old_parent=e.get("category"), new_parent=target_cat,
                             name=e.get("current_name"))
            if item_res["ok"] and str(e.get("folder_id")) not in processed:
                fn = reorganize_fn or normalize.reorganize_show
                r = fn(target_cat, target_name, year=year, apply=True, recorder=recorder,
                       source_name=e.get("current_name"))
                if not r.get("ok"):
                    item_res["ok"] = False
                    item_res["errors"].append(r.get("msg") or "整理失败")
                else:
                    item_res["moved_files"] += len(r.get("plans") or [])
            if item_res["ok"] and trigger_strm:
                try:
                    sfn = strm_fn or strm.trigger
                    sfn(target_cat, target_name)
                    item_res["strm"] = "triggered"
                except Exception as ex:
                    item_res["errors"].append("STRM 触发失败：%s" % ex)
        except Exception as ex:
            item_res["ok"] = False
            item_res["errors"].append(str(ex))
        results.append(item_res)
    manifest["status"] = "done" if all(x.get("ok") for x in results) else "partial"
    manifest["finished_at"] = _now()
    _flush_manifest(manifest, force=True)
    _MANIFEST_LAST.pop(manifest_id, None)
    return {"ok": all(x.get("ok") for x in results), "dry_run": False,
            "manifest_id": manifest_id, "items": results,
            "total_items": len(selected), "total_files": total_files}


def apply_items(item_ids, action_ids=None, dry_run=True, confirm=False, max_items=_MAX_ITEMS,
                audit=None, pan=None, reorganize_fn=None, strm_fn=None, trigger_strm=True):
    """串行化写操作；dry-run 不占用锁。"""
    if dry_run:
        return _apply_items_impl(item_ids, action_ids=action_ids, dry_run=True, confirm=confirm,
                                 max_items=max_items, audit=audit, pan=pan,
                                 reorganize_fn=reorganize_fn, strm_fn=strm_fn, trigger_strm=trigger_strm)
    if not _APPLY_LOCK.acquire(blocking=False):
        return {"ok": False, "error": "已有库整理任务在执行，请等待完成", "items": []}
    try:
        return _apply_items_impl(item_ids, action_ids=action_ids, dry_run=False, confirm=confirm,
                                 max_items=max_items, audit=audit, pan=pan,
                                 reorganize_fn=reorganize_fn, strm_fn=strm_fn, trigger_strm=trigger_strm)
    finally:
        _APPLY_LOCK.release()


def rollback(manifest_id, confirm=False, pan=None):
    if not confirm:
        return {"ok": False, "error": "回滚必须 confirm=true"}
    try:
        path = _manifest_path(manifest_id)
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    man = _read_json(path, {})
    if not man:
        return {"ok": False, "error": "manifest 不存在"}
    # C-P2-14：rollback 必须与 apply 串行——若正有 apply 在跑（持 _APPLY_LOCK）或该 manifest
    # 仍处 running，回滚会与 in-flight apply 交错改同一批 file_id，必须拒绝。
    if not _APPLY_LOCK.acquire(blocking=False):
        return {"ok": False, "error": "已有库整理任务在执行，暂不能回滚"}
    try:
        if str(man.get("status") or "") == "running":
            return {"ok": False, "error": "该 manifest 仍处 running（apply 进行中或崩溃未收尾），暂不能回滚"}
        return _rollback_locked(path, man, pan)
    finally:
        _APPLY_LOCK.release()


def _rollback_locked(path, man, pan=None):
    p = pan or pan123
    restored, skipped, errors = 0, [], []
    for op in reversed(man.get("ops") or []):
        try:
            typ = op.get("op")
            if typ == "move":
                if p.move_files([op.get("file_id")], op.get("old_parent")):
                    restored += 1
                else:
                    errors.append("恢复移动失败：%s" % op.get("file_id"))
            elif typ == "rename":
                if p.rename(op.get("file_id"), op.get("old")):
                    restored += 1
                else:
                    errors.append("恢复改名失败：%s" % op.get("file_id"))
            elif typ == "rename_folder":
                if p.rename(op.get("file_id"), op.get("old")):
                    restored += 1
                else:
                    errors.append("恢复目录名失败：%s" % op.get("file_id"))
            elif typ == "rename_path":
                # CD2 侧改名（无 123 file_id）只能按当前路径回退；先由后面的
                # move/rename 逆操作把文件送回 new_path，再改回 old_path 的名字。
                from integrations import cd2
                new_path = str(op.get("new_path") or "")
                old_name = os.path.basename(str(op.get("old_path") or ""))
                if new_path and old_name:
                    r = cd2.rename_file(new_path, old_name)
                    if isinstance(r, dict) and r.get("success"):
                        restored += 1
                    else:
                        errors.append("恢复文件名失败：%s" % new_path)
                else:
                    skipped.append({"op": op, "reason": "缺少路径，无法恢复文件名"})
            elif typ == "trash":
                skipped.append({"op": op, "reason": "回收站目录需手动恢复"})
            elif typ == "trash_file":
                skipped.append({"op": op, "reason": "回收站文件需手动恢复"})
            elif typ == "move_folder":
                try:
                    old_cat = op.get("old_parent") or ""
                    if old_cat:
                        tid = _cat_id(old_cat, pan=p)
                        if p.move_files([op.get("file_id")], tid):
                            restored += 1
                        else:
                            errors.append("恢复分类失败：%s" % op.get("file_id"))
                    else:
                        skipped.append({"op": op, "reason": "缺少原分类"})
                except Exception as ex:
                    errors.append("恢复分类异常：%s" % ex)
        except Exception as ex:
            errors.append("%s: %s" % (op.get("op"), ex))
    man["status"] = "rolled_back" if (not errors and not skipped) else "rollback_partial"
    man["rolled_back_at"] = _now()
    _mid = os.path.splitext(os.path.basename(path))[0]
    try:
        _atomic_json(path, man)
    except Exception as e:
        log.err("library.apply.rollback", e, _mid)
    return {"ok": not errors, "restored": restored, "skipped": skipped,
            "errors": errors, "manifest_id": man.get("id") or _mid}


def start_apply_job(item_ids, action_ids=None, dry_run=True, confirm=False):
    jid = db.add_job("library_apply", "库整理", "running",
                     "库整理预演中…" if dry_run else "库整理执行中…")
    def _run():
        try:
            r = apply_items(item_ids, action_ids=action_ids, dry_run=dry_run, confirm=confirm)
            if r.get("ok"):
                msg = "预演完成：%d 个条目" % r.get("total_items", 0) if dry_run else \
                    "整理完成：%d 个条目" % r.get("total_items", 0)
                db.update_job(jid, "done", msg, r)
            else:
                db.update_job(jid, "fail", r.get("error") or "整理失败", r)
        except Exception as e:
            log.err("library.apply.job", e)
            db.update_job(jid, "fail", "整理失败：%s" % e)
    threading.Thread(target=_run, name="library-apply", daemon=True).start()
    return jid
