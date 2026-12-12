"""VPS qBittorrent 磁力下载：VPS 下载 → VPS 直传 123 云盘 → 移动入库。

链路（全程不占家庭宽带上下行）：
1. SSH 到 VPS 调用 `/opt/qbt/qbt_job.py`；
2. worker 用 qBittorrent 下载 magnet 到 `/opt/qbt/downloads/job_<id>`；
3. worker 用 123 网页端分片接口把视频文件上传到暂存目录 `EMBY/_subhub_qbt/<id>`；
4. 本模块把暂存内容移动到 `EMBY/<分类>`，再复用 normalize + strm。

worker 通过 stdout 输出 `PROGRESS {json}` / `RESULT {json}`，这里转成任务进度。
"""
import json
import os
import shlex
import subprocess
import threading
import time

from core import categories, config, db, log
from integrations import pan123
from services import common, normalize, strm
from services.rename_manifest import RenameManifest


def _g(key, default=""):
    try:
        v = config.g(key, default)
    except Exception:
        v = default
    v = str(v if v is not None else default).strip()
    return v or str(default)


def _explicit_blank(key, default):
    """P2：区分「未设置（用默认）」与「显式置空（视为缺失）」。

    `_g` 对空串会回落 default，因此需要单独判断：仅当该键有非空默认值、
    而配置里被显式写成空串时才返回 True。
    """
    if not default:
        return False
    try:
        if key in config.ENV:
            return str(config.ENV.get(key) or "").strip() == ""
        if key in os.environ:
            return str(os.environ.get(key) or "").strip() == ""
    except Exception:
        return False
    return False


def _num(key, default):
    # A-31：收敛到 services.common.num（保留本名以兼容测试 monkeypatch）。
    return common.num(key, default, getter=_g)


# A-35：VPS 下载/保存根目录默认值统一（此前 download-root 默认 /opt/qbt/downloads、
# qbt-save-root 默认 /downloads，二者不一致会因 docker 挂载差异导致 worker 找不到文件）。
_DOWNLOAD_ROOT_DEFAULT = "/opt/qbt/downloads"


def _abs_path(key, default):
    """A-35：读取并校验路径配置必须为绝对路径，否则抛清晰的配置错误。"""
    v = _g(key, default)
    if not str(v).startswith("/"):
        raise RuntimeError("配置 %s 必须是绝对路径（以 / 开头），当前为 %r" % (key, v))
    return v


def enabled():
    """R2：默认关闭（与 core.config._DEFAULTS["QBT_VPS_ENABLED"]="0" 保持一致）。"""
    return _g("QBT_VPS_ENABLED", "0") == "1"


# R2：启用 VPS 链路时必须齐备的外连凭据/关键路径。缺失即抛清晰配置错误，
# 绝不静默回退到别的主机或默认凭据。
_REQUIRED_KEYS = (
    ("QBT_VPS_SSH_HOST", "VPS SSH 主机", ""),
    ("QBT_VPS_SSH_USER", "VPS SSH 用户", ""),
    ("QBT_VPS_SSH_KEY", "VPS SSH 私钥路径", ""),
    ("QBT_VPS_WORKER", "VPS worker 脚本路径", "/opt/qbt/qbt_job.py"),
)


def check_required_config():
    """R2：校验启用所需的关键配置，返回缺失键名列表（空表示齐备）。"""
    missing = []
    for key, _label, default in _REQUIRED_KEYS:
        if not _g(key, default) or _explicit_blank(key, default):
            missing.append(key)
    return missing


def require_config():
    """R2：启用但关键配置缺失时抛 RuntimeError（信息含缺失键名）。"""
    missing = check_required_config()
    if missing:
        labels = "、".join("%s（%s）" % (k, dict((a, b) for a, b, _d in _REQUIRED_KEYS)[k])
                           for k in missing)
        raise RuntimeError(
            "VPS qBittorrent 已启用（QBT_VPS_ENABLED=1）但缺少关键配置：%s；"
            "请在 .env 中补齐后重试（不会回退到其它主机）" % labels)
    return True


def _fmt(n):
    try:
        n = float(n)
    except Exception:
        return "0"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return ("%.1f%s" % (n, unit)) if unit != "B" else ("%d%s" % (n, unit))
        n /= 1024
    return str(n)


def _update(job_id, message, detail=None):
    # A-31：收敛到 services.common.update_job。
    return common.update_job(job_id, message, detail, coerce_int=True)


def _fail(job_id, message, detail=None, fallback=True):
    # A-31：收敛到 services.common.fail_job。
    return common.fail_job(job_id, message, detail, fallback=fallback, coerce_int=True)


def _ssh_args():
    # R2：外连凭据不再内置默认值；缺失时抛清晰 RuntimeError（含全部缺失键名），
    # 绝不静默回退到别的主机或默认用户。
    require_config()
    host = _g("QBT_VPS_SSH_HOST", "")
    if not host:
        raise RuntimeError("未配置 QBT_VPS_SSH_HOST")
    # D3-P2-（host key）：不再无条件关闭主机密钥校验并丢到 /dev/null。默认仍 accept-new
    # 以兼容首次连接（首次自动记录），但可通过 QBT_VPS_SSH_STRICT=1 要求严格校验已记录主机。
    _strict = str(_g("QBT_VPS_SSH_STRICT", "") or "").strip().lower() in ("1", "true", "yes", "on")
    if _strict:
        _hk_args = ["-o", "StrictHostKeyChecking=yes"]
    else:
        _hk_args = ["-o", "StrictHostKeyChecking=accept-new"]
    args = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=20"] + _hk_args + [
            "-p", _g("QBT_VPS_SSH_PORT", "22")]
    key = _g("QBT_VPS_SSH_KEY", "")
    if key:
        args += ["-i", key]
    # B-1：用 -- 终止选项解析，防止 user/host 以 - 开头被 ssh getopt 当作选项（ProxyCommand 注入）。
    args += ["--", "%s@%s" % (_g("QBT_VPS_SSH_USER", ""), host)]
    return args


def test_ssh(timeout=None):
    """A-35：SSH 连通性自检。使用独立且可配置的超时，失败时返回明确 stderr 片段。"""
    try:
        base = _ssh_args()
    except Exception as e:
        return {"ok": False, "error": "SSH 配置错误：%s" % e}
    try:
        to = float(timeout if timeout is not None else _num("QBT_VPS_SSH_TEST_TIMEOUT", 15))
    except Exception:
        to = 15.0
    if to <= 0:
        to = 15.0
    cmd = base + ["echo subhub-qbt-ok"]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=to)
    except subprocess.TimeoutExpired:
        return {"ok": False, "timeout": True,
                "error": "SSH 连接超时（%.0fs）" % to}
    except Exception as e:
        return {"ok": False, "error": "SSH 执行失败：%s" % e}
    stdout = (r.stdout or "").strip()
    stderr = (r.stderr or "").strip()
    ok = (r.returncode == 0 and "subhub-qbt-ok" in stdout)
    err = "" if ok else (stderr[-300:] or stdout[-300:] or ("退出码 %s" % r.returncode))
    return {"ok": ok, "returncode": r.returncode, "stdout": stdout[-300:],
            "error": err,
            "target": "%s@%s" % (_g("QBT_VPS_SSH_USER", ""), _g("QBT_VPS_SSH_HOST", ""))}


def _safe_name(n):
    # A-31：收敛到 services.common.safe_name（underscore 风格，不截断）。
    return common.safe_name(n, default="qbt_download", maxlen=None, style="underscore")


def _worker_remote_script(job_id, url, name, staging):
    """构造远端正程脚本（经 ssh stdin 送入）。A-08：qbt 密码不进本地进程 argv——
    先在远端 shell 用环境变量承接，再以 "$QBT_VPS_QBT_PASS" 展开给 worker，
    本地 `ps` 看不到明文密码。"""
    worker = _g("QBT_VPS_WORKER", "/opt/qbt/qbt_job.py")
    if not worker:
        # R2：worker 路径缺失不允许静默用默认脚本，抛清晰配置错误。
        raise RuntimeError("未配置 QBT_VPS_WORKER（VPS worker 脚本路径）")
    argv = ["python3", worker,
            "--magnet", str(url),
            "--job-id", str(job_id),
            "--staging", str(staging),
            "--name", str(name or ""),
            "--qbt-url", _g("QBT_VPS_QBT_URL", "http://127.0.0.1:8091"),
            "--qbt-user", _g("QBT_VPS_QBT_USER", "admin"),
            "--qbt-pass", "\x00PASS\x00",
            "--download-root", _abs_path("QBT_VPS_DOWNLOAD_ROOT", _DOWNLOAD_ROOT_DEFAULT),
            "--qbt-save-root", _abs_path("QBT_VPS_QBT_SAVE_ROOT", _DOWNLOAD_ROOT_DEFAULT),
            "--timeout", str(int(_num("QBT_VPS_TIMEOUT", 21600))),
            "--stall", str(int(_num("QBT_VPS_STALL", 1800))),
            "--poll", str(int(_num("QBT_VPS_POLL", 5)))]
    parts = []
    for t in argv:
        if t == "\x00PASS\x00":
            parts.append('"$QBT_VPS_QBT_PASS"')
        else:
            parts.append(shlex.quote(t))
    pw = _g("QBT_VPS_QBT_PASS", "")
    script = "export QBT_VPS_QBT_PASS=%s\n" % shlex.quote(pw)
    script += "exec " + " ".join(parts) + "\n"
    return script


def _cancel_remote(job_id):
    """远端清理：删除 job 目录对应的 qBittorrent 任务与本地文件。A-08：
    使用 QBT_VPS_DOWNLOAD_ROOT（不再硬编码 /opt/qbt/downloads）；密码经 stdin 环境变量传入。"""
    try:
        code = (
            "import json,urllib.request,urllib.parse,http.cookiejar,shutil,os;"
            "base=os.environ['QBT_BASE'];root=os.environ['QBT_ROOT'];job=os.environ['QBT_JOB'];"
            "jar=http.cookiejar.CookieJar();"
            "op=urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar));\n"
            "def rq(p,d=None):\n"
            "    b=urllib.parse.urlencode(d).encode() if d else None\n"
            "    r=urllib.request.Request(base+p,data=b,method='POST' if d else 'GET')\n"
            "    return op.open(r,timeout=30).read()\n"
            "rq('/api/v2/auth/login',{'username':os.environ['QBT_USER'],'password':os.environ['QBT_PASS']});\n"
            "ts=json.loads(rq('/api/v2/torrents/info?category=subhub') or b'[]');\n"
            "hs=[t['hash'] for t in ts if (t.get('save_path') or '').rstrip('/').endswith('job_'+job)];\n"
            "if hs: rq('/api/v2/torrents/delete',{'hashes':','.join(hs),'deleteFiles':'true'})\n"
            "shutil.rmtree(os.path.join(root,'job_'+job),ignore_errors=True)\n"
        )
        script = (
            "export QBT_BASE=%s QBT_USER=%s QBT_PASS=%s QBT_ROOT=%s QBT_JOB=%s\n"
            % (shlex.quote(_g("QBT_VPS_QBT_URL", "http://127.0.0.1:8091")),
               shlex.quote(_g("QBT_VPS_QBT_USER", "admin")),
               shlex.quote(_g("QBT_VPS_QBT_PASS", "")),
               shlex.quote(_g("QBT_VPS_DOWNLOAD_ROOT", "/opt/qbt/downloads")),
               shlex.quote(str(job_id)))
            + "python3 -c " + shlex.quote(code) + "\n"
        )
        r = subprocess.run(_ssh_args(), input=script, text=True,
                           capture_output=True, timeout=90)
        if r.returncode != 0:
            # D3-P2：旧实现整体 except: pass，远端取消失败（SSH 不通、qB 拒绝删除）
            # 完全无声，本地已经放弃但远端还在下载并上传，磁盘和 123 目录都会重复。
            try:
                log.warn("qbt.cancel_remote.rc", None, "job=%s rc=%s err=%s" % (
                    job_id, r.returncode, (r.stderr or "")[:300]))
            except Exception:
                pass
    except Exception as e:
        try:
            log.warn("qbt.cancel_remote", e, "job=%s" % job_id)
        except Exception:
            pass


def _progress_message(p):
    phase = p.get("phase")
    if phase == "submit":
        return "提交磁力到 VPS qBittorrent…"
    if phase == "download":
        return "VPS qBittorrent 下载中 %s%%（%s / %s，%s）" % (
            p.get("percent", 0), _fmt(p.get("downloaded")), _fmt(p.get("size")),
            _fmt(p.get("speed_bps")) + "/s")
    if phase == "upload":
        if p.get("file"):
            return "上传 123：%s %s / %s（%s）" % (
                p.get("file"), _fmt(p.get("uploaded")), _fmt(p.get("total")),
                p.get("rate") or "")
        return "上传到 123 云盘（%s 个文件）…" % p.get("files")
    if phase == "upload_done":
        return "已上传 %s（%s）" % (p.get("file"), p.get("how"))
    return p.get("msg") or "VPS qBittorrent 处理中"


def _run_worker(job_id, url, name, staging, cancel=None):
    """跑远端 worker，返回 (result_dict, stopped)。"""
    detail = {"phase": "submit", "staging": staging}
    # D-13：脚本构造（含路径/密码配置读取）也可能抛异常，统一捕获为可回退的失败结构，
    # 不再让配置错误直接穿出 run_job 使磁力任务无法降级 CD2。
    try:
        script = _worker_remote_script(job_id, url, name, staging)
    except Exception as e:
        return {"ok": False, "fallback": True,
                "error": "VPS worker 脚本构造失败：%s" % e}, False
    try:
        # A-08：命令经 stdin 送入，密码不进本地 argv；ssh 本体 argv 只含主机等非敏感参数。
        proc = subprocess.Popen(_ssh_args(), stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, bufsize=1)
        try:
            proc.stdin.write(script)
            proc.stdin.flush()
            proc.stdin.close()
        except Exception:
            pass
    except Exception as e:
        return {"ok": False, "fallback": True, "error": "无法启动 VPS worker：%s" % e}, False

    result = None
    tail = []
    # 本地 watchdog：远端 worker 自身有 --timeout，但 ssh/网络挂死时本地读取会永久阻塞。
    _wd = {"fired": False}
    def _watchdog():
        _wd["fired"] = True
        try:
            proc.kill()
        except Exception:
            pass
        try:
            _cancel_remote(job_id)
        except Exception:
            pass
    _wd_timeout = int(_num("QBT_VPS_TIMEOUT", 21600)) + 300
    _timer = threading.Timer(_wd_timeout, _watchdog)
    _timer.daemon = True
    _timer.start()
    try:
        for line in proc.stdout:
            line = line.strip()
            if not line:
                continue
            if line.startswith("PROGRESS "):
                try:
                    p = json.loads(line[8:])
                except Exception:
                    continue
                detail = dict(p)
                detail["staging"] = staging
                _update(job_id, _progress_message(p), detail)
            elif line.startswith("RESULT "):
                try:
                    result = json.loads(line[7:])
                except Exception:
                    result = {"ok": False, "error": line[:300]}
            else:
                tail.append(line[:300])
                if len(tail) > 12:
                    tail.pop(0)
            if cancel and cancel():
                # A-08：取消要真正停掉远端（先 terminate，等待超时后 kill 强杀），再清理远端。
                try:
                    proc.terminate()
                except Exception:
                    pass
                try:
                    proc.wait(timeout=10)
                except Exception:
                    try:
                        proc.kill()
                        proc.wait(timeout=5)
                    except Exception:
                        pass
                _cancel_remote(job_id)
                return {"ok": False, "stopped": True}, True
        proc.wait(timeout=30)
    except Exception as e:
        try:
            proc.kill()
        except Exception:
            pass
        return {"ok": False, "fallback": True, "error": "VPS worker 读取异常：%s" % e, "tail": tail}, False
    finally:
        try:
            _timer.cancel()
        except Exception:
            pass

    if result is None:
        return {"ok": False, "fallback": True, "error": "VPS worker 未返回结果",
                "tail": tail, "rc": proc.returncode}, False
    result.setdefault("detail", {})
    result["detail"].setdefault("tail", tail)
    return result, False


def _move_staging(staging_id, category, name):
    """把暂存目录内容移到 EMBY/<分类>，返回入库后的目录名。"""
    cat = str(category or "").strip()
    if cat not in categories.CATEGORIES:
        raise RuntimeError("未知分类：%s" % cat)
    target_parent = pan123.ensure_folder_path("0", "EMBY/" + categories.rel(cat).strip("/"))
    items = pan123._list_dir(staging_id)
    if not items:
        raise RuntimeError("123 暂存目录为空")
    dirs = [i for i in items if int(i.get("Type") or 0) == 1]
    files = [i for i in items if int(i.get("Type") or 0) != 1]
    if len(items) == 1 and dirs:
        fid = int(dirs[0].get("FileId") or 0)
        actual = _safe_name(dirs[0].get("FileName") or name)
        if not pan123.move_files([fid], target_parent):
            raise RuntimeError("移动 123 文件夹失败")
        return actual
    actual = _safe_name(name or (files[0].get("FileName") if files else "") or "qbt_download")
    actual = os.path.splitext(actual)[0] if len(files) == 1 else actual
    sub = pan123.ensure_folder(target_parent, actual)
    ids = [int(i.get("FileId") or 0) for i in items]
    if not pan123.move_files(ids, sub):
        raise RuntimeError("移动 123 文件失败")
    return actual


def run_job(job_id, url, name, category, dry_run=False, cancel=None):
    """后台任务入口：VPS qBittorrent 下载 + 直传 123 + 入库。"""
    jid = int(job_id)
    if dry_run:
        return {"ok": True, "msg": "预演：VPS qBittorrent 磁力下载", "url": url,
                "name": name, "category": category, "dry_run": True}
    if not enabled():
        return _fail(jid, "VPS qBittorrent 未启用（QBT_VPS_ENABLED）", {"phase": "config"})
    # D-13 / R2：配置缺失前置校验，返回可读错误并允许回退 CD2（下载阶段失败才回退）。
    # R2：缺失键名全部列出，且不允许静默连到别的主机/默认用户。
    try:
        require_config()
    except RuntimeError as e:
        # P2：文案必须与实际门控一致——CD2 离线回退未启用时不要谎称会自动回退。
        _cd2_on = str(config.g("CD2_OFFLINE_ENABLED", "0")).strip().lower() in (
            "1", "true", "yes", "on")
        _tail = ("或将自动回退 CD2 离线下载" if _cd2_on
                 else "CD2 离线回退未启用（CD2_OFFLINE_ENABLED=0）")
        return _fail(jid, "%s；无法使用 qBittorrent 下载，请先配置 QBT_VPS_*；%s" % (e, _tail),
                     {"phase": "config"}, fallback=True)
    staging_root = _g("QBT_VPS_STAGING", "EMBY/_subhub_qbt").strip("/")
    staging = "%s/%s" % (staging_root, jid)
    detail = {"phase": "submit", "url": url, "name": name, "category": category,
              "staging": staging, "started": time.time()}
    _update(jid, "提交磁力到 VPS qBittorrent…", detail)

    result, stopped = _run_worker(jid, url, name, staging, cancel=cancel)
    if stopped:
        return {"ok": False, "stopped": True, "msg": "已停止 VPS qBittorrent 任务",
                "detail": detail}
    if not result.get("ok"):
        return _fail(jid, result.get("error") or "VPS qBittorrent 失败",
                     dict(detail, worker=result))

    staging_id = result.get("staging_id")
    files = result.get("files") or []
    if not staging_id:
        # A-09/D-05：staging_id 为空→直接失败且不回退 CD2（下载已成功，重下无意义），
        # 保留远端 staging 以便重试。
        return _fail(jid, "未获得暂存目录 ID（staging_id 为空），保留远端结果待重试",
                     dict(detail, worker=result), fallback=False)
    detail.update({"phase": "move", "staging_id": staging_id,
                   "files": [f.get("name") for f in files]})
    _update(jid, "下载完成，整理入库…", detail)
    try:
        actual_name = _move_staging(staging_id, category,
                                    name or (files[0].get("name") if files else ""))
    except Exception as e:
        # A-09/D-05：移动失败不回退 CD2、不删 staging，保留以便重试。
        return _fail(jid, "移动到 EMBY 分类失败：%s" % e,
                     dict(detail, worker=result), fallback=False)

    detail.update({"phase": "normalize", "moved": actual_name})
    _update(jid, "规范化入库…", detail)
    mf = RenameManifest(kind="auto_transfer", title="%s/%s" % (category, actual_name),
                        category=category, target=actual_name, job_id=jid)
    norm = normalize.reorganize_show(category, actual_name, recorder=mf.record)
    sres = strm.trigger_and_wait(category, actual_name)  # D-09：超时走 STRM_WAIT_TIMEOUT(默认300s)
    norm_ok = bool(norm.get("ok"))
    strm_ok = bool(sres.get("ok"))
    ok = norm_ok and strm_ok
    mf.finish(ok=ok)
    if ok:
        # A-09/D-06：仅在完全成功后清理 staging；部分失败保留以便重试。
        try:
            pan123.trash_item({"FileId": int(staging_id), "Type": 1,
                               "FileName": str(jid), "parentFileId": 0})
        except Exception:
            pass
    out = {"ok": ok, "normalize": norm, "strm": sres,
           "target": "/123云盘/EMBY/" + categories.rel(category).strip("/") + "/" + actual_name,
           "manifest_id": mf.id,
           "detail": dict(detail, worker=result, normalize_ok=norm_ok,
                          strm_ok=strm_ok, manifest_id=mf.id)}
    if not ok:
        # A-09/D-06：文件已下载并移动入库，但 normalize/strm 部分失败→标 partial（非假成功，
        # 也不回退 CD2 重下），stage 指明失败环节。
        out["partial"] = True
        out["fallback"] = False
        out["error"] = "规范化或 strm 部分失败（已入库，待补齐）"
        out["stage"] = "normalize" if not norm_ok else "strm"
    return out


def _staging_root():
    return _g("QBT_VPS_STAGING", "EMBY/_subhub_qbt").strip("/")


def _trash_staging(staging_id):
    """尽力删除一个 123 暂存目录；失败静默（保留以便人工/重试）。"""
    try:
        pan123.trash_item({"FileId": int(staging_id), "Type": 1,
                           "FileName": str(staging_id), "parentFileId": 0})
        return True
    except Exception as e:
        try:
            log.err("qbt.staging_trash", e, str(staging_id))
        except Exception:
            pass
        return False


def cleanup_staging_ttl(max_age_hours=None):
    """D-06：清理 EMBY/_subhub_qbt 下无活动 job 的孤儿暂存目录。

    - 只删「暂存目录名=job_id」且该 job 不存在或已终态（非 running/queued/pending）的目录；
    - 超过 TTL（QBT_STAGING_TTL_HOURS，默认 72h）的终态目录才清，避免误删刚完成待核对内容；
    - 由启动/定时任务调用，解决进程重启/超时/移动失败残留。
    返回清理数量。
    """
    try:
        hours = float(max_age_hours if max_age_hours is not None
                      else (_g("QBT_STAGING_TTL_HOURS", "72") or 72))
    except Exception:
        hours = 72.0
    cutoff = time.time() - max(0.0, hours) * 3600.0
    root = _staging_root()
    try:
        fid = pan123.ensure_folder_path("0", root)
    except Exception as e:
        try:
            log.err("qbt.staging_cleanup.root", e, root)
        except Exception:
            pass
        return 0
    try:
        items = pan123._list_dir(fid)
    except Exception as e:
        # D3-P2：旧实现静默 return 0，暂存目录会一直堆在 123 上却看不到任何信号。
        try:
            log.warn("qbt.staging_cleanup.list", e, root)
        except Exception:
            pass
        return 0
    # D3-02 同口径：列举被截断时只能看到部分目录，按「清理了 0 个」返回会让人以为
    # 没有孤儿；明确记一条告警。
    try:
        if pan123.last_list_truncated():
            log.warn("qbt.staging_cleanup.truncated", None,
                     "root=%s 列举触达页数上限，本轮只处理已看到的部分" % root)
    except Exception:
        pass
    # job id -> (status, ts)
    jobs = {}
    try:
        for j in db.list_jobs(1000):
            jobs[str(j.get("id"))] = (str(j.get("status") or ""), float(j.get("ts") or 0))
    except Exception:
        pass
    removed = 0
    failed = 0
    for it in items or []:
        try:
            if int(it.get("Type") or 0) != 1:
                continue
            nm = str(it.get("FileName") or "")
            st_ts = jobs.get(nm)
            if st_ts is not None:
                status, ts = st_ts
                if status in ("running", "queued", "pending"):
                    continue  # 活动任务，保留
                if ts and ts > cutoff:
                    continue  # 未过 TTL，保留
            # 无对应 job（真孤儿）也清理
            if _trash_staging(it.get("FileId") or 0):
                removed += 1
            else:
                failed += 1
        except Exception as e:
            failed += 1
            try:
                log.warn("qbt.staging_cleanup.item", e, str(it.get("FileName") or ""))
            except Exception:
                pass
    if failed:
        try:
            log.warn("qbt.staging_cleanup.partial", None,
                     "root=%s 清理 %d 个，失败 %d 个" % (root, removed, failed))
        except Exception:
            pass
    return removed
