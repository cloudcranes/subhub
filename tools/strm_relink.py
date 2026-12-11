#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""strm_relink.py
把媒体库 .strm 里的 SmartStrm(302 链) 改写为 123 云的「最终 CDN 直链(无跳转)」。

背景/原理:
  原 strm 内容 = http://<nas>:8024/smartstrm/123/EMBY/<path>?sign=...
  播放时: smartstrm 302 -> 123 webdav(带签名) 302 -> 123 CDN(cjjd19.com)。
  实测 ffmpeg 在任何 3xx 跳转都会丢 Range，导致 MKV 读不到尾部的 cues 直接
  "File ended prematurely" 失败；mp4 仅能勉强顺序播放、不能拖动。
  若 strm 直接写「最终 CDN 直链」，客户端直连 CDN，Range 原生 206，MKV 可拖动，
  且客户端不经过 NAS，零家宽上行占用。
  最终直链带签名参数 t=<unix过期秒>，实测 TTL ≈ 168 小时(7天)，需定期重签。

解析方法(实测在所有库稳定命中 cjjd19):
  1) curl -w %{redirect_url} <strm_url>            -> 123 webdav 签名 URL(含 user:pass@)
  2) curl -D- -o /dev/null <webdav_url> | 取最后一个 Location 头 -> 最终 CDN 直链

用法:
  python3 strm_relink.py scan   --dir <媒体库根目录>
  python3 strm_relink.py relink --dir <媒体库根目录> [--apply] [--limit N]
                                [--threads N] [--report reports/relink-<ts>.jsonl]
  默认 dry-run(只解析不写)。加 --apply 才改写，并把原内容备份为 <file>.orig。
"""
import argparse
import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

WEBDAV_HOST = "webdav.123pan.cn"
CDN_MARKERS = ("cjjd19.com", "vip-download", "123295.com")


def _curl(args, timeout=35):
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise RuntimeError("curl timeout")


def resolve_cdn(strm_url, timeout=35):
    """返回最终 CDN 直链。"""
    r = _curl(["curl", "-s", "-o", "/dev/null", "-m", str(max(5, timeout - 5)),
               "-w", "%{redirect_url}", strm_url], timeout)
    webdav = (r.stdout or "").strip()
    if not webdav.startswith("http"):
        raise RuntimeError("smartstrm 未返回 302 (可能已是直链或原始链接失效)")
    if WEBDAV_HOST not in webdav:
        # 有些情况一次就跳到 CDN
        if any(m in webdav for m in CDN_MARKERS):
            return webdav
    r2 = _curl(["curl", "-s", "-D", "-", "-o", "/dev/null", "-m",
                str(max(5, timeout - 5)), webdav], timeout)
    locs = []
    for ln in r2.stdout.splitlines():
        if ln.lower().startswith("location:"):
            locs.append(ln.split(":", 1)[1].strip())
    if not locs:
        raise RuntimeError("webdav 未返回 Location 头")
    cdn = locs[-1]
    if not cdn.startswith("http") or WEBDAV_HOST in cdn:
        raise RuntimeError("解析未落到 CDN: " + cdn[:100])
    return cdn


def parse_expiry(cdn_url):
    """从 CDN 直链取 t=<unix> 过期时间，返回 (iso, hours_left) 或 (None, None)。"""
    try:
        from urllib.parse import urlparse, parse_qs
        q = parse_qs(urlparse(cdn_url).query)
        t = q.get("t", [None])[0]
        if t and t.isdigit():
            iv = int(t)
            return (time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(iv)),
                    round((iv - time.time()) / 3600.0, 1))
    except Exception:
        pass
    return (None, None)


def is_direct(url):
    return url.startswith("http") and any(m in url for m in CDN_MARKERS)


def iter_strm(root):
    for dp, _, fns in os.walk(root):
        for fn in fns:
            if fn.lower().endswith(".strm"):
                yield os.path.join(dp, fn)


def relink_one(path, apply=False):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            old = f.read().strip()
    except Exception as e:
        return {"status": "read_error", "path": path, "error": str(e)}
    if not old:
        return {"status": "empty", "path": path}
    if is_direct(old):
        return {"status": "already_direct", "path": path}
    try:
        new = resolve_cdn(old)
    except Exception as e:
        return {"status": "error", "path": path, "error": str(e), "old": old[:120]}
    status = "rewritten" if new != old else "same"
    exp_iso, exp_h = parse_expiry(new)
    rec = {"status": status, "path": path, "expiry": exp_iso,
           "hours_left": exp_h, "cdn_host": new.split("/")[2] if "//" in new else ""}
    if apply and new != old:
        try:
            with open(path + ".orig", "w", encoding="utf-8") as f:
                f.write(old + "\n")
            with open(path, "w", encoding="utf-8") as f:
                f.write(new + "\n")
            rec["applied"] = True
        except Exception as e:
            rec["status"] = "write_error"
            rec["error"] = str(e)
    return rec


def cmd_scan(args):
    files = list(iter_strm(args.dir))
    direct = broken = 0
    for p in files[: args.limit or None]:
        try:
            with open(p, encoding="utf-8", errors="replace") as f:
                u = f.read().strip()
            if is_direct(u):
                direct += 1
        except Exception:
            broken += 1
    print(json.dumps({"dir": args.dir, "strm_total": len(files),
                      "already_direct": direct, "unreadable": broken,
                      "scanned": min(len(files), args.limit or len(files))},
                     ensure_ascii=False, indent=2))


def cmd_relink(args):
    files = list(iter_strm(args.dir))
    if args.limit:
        files = files[: args.limit]
    mode = "APPLY" if args.apply else "DRY-RUN"
    print(f"[{mode}] dir={args.dir} files={len(files)} threads={args.threads}", flush=True)
    report = open(args.report, "a", encoding="utf-8") if args.report else None
    stats = {}
    t0 = time.time()
    done = 0
    with ThreadPoolExecutor(max_workers=args.threads) as ex:
        futs = {ex.submit(relink_one, p, args.apply): p for p in files}
        for fu in as_completed(futs):
            rec = fu.result()
            stats[rec["status"]] = stats.get(rec["status"], 0) + 1
            done += 1
            if report:
                report.write(json.dumps(rec, ensure_ascii=False) + "\n")
            if done % 200 == 0 or done == len(files):
                print(f"  progress {done}/{len(files)} {stats}", flush=True)
    if report:
        report.close()
    dt = round(time.time() - t0, 1)
    print(json.dumps({"mode": mode, "total": len(files), "stats": stats,
                      "elapsed_s": dt}, ensure_ascii=False, indent=2))


def main():
    ap = argparse.ArgumentParser(description="strm -> 123 CDN 直链改写器")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("scan", "relink"):
        p = sub.add_parser(name)
        p.add_argument("--dir", required=True)
        p.add_argument("--limit", type=int, default=0)
        p.add_argument("--threads", type=int, default=8)
        p.add_argument("--apply", action="store_true")
        p.add_argument("--report", default="")
    args = ap.parse_args()
    if args.cmd == "scan":
        cmd_scan(args)
    else:
        cmd_relink(args)


if __name__ == "__main__":
    main()
