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


_TERMINAL = ("done", "ok", "fail", "error", "timeout", "stopped", "skip")


def run_job(root, tok, apply=False, poll=15):
    body = {"root": root}
    if apply:
        body["confirm"] = True
    resp = post("/api/reap/apply" if apply else "/api/reap/preview", body, tok)
    job = resp.get("job")
    if not job:
        return {"error": "no job", "resp": resp}
    # R5-D-13：按 job 状态收尾。旧实现只看 result 的 total>0，预演失败/无输出（total=0）
    # 时会空等满 SELFHEAL_TIMEOUT（默认 3600s）才判超时。
    deadline = time.time() + TIMEOUT
    st = ""
    while time.time() < deadline:
        time.sleep(poll)
        try:
            j = get("/api/jobs/%s" % job, tok)
        except Exception:
            j = None
        st = str((j or {}).get("status") or "")
        if st in _TERMINAL:
            break
    else:
        return {"job": job, "error": "timeout", "status": st}
    # 终态后按 offset 分页拉全量结果（旧实现 limit=500 且无 offset，total>500 永远不齐）。
    lines, err, off = [], "", 0
    while True:
        try:
            res = get("/api/reap/result?job=%s&offset=%d&limit=2000" % (job, off), tok)
        except Exception as e:
            return {"job": job, "lines": lines, "error": "result fetch failed: %s" % e,
                    "status": st}
        if res.get("pending"):
            time.sleep(2)
            continue
        got = res.get("lines") or []
        lines.extend(got)
        err = res.get("error") or err
        total = int(res.get("total") or 0)
        off += len(got)
        if not got or off >= total:
            break
    if st and st not in ("done", "ok") and not lines:
        err = err or ("job %s" % st)
    return {"job": job, "lines": lines, "error": err, "status": st}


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
        return 1 if r.get("error") else 0
    started = time.strftime("%Y-%m-%d %H:%M:%S")
    gap = run_job("deploy:strm-gap:all", tok)
    docs = parse_lines(gap.get("lines"))
    data = next((d for d in docs if isinstance(d, dict) and "items" in d), {})
    gap_error = gap.get("error") or ""
    if not data and not gap_error:
        # 状态 done 但没有任何可解析输出（结果表丢失/服务重启）也算失败。
        gap_error = "no gap output"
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
        "gap_error": gap_error,
    }
    os.makedirs(REPORT_DIR, exist_ok=True)
    path = os.path.join(REPORT_DIR, "strm-selfheal-%s.json" % time.strftime("%Y%m%d"))
    with open(path, "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)
    os.chmod(path, 0o644)
    line = "%s checked=%s shows_with_gap=%s gap_total=%s filled=%s -> %s" % (
        summary["finished"], summary["checked"], summary["shows_with_gap"],
        summary["gap_total"], summary["filled"], path)
    if gap_error:
        line += " gap_error=%s" % gap_error
    _fill_err = [r for r in results if r.get("error")]
    if _fill_err:
        line += " fill_errors=%d" % len(_fill_err)
    os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(line + "\n")
    os.chmod(LOG_FILE, 0o644)
    print(line)
    # R5-D-13：失败必须让 cron/日志可见，不再一律 exit 0。
    return 1 if (gap_error or _fill_err) else 0


if __name__ == "__main__":
    sys.exit(main())
