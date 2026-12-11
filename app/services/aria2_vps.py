"""VPS aria2-pro 磁力链路：SSH 部署 worker → stdin 传 payload → 解析 stage。

链路：NAS 端只做编排与进度落库，实际「下载 → 重命名 → 123 直传」都在 VPS 上完成
（`services/aria2_worker.py` 经 SSH 部署为 `ARIA2_VPS_WORKER` 后执行）。

安全约定：
- 123 access token 只经 **stdin** 传给 worker，不出现在本地 argv / 进程列表。
- SSH 参数复用 qbt_vps 风格（BatchMode、ConnectTimeout、-i 私钥）。
- 失败不静默回退 CD2：`fallback` 恒为 False，由 magnet_download 直接落失败。
"""
import json
import hashlib
import re
import os
import queue
import shlex
import subprocess
import threading
import time

from core import config, db, log
from services import common

_DEPLOYED = {}
_DEPLOY_LOCK = threading.Lock()
_WORKER_LOCAL = os.path.join(os.path.dirname(os.path.abspath(__file__)), "aria2_worker.py")
# v2.30.2：CD2 客户端也随 worker 一起部署到 VPS，供 cd2 上传模式调用
_CD2_LOCAL = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                          "integrations", "cd2.py")
_DEFAULT_WORKER = "/opt/aria2/aria2_job.py"


def _g(key, default=""):
    try:
        v = str(config.g(key, default) or "").strip()
    except Exception:
        v = ""
    return v or default


def _explicit_blank(key, default=""):
    """区分「未设置」与「显式置空」：显式置空视为缺失，避免回落到默认值。"""
    try:
        raw = config.g(key, None)
    except Exception:
        return False
    if raw is None:
        return False
    return str(raw).strip() == "" and bool(default)


def _num(key, default):
    return common.num(key, default)


def enabled():
    return _g("ARIA2_VPS_ENABLED", "0") == "1"


_REQUIRED_KEYS = (
    ("ARIA2_VPS_SSH_HOST", "VPS SSH 主机", ""),
    ("ARIA2_VPS_SSH_USER", "VPS SSH 用户", ""),
    ("ARIA2_VPS_SSH_KEY", "VPS SSH 私钥路径", ""),
    ("ARIA2_VPS_WORKER", "VPS worker 脚本路径", _DEFAULT_WORKER),
)


def check_required_config():
    """返回缺失的关键配置键名列表（空表示齐备）。"""
    missing = []
    for key, _label, default in _REQUIRED_KEYS:
        if not _g(key, default) or _explicit_blank(key, default):
            missing.append(key)
    return missing


def require_config():
    missing = check_required_config()
    if missing:
        labels = "、".join("%s（%s）" % (k, dict((a, b) for a, b, _d in _REQUIRED_KEYS)[k])
                           for k in missing)
        raise RuntimeError(
            "VPS aria2 已启用（ARIA2_VPS_ENABLED=1）但缺少关键配置：%s；"
            "请在 .env 中补齐后重试（不会回退到其它主机）" % labels)
    return True


def _abs_path(key, default):
    v = _g(key, default)
    if not str(v).startswith("/"):
        raise RuntimeError("配置 %s 必须是绝对路径（以 / 开头），当前为 %r" % (key, v))
    return v


def _ssh_args():
    require_config()
    # D3-P2-（host key）：默认 accept-new（首次自动记录，后续不匹配即拒），
    # 可通过 ARIA2_VPS_SSH_STRICT=1 要求严格校验已记录主机密钥。
    _strict = str(_g("ARIA2_VPS_SSH_STRICT", "") or "").strip().lower() in ("1", "true", "yes", "on")
    if _strict:
        _hk_args = ["-o", "StrictHostKeyChecking=yes"]
    else:
        _hk_args = ["-o", "StrictHostKeyChecking=accept-new"]
    args = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=20"] + _hk_args + [
            "-p", _g("ARIA2_VPS_SSH_PORT", "10022")]
    key = _g("ARIA2_VPS_SSH_KEY", "")
    if key:
        args += ["-i", key]
    # B-1：用 -- 终止选项解析，防止 user/host 以 - 开头被 ssh getopt 当作选项（ProxyCommand 注入）。
    args += ["--", "%s@%s" % (_g("ARIA2_VPS_SSH_USER", ""), _g("ARIA2_VPS_SSH_HOST", ""))]
    return args


def worker_source():
    """读取本仓库内的 worker 源码（部署到 VPS 的内容）。"""
    with open(_WORKER_LOCAL, "r", encoding="utf-8") as f:
        return f.read()


def cd2_source():
    """读取本仓库内的 CD2 客户端源码（随 worker 一起部署到 VPS）。"""
    with open(_CD2_LOCAL, "r", encoding="utf-8") as f:
        return f.read()


def deploy_worker(force=False, timeout=90):
    """把 worker 源码与 CD2 客户端经 **一次** SSH 会话写到 VPS（均 0600）；同内容只部署一次。

    v2.30.2：cd2 上传模式需要 VPS 上有 integrations/cd2.py，故与 worker 一并部署到
    worker 同目录下的 cd2.py（默认 /opt/aria2/cd2.py）。
    """
    try:
        require_config()
        src = worker_source()
        cd2src = cd2_source()
        worker = _abs_path("ARIA2_VPS_WORKER", _DEFAULT_WORKER)
        cd2_remote = os.path.join(os.path.dirname(worker), "cd2.py")
        key = (_g("ARIA2_VPS_SSH_HOST", ""), worker,
               hashlib.sha256(src.encode("utf-8")).hexdigest(),
               hashlib.sha256(cd2src.encode("utf-8")).hexdigest())
        with _DEPLOY_LOCK:
            if not force and _DEPLOYED.get(key):
                return {"ok": True, "deployed": False, "path": worker, "cd2_path": cd2_remote}
            script = (
                "set -e\n"
                "mkdir -p %s\n"
                "cat > %s <<'SUBHUB_ARIA2_WORKER_EOF'\n%s\nSUBHUB_ARIA2_WORKER_EOF\n"
                "chmod 600 %s\n"
                "cat > %s <<'SUBHUB_ARIA2_CD2_EOF'\n%s\nSUBHUB_ARIA2_CD2_EOF\n"
                "chmod 600 %s\n"
                "echo SUBHUB_ARIA2_DEPLOYED\n"
            ) % (shlex.quote(os.path.dirname(worker)), shlex.quote(worker),
                 src.rstrip("\n"), shlex.quote(worker),
                 shlex.quote(cd2_remote), cd2src.rstrip("\n"), shlex.quote(cd2_remote))
            r = subprocess.run(_ssh_args(), input=script, text=True,
                               capture_output=True, timeout=timeout)
            out = ((r.stdout or "") + (r.stderr or "")).strip()
            if r.returncode != 0 or "SUBHUB_ARIA2_DEPLOYED" not in (r.stdout or ""):
                return {"ok": False, "error": "worker 部署失败：%s" % (out[-300:] or ("退出码 %s" % r.returncode)),
                        "path": worker, "cd2_path": cd2_remote}
            _DEPLOYED[key] = True
            return {"ok": True, "deployed": True, "path": worker, "cd2_path": cd2_remote,
                    "bytes": len(src), "cd2_bytes": len(cd2src)}
    except Exception as e:
        return {"ok": False, "error": "worker 部署异常：%s" % e}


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


def _progress_message(p):
    stage = p.get("stage")
    if stage == "downloading":
        return "VPS aria2 下载中 %s%%（%s / %s，%s/s）" % (
            p.get("pct", 0), _fmt(p.get("downloaded")), _fmt(p.get("size")),
            _fmt(p.get("speed")))
    if stage == "renaming":
        return "下载完成，重命名：%s" % (p.get("file") or "")
    if stage == "uploading":
        return "上传 123：%s（%s）" % (p.get("file") or "", _fmt(p.get("size")))
    return p.get("msg") or "VPS aria2 处理中"


# D3-22：worker 的 stdout/错误里可能回带 payload（含 123 access token、CD2 token、
# rpc secret 等敏感值）——例如 argparse 报错会把 argv 里 "--qbt-pass ..." 回显，
# 或异常栈把 cfg 打出来。落日志/回显前统一把这些敏感键的值替换成 ***。
_SECRET_KEYS = ("token", "cd2_token", "rpc_secret", "qbt-pass", "qbt_pass",
                "password", "passwd", "cookie", "secret", "authorization")


def _redact(text):
    try:
        t = str(text)
    except Exception:
        return ""
    # 形如 "key": "value" 的 JSON 片段
    def _json_sub(m):
        return '%s***' % m.group(1)
    try:
        t = re.sub(r'("(?:%s)[^"]*"\s*:\s*)"(?:[^"\\]|\\.)*"' % "|".join(_SECRET_KEYS),
                   _json_sub, t)
    except Exception:
        pass
    # --key value 形式
    for k in _SECRET_KEYS:
        t = re.sub(r"(--%s)\s+\S+" % re.escape(k), r"\1 ***", t, flags=re.I)
    return t


def _build_payload(job_id, source, kind, category, show, year, season, episode,
                   quality, ext, target_name, token, token_exp,
                   name_map=None, pack=False):
    return {
        "job_id": int(job_id),
        "source": source,
        "kind": kind,
        "category": category,
        "show": show,
        "year": year,
        "season": int(season or 1),
        "episode": int(episode or 1),
        "quality": quality,
        "ext": ext,
        "target_name": target_name,
        "token": token,
        "token_exp": float(token_exp or 0),
        "download_root": _abs_path("ARIA2_VPS_DOWNLOAD_ROOT", "/opt/aria2/downloads"),
        "rpc_url": _g("ARIA2_VPS_RPC_URL", "http://127.0.0.1:6800"),
        "rpc_secret_file": _abs_path("ARIA2_VPS_RPC_SECRET_FILE", "/opt/aria2/rpc-secret"),
        "poll": int(_num("ARIA2_VPS_POLL", 5)),
        "timeout": int(_num("ARIA2_VPS_TIMEOUT", 21600)),
        "emby_cid": _g("EMBY_CID", "6543013"),
        # v2.30.2：上传方式与 CD2 复制参数
        "upload_mode": _g("ARIA2_VPS_UPLOAD_MODE", "cd2"),
        "cd2_base": _g("ARIA2_VPS_CD2_BASE", "http://127.0.0.1:19798"),
        "cd2_token": _g("ARIA2_VPS_CD2_TOKEN", ""),
        "cd2_root": _g("ARIA2_VPS_CD2_ROOT", "/123云盘/EMBY"),
        "cd2_timeout": int(_num("ARIA2_VPS_CD2_TIMEOUT", 900)),
        "cd2_local_root": _g("ARIA2_VPS_CD2_LOCAL_ROOT", "/aria2-downloads"),
        # v2.31.0：整季包（一个 magnet 含多集）逐文件重命名映射
        "pack": bool(pack),
        # v2.31.31：远端磁盘守护（预检 + 收尾回收）
        "min_free_gb": float(_num("ARIA2_VPS_MIN_FREE_GB", 5)),
        "keep_downloads": str(_g("ARIA2_VPS_KEEP_DOWNLOADS", "0")).strip() in ("1", "true", "yes"),
        "clean_on_fail": str(_g("ARIA2_VPS_CLEAN_ON_FAIL", "1")).strip() in ("1", "true", "yes"),
        # 停滞检测：0 进度超过该秒数即放弃（默认 30 分钟），避免无种子的磁力占槽 6 小时
        "stall_sec": float(_num("ARIA2_VPS_STALL_MIN", 30)) * 60.0,
        "name_map": [
            {"src": str(x.get("src") or ""), "dst": str(x.get("dst") or ""),
             "label": str(x.get("label") or "")}
            for x in (name_map or []) if isinstance(x, dict) and x.get("src")
        ],
    }


_ALREADY_RE = re.compile(r"already\s+registered|already\s+exists|duplicate\s+torrent|"
                          r"\u5df2\u5b58\u5728|\u5df2\u5728\u961f\u5217", re.I)


def _already_registered(err):
    """判断 worker 报错是否为"同 info_hash 已在队列"的幂等信号。"""
    try:
        return bool(err) and bool(_ALREADY_RE.search(str(err)))
    except Exception:
        return False


# 环境/运维类失败（不是"没找到资源"，不该累加订阅 fail_count）。
# 线上实测：VPS /opt/aria2/downloads 堆积 43G 塞满磁盘后，所有磁力下载报
# "Write disk cache flush failure"，被当成内容失败 → 每条订阅 fail_count++ →
# 指数退避到 720 分钟，形成大面积 nosource 假象。
_INFRA_RE = re.compile(
    r"no\s+space\s+left|disk\s+cache\s+flush|disk\s+full|quota\s+exceeded|"
    r"read-only\s+file\s+system|permission\s+denied|"
    r"connection\s+refused|connection\s+timed\s+out|network\s+is\s+unreachable|"
    r"host\s+key\s+verification\s+failed|too\s+many\s+authentication\s+failures|"
    r"\u78c1\u76d8|\u7a7a\u95f4\u4e0d\u8db3|\u53ea\u8bfb|\u6743\u9650\u4e0d\u8db3",
    re.I)

# 磁盘满等环境故障的全局冷却：命中后一段时间内不再 SSH 提交，
# 避免 55 条订阅逐条撞同一个坏环境（每条都要一次 SSH + 一次失败记账）。
_INFRA_UNTIL = {"ts": 0.0}
_INFRA_LK = threading.Lock()


def _infra_error(err):
    """worker 报错是否属于环境类失败。"""
    try:
        return bool(err) and bool(_INFRA_RE.search(str(err)))
    except Exception:
        return False


def _infra_cooldown_min():
    return max(1.0, _num("ARIA2_INFRA_COOLDOWN_MIN", 30))


def infra_blocked():
    """当前是否处于环境故障冷却窗口；返回 (blocked, 剩余秒)。"""
    with _INFRA_LK:
        left = float(_INFRA_UNTIL.get("ts") or 0) - time.time()
    return (left > 0), max(0, int(left))


def _infra_trip():
    """标记环境故障，进入冷却窗口。"""
    mins = _infra_cooldown_min()
    with _INFRA_LK:
        _INFRA_UNTIL["ts"] = time.time() + mins * 60.0
    return int(mins * 60)


def infra_clear():
    """人工恢复后清除冷却（供 API/自检调用）。"""
    with _INFRA_LK:
        _INFRA_UNTIL["ts"] = 0.0


def run_job(job_id, source, kind, category, show, year, season, episode,
            quality, ext, target_name, token, token_exp, cancel=None,
            name_map=None, pack=False):
    """跑远端 aria2 worker。返回 {ok, ...}；失败带 fallback=False（不回退 CD2）。"""
    jid = int(job_id)
    if not enabled():
        return {"ok": False, "fallback": False,
                "error": "VPS aria2 未启用（ARIA2_VPS_ENABLED=0）"}
    try:
        require_config()
    except RuntimeError as e:
        return {"ok": False, "fallback": False, "error": str(e)}

    # 环境故障冷却期内直接短路：不 SSH、不提交、不计订阅失败。
    _blocked, _left = infra_blocked()
    if _blocked:
        return {"ok": False, "fallback": False, "infra": True,
                "error": "VPS 环境故障冷却中（剩余 %d 秒，磁盘/权限类问题），已跳过下载" % _left}

    dep = deploy_worker()
    if not dep.get("ok"):
        return {"ok": False, "fallback": False, "error": dep.get("error") or "worker 部署失败"}
    worker = dep.get("path") or _abs_path("ARIA2_VPS_WORKER", _DEFAULT_WORKER)

    try:
        payload = _build_payload(jid, source, kind, category, show, year, season,
                                 episode, quality, ext, target_name, token, token_exp,
                                 name_map=name_map, pack=pack)
    except Exception as e:
        return {"ok": False, "fallback": False, "error": "payload 构造失败：%s" % e}

    timeout = max(1, int(_num("ARIA2_VPS_TIMEOUT", 21600)))
    detail = {"phase": "aria2_submit", "worker": worker}
    try:
        common.update_job(jid, "提交磁力到 VPS aria2…", detail)
    except Exception:
        pass

    try:
        proc = subprocess.Popen(_ssh_args() + ["python3", worker],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, bufsize=1)
    except Exception as e:
        return {"ok": False, "fallback": False, "error": "无法启动 aria2 worker：%s" % e}

    try:
        proc.stdin.write(json.dumps(payload, ensure_ascii=False))
        proc.stdin.write("\n")
        proc.stdin.flush()
        proc.stdin.close()
    except Exception:
        pass

    q = queue.Queue()

    def _reader():
        try:
            for line in proc.stdout:
                q.put(line)
        except Exception:
            pass
        finally:
            q.put(None)

    threading.Thread(target=_reader, name="aria2-worker-%d" % jid, daemon=True).start()

    deadline = time.time() + timeout
    result = None
    tail = []
    while True:
        remain = deadline - time.time()
        if remain <= 0:
            _kill(proc)
            _cancel_remote(detail)
            return {"ok": False, "fallback": False, "timeout": True,
                    "error": "VPS aria2 任务超时（%d 秒）" % timeout,
                    "detail": dict(detail, tail=tail)}
        try:
            line = q.get(timeout=min(1.0, remain))
        except queue.Empty:
            if cancel and cancel():
                _kill(proc)
                _cancel_remote(detail)
                return {"ok": False, "stopped": True,
                        "error": "已停止 VPS aria2 任务", "detail": detail}
            continue
        if line is None:
            break
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            tail.append(_redact(line[:300]))
            if len(tail) > 12:
                tail.pop(0)
            continue
        if "ok" in msg:
            result = msg
            continue
        if msg.get("stage"):
            detail = dict(msg)
            detail["worker"] = worker
            try:
                common.update_job(jid, _progress_message(msg), detail)
            except Exception:
                pass

    try:
        proc.wait(timeout=30)
    except Exception:
        _kill(proc)

    if result is None:
        return {"ok": False, "fallback": False,
                "error": "VPS aria2 worker 未返回结果",
                "detail": dict(detail, tail=tail, rc=proc.returncode)}
    if not result.get("ok"):
        _err = str(result.get("error") or "")
        # 停滞（无种子/0 进度）：不占槽、不累加订阅失败次数，按"本轮跳过"处理。
        if result.get("stalled"):
            log.warn("aria2.stall", "job %s 无下载进度，已放弃：%s" % (jid, _err[:160]))
            return {"ok": False, "skipped": True, "stalled": True, "fallback": False,
                    "error": _err or "磁力无下载进度（可能无可用种子）",
                    "detail": dict(detail, worker=result)}
        # 幂等信号：torrent 已在 aria2 队列（同 info_hash 重复 add）。
        # 这不是失败，而是"已在下载"，标记 skipped 让上层不计失败、不推进退避。
        if _already_registered(_err):
            log.warn("aria2.worker", "job %s 已在队列，按跳过处理：%s" % (jid, _err[:160]))
            return {"ok": False, "skipped": True, "fallback": False,
                    "error": _err or "InfoHash 已在 aria2 队列",
                    "detail": dict(detail, worker=result)}
        # worker 自己已判定的环境类失败，或文案命中磁盘/权限/网络特征。
        if result.get("infra") or _infra_error(_err):
            _cool = _infra_trip()
            log.warn("aria2.infra", "job %s 环境故障，进入 %d 秒冷却：%s"
                     % (jid, _cool, _err[:160]))
            return {"ok": False, "infra": True, "fallback": False,
                    "error": _err or "VPS 环境故障（磁盘/权限/网络）",
                    "detail": dict(detail, worker=result)}
        log.err("aria2.worker", None, "job %s: %s" % (jid, _err))
        return {"ok": False, "fallback": False,
                "error": _err or "VPS aria2 失败",
                "detail": dict(detail, worker=result)}
    result.setdefault("detail", {})
    result["detail"].setdefault("worker", {})
    result["detail"]["worker"].update({"file_id": result.get("file_id"),
                                       "size": result.get("size")})
    return result


def _kill(proc):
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


def _cancel_remote(detail):
    """超时/取消时在 VPS 端停掉 aria2 任务并回收目录。

    历史事故：_kill(proc) 只杀本地 ssh 进程，远端 aria2c 继续下载并上传，
    造成重复上传 + VPS 磁盘堆积（曾把 /opt/aria2/downloads 撑到 43G 撑满根盘）。
    这里通过 SSH 到 VPS：按 RPC 对属于本 job 目录的 gid 执行 forceRemove，
    再删掉 job_<id> 目录。尽力而为，失败不影响返回。
    """
    if not detail:
        return
    download_root = str(detail.get("download_root") or "/opt/aria2/downloads").rstrip("/")
    jid = str(detail.get("job_id") or "")
    rpc_url = str(detail.get("rpc_url") or "").strip()
    secret_file = str(detail.get("rpc_secret_file") or "/opt/aria2/rpc-secret")
    safe_jid = "".join(ch for ch in jid if ch.isalnum() or ch in "-_")
    job_dir = os.path.join(download_root, "job_" + safe_jid) if safe_jid else ""
    parts = ["set -e"]
    if rpc_url:
        rpc_script = (
            "import sys,json,urllib.request\n"
            "secret,url,job=sys.argv[1],sys.argv[2],sys.argv[3]\n"
            "def call(m,p):\n"
            "    params=([\"token:\"+secret] if secret else [])+p\n"
            "    data=json.dumps({'jsonrpc':'2.0','id':'x','method':m,'params':params}).encode()\n"
            "    req=urllib.request.Request(url,data=data,headers={'Content-Type':'application/json'})\n"
            "    return json.loads(urllib.request.urlopen(req,timeout=8).read())\n"
            "gids=[]\n"
            "for m in ('aria2.tellActive','aria2.tellWaiting'):\n"
            "    try:\n"
            "        r=call(m, [] if m=='aria2.tellActive' else [0,1000])\n"
            "        gids+=[x.get('gid') for x in (r or {}).get('result',[]) or [] if x.get('gid')]\n"
            "    except Exception: pass\n"
            "for g in gids:\n"
            "    try:\n"
            "        st=call('aria2.tellStatus',[g,['dir']])\n"
            "        d=(st or {}).get('result',{}).get('dir','')\n"
            "        if job and job in d: call('aria2.forceRemove',[g])\n"
            "    except Exception: pass\n"
        )
        parts.append(
            'SECRET=$(cat %s 2>/dev/null); '
            'python3 -c %s "$SECRET" %s %s 2>/dev/null || true'
            % (shlex.quote(secret_file), shlex.quote(rpc_script),
               shlex.quote(rpc_url.rstrip('/') + '/jsonrpc'), shlex.quote(safe_jid)))
    if job_dir:
        parts.append("rm -rf %s" % shlex.quote(job_dir))
    script = "\n".join(parts) + "\n"
    try:
        r = subprocess.run(_ssh_args() + ["bash", "-s"], input=script, text=True,
                           capture_output=True, timeout=60)
        if r.returncode != 0:
            # D3-P2：旧实现整体 except: pass。远端清理失败时本地已经放弃任务，
            # 远端 aria2c 会继续下载并上传（重复入库 + VPS 磁盘堆积），必须留痕。
            try:
                log.warn("aria2.cancel_remote.rc", None, "job=%s rc=%s err=%s" % (
                    safe_jid, r.returncode, (r.stderr or "")[:300]))
            except Exception:
                pass
    except Exception as e:
        try:
            log.warn("aria2.cancel_remote", e, "job=%s" % safe_jid)
        except Exception:
            pass

def test_ssh(timeout=None):
    """SSH 连通性自检（配置缺失时返回可读错误，不抛）。"""
    try:
        base = _ssh_args()
    except Exception as e:
        return {"ok": False, "error": "SSH 配置错误：%s" % e}
    try:
        to = float(timeout if timeout is not None else 15)
    except Exception:
        to = 15.0
    try:
        r = subprocess.run(base + ["echo subhub-aria2-ok"], capture_output=True,
                           text=True, timeout=max(1.0, to))
    except subprocess.TimeoutExpired:
        return {"ok": False, "timeout": True, "error": "SSH 连接超时（%.0fs）" % to}
    except Exception as e:
        return {"ok": False, "error": "SSH 执行失败：%s" % e}
    ok = r.returncode == 0 and "subhub-aria2-ok" in (r.stdout or "")
    return {"ok": ok, "returncode": r.returncode,
            "error": "" if ok else ((r.stderr or r.stdout or "")[-300:] or "退出码 %s" % r.returncode)}
