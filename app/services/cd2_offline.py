"""CD2 离线下载：磁力/ed2k → 迅雷云盘离线任务 → 完成后复制到 123。

与 `xunlei_local` 的区别：本模块走 CloudDrive2 的 AddOfflineFiles，
不依赖本机迅雷 App 的每日任务额度；适合磁力/ed2k 链接。
"""
import os
import time

from core import config, db
from integrations import cd2
from services import cd2x, common


def _update(job_id, message, detail=None):
    # A-31：收敛到 services.common.update_job（job_id 原样传入，兼容旧行为）。
    return common.update_job(job_id, message, detail)


def _fail(job_id, message, detail=None):
    # A-31：收敛到 services.common.fail_job（不含 fallback 键，保持旧返回结构）。
    return common.fail_job(job_id, message, detail)


def _default_name(picks, fallback=""):
    """从文件相对路径推导一个可读名称。"""
    if fallback:
        return fallback
    if not picks:
        return "CD2离线下载"
    first = picks[0].split("/")[0]
    if first:
        return first.rsplit(".", 1)[0] if "/" not in picks[0] else first
    return "CD2离线下载"


def _offline_paths(slot):
    """返回槽内全部文件（递归），并附带相对路径/大小。

    D3-P2：tree 触达节点/深度上限时拿到的是残缺清单，这里返回 None 让调用方
    中止（否则会把「只看到一半文件」当成离线下载完成，漏转剩下的集）。
    """
    out = []
    nodes = cd2x.tree(slot)
    if cd2x.last_tree_truncated():
        return None
    for x in nodes:
        if x.get("isDir"):
            continue
        out.append({"rel": x.get("rel") or x.get("name"), "name": x.get("name") or "",
                    "fullPath": x.get("fullPath") or "", "size": int(x.get("size") or 0)})
    return out


def run_job(job_id, url, name, category, dry_run=False, cancel=None):
    """后台任务入口。返回 {ok,msg/error,moved,...}。"""
    if dry_run:
        return {"ok": True, "msg": "预演：CD2 离线下载", "url": url, "name": name,
                "category": category, "dry_run": True}
    slot = cd2x.new_slot()
    # D-22：仅成功或明确放弃时清理槽；失败/取消保留 slot 供重试（崩溃时由
    # cd2x.clean_root() 按 TTL 兜底清理）。
    keep_slot = True
    try:
        _update(job_id, "提交 CD2 离线下载…", {"phase": "submit", "url": url, "slot": slot})
        r = cd2.add_offline(url, slot)
        ok = bool(r.get("success") or r.get("status") == "0")
        if not ok:
            msg = str(r.get("errmsg") or r.get("error") or ("CD2 离线提交失败 status=%s" % r.get("status")))
            if "file_space_not_enough" in msg or "空间不足" in msg:
                msg = "迅雷云盘空间不足（含回收站占用）；请清空迅雷云盘回收站后重试"
            return _fail(job_id, msg, {"phase": "submit", "slot": slot, "raw": r})

        timeout = int(config.g("CD2_OFFLINE_TIMEOUT", "21600") or 21600)
        deadline = time.time() + max(60, timeout)
        last = None
        while time.time() < deadline:
            if cancel and cancel():
                _update(job_id, "已停止 CD2 离线任务（暂存槽保留供重试）",
                        {"phase": "stopped", "slot": slot})
                return {"ok": False, "stopped": True, "msg": "已停止 CD2 离线任务",
                        "slot": slot, "keep_slot": True}
            files = []
            try:
                off = cd2.list_offline_by_path(slot)
                files = off.get("offlineFiles") or []
            except Exception:
                files = []
            if files:
                statuses = [int(f.get("status") or 0) for f in files]
                pcts = [float(f.get("pct") or 0) for f in files]
                last = {"phase": "offline", "files": len(files),
                        "statuses": statuses, "progress": round(sum(pcts) / max(1, len(pcts)), 1)}
                _update(job_id, "迅雷云盘离线下载中（%d 项）" % len(files), last)
                if any(s == 3 for s in statuses):
                    return _fail(job_id, "CD2 离线任务失败（迅雷云盘返回错误）", last)
                if all(s == 2 for s in statuses):
                    break
            else:
                # 部分 CD2 版本的 ListOfflineFilesByPath 不可用；用槽内文件出现判断完成。
                got = _offline_paths(slot)
                if got:
                    break
                if got is None:
                    # 列举触达上限：继续等也不会变准，直接中止（下面 media 分支会给明确报错）。
                    break
                _update(job_id, "等待迅雷云盘离线任务…", {"phase": "offline", "files": 0})
            time.sleep(3)
        else:
            return _fail(job_id, "CD2 离线下载超时", {"phase": "offline", "slot": slot, "last": last})

        media = _offline_paths(slot)
        if media is None:
            return _fail(job_id, "CD2 离线目录过大（列举触达上限），无法确定完整文件清单，已中止",
                         {"phase": "copy", "slot": slot, "truncated": True})
        if not media:
            return _fail(job_id, "CD2 离线完成但槽内没有文件", {"phase": "copy", "slot": slot})
        picks = [x["rel"] for x in media]
        items = {x["rel"]: {"fullPath": x["fullPath"], "size": x["size"]} for x in media}
        target = _default_name(picks, name)
        _update(job_id, "离线完成，复制到 123 云盘…", {"phase": "copy", "files": len(media), "target": target})
        # 延迟导入，避免 services.transfer ↔ services.cd2_offline 循环依赖。
        from services import transfer
        t = {"slot": slot, "items": items, "note": name or ""}
        res = transfer._copy_xl_group(t, picks, category, target)
        if isinstance(res, dict):
            res.setdefault("slot", slot)
            res.setdefault("phase", "done")
        if isinstance(res, dict) and res.get("ok"):
            keep_slot = False  # 成功：可安全清理暂存槽
        return res
    except Exception as e:
        return _fail(job_id, "CD2 离线处理异常：%s" % e, {"phase": "error", "slot": slot})
    finally:
        # D-22：成功才清理；失败/取消保留 slot（写入 job detail 便于重试与展示）。
        if not keep_slot:
            try:
                cd2x.cleanup(slot)
            except Exception:
                pass
        else:
            try:
                _update(job_id, "CD2 离线任务未完成，暂存槽保留供重试",
                        {"phase": "kept_slot", "slot": slot})
            except Exception:
                pass
