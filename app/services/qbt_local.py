"""本机 qBittorrent 磁力下载服务（唯一磁力后端）。

链路：登录 NAS 本机 qBittorrent WebUI → 添加 magnet 到 `<QBT_LOCAL_SAVE_DIR>/job_<jid>`
→ 轮询进度 → 下载完成后停种 → 按命名计划把文件移入转移专用目录
（`QBT_LOCAL_TRANSFER_DIR`，由 CD2 监视并上传 123）→ 删除 qB 种子 → 清理空的临时目录。

不调用任何云盘接口；qB 不可用时给出可读中文错误，不回退到其它链路。
凭据只从 `.env`（core.config）读取，任何消息、detail 与日志都不含密码。
"""
import base64
import errno
import http.client
import json
import os
import re
import shutil
import time
import urllib.error
import urllib.parse
import urllib.request

from core import categories, config, db, log

_BTIH_RE = re.compile(r"urn:btih:([0-9A-Fa-f]{40}|[A-Za-z2-7]{32})", re.I)
_VIDEO_EXTS = frozenset((
    "mkv", "mp4", "avi", "mov", "ts", "m2ts", "mts", "wmv", "flv", "rmvb", "rm",
    "webm", "mpg", "mpeg", "m4v", "vob", "iso", "divx", "asf", "f4v", "ogv", "3gp",
))
_COOKIE_ATTRS = frozenset((
    "path", "domain", "expires", "max-age", "samesite", "secure", "httponly", "version",
))
_REQUIRED_KEYS = ("QBT_LOCAL_URL", "QBT_LOCAL_SAVE_DIR", "QBT_LOCAL_DOWNLOAD_DIR",
                  "QBT_LOCAL_TRANSFER_DIR")
_ACTIVE_STATUSES = frozenset(("queued", "pending", "running", "stopping"))
# qB 报告的出错状态：出现即停止并清理。
_ERROR_STATES = frozenset(("error", "missingFiles"))


class _QbtError(Exception):
    """qB 业务层错误（登录失败、响应无法解析等），消息可直接展示给用户。"""


class _QbtHttpError(Exception):
    """qB 返回 4xx/5xx。status 为状态码，text 为响应正文前 120 字符。"""

    def __init__(self, status, text=""):
        self.status = int(status)
        self.text = str(text or "")[:120]
        super(_QbtHttpError, self).__init__(
            "HTTP %d%s" % (self.status, (": " + self.text) if self.text else ""))


_NET_ERRORS = (urllib.error.URLError, OSError, http.client.HTTPException,
               _QbtError, _QbtHttpError)


def _status_or_none(resp):
    """取响应状态码；取不到时返回 None（登录等场景须 fail-closed）。"""
    for attr in ("status", "code"):
        v = getattr(resp, attr, None)
        if v is not None:
            try:
                return int(v)
            except (TypeError, ValueError):
                pass
    try:
        return int(resp.getcode())
    except Exception:
        return None


def _status(resp):
    """取响应状态码；取不到时按 200 处理（沿用既有调用方语义）。"""
    st = _status_or_none(resp)
    return 200 if st is None else st


def _read(resp):
    """读出响应正文（文本）；无论真假响应对象都安全关闭。"""
    try:
        body = resp.read()
    finally:
        try:
            resp.close()
        except Exception:
            pass
    if isinstance(body, bytes):
        return body.decode("utf-8", "replace")
    return str(body or "")


def _cookie_from(headers):
    """从 Set-Cookie 头提取需要回传的 name=value（丢弃 path/expires 等属性）。"""
    try:
        got = headers.get_all("Set-Cookie")
    except Exception:
        got = None
    if got is None:
        try:
            v = headers.get("Set-Cookie")
        except Exception:
            v = None
        got = [v] if v else []
    pairs = []
    for raw in got:
        for part in str(raw or "").split(";"):
            part = part.strip()
            if "=" not in part:
                continue
            k, v = part.split("=", 1)
            k = k.strip()
            if not k or k.lower() in _COOKIE_ATTRS:
                continue
            pairs.append("%s=%s" % (k, v.strip()))
    return "; ".join(pairs)


class _QbtClient(object):
    """qBittorrent WebUI v2 客户端（登录、add、info、files、stop/start、delete）。"""

    def __init__(self, base=None, user=None, passwd=None, opener=None):
        self.base = str(base if base is not None
                         else config.g("QBT_LOCAL_URL", "")).rstrip("/")
        self.user = user if user is not None else config.g("QBT_LOCAL_USER", "")
        self.passwd = passwd if passwd is not None else config.g("QBT_LOCAL_PASS", "")
        self.opener = opener
        self._cookie = ""
        self._default_opener = None

    def _opener(self):
        if self.opener is not None:
            return self.opener
        if self._default_opener is None:
            self._default_opener = urllib.request.build_opener()
        return self._default_opener

    def _open(self, req, timeout=30):
        """发出请求；qB WebUI 要求带 Referer，登录后带 SID Cookie。"""
        req.add_header("Referer", self.base + "/")
        if self._cookie:
            req.add_header("Cookie", self._cookie)
        try:
            return self._opener().open(req, timeout=timeout)
        except urllib.error.HTTPError as e:
            # HTTPError 本身即响应对象（.status/.read()/.headers）：按响应返回，
            # 4xx/5xx 交给调用方按状态码处理（stop→pause 回退、登录 403 等）。
            return e

    def _checked(self, resp):
        """读正文；状态码 >= 400 时抛 _QbtHttpError。"""
        text = _read(resp)
        st = _status(resp)
        if st >= 400:
            raise _QbtHttpError(st, text)
        return text

    def _post(self, path, fields=None, timeout=30):
        data = urllib.parse.urlencode(fields or {}).encode("utf-8")
        req = urllib.request.Request(self.base + path, data=data, method="POST")
        return self._checked(self._open(req, timeout=timeout))

    def _get_json(self, path, params=None, timeout=30):
        url = self.base + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, method="GET")
        text = self._checked(self._open(req, timeout=timeout))
        try:
            return json.loads(text or "null")
        except ValueError:
            raise _QbtError("qBittorrent 返回了无法解析的响应：%s" % text[:120])

    def login(self):
        """登录 WebUI；成功返回 True，失败抛 _QbtError（凭据错误不外泄）。"""
        data = urllib.parse.urlencode({"username": self.user,
                                       "password": self.passwd}).encode("utf-8")
        req = urllib.request.Request(self.base + "/api/v2/auth/login", data=data, method="POST")
        resp = self._open(req)
        cookie = _cookie_from(getattr(resp, "headers", None))
        st = _status_or_none(resp)
        text = _read(resp)
        # qB 5.2.0（Web API 2.15）起登录成功为 204 + 空 body；旧版为 200 "Ok."。
        # 只认这两种成功形态：3xx（如反代 http→https）与 401/403 均不得视为已登录。
        # AuthSubnetWhitelist 认证绕过时亦返回 204，此时不需要 SID Cookie。
        if not ((st == 200 and text.strip() == "Ok.")
                or (st == 204 and text.strip() == "")):
            raise _QbtError("login failed")
        self._cookie = cookie
        return True

    def add(self, url, savepath, category="subhub"):
        """添加 magnet，返回 qB 响应文本（旧版成功为 "Ok."，5.3.1 为 JSON）。"""
        return self._post("/api/v2/torrents/add", {
            "urls": url, "savepath": savepath, "category": category,
            "autoTMM": "false", "paused": "false"})

    def info(self, info_hash):
        """按 hash 查种子；不存在返回 None。"""
        data = self._get_json("/api/v2/torrents/info", {"hashes": info_hash})
        if isinstance(data, list):
            for it in data:
                if isinstance(it, dict):
                    return it
            return None
        return data if isinstance(data, dict) else None

    def files(self, info_hash):
        """种子内文件列表 [{name, size, progress}]（name 相对 savepath）。"""
        data = self._get_json("/api/v2/torrents/files", {"hash": info_hash})
        if isinstance(data, list):
            return [f for f in data if isinstance(f, dict)]
        return []

    def _toggle(self, info_hash, primary, fallback):
        try:
            return self._post("/api/v2/torrents/" + primary, {"hashes": info_hash})
        except _QbtHttpError as e:
            if e.status != 404:
                raise
        # qB 5.x 用 stop/start，4.x 用 pause/resume：端点 404 时回退。
        return self._post("/api/v2/torrents/" + fallback, {"hashes": info_hash})

    def stop(self, info_hash):
        return self._toggle(info_hash, "stop", "pause")

    def start(self, info_hash):
        return self._toggle(info_hash, "start", "resume")

    def delete(self, info_hash, delete_files=False):
        return self._post("/api/v2/torrents/delete", {
            "hashes": info_hash,
            "deleteFiles": "true" if delete_files else "false"})


def enabled():
    """QBT_LOCAL_ENABLED=1 才启用；默认关闭。"""
    return str(config.g("QBT_LOCAL_ENABLED", "0") or "0").strip() == "1"


def check_required_config():
    """返回缺失的必需键名列表（空表示齐备）。"""
    return [k for k in _REQUIRED_KEYS if not str(config.g(k, "") or "").strip()]


def require_config():
    """配置缺失时抛 RuntimeError，消息含缺失键名。"""
    missing = check_required_config()
    if missing:
        raise RuntimeError("本机 qBittorrent 配置缺失：%s；请在设置页或 .env 中补齐后重试"
                           % "、".join(missing))
    return True


def _parse_info_hash(magnet):
    """从 magnet 解析 40 位小写 hex info_hash；无 btih 返回空串。"""
    m = _BTIH_RE.search(str(magnet or ""))
    if not m:
        return ""
    raw = m.group(1)
    if len(raw) == 40:
        try:
            int(raw, 16)
        except ValueError:
            return ""
        return raw.lower()
    try:
        return base64.b32decode(raw.upper() + "=" * (-len(raw) % 8)).hex()
    except Exception:
        return ""


def _move_file(src, dest):
    """把 src 移/复制到 dest，返回 {src, dest, how}；跨文件系统用 .part 原子落地。

    - 目标已存在且大小相同：视为已存在，删除源文件并复用（how="reuse"）；
    - 目标已存在但大小不同：在扩展名前加 " (2)"、" (3)"…，绝不覆盖；
    - os.replace 跨文件系统（EXDEV）：先复制为 `<dest>.part`，完成后 os.replace 为
      最终名，中途失败清理 .part 并保留源文件。
    """
    src = str(src)
    dest = str(dest)
    if os.path.exists(dest):
        try:
            same = os.path.getsize(dest) == os.path.getsize(src)
        except OSError:
            same = False
        if same:
            os.remove(src)
            return {"src": src, "dest": dest, "how": "reuse"}
        stem, ext = os.path.splitext(dest)
        n = 2
        while True:
            cand = "%s (%d)%s" % (stem, n, ext)
            if not os.path.exists(cand):
                dest = cand
                break
            n += 1
    try:
        os.replace(src, dest)
        how = "move"
    except OSError as e:
        if e.errno != errno.EXDEV:
            raise
        part = dest + ".part"
        try:
            shutil.copyfile(src, part)
            os.replace(part, dest)
        except BaseException:
            try:
                os.remove(part)
            except OSError:
                pass
            raise
        try:
            os.remove(src)
        except OSError:
            pass
        how = "copy"
    return {"src": src, "dest": dest, "how": how}


def _num(key, default):
    try:
        return int(float(str(config.g(key, str(default)) or default).strip()))
    except Exception:
        return int(default)


def _fmt_bytes(n):
    n = float(n or 0)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if n < 1024:
            return "%d%s" % (int(n), unit) if unit == "B" else "%.1f%s" % (n, unit)
        n /= 1024.0
    return "%.1fTiB" % n


def _update(jid, status, message, detail=None):
    """写任务状态；detail 传副本，避免后续就地更新污染已落库的快照。"""
    try:
        return db.update_job(jid, status, str(message)[:480],
                             dict(detail) if isinstance(detail, dict) else detail)
    except Exception as e:
        log.warn("qbt_local.update_job", e, "job=%s status=%s" % (jid, status))
        return False


def _fail(jid, detail, msg, phase, infra=False, extra=None):
    detail = dict(detail or {})
    detail.update({"phase": phase})
    if extra:
        detail.update(extra)
    _update(jid, "fail", msg, detail)
    return {"ok": False, "infra": bool(infra), "error": msg, "detail": detail}


def _unreachable(jid, detail, base, exc):
    return _fail(jid, detail, "无法连接本机 qBittorrent（%s）：%s" % (base, exc),
                 "qbt_unreachable", infra=True)


def _dir_writable(path):
    try:
        return bool(path) and os.path.isdir(path) and os.access(path, os.W_OK)
    except OSError:
        return False


def _norm(path):
    try:
        return os.path.normcase(os.path.normpath(str(path or "").strip().rstrip("/\\")))
    except Exception:
        return str(path or "")


def _inside(root, path):
    """path 归一后是否位于 root 之内（防种子/计划里的路径穿越）。"""
    try:
        r = os.path.normcase(os.path.realpath(root))
        p = os.path.normcase(os.path.realpath(path))
    except OSError:
        return False
    return p == r or p.startswith(r.rstrip(os.sep) + os.sep)


def _safe_component(s, default="未命名"):
    """单个目录/文件名片段：去掉路径分隔符与控制字符，拒 "."/".."。"""
    s = re.sub(r"[\\/:\x00-\x1f]", "_", str(s or "").strip())
    s = s.strip().strip(".")
    return s or default


def _safe_rel(rel):
    parts = [_safe_component(x) for x in str(rel or "").replace("\\", "/").split("/") if x.strip()]
    return os.sep.join(parts)


def _with_ext(name, src_ext):
    """让目标文件名的扩展名与实际源文件一致。

    已一致则原样返回；扩展名是另一种视频格式（如 mp4 对 mkv）则替换；
    缺扩展名（结尾是 .S02E02、.1080p 之类非扩展名片段）则补上源文件扩展名。
    """
    if not src_ext:
        return name
    stem, ext = os.path.splitext(name)
    if ext.lower() == src_ext.lower():
        return name
    if ext.lower().lstrip(".") in _VIDEO_EXTS:
        return stem + src_ext
    return name + src_ext


def _is_video(name):
    ext = os.path.splitext(str(name or "").replace("\\", "/"))[1].lower().lstrip(".")
    return ext in _VIDEO_EXTS


def _dest_dir(tr_root, category, plan):
    """转移目录内的落点：<T>/<分类相对路径>/<show (year)>/Season <N>。

    订阅磁力会带上 123 上已存在的 show_dir 原文：优先用它，避免全角/半角括号
    被重拼成另一种写法，CD2 上传后在同一部剧下建出两个近似目录。
    """
    folder = _safe_component(plan.get("show_dir") or "", "")
    if not folder:
        show = _safe_component(plan.get("show") or "")
        year = _safe_component(plan.get("year") or "", "")
        folder = "%s (%s)" % (show, year) if year else show
    try:
        season = int(plan.get("season") or 0)
    except Exception:
        season = 0
    parts = [tr_root, _safe_rel(categories.rel(category)), folder]
    if season > 0:
        parts.append("Season %d" % season)
    return os.path.join(*parts)


def _wait_stopped(client, info_hash, max_wait=30.0):
    """停种后等 qB 状态变为 stopped*/paused*（超时也继续，文件此时已完整落盘）。"""
    deadline = time.time() + max_wait
    while True:
        item = client.info(info_hash)
        state = str((item or {}).get("state") or "")
        if state.startswith(("stopped", "paused")):
            return state
        if time.time() >= deadline:
            return state
        time.sleep(0.5)


def _stop_and_delete(client, info_hash, delete_files):
    """失败/取消收尾：停止种子并删除；任何一步失败只记日志，不掩盖原始错误。"""
    if client is None:
        return
    try:
        client.stop(info_hash)
    except Exception as e:
        log.warn("qbt_local.stop", e, "hash=%s" % info_hash)
    try:
        client.delete(info_hash, delete_files)
    except Exception as e:
        log.warn("qbt_local.delete", e, "hash=%s" % info_hash)


def _rmtree(path):
    try:
        if path and os.path.isdir(path):
            shutil.rmtree(path, ignore_errors=True)
    except Exception as e:
        log.warn("qbt_local.rmtree", e, str(path))


def _cleanup_fail(jid, detail, client, info_hash, host_dir, msg, phase,
                  infra=True, dead=False):
    """下载期失败：停止并清理（deleteFiles=true + 删临时目录），落 fail。"""
    d = dict(detail or {})
    d.update({"phase": phase, "info_hash": info_hash})
    if dead:
        d["dead"] = True
    _stop_and_delete(client, info_hash, True)
    _rmtree(host_dir)
    _update(jid, "fail", msg, d)
    out = {"ok": False, "infra": bool(infra), "error": msg, "detail": d}
    if dead:
        out["dead"] = True
    return out


def _cancelled(jid, detail, client, info_hash, host_dir):
    """下载中取消：停止种子、连同临时文件删除，job 落 stopped。"""
    d = dict(detail or {})
    d.update({"phase": "qbt_stopped", "info_hash": info_hash})
    _stop_and_delete(client, info_hash, True)
    _rmtree(host_dir)
    _update(jid, "stopped", "已停止", d)
    return {"ok": False, "stopped": True, "msg": "已停止", "detail": d}


def _plan_moves(files, host_dir, dest_dir, plan, name_map, pack):
    """决定要移动的 (种子内相对名, 源路径, 目标文件名, label)；缺失项记入 failed。"""
    items, failed = [], []

    def _src_of(f):
        rel = str(f.get("name") or "").replace("\\", "/")
        src = os.path.join(host_dir, rel)
        if not rel or not _inside(host_dir, src):
            failed.append({"src": rel or "?", "error": "种子内文件路径非法：%s" % (rel or "?")})
            return None
        return rel, src

    if pack:
        by_base = {}
        for f in files:
            by_base.setdefault(os.path.basename(str(f.get("name") or "").replace("\\", "/")), []).append(f)
        used = set()
        for nm in name_map:
            src_name = str((nm or {}).get("src") or "")
            base = os.path.basename(src_name.replace("\\", "/"))
            hits = by_base.get(base) or []
            if not hits:
                failed.append({"src": src_name,
                               "error": "种子内未找到 name_map 指定的文件：%s" % src_name})
                continue
            got = _src_of(hits[0])
            if not got:
                continue
            rel, src = got
            used.add(rel)
            dst = _with_ext(_safe_component((nm or {}).get("dst") or "", base),
                            os.path.splitext(base)[1])
            items.append((rel, src, dst, (nm or {}).get("label")))
        # 整季包里的字幕、nfo 等不在 name_map 中的文件也要随视频一起移走，
        # 否则会留在临时目录，CD2 永远上传不到 123。保留包内子目录结构，
        # 但去掉所有文件共同的种子根目录，落点与单集模式一致。
        rels = [str(f.get("name") or "").replace("\\", "/") for f in files]
        prefix = ""
        try:
            common = os.path.commonpath([r for r in rels if r]) if len(rels) > 1 else ""
            common = str(common or "").rstrip("/")
            if common and all(r.startswith(common + "/") for r in rels if r):
                prefix = common + "/"
        except ValueError:
            prefix = ""
        for f in files:
            rel = str(f.get("name") or "").replace("\\", "/")
            if not rel or rel in used:
                continue
            try:
                if float(f.get("progress") or 1) < 0.999:
                    continue
            except Exception:
                pass
            src = os.path.join(host_dir, rel)
            if not _inside(host_dir, src) or not os.path.isfile(src):
                continue
            dst = _safe_rel(rel[len(prefix):] if rel.startswith(prefix) else rel)
            if dst:
                items.append((rel, src, dst, ""))
        return items, failed

    videos = [f for f in files if _is_video(f.get("name"))]
    if len(videos) > 1:
        raise _QbtError("种子含 %d 个视频文件，但本次按单集提交；请改用整季包模式或换源" % len(videos))
    chosen = videos[0] if videos else (files[0] if len(files) == 1 else None)
    if chosen is None:
        raise _QbtError("种子内未找到视频文件（共 %d 个文件），无法按单集入库；请改用整季包模式或换源"
                        % len(files))
    got = _src_of(chosen)
    if not got:
        raise _QbtError(failed[-1]["error"])
    rel, src = got
    base = os.path.basename(rel)
    target = str(plan.get("target_name") or "").strip()
    dst = _safe_component(target, base) if target else base
    # 扩展名以实际文件为准，避免把 mp4 之类写成计划里的默认 mkv。
    dst = _with_ext(dst, os.path.splitext(base)[1])
    try:
        season, episode = int(plan.get("season") or 0), int(plan.get("episode") or 0)
    except Exception:
        season, episode = 0, 0
    label = "S%02dE%02d" % (season, episode) if season > 0 and episode > 0 else ""
    items.append((rel, src, dst, label))
    return items, failed


def _qbt_add_status(text, info_hash):
    """判定 /torrents/add 响应：'ok' / 'fail' / 'unknown'。

    旧版 qB 成功为纯文本 "Ok."；qB 5.3.1（Web API 2.16）返回 JSON，例如
    {"added_torrent_ids":[...],"failure_count":0,"pending_count":0,"success_count":1}。
    空响应归为 unknown，由调用方查 info() 复核，不能直接当成功或失败。
    """
    s = str(text or "").strip()
    if not s:
        return "unknown"
    if s.lower() == "ok.":
        return "ok"
    try:
        j = json.loads(s)
    except ValueError:
        return "fail"
    if not isinstance(j, dict):
        return "fail"
    h = str(info_hash or "").lower()
    ids = j.get("added_torrent_ids")
    if isinstance(ids, list) and any(str(x or "").lower() == h for x in ids):
        return "ok"
    try:
        if int(j.get("success_count") or 0) > 0:
            return "ok"
        if int(j.get("pending_count") or 0) > 0 and int(j.get("failure_count") or 0) == 0:
            return "ok"
    except (TypeError, ValueError):
        pass
    return "fail"


def _info_retry(client, info_hash, tries=3, delay=0.2):
    """添加后立即查 info 可能遇到 qB 列表尚未刷新：短重试几次。"""
    for i in range(tries):
        try:
            item = client.info(info_hash)
        except _NET_ERRORS:
            item = None
        if item:
            return item
        if i + 1 < tries:
            time.sleep(delay)
    return None


def run_job(job_id, url, name, category, plan=None, name_map=None, pack=False, cancel=None):
    """本机 qBittorrent 下载到转移目录的后台任务入口。

    返回 {ok, mode, msg/error, target, files, labels, failed, detail}；任务终态同时写入
    job 行（done / fail / stopped / skipped）。cancel 为可调用对象，返回 True 表示用户已取消。
    """
    jid = int(job_id)
    plan = dict(plan or {})
    name_map = list(name_map or [])
    pack = bool(pack)
    detail = {"phase": "qbt_local", "url": url, "name": name, "category": category,
              "pack": pack, "name_map_n": len(name_map), "started": time.time()}
    _update(jid, "running", "本机 qBittorrent 任务开始", detail)

    try:
        require_config()
    except RuntimeError as e:
        return _fail(jid, detail, str(e), "qbt_config")

    info_hash = _parse_info_hash(url)
    if not info_hash:
        return _fail(jid, detail, "无法从磁力链接解析 info_hash（缺少 btih）", "qbt_bad_magnet")

    base = str(config.g("QBT_LOCAL_URL", "") or "").rstrip("/")
    dl_root = str(config.g("QBT_LOCAL_DOWNLOAD_DIR", "") or "").strip()
    tr_root = str(config.g("QBT_LOCAL_TRANSFER_DIR", "") or "").strip()
    save_root = str(config.g("QBT_LOCAL_SAVE_DIR", "") or "").strip().rstrip("/")
    qb_category = str(config.g("QBT_LOCAL_CATEGORY", "subhub") or "subhub").strip() or "subhub"
    host_dir = os.path.join(dl_root, "job_%d" % jid)
    qb_save = "%s/job_%d" % (save_root, jid)
    detail.update({"info_hash": info_hash, "save_path": qb_save, "download_path": host_dir})

    # 预检：不通过绝不连接 qB、不添加种子（配置问题，infra=False）。
    if not _dir_writable(dl_root):
        return _fail(jid, detail, "下载目录不可用：%s（请检查 QBT_LOCAL_DOWNLOAD_DIR）" % dl_root,
                     "qbt_preflight")
    if not _dir_writable(tr_root):
        return _fail(jid, detail, "转移目录不可用：%s（请检查 QBT_LOCAL_TRANSFER_DIR）" % tr_root,
                     "qbt_preflight")

    client = _QbtClient()
    try:
        client.login()
    except _QbtError:
        return _fail(jid, detail, "qBittorrent 登录失败（请检查 QBT_LOCAL_USER / QBT_LOCAL_PASS）",
                     "qbt_login", infra=True)
    except _NET_ERRORS as e:
        return _unreachable(jid, detail, base, e)

    # 查重：同一 hash 已在本次任务的目录里（同一任务被重复执行）→ 跳过，不重复 add。
    try:
        existing = client.info(info_hash)
    except _NET_ERRORS as e:
        return _unreachable(jid, detail, base, e)
    if existing:
        same = _norm(existing.get("save_path")) in (_norm(qb_save), _norm(host_dir))
        if same:
            msg = "该磁力已在 qBittorrent 队列，跳过重复提交"
            d = dict(detail, phase="qbt_duplicate")
        else:
            msg = "该磁力已在 qBittorrent 队列的其他任务中，跳过重复提交"
            d = dict(detail, phase="qbt_duplicate",
                     existing_save_path=existing.get("save_path"))
        _update(jid, "skipped", msg, d)
        return {"ok": False, "skipped": True, "error": msg, "detail": d}

    if cancel and cancel():
        return _cancelled(jid, detail, None, info_hash, host_dir)

    added = ""
    add_status = "unknown"
    try:
        added = client.add(url, qb_save, qb_category)
        add_status = _qbt_add_status(added, info_hash)
    except _QbtHttpError as e:
        if e.status != 409:
            return _unreachable(jid, detail, base, e)
        # 同一 hash 已在 qB 队列（另一任务抢先添加）时 qB 返回 409：按重复处理，不记环境故障。
        add_status = "ok" if _qbt_add_status(e.text, info_hash) == "ok" else "duplicate"
    except _NET_ERRORS as e:
        return _unreachable(jid, detail, base, e)

    if add_status == "fail":
        after = _info_retry(client, info_hash)
        if not (after and _norm(after.get("save_path")) in (_norm(qb_save), _norm(host_dir))):
            return _fail(jid, detail, "qBittorrent 拒绝添加磁力：%s" % str(added or "")[:200],
                         "qbt_add_rejected")
    elif add_status == "duplicate":
        after = _info_retry(client, info_hash)
        if after and _norm(after.get("save_path")) in (_norm(qb_save), _norm(host_dir)):
            pass
        elif after:
            msg = "该磁力已在 qBittorrent 队列的其他任务中，跳过重复提交"
            d = dict(detail, phase="qbt_duplicate",
                     existing_save_path=after.get("save_path"))
            _update(jid, "skipped", msg, d)
            return {"ok": False, "skipped": True, "error": msg, "detail": d}
        else:
            return _fail(jid, detail, "qBittorrent 添加磁力冲突（HTTP 409）", "qbt_add_conflict")
    elif add_status == "unknown":
        after = _info_retry(client, info_hash)
        if not (after and _norm(after.get("save_path")) in (_norm(qb_save), _norm(host_dir))):
            return _fail(jid, detail, "qBittorrent 拒绝添加磁力：空响应", "qbt_add_rejected")

    try:
        db.set_job_remote(jid, remote_id="qbt:" + info_hash)
    except Exception as e:
        log.warn("qbt_local.remote_id", e, "job=%s" % jid)
    detail.update({"phase": "qbt_added"})
    _update(jid, "running", "提交磁力到本机 qBittorrent，等待元数据", detail)

    poll = max(1, _num("QBT_LOCAL_POLL", 5))
    timeout = _num("QBT_LOCAL_TIMEOUT", 21600)
    stall = _num("QBT_LOCAL_STALL", 1800)
    meta_timeout = _num("QBT_LOCAL_META_TIMEOUT", 120)
    t_added = time.time()
    stall_since = None
    file_count = None
    while True:
        try:
            item = client.info(info_hash)
        except _NET_ERRORS as e:
            return _unreachable(jid, detail, base, e)
        now = time.time()
        state = str((item or {}).get("state") or "")
        if item is None or state == "metaDL":
            # 元数据尚未就绪（qB 列表里还没有，或仍在 metaDL）：只受元数据超时约束。
            if cancel and cancel():
                return _cancelled(jid, detail, client, info_hash, host_dir)
            if now - t_added >= meta_timeout:
                return _cleanup_fail(jid, detail, client, info_hash, host_dir,
                                     "qBittorrent 未在 %d 秒内获取到磁力元数据（磁力可能已失效）"
                                     % meta_timeout,
                                     "qbt_meta_timeout", infra=False, dead=True)
            time.sleep(poll)
            continue
        progress = float(item.get("progress") or 0)
        if progress >= 1 and state != "moving":
            break
        if cancel and cancel():
            return _cancelled(jid, detail, client, info_hash, host_dir)
        if state in _ERROR_STATES:
            return _cleanup_fail(jid, detail, client, info_hash, host_dir,
                                 "qBittorrent 下载出错（qB 状态：%s）" % state, "qbt_error")
        if now - t_added >= timeout:
            return _cleanup_fail(jid, detail, client, info_hash, host_dir,
                                 "qBittorrent 下载超时（QBT_LOCAL_TIMEOUT=%d 秒）" % timeout,
                                 "qbt_timeout")
        speed = int(item.get("dlspeed") or 0)
        if speed <= 0:
            if stall_since is None:
                stall_since = now
            if now - stall_since >= stall:
                return _cleanup_fail(jid, detail, client, info_hash, host_dir,
                                     "qBittorrent 下载停滞（速度持续为 0 超过 QBT_LOCAL_STALL=%d 秒）" % stall,
                                     "qbt_stall")
        else:
            stall_since = None
        size = int(item.get("size") or 0)
        downloaded = int(item.get("downloaded") or 0)
        pct = int(round(min(1.0, max(0.0, progress)) * 100))
        if file_count is None:
            try:
                file_count = len(client.files(info_hash))
            except _NET_ERRORS:
                file_count = None
        detail.update({"phase": "qbt_download", "progress": pct, "downloaded": downloaded,
                       "size": size, "speed_bps": speed, "file_count": file_count})
        _update(jid, "running", "本机 qBittorrent 下载中 %d%%（%s / %s，%s/s）" % (
            pct, _fmt_bytes(downloaded), _fmt_bytes(size), _fmt_bytes(speed)), detail)
        time.sleep(poll)

    # 下载完成：停种 → 等 qB 停止 → 取文件列表。此后不再响应取消（文件已完整下载）。
    try:
        client.stop(info_hash)
        _wait_stopped(client, info_hash)
        files = client.files(info_hash)
    except _NET_ERRORS as e:
        return _unreachable(jid, detail, base, e)
    if not os.path.isdir(host_dir):
        # 保留 qB 种子以便排查路径映射问题。
        return _fail(jid, detail,
                     "qBittorrent 报告下载完成，但宿主机下载目录不存在：%s"
                     "（请检查 QBT_LOCAL_SAVE_DIR / QBT_LOCAL_DOWNLOAD_DIR 映射）" % host_dir,
                     "qbt_host_dir_missing", infra=True)
    if not files:
        return _fail(jid, detail, "qBittorrent 未返回种子文件列表，无法移入转移目录",
                     "qbt_no_files", infra=True)

    dest_dir = _dest_dir(tr_root, category, plan)
    if not _inside(tr_root, dest_dir):
        return _fail(jid, detail, "转移目录不可用：%s（请检查 QBT_LOCAL_TRANSFER_DIR）" % tr_root,
                     "qbt_preflight")
    try:
        items, failed = _plan_moves(files, host_dir, dest_dir, plan, name_map, pack)
    except _QbtError as e:
        # 内容与本次请求不匹配（多视频按单集提交 / 包内文件全部缺失）：清理后换源或改整季包。
        d = dict(detail, phase="qbt_content_mismatch")
        _stop_and_delete(client, info_hash, True)
        _rmtree(host_dir)
        _update(jid, "fail", str(e), d)
        return {"ok": False, "infra": False, "error": str(e), "detail": d}
    if not items:
        msg = "种子内未找到 name_map 指定的文件：%s" % "、".join(x.get("src") or "" for x in failed)
        d = dict(detail, phase="qbt_content_mismatch", failed=failed)
        _stop_and_delete(client, info_hash, True)
        _rmtree(host_dir)
        _update(jid, "fail", msg, d)
        return {"ok": False, "infra": False, "error": msg, "detail": d}

    moved, labels = [], []
    try:
        os.makedirs(dest_dir, exist_ok=True)
    except OSError as e:
        return _fail(jid, detail, "移动到转移目录失败：%s" % e, "qbt_move_failed", infra=True)
    for rel, src, dst_name, label in items:
        dest = os.path.join(dest_dir, dst_name)
        try:
            parent = os.path.dirname(dest)
            if parent:
                os.makedirs(parent, exist_ok=True)
            res = _move_file(src, dest)
        except Exception as e:
            # 移动失败：保留源文件、临时目录与 qB 种子，绝不删除已下载内容。
            return _fail(jid, detail, "移动到转移目录失败：%s" % e, "qbt_move_failed", infra=True,
                         extra={"files": moved, "transfer_path": tr_root})
        moved.append({"src": rel, "dest": res.get("dest") or dest, "how": res.get("how")})
        if label:
            labels.append(label)

    # 收尾：删除 qB 种子（文件已移走，deleteFiles=false），清理空的临时目录；
    # 有未匹配残留文件时保留目录，交给 cleanup_temp_ttl 按 TTL 回收。
    seed_deleted = True
    try:
        client.delete(info_hash, False)
    except _NET_ERRORS as e:
        seed_deleted = False
        log.warn("qbt_local.delete", e, "job=%s hash=%s" % (jid, info_hash))
    try:
        if os.path.isdir(host_dir) and not os.listdir(host_dir):
            os.rmdir(host_dir)
    except OSError as e:
        log.warn("qbt_local.rmdir", e, str(host_dir))

    target = moved[0]["dest"] if (not pack and len(moved) == 1) else dest_dir
    msg = "已移入转移目录，等待 CD2 上传 123"
    if failed:
        msg += "（部分文件未找到：%s）" % "、".join(str(x.get("src") or "") for x in failed)
    d = dict(detail, phase="qbt_done", transfer_path=tr_root, target=target, files=moved,
             labels=labels, failed=failed, seed_deleted=seed_deleted)
    _update(jid, "done", msg, d)
    return {"ok": True, "mode": "qbt_local", "msg": msg, "target": target, "files": moved,
            "labels": labels, "failed": failed, "detail": d}


def _job_active(jid):
    try:
        row = db.get_job(jid) or {}
    except Exception:
        return False
    return str(row.get("status") or "") in _ACTIVE_STATUSES


def cleanup_temp_ttl(max_age_hours=None):
    """清理孤儿临时下载目录 `<QBT_LOCAL_DOWNLOAD_DIR>/job_*`，返回清理数量。

    仍在排队/运行的 job 目录跳过；无对应 job 或已终态且目录超过 TTL 的删除。
    目录不存在时返回 0，不报错。
    """
    root = str(config.g("QBT_LOCAL_DOWNLOAD_DIR", "") or "").strip()
    if not root or not os.path.isdir(root):
        return 0
    ttl = _num("QBT_LOCAL_TEMP_TTL_HOURS", 72) if max_age_hours is None else max_age_hours
    try:
        ttl = float(ttl)
    except Exception:
        ttl = 72.0
    try:
        names = os.listdir(root)
    except OSError:
        return 0
    now = time.time()
    n = 0
    for nm in names:
        m = re.match(r"^job_(\d+)$", nm)
        if not m:
            continue
        path = os.path.join(root, nm)
        if not os.path.isdir(path) or _job_active(int(m.group(1))):
            continue
        try:
            age = now - os.path.getmtime(path)
        except OSError:
            continue
        if age < ttl * 3600:
            continue
        try:
            shutil.rmtree(path)
            n += 1
        except OSError as e:
            log.warn("qbt_local.cleanup_temp_ttl", e, str(path))
    return n
