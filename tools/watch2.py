# -*- coding: utf-8 -*-
"""watch2：等待 JY(#39 地狱乐) + WG(#8 我的有罪之人) 两批 CD2 复制完成 → 收尾整理 → 出片 → 验收。

跑在 root 下（由 root py: 通道 setsid 启动），日志 reports/watch2.log。
"""
import os, sys, time, json, urllib.request, subprocess

os.environ["SUBHUB_ENV"] = "/vol1/@appdata/subhub/.env"
os.environ["SUBHUB_DB"] = "/vol1/@appdata/subhub/subhub.db"
sys.path.insert(0, "/vol3/1000/code/movies/fpk/app")
from core import config
config.reload()
from integrations import cd2, pan123
cd2.reload_env()
pan123.reload_env()

JY = "1795738518285"
WG = "1795736177997"
XL_PID = 1025758
APP = "http://127.0.0.1:8788"
LOG = "/vol3/1000/code/movies/reports/watch2.log"

_rep = {"steps": []}


def log(*a):
    s = "%s %s" % (time.strftime("%H:%M:%S"), " ".join(str(x) for x in a))
    print(s, flush=True)
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(s + "\n")
    except Exception:
        pass


def copy_state(slot):
    ct = cd2.get_copy_tasks() or {}
    ts = [t for t in (ct.get("copyTasks") or []) if slot in (t.get("sourcePath") or "")]
    done = sum(1 for t in ts if t.get("uploadedFiles") and t.get("uploadedFiles") == t.get("totalFiles"))
    return done, len(ts)


def alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except Exception:
        return False


def api(path, payload, timeout=600):
    req = urllib.request.Request(APP + path, data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def api_retry(path, payload, tries=6):
    last = None
    for i in range(tries):
        try:
            return api(path, payload)
        except Exception as e:
            last = repr(e)
            log("api retry", path, repr(e)[:120])
            time.sleep(10)
    return {"ok": False, "error": str(last)}


def snap_show(pid, label):
    out = {"label": label}
    try:
        items = pan123._list_dir(pid)
        out["root"] = [{"n": i.get("FileName"), "d": int(i.get("Type") or 0) == 1, "sz": i.get("Size")}
                       for i in items]
        seasons = {}
        for it in items:
            if int(it.get("Type") or 0) == 1 and (it.get("FileName") or "").startswith("Season "):
                s = (it.get("FileName") or "").split()[-1]
                kids = pan123._list_dir(it.get("FileId"))
                vids = [k for k in kids if (k.get("FileName") or "").lower().endswith(
                    (".mkv", ".mp4", ".avi", ".mov", ".ts", ".wmv", ".flv", ".m4v", ".m2ts"))]
                seasons[s] = {"files": len(kids), "videos": len(vids),
                              "names": sorted((k.get("FileName") or "") for k in vids)[:60]}
        out["seasons"] = seasons
    except Exception as e:
        out["error"] = repr(e)
    return out


# ── 1. 等待复制完成 ───────────────────────────────────────────
t0 = time.time()
while True:
    jd, jt = copy_state(JY)
    wd, wt = copy_state(WG)
    log("JY %d/%d  WG %d/%d  elapsed=%.0fs" % (jd, jt, wd, wt, time.time() - t0))
    if jt > 0 and jd == jt and wt > 0 and wd == wt:
        log("all copies done")
        break
    if time.time() - t0 > 6 * 3600:
        log("timeout waiting copies")
        break
    time.sleep(60)

# ── 2. 等 xl runner（#39 自动整理+出片）退出 ─────────────────
for _ in range(120):
    if not alive(XL_PID):
        break
    time.sleep(20)
log("xl runner alive?", alive(XL_PID))

# ── 3a. 地狱乐整理（根目录 S02 视频 → Season 2 + 统一命名） ───
try:
    from services import normalize
    _rep["jy_reorganize"] = normalize.reorganize_show("日番", "地狱乐 (2023)", year=2023, apply=True)
    log("jy reorganize", str(_rep["jy_reorganize"])[:300])
    time.sleep(5)
except Exception as e:
    _rep["jy_reorganize_error"] = repr(e)
    log("jy reorganize error", repr(e))

# ── 3. 地狱乐侧车改名 + 清理测试目录 ─────────────────────────
try:
    g = {"__name__": "__fix_jy__"}
    exec(compile(open("/vol3/1000/code/movies/.fix_jy.py", encoding="utf-8").read(),
                 ".fix_jy.py", "exec"), g)
    _rep["fix_jy"] = g.get("rep")
    log("fix_jy done")
except Exception as e:
    _rep["fix_jy_error"] = repr(e)
    log("fix_jy error", repr(e))

# ── 4. #8 我的有罪之人：整理 + 出片 ─────────────────────────
try:
    from services import normalize, strm
    r = normalize.reorganize_show("日韩剧", "我的有罪之人", year=2026, apply=True)
    _rep["wg_reorganize"] = r
    log("wg reorganize", str(r)[:200])
    time.sleep(5)
    _rep["wg_strm"] = strm.trigger_and_wait("日韩剧", "我的有罪之人 (2026)", timeout=120)
    log("wg strm", str(_rep["wg_strm"])[:200])
    try:
        _rep["wg_strm2"] = strm.trigger_and_wait("日韩剧", "我的有罪之人", timeout=60)
    except Exception:
        pass
except Exception as e:
    _rep["wg_error"] = repr(e)
    log("wg error", repr(e))

# ── 5. 地狱乐补一次出片触发 ────────────────────────────────
try:
    from services import strm
    _rep["jy_strm"] = strm.trigger_and_wait("日番", "地狱乐 (2023)", timeout=120)
    log("jy strm", str(_rep["jy_strm"])[:200])
    try:
        _rep["jy_strm2"] = strm.trigger_and_wait("日番", "地狱乐", timeout=60)
    except Exception:
        pass
except Exception as e:
    _rep["jy_error"] = repr(e)

# ── 6. strm 同步清理 ────────────────────────────────────────
for cat in ("日番", "日韩剧"):
    r = api_retry("/api/reap/apply", {"root": "strm-sync:" + cat, "confirm": True})
    _rep["strm_sync_" + cat] = r
    log("strm-sync", cat, str(r)[:160])

# ── 7. 快照 + 飞牛验收 + plan ───────────────────────────────
_rep["snap_jy"] = snap_show("33725393", "地狱乐 (2023)")
try:
    _rep["snap_wg"] = snap_show("50726895", "我的有罪之人")
except Exception as e:
    _rep["snap_wg"] = {"error": repr(e)}
try:
    from services import strm as _strm2
    _rep["strm_counts"] = {
        "地狱乐 (2023)": _strm2._strm_count_for("日番", "地狱乐 (2023)"),
        "地狱乐": _strm2._strm_count_for("日番", "地狱乐"),
        "我的有罪之人 (2026)": _strm2._strm_count_for("日韩剧", "我的有罪之人 (2026)"),
        "我的有罪之人": _strm2._strm_count_for("日韩剧", "我的有罪之人"),
    }
    log("strm counts", str(_rep["strm_counts"]))
except Exception as e:
    _rep["strm_counts"] = {"error": repr(e)}
_rep["feiniu"] = api_retry("/api/reap/preview", {"root": "feiniu:"})
log("feiniu", str(_rep["feiniu"])[-300:])
for sid in (39, 8):
    try:
        p = api("/api/pan/subscriptions/%d/plan" % sid, {})
        c = p.get("completion") or {}
        _rep["plan_%d" % sid] = {"ok": p.get("ok"), "msg": p.get("msg"),
                                 "existing": c.get("existing"), "missing": c.get("missing"),
                                 "expected": c.get("expected"),
                                 "seasons": c.get("existing_by_season")}
        log("plan", sid, str(_rep["plan_%d" % sid])[:200])
    except Exception as e:
        _rep["plan_%d" % sid] = {"error": repr(e)}

ts = time.strftime("%Y%m%d-%H%M%S")
path = "/vol3/1000/code/movies/reports/finish2-%s.json" % ts
open(path, "w", encoding="utf-8").write(json.dumps(_rep, ensure_ascii=False, indent=1))
log("report written", path)
