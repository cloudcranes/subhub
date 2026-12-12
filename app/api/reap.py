"""本地热缓存清理（migrate.py）API。"""

import json
import os
import threading
import time

from core import config, db, log
from core.errtext import safe_err
from services.reap import _run_migrate


def _mgmt_denied(h):
    """A-01：handler 内兜底管理面鉴权（直接调用 handler、绕过 _dispatch 时）。"""
    try:
        from app import handler_mgmt_denied
        return handler_mgmt_denied(h)
    except Exception:
        # D4-P2：鉴权兜底异常时 fail-closed，避免异常路径绕过管理面。
        return True


def _audit(h, action, **kv):
    """A-24：破坏性/敏感操作审计日志（操作者 IP、动作、路径、参数）。"""
    try:
        ca = getattr(h, "client_address", None)
        ip = ""
        if isinstance(ca, (tuple, list)):
            ip = str(ca[0] or "")
        elif ca:
            ip = str(ca)
        parts = ["ip=%s" % (ip or "-"), "action=%s" % action]
        for k, v in kv.items():
            parts.append("%s=%r" % (k, v))
        log.info("audit.reap", " ".join(parts))
    except Exception:
        pass


def _spawn_reap_job(jid, argv, timeout, fail_title, kind, target):
    """M-08 / A-34：把会阻塞数分钟的 migrate 清理/扫描放到后台线程执行，job 先行标记 running。

    完成后把 job 置 done/fail 并写入结果摘要；结果文本按行存入内存结果表，
    可用 /api/reap/result 分页读取（避免超大输出一次性回传导致浏览器超时）。
    """
    def _run():
        try:
            r = _run_migrate(argv, timeout=timeout)
        except Exception as e:
            r = {"ok": False, "error": safe_err(e), "out": ""}
        ok = bool(r.get("ok"))
        nlines = _store_result(jid, ok, r.get("out"), r.get("error"))
        # 先补失败通知，再落定 job 状态，确保观察到 status=fail 时通知已存在（避免竞态）
        if not ok:
            try:
                db.add_notif("err", "%s · %s" % (fail_title, (r.get("error") or r.get("out") or "")[:120]),
                             kind=kind, target=target)
            except Exception:
                pass
        try:
            db.update_job(jid, "done" if ok else "fail",
                          (r.get("out") or r.get("error") or "")[-300:],
                          detail={"ok": ok, "result_lines": nlines,
                                  "error": (r.get("error") or "")[:200]})
        except Exception:
            pass

    threading.Thread(target=_run, name="reap-%s-%s" % (kind, jid), daemon=True).start()


# A-34：后台扫描/预览结果的内存分页表（按 job id 索引，带 TTL 与条数上限）
_RESULT_LOCK = threading.Lock()
_RESULTS = {}
_RESULTS_MAX = 200
_RESULTS_TTL = 3600


def _store_result(jid, ok, out, error):
    """把后台 migrate 的文本输出按行存入结果表，返回行数。"""
    try:
        lines = str(out or "").splitlines()
        now_ts = time.time()
        with _RESULT_LOCK:
            _RESULTS[int(jid)] = {"ok": bool(ok), "error": str(error or ""),
                                  "lines": lines, "ts": now_ts}
            expired = [k for k, v in _RESULTS.items() if now_ts - v.get("ts", 0) > _RESULTS_TTL]
            for k in expired:
                _RESULTS.pop(k, None)
            while len(_RESULTS) > _RESULTS_MAX:
                oldest = min(_RESULTS, key=lambda k: _RESULTS[k].get("ts", 0))
                _RESULTS.pop(oldest, None)
        return len(lines)
    except Exception:
        return 0


def _int_param(body, q, name, default):
    """A-34：从 body 或 query 取整数参数，安全兜底。"""
    v = None
    try:
        if isinstance(body, dict) and body.get(name) is not None:
            v = body.get(name)
        elif q:
            v = (q.get(name) or [None])[0]
        if v is None or v == "":
            return int(default)
        return int(float(str(v)))
    except Exception:
        return int(default)


_ALLOWED_ROOT_PREFIXES = ("deploy:", "cd2:", "strm-orphans:")

# R3-P0-3/A2/A4：deploy: 子命令白名单 + 路径参数守卫。
# deploy: 前缀可直达 root 侧 migrate 命令，若放行任意 path 参数即等于「一张令牌任意目录 chmod /
# 任意文件复制」。这里收敛到「命令 + 允许的根目录」两级：命令必须在内置白名单内，且其后的路径
# 参数必须落在规定根目录之下（migrate 侧还会二次 realpath 校验）。
_DEPLOY_SUBCMDS = (
    "pathfix:",       # deploy:pathfix:<path>         仅限 STRM
    "strm-prune:",    # deploy:strm-prune:<cat>[/show] 仅限 STRM
    "strm-fill:",     # deploy:strm-fill:<cat>/<show>  仅限 STRM
    "spool:",         # deploy:spool:<src>:<dst>       仅限历史下载目录 / STRM / 工作区 / /tmp
    "spool-ls:",      # deploy:spool-ls:<path>         仅限历史下载目录 / STRM / 工作区 / /tmp
)


def _deploy_path_allowed(body):
    """R3-P0-3：校验 `deploy:` 通道的根路径参数（body 为 --root 的字符串值）。

    返回 (ok, error)。命令须属 _DEPLOY_SUBCMDS；拒绝 NUL 与 `..` 段；路径参数 realpath 后须落在
    规定根目录内。spool:<src>:<dst> 两段都校验。
    """
    r = str(body or "").strip()
    sub = r[len("deploy:"):] if r.startswith("deploy:") else r
    if not any(sub.startswith(pfx) for pfx in _DEPLOY_SUBCMDS):
        return False, "deploy 子命令不在白名单：%s" % sub[:40]
    payload = sub.split(":", 1)[1] if ":" in sub else ""
    if not payload:
        return False, "deploy 缺少路径参数"
    try:
        strm_root = os.path.realpath(config.g("STRM_ROOT", "") or "")
    except Exception:
        strm_root = ""
    # 历史下载目录（迁移/清理旧文件用；新磁力链路落在 QBT_LOCAL_* 目录，不经此处）
    spool_roots = [
        "/vol2/@team/Downloads/action/xunlei",
        "/vol2/@team/Downloads",
        "/vol3/1000/code/movies",
        "/tmp",
    ]
    if strm_root:
        spool_roots.append(strm_root)
    spool_roots = [os.path.realpath(x) for x in spool_roots]

    def _under(real, roots):
        return any(real == rt or real.startswith(rt + os.sep) for rt in roots)

    segs = payload.replace("\\", "/")
    # 拒绝 NUL 与 `..` 段（绝对路径 split 后首段为空属正常，不能据此判非法）
    if "\x00" in segs or ".." in segs.split("/"):
        return False, "deploy 路径含非法段"

    # strm-prune:<分类>[/<剧名>] 与 strm-fill:<分类>/<剧名> 的载荷是**相对**剧集规格，
    # 不是绝对路径：migrate.py 内部再 os.path.join(STRM, spec) 并 _guard_under_strm 二次校验。
    # 这里只做路径段消毒（已在上方拒绝 .. / 空段 / NUL），不做 realpath-under-STRM 检查
    # （相对名 realpath 会落到进程 CWD 下，与 STRM 无关，误判为越界）。
    if sub.startswith("strm-prune:") or sub.startswith("strm-fill:"):
        _parts = [x for x in segs.split("/") if x]
        if not _parts:
            return False, "deploy 缺少路径参数"
        return True, ""

    if sub.startswith("spool:") and not sub.startswith("spool-ls:"):
        if ":" not in payload:
            return False, "deploy:spool 需要 <src>:<dst>"
        src, _sep, dst = payload.rpartition(":")
        for label, p in (("src", src.strip()), ("dst", dst.strip())):
            real = os.path.realpath(p)
            if not _under(real, spool_roots):
                return False, "deploy:spool %s 越界：%s" % (label, real)
        return True, ""

    real = os.path.realpath(payload.strip())
    if sub.startswith("spool-ls:"):
        if not _under(real, spool_roots):
            return False, "deploy:spool-ls 越界：%s" % real
        return True, ""
    if not strm_root:
        return False, "未配置 STRM_ROOT，deploy:%s 拒绝" % sub.split(":", 1)[0]
    if not _under(real, [strm_root]):
        return False, "deploy:%s 越界：%s 不在 STRM(%s) 内" % (sub.split(":", 1)[0], real, strm_root)
    return True, ""


# B4-P0-2：cd2: 通道此前只做前缀匹配、payload 零校验，而 tools/migrate.py 的 cmd_cd2
# 以 root 身份执行并实现了三个未在 docstring 声明的 op：
#   exportcfg（tar CD2 配置，含 api_tokens.json；out 无校验 + chmod 0644）
#   dbexport （整库 con.backup() 到任意 out + chmod 0644）
#   lsconfig （列 CD2 配置目录）
# 另有 url（返回任意云盘文件下载直链）、delete/move/rename/copy/share（任意破坏/搬运）。
# 一条 POST /api/reap/preview {"root":"cd2:{\"op\":\"exportcfg\",\"out\":\"/tmp/x.tgz\"}"}
# （preview 不需要 confirm）即 root 任意文件写 + 全量网盘凭据导出。
# 这里只放行「只读、无本地文件写」的 op 白名单，并拒绝 out/dst 等写参数。
_CD2_READONLY_OPS = frozenset({"mounts", "cloudapis", "tasks", "detail", "space", "list", "url"})
_CD2_FORBIDDEN_KEYS = frozenset({"out", "dst", "target", "to", "dest", "outdir", "out_dir"})


def _cd2_payload_allowed(body):
    """B4-P0-2：校验 `cd2:` 通道的 JSON payload（body 为 --root 的字符串值）。返回 (ok, error)。"""
    raw = str(body or "").strip()
    payload = raw[4:] if raw[:4].lower() == "cd2:" else raw
    if not payload.strip():
        return False, "cd2 缺少 JSON payload"
    try:
        op = json.loads(payload)
    except Exception:
        return False, "cd2 payload 不是合法 JSON"
    if not isinstance(op, dict):
        return False, "cd2 payload 必须是 JSON 对象"
    name = str(op.get("op") or "").strip().lower()
    if name not in _CD2_READONLY_OPS:
        return False, "cd2 op 不在只读白名单：%s" % (name[:40] or "(空)")
    bad = sorted(str(k) for k in op if str(k).strip().lower() in _CD2_FORBIDDEN_KEYS)
    if bad:
        return False, "cd2 只读 op 不接受参数：%s" % ",".join(bad)[:40]
    # 路径/ID 类参数不得含 NUL 或 ..（list/url/space/detail 的 path 是云盘虚拟路径，仍拒绝穿越段）
    for k in ("path", "id", "task_id", "name", "paths"):
        v = op.get(k)
        if v is None:
            continue
        for s in (v if isinstance(v, (list, tuple)) else [v]):
            st = str(s)
            if "\x00" in st or ".." in st.replace("\\", "/").split("/"):
                return False, "cd2 参数 %s 含非法段" % k
    return True, ""


def _root_allowed(root):
    """A-01：reap --root 通道白名单（布尔包装，保留旧调用点语义）。"""
    return _root_check(root)[0]


def _root_check(root):
    """A-01/B4-P0-2：reap --root 通道白名单，返回 (ok, error)。

    仅放行显式白名单前缀（deploy: / cd2: / strm-orphans:），其余前缀（xl:/dbscan:/strm*/py: 等）
    一律拒绝。strm-orphans: 用于把「云端已不存在的分类目录」整棵隔离到 STRM/_orphans/，
    只移动不删除；/api/reap/apply 仍需 confirm=true 才会执行。
    其中 `py:` 会以 root 执行任意 Python（cmd_py），属最高危通道：默认始终拒绝，仅当显式
    设置 SUBHUB_ALLOW_PY=1/true/yes/on 时才单独放开。
    """
    r = str(root or "").strip()
    if not r:
        return True, ""
    low = r.lower()
    if low.startswith("py:"):
        v = ""
        try:
            v = str(config.g("SUBHUB_ALLOW_PY", "") or os.environ.get("SUBHUB_ALLOW_PY", "") or "").strip().lower()
        except Exception:
            v = str(os.environ.get("SUBHUB_ALLOW_PY", "") or "").strip().lower()
        if v in ("1", "true", "yes", "on"):
            return True, ""
        return False, "py 通道默认禁用（需 SUBHUB_ALLOW_PY=1）"
    if low.startswith("deploy:"):
        # R3-P0-3/A2/A4：deploy: 通道必须通过子命令 + 路径双重白名单
        return _deploy_path_allowed(r)
    if low.startswith("cd2:"):
        # B4-P0-2：cd2: 通道必须通过只读 op 白名单 + 参数消毒
        return _cd2_payload_allowed(r)
    if low.startswith("strm-orphans:"):
        return True, ""
    return False, "root 通道不在白名单（仅 deploy: / cd2: / strm-orphans:）"


def _num_ok(v, lo, hi):
    """A-24：范围校验——数值参数必须为数字且落在 [lo,hi]，否则 False。"""
    if v is None or v == "":
        return True
    try:
        x = float(v)
    except (TypeError, ValueError):
        return False
    return lo <= x <= hi


def _reap_argv_ok(b):
    """A-24：校验 reap 相关数值参数范围，返回 (ok, error)。"""
    if not _num_ok(b.get("min_age_days"), 0, 36500):
        return False, "min_age_days 越界(0-36500)"
    if not _num_ok(b.get("hot_days"), 0, 36500):
        return False, "hot_days 越界(0-36500)"
    if not _num_ok(b.get("limit_gb"), 0, 1000000):
        return False, "limit_gb 越界(0-1000000)"
    if not _num_ok(b.get("older_days"), 0, 36500):
        return False, "older_days 越界(0-36500)"
    return True, ""


def handle(h, path, method, q, body):
    # A-24：scan 收敛为 POST-only（前端 reap.js 由前端任务同步改为 POST）。
    if path == "/api/reap/scan" and method == "POST":
        if _mgmt_denied(h):
            h._json(403, {"ok": False, "error": "forbidden"})
            return True
        _audit(h, "reap_scan")
        # A-34：大目录扫盘异步化——立即返回 job_id，结果经 /api/reap/result 分页读取
        jid = db.add_job("reap_scan", "scan", "running", "后台扫描热缓存执行中…")
        _spawn_reap_job(jid, ["scan"], 1800, "扫描热缓存失败", "reap_scan", "scan")
        h._json(200, {"ok": True, "async": True, "job": jid, "status": "running",
                      "out": "已提交后台扫描任务(job %s)，可在任务列表查看进度，结果用 /api/reap/result 分页读取" % jid})
        return True
    if path == "/api/reap/result" and method in ("GET", "POST"):
        if _mgmt_denied(h):
            h._json(403, {"ok": False, "error": "forbidden"})
            return True
        jid = _int_param(body, q, "job", 0)
        off = max(0, _int_param(body, q, "offset", 0))
        lim = _int_param(body, q, "limit", 200)
        lim = 1 if lim < 1 else (2000 if lim > 2000 else lim)
        if jid <= 0:
            h._json(200, {"ok": False, "error": "bad job"})
            return True
        with _RESULT_LOCK:
            rec = _RESULTS.get(jid)
        if not rec:
            j = db.get_job(jid)
            pending = bool(j and j.get("status") == "running")
            h._json(200, {"ok": bool(j and j.get("status") == "done"), "job": jid,
                          "pending": pending, "status": (j or {}).get("status"),
                          "total": 0, "offset": off, "limit": lim, "lines": []})
            return True
        lines = rec.get("lines") or []
        total = len(lines)
        h._json(200, {"ok": rec.get("ok", False), "job": jid, "total": total,
                      "offset": off, "limit": lim,
                      "lines": lines[off:off + lim], "error": rec.get("error", "")})
        return True
    if path == "/api/reap/preview" and method == "POST":
        if _mgmt_denied(h):
            h._json(403, {"ok": False, "error": "forbidden"})
            return True
        b = body or {}
        _ok, _err = _reap_argv_ok(b)
        if not _ok:
            h._json(200, {"ok": False, "error": _err})
            return True
        if b.get("root") is not None:
            _rok, _rerr = _root_check(b.get("root"))
            if not _rok:
                h._json(200, {"ok": False, "error": _rerr or "root 通道不可用"})
                return True
        a = ["reap"]
        if b.get("root"): a += ["--root", str(b["root"])]
        if b.get("min_age_days") is not None: a += ["--min-age-days", str(b["min_age_days"])]
        if b.get("hot_days") is not None: a += ["--hot-days", str(b["hot_days"])]
        if b.get("limit_gb"): a += ["--limit-GB", str(b["limit_gb"])]
        _audit(h, "reap_preview", root=b.get("root"), min_age_days=b.get("min_age_days"),
               hot_days=b.get("hot_days"), limit_gb=b.get("limit_gb"))
        # A-34：预览扫盘异步化——立即返回 job_id，结果经 /api/reap/result 分页读取
        jid = db.add_job("reap_preview", "preview", "running", "后台预览热缓存执行中…")
        _spawn_reap_job(jid, a, 1800, "预览热缓存失败", "reap_preview", "preview")
        h._json(200, {"ok": True, "async": True, "job": jid, "status": "running",
                      "out": "已提交后台预览任务(job %s)，可在任务列表查看进度，结果用 /api/reap/result 分页读取" % jid})
        return True
    if path == "/api/reap/apply" and method == "POST":
        if _mgmt_denied(h):
            h._json(403, {"ok": False, "error": "forbidden"})
            return True
        b = body or {}
        if not b.get("confirm"):
            h._json(200, {"ok": False, "error": "need confirm"})
            return True
        _ok, _err = _reap_argv_ok(b)
        if not _ok:
            h._json(200, {"ok": False, "error": _err})
            return True
        if b.get("root") is not None:
            _rok, _rerr = _root_check(b.get("root"))
            if not _rok:
                h._json(200, {"ok": False, "error": _rerr or "root 通道不可用"})
                return True
        a = ["reap", "--apply"]
        if b.get("root"): a += ["--root", str(b["root"])]
        if b.get("min_age_days") is not None: a += ["--min-age-days", str(b["min_age_days"])]
        if b.get("hot_days") is not None: a += ["--hot-days", str(b["hot_days"])]
        if b.get("limit_gb"): a += ["--limit-GB", str(b["limit_gb"])]
        # M-08：异步化——先建 running job，再后台线程执行 migrate
        jid = db.add_job("reap_apply", "reap", "running", "后台热缓存清理执行中…")
        _audit(h, "reap_apply", root=b.get("root"), min_age_days=b.get("min_age_days"),
               hot_days=b.get("hot_days"), limit_gb=b.get("limit_gb"), job=jid)
        _spawn_reap_job(jid, a, 1800, "热缓存清理失败", "reap_apply", "reap")
        h._json(200, {"ok": True, "async": True, "job": jid, "status": "running",
                      "out": "已提交后台清理任务(job %s)，可在任务列表查看进度" % jid})
        return True
    if path == "/api/reap/trash" and method == "POST":
        if _mgmt_denied(h):
            h._json(403, {"ok": False, "error": "forbidden"})
            return True
        b = body or {}
        if not b.get("confirm"):
            h._json(200, {"ok": False, "error": "need confirm"})
            return True
        _ok, _err = _reap_argv_ok(b)
        if not _ok:
            h._json(200, {"ok": False, "error": _err})
            return True
        a = ["purge-trash"]
        if b.get("older_days") is not None: a += ["--trash-older-days", str(b["older_days"])]
        # M-08：异步化——先建 running job，再后台线程执行 purge
        jid = db.add_job("reap_purge", "trash", "running", "后台回收站清理执行中…")
        _audit(h, "reap_trash", older_days=b.get("older_days"), job=jid)
        _spawn_reap_job(jid, a, 1800, "回收站清理失败", "reap_purge", "trash")
        h._json(200, {"ok": True, "async": True, "job": jid, "status": "running",
                      "out": "已提交后台清理任务(job %s)，可在任务列表查看进度" % jid})
        return True
    return False
