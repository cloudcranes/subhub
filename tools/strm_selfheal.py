#!/usr/bin/env python3
"""strm 每日自愈：SmartStrm 全量同步之后，比对云端媒体数与本地 strm，只补不删。

流程：
  1) POST /api/reap/preview {"root":"deploy:strm-gap:all"}  → 得到 job
  2) 轮询 /api/reap/result 拿 lines[]（每行一个 JSON），解析 items 里 gap>0 的剧
  3) 对每部剧 POST /api/reap/apply {"confirm":true,"root":"deploy:strm-fill:<分类>/<剧>"}
  4) 结果写 reports/strm-selfheal-YYYYMMDD.json，并向 logs/strm-selfheal.log 追加一行摘要

只补不删：本脚本不会删除任何 strm 或云端文件。
"""
import json
import os
import sys
import time
import urllib.request

BASE = os.environ.get("SUBHUB_BASE", "http://127.0.0.1:8788")
TOKEN_FILE = "/vol1/@appcenter/subhub/access_token.txt"
REPORT_DIR = "/vol3/1000/code/movies/reports"
LOG_FILE = "/vol3/1000/code/movies/logs/strm-selfheal.log"
TIMEOUT = int(os.environ.get("SELFHEAL_TIMEOUT", "3600"))


def token():
    with open(TOKEN_FILE, "r", encoding="utf-8") as f:
        return f.read().strip()


def post(path, body, tok):
    req = urllib.request.Request(
        BASE + path,
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "X-SubHub-Token": tok},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read().decode())


def get(path, tok):
    req = urllib.request.Request(BASE + path, headers={"X-SubHub-Token": tok})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read().decode())


def run_job(root, tok, apply=False, poll=15):
    body = {"root": root}
    if apply:
        body["confirm"] = True
    resp = post("/api/reap/apply" if apply else "/api/reap/preview", body, tok)
    job = resp.get("job")
    if not job:
        return {"error": "no job", "resp": resp}
    deadline = time.time() + TIMEOUT
    while time.time() < deadline:
        time.sleep(poll)
        res = get("/api/reap/result?job=%s&limit=500" % job, tok)
        total = res.get("total") or 0
        if total and len(res.get("lines") or []) >= total:
            return {"job": job, "lines": res["lines"], "error": res.get("error")}
    return {"job": job, "error": "timeout"}


def parse_lines(lines):
    out = []
    for ln in lines or []:
        try:
            out.append(json.loads(ln))
        except Exception:
            out.append({"_raw": ln})
    return out


def main():
    tok = token()
    if len(sys.argv) > 2 and sys.argv[1] == "--selftest":
        r = run_job("deploy:strm-fill:" + sys.argv[2], tok, apply=True, poll=5)
        d = next((x for x in parse_lines(r.get("lines")) if isinstance(x, dict) and "todo" in x), {})
        print(json.dumps({"root": sys.argv[2], "job": r.get("job"), "error": r.get("error"),
                          "media": d.get("media"), "todo": d.get("todo"),
                          "skipped": d.get("skipped"), "written": d.get("written"),
                          "zero_byte": d.get("zero_byte")}, ensure_ascii=False))
        return 0
    started = time.strftime("%Y-%m-%d %H:%M:%S")
    gap = run_job("deploy:strm-gap:all", tok)
    docs = parse_lines(gap.get("lines"))
    data = next((d for d in docs if isinstance(d, dict) and "items" in d), {})
    items = [i for i in data.get("items", []) if int(i.get("gap") or 0) > 0]
    results = []
    for it in items:
        cat, show = it.get("cat"), it.get("show")
        if not cat or not show:
            continue
        r = run_job("deploy:strm-fill:%s/%s" % (cat, show), tok, apply=True, poll=10)
        d = next((x for x in parse_lines(r.get("lines")) if isinstance(x, dict) and "todo" in x), {})
        results.append({
            "cat": cat, "show": show, "gap": it.get("gap"),
            "media": d.get("media"), "todo": d.get("todo"), "skipped": d.get("skipped"),
            "written": d.get("written"), "zero_byte": d.get("zero_byte"),
            "error": r.get("error") or d.get("error"),
        })
    summary = {
        "started": started,
        "finished": time.strftime("%Y-%m-%d %H:%M:%S"),
        "checked": data.get("checked"),
        "shows_with_gap": data.get("shows_with_gap"),
        "gap_total": data.get("gap_total"),
        "filled": len(results),
        "results": results,
        "gap_error": gap.get("error"),
    }
    os.makedirs(REPORT_DIR, exist_ok=True)
    path = os.path.join(REPORT_DIR, "strm-selfheal-%s.json" % time.strftime("%Y%m%d"))
    with open(path, "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)
    os.chmod(path, 0o644)
    line = "%s checked=%s shows_with_gap=%s gap_total=%s filled=%s -> %s\n" % (
        summary["finished"], summary["checked"], summary["shows_with_gap"],
        summary["gap_total"], summary["filled"], path)
    os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(line)
    os.chmod(LOG_FILE, 0o644)
    print(line.strip())
    return 0


if __name__ == "__main__":
    sys.exit(main())
