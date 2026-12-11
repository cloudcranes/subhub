#!/usr/bin/env python3
"""等待 job 383（订阅 #8 我的有罪之人，迅雷→123 复制）完成后自动收尾：
strm 同步 → 飞牛复核 → plan 复验 → 落报告。"""
import json
import time
import urllib.request
import datetime

BASE = "http://127.0.0.1:8788"
LOG = "/vol3/1000/code/movies/reports/watch-job383.log"
JOB_ID = 383
MAX_SECONDS = 8 * 3600


def log(msg):
    line = "%s %s" % (datetime.datetime.now().isoformat(timespec="seconds"), msg)
    print(line, flush=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def get(path):
    req = urllib.request.Request(BASE + path)
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def post(path, payload):
    req = urllib.request.Request(
        BASE + path, data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=1800) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def job_status():
    d = get("/api/tasks?limit=10")
    for j in d.get("jobs") or []:
        if j.get("id") == JOB_ID:
            return j
    return None


def main():
    log("watchdog start, waiting job %d" % JOB_ID)
    t0 = time.time()
    while time.time() - t0 < MAX_SECONDS:
        try:
            j = job_status()
        except Exception as e:
            log("poll error %s" % e)
            time.sleep(120)
            continue
        if not j:
            log("job %d not found" % JOB_ID)
            time.sleep(120)
            continue
        st = j.get("status")
        log("job %d status=%s msg=%s" % (JOB_ID, st, str(j.get("message"))[:160]))
        if st and st != "running":
            break
        time.sleep(150)

    report = {"finished_at": datetime.datetime.now().isoformat(timespec="seconds"),
              "job": job_status()}
    # 1) strm 同步（清孤儿/旧命名）
    try:
        report["strm_sync"] = post("/api/reap/apply", {"root": "strm-sync:日韩剧", "confirm": True})
        log("strm-sync done: %s" % json.dumps(report["strm_sync"], ensure_ascii=False)[:300])
    except Exception as e:
        report["strm_sync"] = {"error": str(e)}
        log("strm-sync error %s" % e)
    # 2) 飞牛复核
    try:
        report["feiniu"] = post("/api/reap/preview", {"root": "feiniu:"})
        log("feiniu done")
    except Exception as e:
        report["feiniu"] = {"error": str(e)}
        log("feiniu error %s" % e)
    # 3) 订阅 plan 复验
    for sid in (8, 9, 49):
        try:
            report["plan_%d" % sid] = get("/api/pan/subscriptions/%d/plan" % sid)
        except Exception as e:
            report["plan_%d" % sid] = {"error": str(e)}
    path = "/vol3/1000/code/movies/reports/myguiziren-final-%s.json" % (
        datetime.datetime.now().strftime("%Y%m%d-%H%M%S"))
    with open(path, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    log("report written %s" % path)
    for sid in (8, 9, 49):
        p = report.get("plan_%d" % sid) or {}
        log("plan %s -> existing=%s missing=%s ok=%s msg=%s" % (
            sid, p.get("existing_count"), p.get("missing_count"), p.get("ok"),
            str(p.get("msg"))[:200]))


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log("fatal %s" % e)
        raise
