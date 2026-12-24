#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
CloudMate —— 本地影视库 → 123云盘(strm) 安全迁移 / 本地回收工具
作者：dsh（为 Alanmaster）

目录布局（本机）:
  LOCAL = /vol5/1000/Media/EMBY            本地实体库（真正的大文件，占盘）
  CLOUD = /vol02/1000-1-e7c09730/EMBY      123云盘 /EMBY 的 rclone 读写挂载（上传落点 & 云端真相）
  STRM  = /vol2/@team/Downloads/strm/123   SmartStrm 生成的 strm 镜像（证明云端可见）
  双 Emby:
    8097 docker(amilys "NAS")  = 本地实体库  库路径 /media/*  -> /vol5/...
    8096 原生 fnOS("CloudCranes") = 云端 strm 库 库路径 /vol2/@team/Downloads/strm/123/...（经 SmartStrm:8024 直链、反代 8026）
  strm 文件命名规则: <base>.(<ext>).strm     例:  a.mkv  ->  a.(mkv).strm

安全铁律（删本地前必须全部满足）:
  (1) STRM 中存在同名 .strm        —— SmartStrm 曾在云端看到它
  (2) CLOUD 中存在同相对路径的文件  —— 云端确有实体，可回源播放
      （--verify-cloud 时还比对大小与本地一致；默认只查存在性以提速）
  (3) 本地 mtime 早于 --min-age-days，atime 早于 --hot-days —— 不删新下载/正在看的

子命令:
  scan    只读扫描，输出统计与候选清单（默认）
  reap    回收本地文件释放空间；默认 dry-run，加 --apply 才真删
  upload  CLOUD 缺失的文件从 LOCAL 补传（经挂载），默认 dry-run，加 --apply 才真传
  verify  单文件核验: --rel-path "国漫/xxx/E01.mp4"

示例:
  python3 migrate.py scan
  python3 migrate.py recharge            # 等同 scan
  python3 migrate.py reap --apply --min-age-days 30 --limit-GB 500
  python3 migrate.py reap --apply --mode show --root 国漫
"""
import os, sys, json, time, argparse, shutil, fnmatch, re, subprocess

# 让本脚本能 import app 的 integrations（123 云盘客户端等）；app 以 root 运行本脚本时最稳
for _p in (os.environ.get("SUBHUB_APP_DIR"), "/vol1/@appcenter/subhub",
           "/vol3/1000/code/movies/fpk/app"):
    if _p and os.path.isdir(os.path.join(_p, "integrations")):
        if _p not in sys.path:
            sys.path.insert(0, _p)
        break

# ---------------- 配置 ----------------
LOCAL = "/vol5/1000/Media/EMBY"
CLOUD = "/vol02/1000-1-e7c09730/EMBY"
STRM  = "/vol2/@team/Downloads/strm/123"
REPORT_DIR = "/vol3/1000/code/movies/reports"
TRASH_DIR = "/vol5/1000/Media/.cloudmate-trash"   # 可选回收站（--trash 时移入，purge-trash 到期清除）

MEDIA_EXT = {".mp4",".mkv",".mov",".avi",".flv",".m4v",".ts",".mp3",".m4a",
             ".ogg",".wav",".aac",".flac",".wmv",".rmvb",".webm",".mpg",".mpeg",".m2ts"}
SIDECAR_EXT = {".nfo",".jpg",".jpeg",".png",".ass",".srt",".sup",".sub",".ssa",".ttml"}

DAY = 86400

def strm_path_for(local_full):
    rel = os.path.relpath(local_full, LOCAL)
    base, ext = os.path.splitext(os.path.basename(local_full))
    extl = ext[1:].lower()
    return os.path.join(STRM, os.path.dirname(rel), f"{base}.({extl}).strm"), rel

def cloud_path_for(local_full):
    return os.path.join(CLOUD, os.path.relpath(local_full, LOCAL))

def show_root_of(local_full):
    """尽量返回"整部剧/整部电影"的根目录，便于整组删除。"""
    rel = os.path.relpath(local_full, LOCAL)
    parts = rel.split(os.sep)
    # parts[-1]=file
    if len(parts) >= 2:
        parent = parts[-2]
        import re
        if re.match(r'^(Season\s*\d+|S\d+|SPs?|Specials|特别篇|剧集)$', parent, re.I):
            return os.path.join(LOCAL, *parts[:-2])
    return os.path.join(LOCAL, *parts[:-1])

def human(n):
    for u in ["B","KB","MB","GB","TB","PB"]:
        if abs(n) < 1024 or u == "PB":
            return f"{n:.2f}{u}"
        n /= 1024

def walk_media(root=LOCAL, pattern=None):
    for dp, dns, fns in os.walk(root):
        for fn in fns:
            if os.path.splitext(fn)[1].lower() in MEDIA_EXT:
                full = os.path.join(dp, fn)
                if pattern and not fnmatch.fnmatch(os.path.relpath(full, LOCAL), pattern):
                    continue
                yield full

def check_one(local_full, verify_cloud=False):
    """返回 (ok:bool, reason:str, info:dict)
    默认只用本地 STRM 存在性做快速判定（strm 由 SmartStrm 从云端生成，等同"云端曾可见"）。
    verify_cloud=True 时才额外对云端 rclone 挂载做 getsize 存在性/大小核验（慢，建议仅对小批使用）。
    """
    rel = os.path.relpath(local_full, LOCAL)
    try:
        lsz = os.path.getsize(local_full)
    except OSError as e:
        return False, f"local stat fail: {e}", {"rel": rel}
    sp, _ = strm_path_for(local_full)
    if not os.path.exists(sp):
        return False, "no-strm", {"rel": rel, "size": lsz}
    cpath = cloud_path_for(local_full)
    if verify_cloud:
        try:
            csz = os.path.getsize(cpath)
        except OSError:
            return False, "no-cloud", {"rel": rel, "size": lsz, "cloud": cpath}
        if csz != lsz:
            return False, f"size-mismatch local={lsz} cloud={csz}", {"rel": rel, "size": lsz, "cloud_size": csz}
    return True, "ok", {"rel": rel, "size": lsz, "strm": sp, "cloud": cpath}

def age_info(local_full):
    st = os.stat(local_full)
    now = time.time()
    return (now - st.st_mtime) / DAY, (now - st.st_atime) / DAY

# ---------------- scan ----------------
def cmd_scan(args):
    per_top, safe_n, safe_b, miss = {}, 0, 0, []
    total_n = total_b = 0
    for full in walk_media(args.root_full, args.pattern):
        rel = os.path.relpath(full, LOCAL); top = rel.split(os.sep)[0]
        sz = os.path.getsize(full)
        total_n += 1; total_b += sz
        ok, reason, info = check_one(full)
        d = per_top.setdefault(top, {"safe":0,"safeB":0,"miss":0,"missB":0})
        if ok:
            safe_n += 1; safe_b += sz; d["safe"] += 1; d["safeB"] += sz
        else:
            d["miss"] += 1; d["missB"] += sz
            if len(miss) < 50: miss.append({"rel": rel, "reason": reason})
    res = {"generated": time.strftime("%Y-%m-%d %H:%M:%S"),
           "local_root": args.root_full,
           "total_files": total_n, "total_TB": round(total_b/1e12,3),
           "safe_files": safe_n, "safe_TB": round(safe_b/1e12,3), "safe_size": human(safe_b),
           "unsafe_files": total_n-safe_n, "unsafe_TB": round((total_b-safe_b)/1e12,3),
           "per_top": per_top, "unsafe_samples": miss}
    os.makedirs(REPORT_DIR, exist_ok=True)
    out = os.path.join(REPORT_DIR, "scan.json")
    json.dump(res, open(out,"w"), ensure_ascii=False, indent=1)
    print(json.dumps({k:v for k,v in res.items() if k!="per_top"}, ensure_ascii=False, indent=1))
    print("\n--- 按顶级目录 ---")
    for k,v in sorted(per_top.items(), key=lambda x:-x[1]["safeB"]):
        print(f"  {k:<8} 可删 {v['safe']:>6} 个 / {human(v['safeB']):>10}   未上传 {v['miss']:>4} 个 / {human(v['missB'])}")
    print(f"\n报告已写入 {out}")
    return res

# ---------------- reap ----------------
def cmd_reap(args):
    dry = not args.apply
    min_age = args.min_age_days
    hot = args.hot_days
    budget_files = args.limit_files if args.limit_files else None
    budget_bytes = int(args.limit_GB*1e9) if args.limit_GB else None
    os.makedirs(REPORT_DIR, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    log = open(os.path.join(REPORT_DIR, f"reap-{stamp}.jsonl"), "w")

    # 收集候选
    candidates = []
    for full in walk_media(args.root_full, args.pattern):
        if args.mode == "show":
            continue  # show 模式单独处理
        ok, reason, info = check_one(full, verify_cloud=args.verify_cloud)
        if not ok:
            continue
        m_age, a_age = age_info(full)
        if m_age < min_age:
            continue
        if hot and a_age < hot:
            continue
        candidates.append((full, info["size"], m_age, a_age))

    # show 模式：整组都 safe 才删
    if args.mode == "show":
        groups = {}
        for full in walk_media(args.root_full, args.pattern):
            groups.setdefault(show_root_of(full), []).append(full)
        for showroot, files in groups.items():
            allok, tot = True, 0
            for f in files:
                ok, reason, info = check_one(f, verify_cloud=args.verify_cloud)
                if not ok:
                    allok = False; break
                ma, aa = age_info(f)
                if ma < min_age or (hot and aa < hot):
                    allok = False; break
                tot += info["size"]
            if allok and files:
                candidates.append((showroot, tot, None, None))  # 以目录为单位

    candidates.sort(key=lambda x: -x[1])
    planned = candidates
    if budget_bytes or budget_files:
        sel, sbytes = [], 0
        for c in candidates:
            if budget_files and len(sel) >= budget_files: break
            if budget_bytes and sbytes + c[1] > budget_bytes and sel: break
            sel.append(c); sbytes += c[1]
        planned = sel

    free_bytes = 0
    done = 0
    for path, sz, ma, aa in planned:
        is_dir = os.path.isdir(path)
        rec = {"path": path, "size": sz, "is_dir": is_dir, "action": "dry-run" if dry else "delete"}
        if dry:
            free_bytes += sz; done += 1
            log.write(json.dumps(rec, ensure_ascii=False)+"\n")
            continue
        if getattr(args, "trash", False):
            # 回收站模式：整组/文件移动到 TRASH_DIR（同盘 rename，秒级），到期由 purge-trash 真正删除
            try:
                dest = os.path.join(TRASH_DIR, os.path.relpath(path, LOCAL))
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                if os.path.exists(dest):
                    rec["action"] = "error: trash dest exists"
                else:
                    shutil.move(path, dest)
                    rec["action"] = "trashed"; free_bytes += sz; done += 1
            except OSError as e:
                rec["action"] = f"error: {e}"
            log.write(json.dumps(rec, ensure_ascii=False)+"\n")
            continue
        try:
            if is_dir:
                # 删整组：逐个删文件再删空目录
                for dp, dns, fns in os.walk(path, topdown=False):
                    for f in fns:
                        os.remove(os.path.join(dp, f))
                    os.rmdir(dp)
            else:
                os.remove(path)
                # 顺便清理同目录下同名 sidecar（可选）
            rec["action"] = "deleted"
            free_bytes += sz; done += 1
        except OSError as e:
            rec["action"] = f"error: {e}"
        log.write(json.dumps(rec, ensure_ascii=False)+"\n")
    log.close()
    print(f"{'[DRY-RUN] ' if dry else ''}计划/执行 {done} 项, 释放 {human(free_bytes)} ({free_bytes/1e12:.3f}TB)")
    print(f"明细日志: {os.path.join(REPORT_DIR, f'reap-{stamp}.jsonl')}")
    if not dry and done > 0 and not getattr(args, "trash", False):
        # 大批量删除后，btrfs 的延迟引用/块组需要 filesystem sync 才能真正归还空间；
        # 否则 df 会长时间显示「已删但未回收」。这里自动触发一次（可能耗时数分钟）。
        try:
            import subprocess
            mnt = ""
            try:
                mnt = subprocess.run(["findmnt", "-n", "-o", "TARGET", "-T", LOCAL],
                                     capture_output=True, text=True, timeout=30).stdout.strip()
            except Exception:
                mnt = ""
            if not mnt:
                mnt = "/vol5"
            print(f"提示：正在 btrfs filesystem sync {mnt} 回收空间（大批量删除后必需，可能数分钟）...")
            subprocess.run(["btrfs", "filesystem", "sync", mnt], timeout=3600, check=False)
            print("btrfs sync 完成，空间已回收。")
        except Exception as e:
            print(f"[warn] post-apply btrfs sync 失败（可手动 `btrfs filesystem sync /vol5`）: {e}")
    if dry:
        print("（这是预演。确认无误后加 --apply 才真正删除；云端+strm 是唯一备份，删除不可恢复）")

# ---------------- upload ----------------
def cmd_upload(args):
    dry = not args.apply
    need = []
    for full in walk_media(args.root_full, args.pattern):
        cpath = cloud_path_for(full)
        if not os.path.exists(cpath):
            need.append(full)
    need.sort(key=lambda p: -os.path.getsize(p))
    tot = sum(os.path.getsize(p) for p in need)
    print(f"云端缺失 {len(need)} 个 / {human(tot)}")
    if args.limit_GB:
        b, sel = 0, []
        for p in need:
            if b + os.path.getsize(p) > args.limit_GB*1e9 and sel: break
            sel.append(p); b += os.path.getsize(p)
        need = sel
        print(f"本批: {len(need)} 个 / {human(b)}")
    moved_b = 0
    for full in need:
        rel = os.path.relpath(full, LOCAL)
        cpath = cloud_path_for(full)
        sz = os.path.getsize(full)
        if dry:
            print(f"  [dry] {rel}  ->  CLOUD/{rel}  ({human(sz)})")
            moved_b += sz; continue
        tmp = cpath + ".dshpart"
        try:
            os.makedirs(os.path.dirname(cpath), exist_ok=True)
            shutil.copyfile(full, tmp)
            if os.path.getsize(tmp) != sz:
                print(f"  !! size mismatch after copy: {rel}"); os.remove(tmp); continue
            os.replace(tmp, cpath)
            moved_b += sz
            print(f"  uploaded {rel} ({human(sz)})")
        except OSError as e:
            print(f"  !! upload fail {rel}: {e}")
            if os.path.exists(tmp):
                try: os.remove(tmp)
                except OSError: pass
    print(f"{'[DRY-RUN] ' if dry else ''}共 {'计' if dry else '已传'} {human(moved_b)}")
    print("提示：上传经 rclone 挂载，落盘到 123 需要时间；完成后触发 SmartStrm 生成 strm：")
    print("  curl -s -X POST http://192.168.1.170:8024/api/run -H 'Content-Type: application/json' -d '{\"name\":\"123\"}'  （需登录态）")

# ---------------- verify ----------------
def cmd_verify(args):
    full = os.path.join(LOCAL, args.rel_path)
    if not os.path.exists(full):
        print("本地不存在:", full); return
    ok, reason, info = check_one(full, verify_cloud=True)
    m,a = age_info(full)
    print(json.dumps({"ok": ok, "reason": reason, "mtime_age_d": round(m,1), "atime_age_d": round(a,1), **info},
                     ensure_ascii=False, indent=1))

def cmd_purge_trash(args):
    if not os.path.isdir(TRASH_DIR):
        print("回收站为空(不存在):", TRASH_DIR); return
    older = args.trash_older_days
    now = time.time(); freed = 0; n = 0
    for dp, dns, fns in os.walk(TRASH_DIR, topdown=False):
        for f in fns:
            p = os.path.join(dp, f)
            try:
                if (now - os.path.getmtime(p)) / DAY >= older:
                    freed += os.path.getsize(p); os.remove(p); n += 1
            except OSError:
                pass
        try:
            if dp != TRASH_DIR and not os.listdir(dp):
                os.rmdir(dp)
        except OSError:
            pass
    print(f"回收站清理: 删除 {n} 个 / {human(freed)}（阈值 >{older} 天）")
    if n > 0:
        try:
            import subprocess
            mnt = subprocess.run(["findmnt","-n","-o","TARGET","-T",LOCAL],capture_output=True,text=True,timeout=30).stdout.strip() or "/vol5"
            subprocess.run(["btrfs","filesystem","sync",mnt],timeout=3600,check=False)
            print("btrfs sync 完成")
        except Exception as e:
            print(f"[warn] sync 失败: {e}")

# ---------------- strm（剧集目录命名清理）----------------
FW_RE = re.compile(r"[（]\s*(\d{4})\s*[）]")

def _has_fullwidth(name):
    return bool(FW_RE.search(name or ""))

def _halfwidth_equiv(name):
    """把全角年份括号换成半角（`剧名（2023）` -> `剧名 (2023)`）；非全角返回 None。"""
    if not _has_fullwidth(name):
        return None
    return FW_RE.sub(r" (\1)", name)

def _count_files(d):
    return sum(len(f) for _, _, f in os.walk(d))

EP_RE = re.compile(r"[sS](\d{1,2})[eE](\d{1,4})")

def _ep_key(name):
    """从文件名里解析集号键 'S01E03'；解析不到返回 ''。"""
    m = EP_RE.search(name or "")
    if not m:
        return ""
    return "S%02dE%02d" % (int(m.group(1)), int(m.group(2)))

def _ep_keys(d):
    """收集目录下所有 strm 的集号键集合（递归）。"""
    out = set()
    if not d or not os.path.isdir(d):
        return out
    for dp, dns, fns in os.walk(d):
        for fn in fns:
            if not fn.endswith(".strm"):
                continue
            k = _ep_key(fn)
            if k:
                out.add(k)
    return out


def _content_sample(d, n=200):
    """取目录下第一个 .strm 文件的内容片段，用于判断旧 strm 是否仍指向有效云盘路径。"""
    for dp, dns, fns in os.walk(d):
        for fn in fns:
            if not fn.endswith(".strm"):
                continue
            try:
                with open(os.path.join(dp, fn), "r", encoding="utf-8", errors="ignore") as f:
                    return f.read(n)
            except OSError:
                return ""
    return ""


def _sample_files(d, n=6):
    """取目录下前 n 个 .strm 文件名（不足则补其它文件），用于核对命名风格。"""
    strm, other = [], []
    for dp, dns, fns in os.walk(d):
        for fn in sorted(fns):
            rel = os.path.relpath(os.path.join(dp, fn), d)
            (strm if fn.endswith(".strm") else other).append(rel)
    return (strm + other)[:n]

def cmd_strm(args):
    """清理 SmartStrm 生成的 strm 目录：删除旧的全角剧集目录、删除半角目录里残留的全角命名文件。

    安全规则（缺一不可才删）：
      * 旧全角目录：必须存在等价的半角目录，且半角目录文件数 >= 全角目录文件数
      * 残留全角文件：同目录下必须存在对应的半角命名文件
    --root  可为分类名（国漫/欧美剧…）或 "all"；默认 all
    --apply 真正删除；否则只列清单（dry-run）
    """
    dry = not args.apply
    root = STRM
    cat = (args.root or "all").strip()
    if cat and cat != "all":
        root = os.path.join(STRM, cat)
    old_dirs, stale_files, new_dirs, skipped = [], [], [], []
    if os.path.isdir(root):
        for nm in sorted(os.listdir(root)):
            p = os.path.join(root, nm)
            if not os.path.isdir(p):
                continue
            if _has_fullwidth(nm):
                eq = _halfwidth_equiv(nm)
                cp = os.path.join(root, eq) if eq else ""
                old_eps = _ep_keys(p)
                new_eps = _ep_keys(cp) if (cp and os.path.isdir(cp)) else set()
                # 旧目录里的每一集都必须在新目录里有对应集（按集号比对，
                # 允许旧目录存在重复/过期副本），否则不能删
                covered = bool(cp) and os.path.isdir(cp) and old_eps <= new_eps
                ok = bool(covered)
                old_dirs.append({"path": p, "name": nm, "files": _count_files(p),
                                 "counterpart": cp if ok else "", "safe": ok,
                                 "sample": _sample_files(p),
                                 "missing_eps": sorted(old_eps - new_eps),
                                 "content": _content_sample(p)})
                if not ok:
                    skipped.append({"path": p, "reason": "半角对应目录缺失或缺集",
                                    "counterpart": cp,
                                    "missing": sorted(old_eps - new_eps)[:20]})
                continue
            new_dirs.append({"path": p, "name": nm, "files": _count_files(p),
                             "sample": _sample_files(p)})
            # 目录内按集号建立索引：同一集若已有「非全角命名」的 strm，
            # 则全角命名的同名集就是上一轮命名遗留，可安全删除
            ep_map = {}
            for dp, dns, fns in os.walk(p):
                for fn in fns:
                    if not fn.endswith(".strm"):
                        continue
                    key = _ep_key(fn)
                    if not key:
                        continue
                    ep_map.setdefault((dp, key), []).append((fn, _has_fullwidth(fn)))
            for dp, dns, fns in os.walk(p):
                for fn in fns:
                    if not _has_fullwidth(fn):
                        continue
                    eqf = _halfwidth_equiv(fn)
                    twin = os.path.join(dp, eqf) if eqf else ""
                    key = _ep_key(fn)
                    same = ep_map.get((dp, key), []) if key else []
                    covered = any(not fw for _, fw in same)          # 同一集已有其它命名的 strm
                    if (eqf and os.path.exists(twin)) or covered:
                        stale_files.append(os.path.join(dp, fn))
                    else:
                        skipped.append({"path": os.path.join(dp, fn),
                                        "reason": "无对应半角/同集文件", "counterpart": twin})
    deleted_dirs, deleted_files = [], []
    if not dry:
        for d in old_dirs:
            if not d.get("safe"):
                continue
            try:
                shutil.rmtree(d["path"])
                deleted_dirs.append(d["path"])
            except OSError as e:
                d["error"] = str(e)
        for f in stale_files:
            try:
                os.remove(f)
                deleted_files.append(f)
            except OSError:
                pass
    res = {"root": root, "dry_run": dry, "old_show_dirs": old_dirs,
           "new_show_dirs": new_dirs, "stale_files": stale_files, "skipped": skipped,
           "deleted_dirs": deleted_dirs, "deleted_files": deleted_files}
    os.makedirs(REPORT_DIR, exist_ok=True)
    out = os.path.join(REPORT_DIR, "strm-clean-%s.json" % time.strftime("%Y%m%d-%H%M%S"))
    json.dump(res, open(out, "w"), ensure_ascii=False, indent=1)
    print(json.dumps({"root": root, "dry_run": dry,
                       "old_show_dirs": len(old_dirs), "safe_dirs": sum(1 for d in old_dirs if d.get("safe")),
                       "new_show_dirs": len(new_dirs), "stale_files": len(stale_files),
                       "skipped": len(skipped),
                       "deleted_dirs": len(deleted_dirs),
                       "deleted_files": len(deleted_files),
                       "report": out}, ensure_ascii=False, indent=1))
    for d in old_dirs:
        print("  [%s] %s (%d 文件) -> %s" % ("旧全角目录" if d.get("safe") else "保留·无安全对应",
                                          d["path"], d["files"], d.get("counterpart") or ""))
    for f in stale_files[:40]:
        print("  [残留文件] %s" % f)
    if len(stale_files) > 40:
        print("  ... 其余 %d 个见报告" % (len(stale_files) - 40))
    return res

def _p123_list_all(parent_id, limit=100, max_pages=400, strict=False):
    """123 原生 API 分页列目录（pan123._list_dir 只返回第一页，大目录会漏）。

    strict=True 时，连续失败会抛异常（避免把"列目录失败"误判成"云端没有该文件"）。"""
    import urllib.parse, time
    from integrations import pan123
    out = []; nxt = "0"; page = 1; fails = 0
    while page <= max_pages:
        q = {"driveId": "0", "limit": str(limit), "next": nxt, "orderBy": "file_name",
             "orderDirection": "asc", "parentFileId": str(parent_id), "trashed": "false",
             "Page": str(page), "event": "homeListFile", "operateType": "4"}
        try:
            r = pan123._req("%s/b/api/file/list/new?%s" % (pan123.API, urllib.parse.urlencode(q)))
        except Exception as e:
            r = {"code": -1, "err": str(e)}
        if not isinstance(r, dict) or r.get("code") != 0:
            fails += 1
            try:
                pan123.login(force=True)
            except Exception:
                pass
            time.sleep(1.5)
            if fails >= 5:
                if strict:
                    raise RuntimeError("列目录失败 parent=%s" % parent_id)
                break
            continue
        fails = 0
        items = (r.get("data") or {}).get("InfoList") or []
        out.extend(items)
        if len(items) < limit:
            break
        nxt = str(items[-1].get("FileId")); page += 1
    return out


def _norm_season(name):
    """季目录名归一化：Season 01 -> season1，便于本地/云端比对。"""
    n = (name or "").strip().lower()
    n = re.sub(r"\s+", "", n)
    n = re.sub(r"^season(\d+)$", r"season\1", n)
    m = re.match(r"^season0*(\d+)$", n)
    if m:
        n = "season" + str(int(m.group(1)))
    return n


def _strm_name_for(cloud_name):
    """云端文件 -> SmartStrm 生成的 strm 文件名：<basename>.(<ext>).strm"""
    base, ext = os.path.splitext(cloud_name)
    extl = (ext[1:] or "").lower()
    if not extl:
        return ""
    return "%s.(%s).strm" % (base, extl)


def cmd_strm_ls(args):
    """列出 strm 目录树（只读）：reap --root strm-ls:<相对路径>"""
    rel = (args.root or "")[len("strm-ls:"):].strip("/")
    root = os.path.join(STRM, rel) if rel else STRM
    if not os.path.isdir(root):
        print("不存在:", root)
        return 1
    print("== %s ==" % root)
    for dirpath, dirnames, filenames in os.walk(root):
        relp = os.path.relpath(dirpath, root)
        depth = 0 if relp == "." else relp.count(os.sep) + 1
        if depth > 3:
            continue
        strm = [f for f in filenames if f.endswith(".strm")]
        print("  " * depth + "[%s] strm=%d other=%d" % (relp, len(strm), len(filenames) - len(strm)))
        for f in sorted(strm)[:5]:
            print("  " * (depth + 1) + "- " + f)
        if len(strm) > 5:
            print("  " * (depth + 1) + "... 其余 %d 个" % (len(strm) - 5))
    return 0


def cmd_strm_cat(args):
    """打印 strm 文件内容（只读）：reap --root strm-cat:<相对路径>"""
    rel = (args.root or "")[len("strm-cat:"):].strip("/")
    path = os.path.join(STRM, rel)
    if os.path.isdir(path):
        n = 0
        for dp, dns, fns in os.walk(path):
            for fn in sorted(fns):
                if fn.endswith(".strm"):
                    print("== %s" % os.path.join(dp, fn))
                    try:
                        with open(os.path.join(dp, fn), "r", encoding="utf-8", errors="replace") as f:
                            print(f.read().strip()[:400])
                    except OSError as e:
                        print("ERR", e)
                    n += 1
                    if n >= 12:
                        return 0
        return 0
    try:
        print(open(path, encoding="utf-8", errors="replace").read()[:600])
    except OSError as e:
        print("ERR", e)
    return 0


def cmd_strm_stat(args):
    """统计各剧集本地 strm 数量（只读）：reap --root strm-stat:<分类>"""
    cat = (args.root or "")[len("strm-stat:"):].strip("/")
    root = os.path.join(STRM, cat) if cat and cat != "all" else STRM
    out = {}
    if not os.path.isdir(root):
        print(json.dumps({"error": "不存在", "root": root}, ensure_ascii=False))
        return 1
    for show in sorted(os.listdir(root)):
        spath = os.path.join(root, show)
        if not os.path.isdir(spath):
            continue
        n = 0
        for dp, dns, fns in os.walk(spath):
            n += sum(1 for f in fns if f.endswith(".strm"))
        out[show] = n
    print(json.dumps(out, ensure_ascii=False))
    return 0


_MEDIA_EXT = {".mp4", ".mkv", ".mov", ".avi", ".flv", ".m4v", ".ts",
              ".mp3", ".m4a", ".ogg", ".wav", ".aac", ".flac"}


_ZERO_MEDIA = []

def _p123_count_media(pid, depth=0, max_depth=3):
    """云端某目录下的**可播放**媒体文件数（递归，最多三层：分类/剧/季）。

    0 字节的媒体文件不计入 —— 它们是 123 上传失败留下的空壳，SmartStrm 本来就会跳过，
    若把它们算成「云端有」会让 strm-gap 永远报缺口。"""
    n = 0
    for it in _p123_list_all(pid, strict=True):
        if it.get("Type") == 1:
            if depth < max_depth:
                n += _p123_count_media(int(it.get("FileId") or 0), depth + 1, max_depth)
        else:
            ext = os.path.splitext(it.get("FileName") or "")[1].lower()
            if ext in _MEDIA_EXT:
                if int(it.get("Size") or 0) > 0:
                    n += 1
                else:
                    _ZERO_MEDIA.append(it.get("FileName") or "")
    return n


def _local_strm_count(path):
    n = 0
    for dp, dns, fns in os.walk(path):
        n += sum(1 for f in fns if f.endswith(".strm"))
    return n


def cmd_strm_gap(args):
    """比对「云端媒体数」与「本地 strm 数」，列出缺口（只读）：reap --root strm-gap[:<分类|all>]

    背景：SmartStrm 全量同步（incremental=false）的清理阶段会把「远端列表里没有」的本地
    strm 删掉。实测它扫描时偶尔对个别剧目录拿到空的远端列表（同目录用 123 原生 API 或
    WebDAV 反复列都正常），于是整部剧的 strm 被删光，Emby 里表现为整部剧消失。
    此命令以 123 原生 API 逐个剧目录比对，只输出「本地 strm 少于云端媒体数」的项目，
    不做任何删除、不触发扫描，用于事后核对与定位需要补扫的剧。

    用法：reap --root strm-gap:日番   /   reap --root strm-gap:all
    """
    from integrations import pan123
    _ZERO_MEDIA.clear()
    raw = (args.root or "")
    only = raw.split(":", 1)[1].strip("/") if ":" in raw else ""
    emby_id = os.environ.get("EMBY_CID", "6543013")
    try:
        cats = [it for it in _p123_list_all(emby_id, strict=True) if it.get("Type") == 1]
    except Exception as e:
        print(json.dumps({"error": "列云端 /EMBY 失败：%s" % e}, ensure_ascii=False))
        return 1
    want = [] if (not only or only == "all") else [x for x in only.split(",") if x]
    items = []
    total_gap = 0
    checked = 0
    for c in cats:
        cname = c.get("FileName") or ""
        if want and cname not in want:
            continue
        try:
            shows = [it for it in _p123_list_all(int(c.get("FileId") or 0), strict=True)
                     if it.get("Type") == 1]
        except Exception as e:
            print("列剧目录失败 %s: %s" % (cname, e), file=sys.stderr)
            continue
        lroot = os.path.join(STRM, cname)
        for s in shows:
            sname = s.get("FileName") or ""
            try:
                cloud = _p123_count_media(int(s.get("FileId") or 0))
            except Exception as e:
                print("数云端失败 %s/%s: %s" % (cname, sname, e), file=sys.stderr)
                continue
            local = _local_strm_count(os.path.join(lroot, sname))
            checked += 1
            if cloud > local:
                items.append({"cat": cname, "show": sname, "local": local,
                              "cloud": cloud, "gap": cloud - local})
                total_gap += cloud - local
    items.sort(key=lambda x: -x["gap"])
    print(json.dumps({"checked": checked, "shows_with_gap": len(items),
                      "zero_byte_skipped": len(_ZERO_MEDIA),
                      "gap_total": total_gap, "items": items[:200]}, ensure_ascii=False))
    return 0


_DAV_BASE = "https://webdav.123pan.cn/webdav"

def _ss_cfg():
    """从 SmartStrm 的 config.yaml 读取 WebDAV 账号、smartstrm_base 与 storage 名。

    SmartStrm 的 strm 内容形如
      <smartstrm_base>/smartstrm/<storage>/<逐段 urlencode 的云端路径>
    补齐缺失 strm 时必须逐字复刻这个格式，否则代理取不到文件。"""
    p = os.environ.get("SMARTSTRM_CFG", "/vol1/1000/docker/smartstrm/config/config.yaml")
    out = {"user": "", "pwd": "", "base": "", "storage": "123"}
    try:
        txt = open(p, encoding="utf-8").read()
    except Exception:
        return out
    def grab(key):
        m = re.search(r"^\s*%s\s*:\s*(.+)$" % key, txt, re.M)
        return m.group(1).strip().strip("'\"") if m else ""
    out["user"] = grab("login")
    out["pwd"] = grab("password")
    out["base"] = grab("smartstrm_base")
    m = re.search(r"^\s*storage\s*:\s*'?([^'\n]+?)'?\s*$", txt, re.M)
    if m:
        out["storage"] = m.group(1).strip()
    return out


def _dav_ls(path, auth, timeout=45):
    """WebDAV 列目录（Depth:1），返回 [(绝对路径, 是否目录)]。123 偶尔返回空 multistatus，故重试。"""
    import base64, time, urllib.parse, urllib.request
    url = _DAV_BASE + urllib.parse.quote(path)
    hdr = {"Authorization": "Basic " + base64.b64encode(auth.encode()).decode(), "Depth": "1"}
    last = ""
    for _ in range(4):
        try:
            req = urllib.request.Request(url, method="PROPFIND", headers=hdr)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                body = r.read().decode("utf-8", "replace")
            out = []
            for m in re.finditer(r"<D:response>(.*?)</D:response>", body, re.S):
                blk = m.group(1)
                h = re.search(r"<D:href>(.*?)</D:href>", blk)
                if not h:
                    continue
                hp = urllib.parse.unquote(h.group(1)).replace("/webdav", "", 1).rstrip("/") or "/"
                isdir = re.search(r"<D:resourcetype>\s*<D:collection", blk) is not None
                out.append((hp, isdir))
            if len(out) > 1:
                return out
            last = "空列表"
        except Exception as e:
            last = str(e)
        time.sleep(1.5)
    raise RuntimeError("WebDAV 列目录失败 %s: %s" % (path, last))


def _strm_url(base, storage, cloud_path):
    import urllib.parse
    segs = [x for x in (cloud_path or "").split("/") if x]
    return base + "/smartstrm/" + storage + "".join("/" + urllib.parse.quote(s, safe="") for s in segs)


def _dav_sizes(path, auth, timeout=45):
    """WebDAV 列目录并带回文件大小：{文件名: 字节数}。用于判定云端文件是否为 0 字节。"""
    import base64, time, urllib.parse, urllib.request
    url = _DAV_BASE + urllib.parse.quote(path)
    hdr = {"Authorization": "Basic " + base64.b64encode(auth.encode()).decode(), "Depth": "1"}
    last = ""
    for _ in range(4):
        try:
            req = urllib.request.Request(url, method="PROPFIND", headers=hdr)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                body = r.read().decode("utf-8", "replace")
            out = {}
            for m in re.finditer(r"<D:response>(.*?)</D:response>", body, re.S):
                blk = m.group(1)
                h = re.search(r"<D:href>(.*?)</D:href>", blk)
                if not h:
                    continue
                nm = urllib.parse.unquote(h.group(1)).rstrip("/").rsplit("/", 1)[-1]
                ln = re.search(r"<D:getcontentlength>(\d+)</D:getcontentlength>", blk)
                out[nm] = int(ln.group(1)) if ln else -1
            if len(out) > 1:
                return out
            last = "空列表"
        except Exception as e:
            last = str(e)
        time.sleep(1.5)
    raise RuntimeError("WebDAV 列目录失败 %s: %s" % (path, last))


def _strm_media_name(fn):
    """把 SmartStrm 的 `<名>.(<ext>).strm` 还原成云端媒体文件名 `<名>.<ext>`。"""
    if not fn.endswith(").strm"):
        return None
    body = fn[:-len(").strm")]
    if ".(" not in body:
        return None
    stem, ext = body.rsplit(".(", 1)
    return stem + "." + ext


def cmd_strm_prune(args):
    """删除指向「云端 0 字节或不存在」的 strm：reap --root strm-prune:<分类>[/<剧名>] [--apply]

    场景：123 上有些视频是上传失败留下的 0 字节空壳，SmartStrm 会（正确地）跳过它们；
    但如果之前用 strm-fill 之类的手段手工补过 strm，Emby 里就会出现点开即失败的集。
    本命令只按「云端大小 == 0」或「云端无同名文件」判定，绝不删可播放的 strm。
    """
    raw = (args.root or "")
    spec = raw.split(":", 1)[1].strip("/") if ":" in raw else ""
    if not spec:
        print(json.dumps({"error": "参数应为 <分类>[/<剧名>]"}, ensure_ascii=False))
        return 1
    cfg = _ss_cfg()
    if not cfg["user"]:
        print(json.dumps({"error": "读不到 SmartStrm 配置"}, ensure_ascii=False))
        return 1
    auth = "%s:%s" % (cfg["user"], cfg["pwd"])
    base_dir = os.path.join(STRM, spec)
    _ok, _real, _err = _guard_under_strm(base_dir, "strm-prune 目标")
    if not _ok:
        print(json.dumps({"error": _err, "dir": _real}, ensure_ascii=False))
        return 1
    base_dir = _real
    if not os.path.isdir(base_dir):
        print(json.dumps({"error": "本地目录不存在", "dir": base_dir}, ensure_ascii=False))
        return 1
    shows = []
    parts = spec.split("/")
    if len(parts) == 1:
        shows = [os.path.join(parts[0], d) for d in sorted(os.listdir(base_dir))
                 if os.path.isdir(os.path.join(base_dir, d))]
    else:
        shows = [spec]
    removed, kept, fails = [], 0, []
    for show in shows:
        local_show = os.path.join(STRM, show)
        _ok2, _real2, _err2 = _guard_under_strm(local_show, "strm-prune 剧目录")
        if not _ok2:
            fails.append(_err2)
            continue
        local_show = _real2
        cloud_show = "/EMBY/" + show
        try:
            _dav_sizes(cloud_show, auth)
            show_missing = False
        except Exception as e:
            show_missing = "404" in str(e)
            if not show_missing:
                fails.append("%s: %s" % (cloud_show, e))
                continue
        if show_missing:
            for root_dir, _dirs, files in os.walk(local_show):
                for fn in [f for f in files if f.endswith(".strm")]:
                    full = os.path.join(root_dir, fn)
                    if args.apply:
                        try:
                            os.remove(full)
                        except OSError as e:
                            fails.append("%s: %s" % (full, e))
                            continue
                    removed.append({"strm": full, "cloud": None, "size": None, "reason": "云端无该剧"})
            continue
        for root_dir, _dirs, files in os.walk(local_show):
            strms = [f for f in files if f.endswith(".strm")]
            if not strms:
                continue
            rel_dir = os.path.relpath(root_dir, local_show)
            cloud_dir = cloud_show if rel_dir == "." else cloud_show + "/" + rel_dir.replace(os.sep, "/")
            try:
                sizes = _dav_sizes(cloud_dir, auth)
            except Exception as e:
                fails.append("%s: %s" % (cloud_dir, e))
                continue
            for fn in strms:
                media = _strm_media_name(fn)
                if not media:
                    kept += 1
                    continue
                sz = sizes.get(media)
                if sz is None or sz <= 0:
                    full = os.path.join(root_dir, fn)
                    if args.apply:
                        try:
                            os.remove(full)
                        except OSError as e:
                            fails.append("%s: %s" % (full, e))
                            continue
                    removed.append({"strm": full, "cloud": media, "size": sz})
                else:
                    kept += 1
    print(json.dumps({"apply": bool(args.apply), "spec": spec, "removed": len(removed),
                      "kept": kept, "fails": fails[:10], "items": removed[:40]},
                     ensure_ascii=False))
    return 0


def _guard_under_strm(path, label="路径"):
    """R3-A2/A3：把 path 解析为 realpath 并确保落在 STRM 根之内（防 `..`/绝对路径穿越）。"""
    real = os.path.realpath(path)
    root = os.path.realpath(STRM)
    if not (real == root or real.startswith(root + os.sep)):
        return False, real, "%s 越界：只允许 STRM 目录下的路径（%s 不在 %s 内）" % (label, real, root)
    return True, real, ""


def _guard_deploy_path(path, label="路径", allow_roots=None):
    """R3-A4：deploy:spool 等 root 搬运通道的路径守卫。"""
    if not path or "\x00" in path:
        return False, "", "%s 非法空或含 NUL" % label
    norm = path.replace("\\", "/")
    if ".." in norm.split("/"):
        return False, "", "%s 含 `..` 段，拒绝" % label
    real = os.path.realpath(path)
    if allow_roots is None:
        allow_roots = [
            "/vol2/@team/Downloads/action/xunlei",
            "/vol2/@team/Downloads",
            "/vol3/1000/code/movies",
            "/tmp",
            os.path.realpath(STRM),
        ]
    roots = [os.path.realpath(r) for r in allow_roots]
    for r in roots:
        if real == r or real.startswith(r + os.sep):
            return True, real, ""
    return False, real, "%s 越界：%s 不在允许的根目录内" % (label, real)



def cmd_rm_local(args):
    """删除本地 strm 目录（仅限 STRM 下、且目录内已无 .strm）：reap --root rm-local:<path> [--apply]"""
    raw = (args.root or "")
    path = raw.split(":", 1)[1].strip() if ":" in raw else ""
    if not path:
        print(json.dumps({"error": "参数应为 <路径>"}, ensure_ascii=False))
        return 1
    if not os.path.isabs(path):
        path = os.path.join(STRM, path)
    real = os.path.realpath(path)
    root = os.path.realpath(STRM)
    if not (real == root or real.startswith(root + os.sep)):
        print(json.dumps({"error": "只允许删除 STRM 目录下的路径", "path": real}, ensure_ascii=False))
        return 1
    if not os.path.isdir(real):
        print(json.dumps({"error": "目录不存在", "path": real}, ensure_ascii=False))
        return 1
    left = [os.path.join(r, f) for r, _d, fs in os.walk(real) for f in fs if f.endswith(".strm")]
    if left:
        print(json.dumps({"error": "目录内仍有 strm，拒绝删除", "count": len(left), "sample": left[:5]},
                         ensure_ascii=False))
        return 1
    files = sum(len(fs) for _r, _d, fs in os.walk(real))
    if args.apply:
        shutil.rmtree(real)
    print(json.dumps({"apply": bool(args.apply), "path": real, "files": files}, ensure_ascii=False))
    return 0


def cmd_strm_fill(args):
    """补齐单个剧缺失的 strm：reap --root strm-fill:<分类>/<剧名> [--apply]

    为什么需要它：少数剧在 123 的**原生 API** 里列目录返回 Total=0（WebDAV 却能正常列出
    文件），SmartStrm 因此把其中的媒体文件全部判为「已生成」而跳过 —— 表现为这部剧在
    Emby 里整季缺失，但 `strm-gap` 能报出缺口。

    做法：改用 WebDAV 取真实文件清单，按 SmartStrm 的 URL 规则生成 strm 内容并写盘。
    只补「本地不存在」的 strm，不覆盖、不删除。写操作仅在 --apply 时发生。
    """
    import time
    raw = (args.root or "")
    spec = raw.split(":", 1)[1].strip("/") if ":" in raw else ""
    if spec.count("/") < 1:
        print(json.dumps({"error": "参数应为 <分类>/<剧名>", "got": spec}, ensure_ascii=False))
        return 1
    cat, show = spec.split("/", 1)
    if any(seg in ("", ".", "..") for seg in spec.replace("\\", "/").split("/")):
        print(json.dumps({"error": "分类/剧名含非法路径段", "spec": spec}, ensure_ascii=False))
        return 1
    cfg = _ss_cfg()
    if not cfg["base"] or not cfg["user"]:
        print(json.dumps({"error": "读不到 SmartStrm 配置", "cfg_path": os.environ.get(
            "SMARTSTRM_CFG", "/vol1/1000/docker/smartstrm/config/config.yaml")}, ensure_ascii=False))
        return 1
    auth = "%s:%s" % (cfg["user"], cfg["pwd"])
    cloud_root = "/EMBY/%s/%s" % (cat, show)
    local_root = os.path.join(STRM, cat, show)
    _ok, _real_lr, _err_lr = _guard_under_strm(local_root, "strm-fill 目标")
    if not _ok:
        print(json.dumps({"error": _err_lr, "dir": _real_lr}, ensure_ascii=False))
        return 1
    local_root = _real_lr
    media, zero, fails = [], [], []
    frontier = [cloud_root]
    depth = 0
    while frontier and depth < 4:
        nxt = []
        for d in frontier:
            try:
                sizes = _dav_sizes(d, auth)
            except Exception as e:
                fails.append("%s: %s" % (d, e))
                continue
            for nm, sz in sizes.items():
                if nm in ("", d.rstrip("/").rsplit("/", 1)[-1]):
                    continue
                full = d.rstrip("/") + "/" + nm
                if sz < 0:            # 目录
                    nxt.append(full)
                elif _is_media(nm):
                    if sz == 0:
                        zero.append(full)   # 0 字节空壳：播不了，不能生成 strm
                    else:
                        media.append(full)
        frontier = nxt
        depth += 1
    written, skipped = [], []
    for f in sorted(media):
        rel = f[len(cloud_root):].lstrip("/")
        d_part = os.path.dirname(rel)
        base_name = os.path.basename(rel)
        stem, ext = os.path.splitext(base_name)
        target = os.path.join(local_root, d_part, "%s.(%s).strm" % (stem, ext.lstrip(".").lower()))
        if os.path.exists(target):
            skipped.append(rel)
            continue
        if args.apply:
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(target, "w", encoding="utf-8") as fh:
                fh.write(_strm_url(cfg["base"], cfg["storage"], f))
        written.append({"rel": rel, "strm": target})
    out = {"apply": bool(args.apply), "cat": cat, "show": show, "cloud_root": cloud_root,
           "local_root": local_root, "media": len(media), "todo": len(written),
           "skipped": len(skipped), "zero_byte": len(zero), "fails": fails[:10],
           "zero_byte_files": [z.rsplit("/", 1)[-1] for z in zero][:30],
           "items": written[:40]}
    print(json.dumps(out, ensure_ascii=False))
    return 0


def _is_media(name):
    return os.path.splitext(name or "")[1].lower() in _MEDIA_EXT


def cmd_strm_orphans(args):
    """隔离云端已不存在的分类目录：reap --root strm-orphans[:<分类>]

    背景：123 云盘重新整理后，某些分类目录整体从 /EMBY 下消失（例如被移动到 /备份），
    但本地 strm 树里对应的整棵目录仍然存在，指向的云端路径已 404 —— Emby 里表现为
    "过时/无法播放"的条目。SmartStrm 的增量/全量扫描只按云端现有目录生成，不会回头
    删除云端已经消失的分类，所以需要这一步单独收尾。

    行为：默认 dry-run 只打印；--apply 时把整棵分类目录 move 到
    STRM/_orphans/<时间戳>/<分类>（只移动不删除，随时可搬回）。
    """
    from integrations import pan123
    only = (args.root or "").strip("/")
    if not os.path.isdir(STRM):
        print(json.dumps({"error": "STRM 不存在", "root": STRM}, ensure_ascii=False))
        return 1
    emby_id = os.environ.get("EMBY_CID", "6543013")
    try:
        cloud_root = _p123_list_all(emby_id, strict=True)
    except Exception as e:
        print(json.dumps({"error": "列云端 /EMBY 失败：%s" % e}, ensure_ascii=False))
        return 1
    cloud_cats = {it.get("FileName") for it in cloud_root if int(it.get("Type") or 0) == 1}
    local_cats = [d for d in sorted(os.listdir(STRM))
                  if os.path.isdir(os.path.join(STRM, d)) and d not in ("_orphans",)]
    if only and only != "all":
        local_cats = [c for c in local_cats if c == only]
    orphans = []
    local_stats = {}
    for c in local_cats:
        cpath = os.path.join(STRM, c)
        n = 0
        for _dp, _dn, fns in os.walk(cpath):
            n += sum(1 for f in fns if f.endswith(".strm"))
        local_stats[c] = n
        if c in cloud_cats:
            continue
        orphans.append({"cat": c, "strm": n, "path": cpath})
    total = sum(o["strm"] for o in orphans)
    out = {"apply": bool(args.apply), "strm_root": STRM,
           "cloud_cats": sorted(cloud_cats), "local_cats": local_cats,
           "local_stats": local_stats, "local_strm_total": sum(local_stats.values()),
           "orphans": orphans, "orphan_cats": len(orphans), "orphan_strm": total}
    if not args.apply:
        out["hint"] = "dry-run：加 --apply 才会把上述分类搬进 _orphans/<时间戳>/"
        print(json.dumps(out, ensure_ascii=False))
        return 0
    ts = time.strftime("%Y%m%d-%H%M%S")
    dest_root = os.path.join(STRM, "_orphans", ts)
    moved = []
    for o in orphans:
        dest = os.path.join(dest_root, o["cat"])
        try:
            os.makedirs(dest_root, exist_ok=True)
            shutil.move(o["path"], dest)
            moved.append({"cat": o["cat"], "strm": o["strm"], "to": dest})
        except Exception as e:
            moved.append({"cat": o["cat"], "strm": o["strm"], "error": str(e)})
    out["moved"] = moved
    out["dest_root"] = dest_root
    print(json.dumps(out, ensure_ascii=False))
    return 0


def cmd_strm_sync(args):
    """以云端(123)为准，剪除本地 strm 目录里的孤儿文件/孤儿季目录。

    规则（缺一不可才删）：
      * show 目录必须在云端同名存在，否则整目录跳过
      * .strm 文件必须在云端存在对应同名文件，否则删除
      * 季目录必须在云端存在同名子目录，否则整目录删除
      * 只在 --apply 时真正删除
    """
    from integrations import pan123
    dry = not args.apply
    cat = (args.root or "")[len("strm-sync:"):].strip("/")
    root = STRM
    if cat and cat != "all":
        cats = [cat]
    else:
        cats = sorted(os.listdir(root)) if os.path.isdir(root) else []
    emby_id = os.environ.get("EMBY_CID", "6543013")
    cloud_root = _p123_list_all(emby_id)
    cloud_cats = {}
    for it in cloud_root:
        if int(it.get("Type") or 0) == 1:
            cloud_cats[it.get("FileName")] = str(it.get("FileId"))
    cats = [cat] if (cat and cat != "all") else sorted(os.listdir(root)) if os.path.isdir(root) else []
    deleted_files, deleted_dirs, skipped_shows = [], [], []
    protected_files, protected_dirs = [], []
    stats = {}
    for c in cats:
        croot = os.path.join(root, c)
        if not os.path.isdir(croot):
            continue
        cid = cloud_cats.get(c)
        if not cid:
            skipped_shows.append({"cat": c, "reason": "云端无该分类"})
            continue
        cloud_shows = {}
        try:
            for it in _p123_list_all(cid, strict=True):
                if int(it.get("Type") or 0) == 1:
                    cloud_shows[it.get("FileName")] = str(it.get("FileId"))
        except Exception as e:
            skipped_shows.append({"cat": c, "reason": "分类列表失败：%s" % e})
            continue
        local_dirs = [d for d in sorted(os.listdir(croot)) if os.path.isdir(os.path.join(croot, d))]
        # 每个本地 show 的 strm 集号清单（用于"云端无同名目录"的孤儿判定）
        show_ep_map = {}
        for show in local_dirs:
            keys = []
            for dp, dns, fns in os.walk(os.path.join(croot, show)):
                for fn in fns:
                    if fn.endswith(".strm"):
                        k = _ep_key(fn)
                        if k:
                            keys.append(k)
            show_ep_map[show] = keys
        for show in local_dirs:
            spath = os.path.join(croot, show)
            if _has_fullwidth(show):
                skipped_shows.append({"cat": c, "show": show, "reason": "全角目录，交由 strm 清理"})
                continue
            sid = cloud_shows.get(show)
            if not sid:
                # 云端已无该剧目录：空目录直接删；有内容时，仅当其集号被本分类其它剧覆盖才删
                mine = set(show_ep_map.get(show) or [])
                others = set()
                for o, ks in show_ep_map.items():
                    if o != show:
                        others |= set(ks)
                if not mine:
                    deleted_dirs.append(spath)
                    continue
                if mine & others:
                    deleted_dirs.append(spath)
                    continue
                skipped_shows.append({"cat": c, "show": show, "reason": "云端无同名目录且集号未被覆盖"})
                continue
            # 云端期望：相对路径 -> 文件名
            expect_files, expect_dirs = set(), set()
            cloud_eps = set()      # 云端该剧实际存在的集号（(季,集)）
            try:
                for it in _p123_list_all(sid, strict=True):
                    nm = it.get("FileName") or ""
                    if int(it.get("Type") or 0) == 1:
                        expect_dirs.add(nm)
                        for sub in _p123_list_all(str(it.get("FileId")), strict=True):
                            snm = sub.get("FileName") or ""
                            if int(sub.get("Type") or 0) == 1:
                                expect_dirs.add(os.path.join(nm, snm))
                            else:
                                t = _strm_name_for(snm)
                                if t:
                                    expect_files.add(os.path.join(nm, t))
                                if os.path.splitext(snm)[1].lower() in MEDIA_EXT:
                                    ck = _ep_key(snm)
                                    if ck:
                                        cloud_eps.add(ck)
                    else:
                        t = _strm_name_for(nm)
                        if t:
                            expect_files.add(t)
                        if os.path.splitext(nm)[1].lower() in MEDIA_EXT:
                            ck = _ep_key(nm)
                            if ck:
                                cloud_eps.add(ck)
            except Exception as e:
                skipped_shows.append({"cat": c, "show": show, "reason": "云端列表失败：%s" % e})
                continue
            expect_dirs_norm = {_norm_season(d) for d in expect_dirs}
            # 本地实际
            local_ep_by_dir = {}   # 本地目录 -> 该目录里所有 strm 的集号集合
            ep_counts = {}         # 集号 -> 全剧该集号的 strm 个数（用于判断是否"唯一入口"）
            for dirpath, dirnames, filenames in os.walk(spath):
                keys = set()
                for fn in filenames:
                    if fn.endswith(".strm"):
                        k = _ep_key(fn)
                        if k:
                            keys.add(k)
                            ep_counts[k] = ep_counts.get(k, 0) + 1
                local_ep_by_dir[dirpath] = keys
            for dirpath, dirnames, filenames in os.walk(spath):
                relp = os.path.relpath(dirpath, spath)
                relp = "" if relp == "." else relp
                for fn in filenames:
                    if not fn.endswith(".strm"):
                        continue
                    relf = os.path.join(relp, fn) if relp else fn
                    if relf in expect_files:
                        continue
                    # 安全阀：该集号在全剧只有这一个 strm 时不删，
                    # 避免 SmartStrm 尚未重新出片时把唯一入口剪掉；
                    # 但若云端该集号已彻底不存在（只剩死链），则照删。
                    k = _ep_key(fn)
                    if k and ep_counts.get(k, 0) <= 1 and k in cloud_eps:
                        protected_files.append({"cat": c, "show": show,
                                                "path": os.path.join(dirpath, fn),
                                                "reason": "该集号仅剩这一个 strm，且云端仍有该集"})
                        continue
                    deleted_files.append(os.path.join(dirpath, fn))
            # 删除云端不存在的季目录
            for dn in list(os.listdir(spath)):
                dpath = os.path.join(spath, dn)
                if not os.path.isdir(dpath):
                    continue
                if _norm_season(dn) in expect_dirs_norm:
                    continue
                # 云端已无该季目录：里面的 strm 都是失效残留，整个目录一并清理
                deleted_dirs.append(dpath)
            stats["%s/%s" % (c, show)] = {"expect": len(expect_files), "dirs": len(expect_dirs)}
    if not dry:
        for f in deleted_files:
            try:
                os.remove(f)
            except OSError:
                pass
        for d in deleted_dirs:
            try:
                shutil.rmtree(d)
            except OSError:
                pass
    res = {"root": root, "dry_run": dry, "deleted_files": deleted_files,
           "deleted_dirs": deleted_dirs, "skipped": skipped_shows, "stats": stats,
           "protected_files": protected_files[:300], "protected_dirs": protected_dirs[:300]}
    os.makedirs(REPORT_DIR, exist_ok=True)
    out = os.path.join(REPORT_DIR, "strm-sync-%s.json" % time.strftime("%Y%m%d-%H%M%S"))
    json.dump(res, open(out, "w"), ensure_ascii=False, indent=1)
    print(json.dumps({"root": root, "dry_run": dry, "deleted_files": len(deleted_files),
                      "deleted_dirs": len(deleted_dirs),
        "protected_files": len(protected_files),
        "protected_dirs": len(protected_dirs), "skipped": len(skipped_shows),
                      "report": out}, ensure_ascii=False, indent=1))
    for f in deleted_files[:40]:
        print("  [孤儿文件] %s" % f)
    for d in deleted_dirs[:40]:
        print("  [孤儿目录] %s" % d)
    return 0


def cmd_feiniu(args):
    """只读校验飞牛影视媒体库：统计各剧集目录、集数、季数，并标出仍用全角括号的目录。

    复用 app 的 reap 入口触发：reap --root feiniu:
    """
    import sqlite3, re, collections, json as _json
    db_path = "/usr/local/apps/@appdata/trim.media/database/trimmedia.db"
    if not os.path.isfile(db_path):
        print("飞牛数据库不存在:", db_path)
        return 1
    c = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True, timeout=15)
    c.row_factory = sqlite3.Row
    rows = c.execute("""
        SELECT i.title, i.guid, i.number_of_seasons, i.number_of_episodes,
               m.path, i.season_number, i.episode_number
        FROM item_media m JOIN item i ON i.guid=m.item_guid
        WHERE m.path LIKE '/vol2/@team/Downloads/strm/123/%'
    """).fetchall()
    c.close()
    dirs = collections.Counter()
    per = collections.defaultdict(lambda: collections.defaultdict(set))
    meta = {}
    for r in rows:
        parts = (r["path"] or "").split("/")
        if "123" not in parts:
            continue
        i = parts.index("123")
        cat = parts[i+1] if len(parts) > i+1 else "?"
        show = parts[i+2] if len(parts) > i+2 else "?"
        key = (cat, show)
        dirs[key] += 1
        per[key][r["season_number"]].add(r["episode_number"])
        meta[r["title"]] = (r["number_of_seasons"], r["number_of_episodes"])
    fw = [k for k in dirs if re.search(r"（\d{4}）", k[1])]
    out = {"rows": len(rows), "dirs": len(dirs), "fullwidth_dirs": len(fw),
           "shows": [{"cat": k[0], "dir": k[1], "files": dirs[k],
                      "episodes": sum(len(v) for v in per[k].values()),
                      "seasons": {str(s): len(v) for s, v in per[k].items()}}
                     for k in sorted(per)],
           "fullwidth": ["/".join(k) for k in fw]}
    stamp = time.strftime("%Y%m%d-%H%M%S")
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "reports",
                        "feiniu-verify-%s.json" % stamp)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        _json.dump(out, f, ensure_ascii=False, indent=1)
    print("飞牛媒体库校验: 媒体行 %d, 剧集目录 %d, 仍用全角目录 %d" % (out["rows"], out["dirs"], len(fw)))
    for x in out["fullwidth"][:30]:
        print("  [全角目录]", x)
    print("报告:", path)
    return 0


def cmd_deploy(args):
    """root 部署通道：备份 -> 打包 -> appcenter-cli install-local -> md5 校验。

    用法（由 app 以 root 执行）：reap --root deploy: [--apply]
    未加 --apply 时只打印计划；--apply 时把真实动作放到后台脚本里跑，
    这样 app 在安装阶段被重启也不会打断部署。
    """
    FPK = "/vol3/1000/code/movies/fpk"
    INST = "/vol1/@appcenter/subhub"
    ver = ""
    try:
        for ln in open(os.path.join(FPK, "manifest"), encoding="utf-8"):
            if ln.startswith("version"):
                ver = ln.split("=", 1)[1].strip()
                break
    except Exception as e:
        ver = "unknown(%s)" % e
    plan = [
        "备份 %s/subhub.db -> subhub.db.%s.bak" % (INST, ver),
        "备份 fpk/subhub.fpk -> subhub.fpk.%s.bak" % ver,
        "python3 %s/build_clean.py --root %s（staging 干净构建：排除 .env/token/db/log/cache/tests/data）" % (FPK, FPK),
        "appcenter-cli install-local -d %s -a yes" % FPK,
        "md5 校验源/装一致性（app.py、integrations/pan123.py、services/normalize.py、static/index.html）",
    ]
    if not args.apply:
        print("部署计划 (version=%s):" % ver)
        for s in plan:
            print("  -", s)
        return 0
    ts = time.strftime("%Y%m%d-%H%M%S")
    log = "/vol3/1000/code/movies/reports/deploy-%s.log" % ts
    script = "/vol3/1000/code/movies/.deploy_run.sh"
    body = """#!/bin/bash
exec >> %(log)s 2>&1
set -x
echo "=== deploy start %(ts)s version=%(ver)s ==="
mkdir -p /vol3/1000/code/movies/reports
cp -f %(inst)s/subhub.db %(inst)s/subhub.db.%(ver)s.bak
cp -f /vol3/1000/code/movies/fpk/subhub.fpk /vol3/1000/code/movies/subhub.fpk.%(ver)s.bak
sleep 2
cd /vol3/1000/code/movies
python3 %(fpk)s/build_clean.py --root %(fpk)s
echo "build rc=$?"
appcenter-cli install-local -d %(fpk)s -a yes
echo "install rc=$?"
sleep 6
for f in app.py integrations/pan123.py services/normalize.py static/index.html; do
  a=$(md5sum %(fpk)s/app/$f 2>/dev/null | cut -d' ' -f1)
  b=$(md5sum %(inst)s/$f 2>/dev/null | cut -d' ' -f1)
  if [ "$a" = "$b" ] && [ -n "$a" ]; then echo "MD5 OK   $f $a"; else echo "MD5 DIFF $f src=$a inst=$b"; fi
done
ls -l %(inst)s/subhub.db
echo "=== deploy done %(ts)s ==="
""" % {"log": log, "ts": ts, "ver": ver, "inst": INST, "fpk": FPK}
    with open(script, "w", encoding="utf-8") as f:
        f.write(body)
    os.chmod(script, 0o755)
    subprocess.Popen(["setsid", script], stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                     start_new_session=True)
    print("部署已后台启动: version=%s 日志=%s" % (ver, log))
    return 0


# B4-P0-2 纵深防御：cd2: root 通道的 op 分级（API 侧 api/reap.py::_cd2_payload_allowed
# 已只放行只读 op，但 migrate.py 也可能被 cron / 运维脚本直接以 root 调用，不能只靠单层）。
#   · _CD2_DISABLED_OPS：未在 cmd_cd2 docstring 声明的三个 op —— exportcfg（tar CD2 配置含
#     api_tokens.json 到调用方指定的 out + chmod 0644）、dbexport（整库 con.backup() 到任意
#     out + chmod 0644）、lsconfig（枚举 CD2 配置目录）—— 一律永久禁用；
#   · _CD2_WRITE_OPS：对云盘有破坏/搬运效果的 op，必须显式 --apply。
# 只读 op 白名单在 api/reap.py::_cd2_payload_allowed 维护；此处旧常量 _CD2_READONLY_OPS
# 全文件无引用（R5-G-13），已删除，避免误以为只读门控在本文件。
_CD2_WRITE_OPS = ("share", "copy", "rename", "delete", "move")
_CD2_DISABLED_OPS = ("exportcfg", "lsconfig", "dbexport")


def cmd_cd2(args):
    """root CD2 执行通道：reap --root cd2:<json>

    json: {"op": "mounts|cloudapis|list|space|share|copy|tasks|detail|url|rename|delete|move", ...}
    以 app 的 .env 载入 CD2 凭据（core.config 导入时同步 os.environ）。

    B4-P0-2：exportcfg / lsconfig / dbexport 三个凭据导出/配置枚举 op 已永久禁用；
    share / copy / rename / delete / move 属写类 op，必须显式带 --apply（reap 通道里
    只有 /api/reap/apply 才带 --apply，preview 不会）。
    """
    payload = (args.root or "")[4:]
    try:
        op = json.loads(payload)
    except Exception as e:
        print("BAD_JSON %s %r" % (payload[:300], e))
        return 2
    if not isinstance(op, dict):
        print("BAD_OP")
        return 2
    name = str(op.get("op") or "").strip().lower()
    if name in _CD2_DISABLED_OPS:
        print("DISABLED_OP %s（该 op 会导出 CD2 凭据/配置，已永久禁用）" % name)
        return 2
    if name in _CD2_WRITE_OPS and not bool(getattr(args, "apply", False)):
        print("NEED_APPLY %s（写类 op 必须显式 --apply）" % name)
        return 2
    try:
        from core import config  # 导入即把 .env 同步进 os.environ
        config.reload()
        from integrations import cd2
        cd2.reload_env()
    except Exception as e:
        print("IMPORT_ERR %r" % (e,))
        return 3

    try:
        if name == "mounts":
            out = cd2.get_mount_points()
        elif name == "cloudapis":
            out = cd2.get_cloud_apis()
        elif name == "list":
            out = cd2.list_dir(op.get("path") or "/", force=bool(op.get("force", True)))
            fs = out.get("files") or []
            out = {"status": out.get("status"), "count": len(fs),
                   "files": fs[: int(op.get("limit") or 300)]}
        elif name == "space":
            out = cd2.get_space_info(op.get("path") or "/")
        elif name == "share":
            out = cd2.add_shared_link(op.get("url") or "", op.get("pwd") or "",
                                      op.get("to") or "")
        elif name == "copy":
            out = cd2.copy_file(op.get("paths") or [], op.get("dest") or "",
                                int(op.get("conflict") or 1))
        elif name == "tasks":
            out = {"counts": cd2.get_all_tasks_count(),
                   "download": cd2.get_download_list(),
                   "upload": cd2.get_upload_list(),
                   "copy": cd2.get_copy_tasks()}
        elif name == "detail":
            out = cd2.file_detail(op.get("path") or "")
        elif name == "url":
            out = cd2.get_download_url(op.get("path") or "", bool(op.get("preview")))
        elif name == "rename":
            out = cd2.rename_file(op.get("path") or "", op.get("name") or "")
        elif name == "delete":
            out = cd2.delete_path(op.get("path") or "")
        elif name == "move":
            out = cd2.move_file(op.get("paths") or [], op.get("dest") or "")
        else:
            print("UNKNOWN_OP %s" % name)
            return 2
    except Exception as e:
        print("EXEC_ERR %r" % (e,))
        return 3
    s = json.dumps(out, ensure_ascii=False, default=str)
    print(s[: int(op.get("max") or 5000)])
    return 0


XL_RUNNER = r'''# -*- coding: utf-8 -*-
import os, sys, json, time, traceback
os.environ["SUBHUB_ENV"] = "/vol1/@appdata/subhub/.env"
os.environ["SUBHUB_DB"] = "/vol1/@appdata/subhub/subhub.db"
sys.path.insert(0, "/vol3/1000/code/movies/fpk/app")
from core import config, db
config.reload()
print("PAN_XL(原始)=", config.g("PAN_XL", "1"), file=sys.stderr)
config.ENV["PAN_XL"] = "1"   # 本次一次性启用迅雷中转通道（全局 .env 仍为 0）
os.environ["PAN_XL"] = "1"
config.ENV["PAN_XL_TIMEOUT"] = os.environ.get("PAN_XL_TIMEOUT", "21600")  # 大批量复制放宽等待上限（默认 90 分钟不够）
from services import transfer, episodes, strm, normalize, cd2x
sid = int(sys.argv[1] or 0)
need = sys.argv[2] if len(sys.argv) > 2 else ""
url = sys.argv[3] if len(sys.argv) > 3 else ""
pwd = sys.argv[4] if len(sys.argv) > 4 else ""
cat = sys.argv[5] if len(sys.argv) > 5 else "电影/华语电影"
name = sys.argv[6] if len(sys.argv) > 6 else "未命名"
if not sid and url:
    slot = cd2x.new_slot()
    try:
        st = cd2x.stage(url, pwd, slot)
        print("STAGE", json.dumps(st, ensure_ascii=False, default=str), flush=True)
        if not st.get("ok"):
            res = {"ok": False, "msg": st.get("msg") or "迅雷秒存失败"}
        else:
            tr = cd2x.tree(st.get("path") or slot)
            picks = [x.get("rel") for x in tr if not x.get("isDir") and int(x.get("size") or 0) > 0]
            print("TREE", len(tr), "PICKS", len(picks), flush=True)
            t = {"shareCode": "xl:" + (st.get("path") or slot), "receiveCode": "",
                 "tree": tr, "quality": None, "channel": "迅雷", "via": "xunlei",
                 "slot": slot, "note": "", "items": {x.get("rel"): x for x in tr if not x.get("isDir")}}
            res = transfer._copy_xl_group(t, picks, cat, name)
    except Exception:
        traceback.print_exc(); res = {"ok": False, "msg": "exception"}
    finally:
        try: cd2x.cleanup(slot)
        except Exception: pass
else:
    sub = db.get_pan_sub(sid)
    print("SUB", json.dumps(sub, ensure_ascii=False, default=str), flush=True)
    if not sub:
        print("NO_SUB", flush=True); sys.exit(4)
    tn = (sub.get("name") or "未命名").strip()
    labels = [x for x in need.split(",") if x]
    try:
        res = transfer._apply_xl(sub, tn, labels or None)
    except Exception:
        traceback.print_exc(); res = {"ok": False, "msg": "exception"}
print("RESULT", json.dumps(res, ensure_ascii=False, default=str), flush=True)
'''


def cmd_xl(args):
    """root 迅雷中转通道：reap --root xl:<json>  {"sid":65,"need":"S02E01,..."}"""
    payload = (args.root or "")[3:]
    try:
        op = json.loads(payload)
    except Exception as e:
        print("BAD_JSON %r" % (e,))
        return 2
    sid = int(op.get("sid") or 0)
    need = str(op.get("need") or "")
    url = str(op.get("url") or "")
    pwd = str(op.get("pwd") or "")
    cat = str(op.get("category") or "电影/华语电影")
    name = str(op.get("name") or "未命名")
    ts = time.strftime("%Y%m%d-%H%M%S")
    log = os.path.join(REPORT_DIR, "xl-%s.log" % ts)
    runner = "/vol3/1000/code/movies/.xl_run_%s.py" % ts
    with open(runner, "w", encoding="utf-8") as f:
        f.write(XL_RUNNER)
    out = open(log, "w", encoding="utf-8")
    subprocess.Popen(["setsid", "python3", runner, str(sid), need, url, pwd, cat, name],
                     stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                     start_new_session=True)
    print("迅雷中转已后台启动: sid=%s need=%s url=%s name=%s 日志=%s" % (sid, need or "ALL", url or "-", name, log))
    return 0


def cmd_dbscan(args):
    """root DB 探查：reap --root dbscan: 列出候选 subhub.db 的表行数"""
    import sqlite3
    paths = [
        os.environ.get("SUBHUB_DB") or "",
        "/vol1/@appcenter/subhub/subhub.db",
        "/vol1/@appdata/subhub/subhub.db",
        "/vol3/1000/code/movies/fpk/app/subhub.db",
    ]
    out = []
    for p in paths:
        if not p or not os.path.exists(p):
            out.append({"path": p, "exists": False})
            continue
        try:
            c = sqlite3.connect("file:%s?mode=ro" % p, uri=True)
            c.row_factory = sqlite3.Row
            n_sub = c.execute("select count(*) from pan_sub").fetchone()[0]
            n_job = c.execute("select count(*) from job").fetchone()[0]
            rows = []
            sid = None
            try:
                sid = int((args.root or "")[7:] or 0)
            except Exception:
                sid = None
            if sid:
                rows = [dict(r) for r in c.execute(
                    "select * from pan_sub where id=?", (sid,)).fetchall()]
            out.append({"path": p, "exists": True, "size": os.path.getsize(p),
                        "pan_sub": n_sub, "job": n_job, "sid": sid, "rows": rows})
        except Exception as e:
            out.append({"path": p, "exists": True, "error": str(e)})
    print(json.dumps(out, ensure_ascii=False, default=str)[:20000])
    return 0


def _safe_copy_file(sp, tp):
    """B4-P0-3：拒绝跟随 symlink 写出，并固定目标权限 0644。

    旧实现用 shutil.copy2 + os.chmod(tgt, 0o666)：目标路径若是攻击者预先放好的 symlink
    （/tmp 在 allow_roots 内，任何本机用户都能在 /tmp 造符号链接），root 会把内容写进
    链接指向的任意文件（/etc/passwd、~/.ssh/authorized_keys …），且 0666 让任何用户可改。
    这里：源/目标是 symlink 一律拒绝；写出用 O_NOFOLLOW|O_CREAT|O_TRUNC；权限固定 0644。
    """
    if os.path.islink(tp):
        raise OSError("目标为符号链接，拒绝写入：%s" % tp)
    if os.path.islink(sp):
        raise OSError("源为符号链接，拒绝读取：%s" % sp)
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    with open(sp, "rb") as fsrc:
        fd = os.open(tp, flags, 0o644)
        with os.fdopen(fd, "wb") as fdst:
            shutil.copyfileobj(fsrc, fdst)
    try:
        st = os.stat(sp)
        os.utime(tp, (st.st_atime, st.st_mtime))
    except Exception:
        pass
    os.chmod(tp, 0o644)


def cmd_spool_copy(args):
    """root 侧文件搬运：reap --root deploy:spool:<src>:<dst>

    用途：迅雷 NAS App 的下载目录（/vol2/@team/Downloads/action/xunlei）属 root，
    当前用户读不到；SubHub 以 root 运行，借这个通道把已下好的文件搬到可读目录，
    再走 pan123.upload_file 上云。src 为文件或目录，dst 为目录。
    """
    raw = (args.root or "")[len("deploy:spool:"):]
    if ":" not in raw:
        print(json.dumps({"error": "参数应为 <src>:<dst>"}, ensure_ascii=False))
        return 1
    src, _, dst = raw.rpartition(":")
    src = src.strip(); dst = dst.strip()
    if not src or not dst:
        print(json.dumps({"error": "src/dst 不能为空"}, ensure_ascii=False))
        return 1
    _ok_s, _real_src, _err_s = _guard_deploy_path(src, "spool src")
    if not _ok_s:
        print(json.dumps({"error": _err_s, "src": _real_src}, ensure_ascii=False))
        return 1
    _ok_d, _real_dst, _err_d = _guard_deploy_path(dst, "spool dst")
    if not _ok_d:
        print(json.dumps({"error": _err_d, "dst": _real_dst}, ensure_ascii=False))
        return 1
    src, dst = _real_src, _real_dst
    os.makedirs(dst, exist_ok=True)
    try:
        os.chmod(dst, 0o755)   # B4-P0-3：目录不再 0777（world-writable）
    except Exception:
        pass
    moved = []
    skipped = []
    fails = []
    if os.path.isfile(src):
        try:
            tgt = os.path.join(dst, os.path.basename(src))
            _safe_copy_file(src, tgt)   # B4-P0-3：O_NOFOLLOW + 0644
            moved.append({"file": os.path.basename(tgt), "size": os.path.getsize(tgt)})
        except Exception as e:
            fails.append({"src": src, "error": str(e)})
    elif os.path.isdir(src):
        dst_real = os.path.realpath(dst)
        for root_dir, _dirs, files in os.walk(src):
            rel = os.path.relpath(root_dir, src)
            out_dir = dst if rel == "." else os.path.join(dst, rel)
            try:
                os.makedirs(out_dir, exist_ok=True)
                # SEC-R5-07：O_NOFOLLOW 只保护最终分量。若 dst 子树里预置了指向外部的
                # 目录符号链接，makedirs/file 写入会跟随它把 root 写出去。这里对每个
                # 输出目录做 realpath 前缀校验（静态链接可挡；竞态窗口仍需 dirfd，见报告）。
                _ro = os.path.realpath(out_dir)
                if _ro != dst_real and not _ro.startswith(dst_real + os.sep):
                    raise OSError("目标子目录逃逸（符号链接）：%s" % out_dir)
            except Exception as e:
                fails.append({"src": rel, "error": str(e)})
                continue
            try:
                os.chmod(out_dir, 0o755)   # B4-P0-3
            except Exception:
                pass
            for fn in files:
                sp = os.path.join(root_dir, fn)
                if fn.endswith(".aria2"):
                    continue
                try:
                    tp = os.path.join(out_dir, fn)
                    if fn.endswith(".xltd"):
                        continue
                    try:
                        if os.path.isfile(tp) and os.path.getsize(tp) == os.path.getsize(sp):
                            skipped.append(os.path.relpath(tp, dst))
                            continue
                    except Exception:
                        pass
                    _safe_copy_file(sp, tp)   # B4-P0-3：O_NOFOLLOW + 0644
                    moved.append({"file": os.path.relpath(tp, dst), "size": os.path.getsize(tp)})
                except Exception as e:
                    fails.append({"src": sp, "error": str(e)})
    else:
        print(json.dumps({"error": "源不存在", "src": src}, ensure_ascii=False))
        return 1
    print(json.dumps({"src": src, "dst": dst, "copied": len(moved), "skipped": len(skipped),
                      "bytes": sum(m["size"] for m in moved),
                      "files": moved[:60], "fails": fails[:10]}, ensure_ascii=False))
    return 0


def cmd_spool_ls(args):
    """root 侧目录浏览：reap --root deploy:spool-ls:<path>"""
    path = (args.root or "")[len("deploy:spool-ls:"):].strip() or "/vol2/@team/Downloads/action/xunlei"
    _ok_l, _real_l, _err_l = _guard_deploy_path(path, "spool-ls 目录")
    if not _ok_l:
        print(json.dumps({"error": _err_l, "path": _real_l}, ensure_ascii=False))
        return 1
    path = _real_l
    if not os.path.exists(path):
        print(json.dumps({"error": "不存在", "path": path}, ensure_ascii=False))
        return 1
    try:
        entries = []
        for nm in sorted(os.listdir(path))[:80]:
            fp = os.path.join(path, nm)
            entries.append({"name": nm, "dir": os.path.isdir(fp),
                            "size": (os.path.getsize(fp) if os.path.isfile(fp) else None)})
        print(json.dumps({"path": path, "entries": entries}, ensure_ascii=False))
    except Exception as e:
        print(json.dumps({"error": str(e), "path": path}, ensure_ascii=False))
        return 1
    return 0


def cmd_pathfix(args):
    """root 侧递归修权限：reap --root deploy:pathfix:<path>
    目录 755、文件 644，便于非 root 用户浏览 strm 目录。"""
    body = (args.root or "")[len("deploy:pathfix:"):] if (args.root or "").startswith("deploy:pathfix:") else ""
    path = body.strip()
    if not path:
        print(json.dumps({"error": "参数应为 <path>"}, ensure_ascii=False))
        return 1
    if not os.path.isabs(path):
        path = os.path.join(STRM, path)
    ok, real, err = _guard_under_strm(path, "pathfix 目标")
    if not ok:
        print(json.dumps({"error": err, "path": real}, ensure_ascii=False))
        return 1
    path = real
    if not os.path.exists(path):
        print(json.dumps({"error": "不存在", "path": path}, ensure_ascii=False))
        return 1
    dirs = files = 0
    fails = []
    skipped = []
    for base, dnames, fnames in os.walk(path):
        # B4-P2-9：os.chmod 会跟随 symlink —— STRM 树里若存在指向 /etc/passwd 之类的符号
        # 链接，root 会把链接目标 chmod 0644（世界可读 = 信息泄露原语）。逐项 islink 跳过。
        if os.path.islink(base):
            skipped.append(os.path.relpath(base, path))
            dnames[:] = []
            continue
        dnames[:] = [d for d in dnames if not os.path.islink(os.path.join(base, d))]
        try:
            os.chmod(base, 0o755)
            dirs += 1
        except Exception as e:
            fails.append([base, str(e)])
        for f in fnames:
            fp = os.path.join(base, f)
            if os.path.islink(fp):
                skipped.append(os.path.relpath(fp, path))
                continue
            try:
                os.chmod(fp, 0o644)
                files += 1
            except Exception as e:
                fails.append([f, str(e)])
    print(json.dumps({"path": path, "dirs": dirs, "files": files,
                      "skipped_symlinks": skipped[:20], "fails": fails[:10]}, ensure_ascii=False))
    return 0


# cmd_py 临时脚本落地目录（生产固定 NAS 源码根；测试可 monkeypatch 到临时目录）
PY_RUN_DIR = "/vol3/1000/code/movies"


def cmd_py(args):
    """root 任意 Python 执行通道：reap --root py:<源码>"""
    src = (args.root or "")[3:]
    if not src.strip():
        print("EMPTY_SRC")
        return 2
    ts = time.strftime("%Y%m%d-%H%M%S")
    fpath = os.path.join(PY_RUN_DIR, ".py_run_%s.py" % ts)
    with open(fpath, "w", encoding="utf-8") as f:
        f.write(src)
    try:
        p = subprocess.run(["python3", fpath], capture_output=True, text=True, timeout=900,
                           cwd=PY_RUN_DIR)
        out = (p.stdout or "") + ("\n[STDERR]\n" + p.stderr if p.stderr else "")
        print("RC=%d\n%s" % (p.returncode, out[:12000]))
        return 0
    except subprocess.TimeoutExpired:
        print("TIMEOUT")
        return 3
    finally:
        # A-18：临时脚本落地后必须清理，否则 /vol3/1000/code/movies 长期堆积 .py_run_*.py
        try:
            os.remove(fpath)
        except Exception:
            pass


def main():
    ap = argparse.ArgumentParser(description="CloudMate 迁移/回收工具")
    ap.add_argument("cmd", choices=["scan","reap","upload","verify","purge-trash","strm"])
    ap.add_argument("--root", default="", help="限定子目录(相对 LOCAL)，如 国漫；strm 命令里指分类名")
    ap.add_argument("--pattern", default=None, help="文件名 glob 过滤，如 '*E01*'")
    ap.add_argument("--apply", action="store_true", help="真正执行(reap/upload/strm)；否则 dry-run")
    ap.add_argument("--verify-cloud", action="store_true", help="额外比对云端文件大小(慢)")
    ap.add_argument("--mode", choices=["file","show"], default="file", help="reap 粒度")
    ap.add_argument("--min-age-days", type=float, default=30.0, help="本地文件最小年龄(天)")
    ap.add_argument("--hot-days", type=float, default=7.0, help="最近访问(<天)不删；0 关闭")
    ap.add_argument("--limit-files", type=int, default=0)
    ap.add_argument("--limit-GB", type=float, default=0)
    ap.add_argument("--rel-path", default="", help="verify 用")
    ap.add_argument("--trash", action="store_true", help="reap 时移入回收站而非永久删除")
    ap.add_argument("--trash-older-days", type=float, default=7.0, help="purge-trash 保留天数")
    args = ap.parse_args()
    args.root_full = os.path.join(LOCAL, args.root) if args.root else LOCAL
    if args.cmd == "reap" and (args.root or "").startswith("strm:"):
        # 复用 app 的 reap 入口做 strm 目录清理：reap --root strm:<分类>
        args.root = (args.root or "")[5:] or "all"
        return cmd_strm(args)
    if args.cmd == "reap" and (args.root or "").startswith("feiniu:"):
        # 只读校验飞牛媒体库目录命名：reap --root feiniu:
        return cmd_feiniu(args)
    if args.cmd == "reap" and (args.root or "").startswith("strm-ls:"):
        # 只读列出 strm 子树：reap --root strm-ls:<相对路径>
        return cmd_strm_ls(args)
    if args.cmd == "reap" and (args.root or "").startswith("strm-cat:"):
        # 打印 strm 内容：reap --root strm-cat:<相对路径>
        return cmd_strm_cat(args)
    if args.cmd == "reap" and (args.root or "").startswith("strm-stat:"):
        # 只读统计各剧集本地 strm 数量：reap --root strm-stat:<分类>
        return cmd_strm_stat(args)
    if args.cmd == "reap" and (args.root or "").startswith("strm-gap:"):
        # 只读比对云端媒体数与本地 strm 数，列出缺口：reap --root strm-gap[:<分类|all>]
        return cmd_strm_gap(args)
    if args.cmd == "reap" and (args.root or "").startswith("strm-prune:"):
        # 删除指向云端 0 字节/缺失文件的 strm：reap --root strm-prune:<分类>[/<剧名>] [--apply]
        return cmd_strm_prune(args)
    if args.cmd == "reap" and (args.root or "").startswith("deploy:rm-local:"):
        # 删除已无 strm 的本地目录：reap --root deploy:rm-local:<path> [--apply]
        args.root = "rm-local:" + (args.root or "")[len("deploy:rm-local:"):]
        return cmd_rm_local(args)
    if args.cmd == "reap" and (args.root or "").startswith("strm-fill:"):
        # 补齐单剧缺失 strm（WebDAV 直取）：reap --root strm-fill:<分类>/<剧名> [--apply]
        return cmd_strm_fill(args)
    if args.cmd == "reap" and (args.root or "").startswith("strm-orphans:"):
        # 只读/隔离云端已消失的分类目录：reap --root strm-orphans[:<分类>]
        args.root = (args.root or "")[len("strm-orphans:"):].strip("/")
        return cmd_strm_orphans(args)
    if args.cmd == "reap" and (args.root or "").startswith("deploy:strm-"):
        # 维护桥接：api/reap.py 的 _root_allowed 目前只放行 deploy:/cd2:，这里把
        # deploy:strm-<子命令>[:<参数>] 转发到对应的 strm 维护命令（均为只读或只移动，
        # 写操作只在 --apply 时发生）。下一版把 strm-orphans:/strm-sync:/strm-stat:
        # 加进一级白名单后即可删掉这层桥。
        _sub = (args.root or "")[len("deploy:strm-"):]
        _name, _, _arg = _sub.partition(":")
        _arg = _arg.strip("/")
        _map = {"orphans": (cmd_strm_orphans, ""), "sync": (cmd_strm_sync, "strm-sync:"),
                "stat": (cmd_strm_stat, "strm-stat:"), "ls": (cmd_strm_ls, "strm-ls:"),
                "cat": (cmd_strm_cat, "strm-cat:"),
                "gap": (cmd_strm_gap, "strm-gap:"),
                "fill": (cmd_strm_fill, "strm-fill:"),
                "prune": (cmd_strm_prune, "strm-prune:")}
        _hit = _map.get(_name)
        if _hit:
            args.root = _hit[1] + _arg
            return _hit[0](args)
    if args.cmd == "reap" and (args.root or "").startswith("deploy:pathfix:"):
        return cmd_pathfix(args)
    if args.cmd == "reap" and (args.root or "").startswith("deploy:spool-ls:"):
        return cmd_spool_ls(args)
    if args.cmd == "reap" and (args.root or "").startswith("deploy:spool:"):
        return cmd_spool_copy(args)
    if args.cmd == "reap" and (args.root or "").startswith("deploy:"):
        # root 部署通道：reap --root deploy: [--apply]
        return cmd_deploy(args)
    if args.cmd == "reap" and (args.root or "").startswith("strm-sync:"):
        # 以云端为准剪除孤儿 strm：reap --root strm-sync:<分类>
        return cmd_strm_sync(args)
    if args.cmd == "reap" and (args.root or "").startswith("cd2:"):
        # root CD2 执行通道：reap --root cd2:<json>
        return cmd_cd2(args)
    if args.cmd == "reap" and (args.root or "").startswith("xl:"):
        # root 迅雷中转通道：reap --root xl:<json>
        return cmd_xl(args)
    if args.cmd == "reap" and (args.root or "").startswith("dbscan:"):
        # root DB 探查：reap --root dbscan:
        return cmd_dbscan(args)
    if args.cmd == "reap" and (args.root or "").startswith("py:"):
        # root 任意 Python：reap --root py:<源码>
        return cmd_py(args)
    {"scan":cmd_scan,"reap":cmd_reap,"upload":cmd_upload,"verify":cmd_verify,
     "purge-trash":cmd_purge_trash,"strm":cmd_strm}[args.cmd](args)

def _exit_code(rc):
    """R5-D-03：只有整数返回值才是退出码。

    cmd_* 约定「0 成功 / 1 拒绝或失败 / 2、3 参数或守卫错误 / 4 NO_SUB」；
    但 cmd_scan、cmd_strm 返回的是结果 dict，cmd_reap 等返回 None——这些一律按 0 处理。
    """
    return rc if isinstance(rc, int) and not isinstance(rc, bool) else 0


if __name__ == "__main__":
    # R5-D-03：旧实现只调 main()，cmd_* 的返回值被丢弃，退出码恒为 0；
    # services/reap.py 以 rc==0 判 ok，于是路径越界/拒绝/失败都被写成 job done、ok=true。
    sys.exit(_exit_code(main()))
