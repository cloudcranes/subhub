"""CloudDrive2 gRPC-web 客户端（纯标准库，无需 grpcio）。

服务: clouddrive.CloudDriveFileSrv @ http://192.168.1.170:19798
鉴权: header  authorization: Bearer <token>
传输: gRPC-web，body = 0x00 + 4字节大端长度 + protobuf 消息。
本模块手写最小 protobuf 编解码，字段号来自 subhub/proto/clouddrive.proto。
"""
import struct, urllib.request, urllib.parse, urllib.error, ssl, json, os

from core import config

BASE = os.environ.get("CD2_BASE", "http://192.168.1.170:19798")
TOKEN = os.environ.get("CD2_TOKEN", "")


def reload_env():
    global BASE, TOKEN
    BASE = os.environ.get("CD2_BASE", "http://192.168.1.170:19798")
    TOKEN = os.environ.get("CD2_TOKEN", "")

_DB = "/vol1/@appshare/CloudDrive/Waytech/clouddrive_data.sqlite"
def _sqlite_token():
    """从 CD2 sqlite 取最新 admin token（服务以 root 运行时可用；否则 None）。"""
    try:
        import sqlite3
        con = sqlite3.connect("file:%s?mode=ro" % _DB, uri=True)
        r = con.execute("select token from admin_tokens order by rowid desc limit 1").fetchone()
        con.close()
        return r[0] if r and r[0] else None
    except Exception:
        return None

# ---------- protobuf 编码 ----------
def _vi(n):
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b); break
    return bytes(out)

def _key(field, wire):
    return _vi((field << 3) | wire)

def enc_str(field, s):
    if s is None:
        return b""
    b = s.encode("utf-8")
    return _key(field, 2) + _vi(len(b)) + b

def enc_bool(field, v):
    return _key(field, 0) + _vi(1 if v else 0)

def enc_int(field, v):
    return _key(field, 0) + _vi(int(v))

# ---------- protobuf 解码 ----------
def _read_vi(data, i):
    """读一个 varint。

    D3-P2：旧实现直接 ``data[i]``，截断的响应（gRPC-web 分帧不完整、被 WAF 截断）
    会抛 IndexError 冒到调用方，把「响应损坏」变成未捕获异常；varint 长度也没有
    上限，恶意/损坏数据能让 shift 一路涨到天文数字并长时间空转。这里改成：
    越界返回 (0, len(data))（等价「到此为止」），超长 varint 直接判损坏。
    """
    n = 0; shift = 0
    ln = len(data)
    while True:
        if i >= ln:
            return 0, ln
        b = data[i]; i += 1
        n |= (b & 0x7F) << shift
        if not (b & 0x80):
            break
        shift += 7
        if shift > 63:  # protobuf varint 最多 10 字节
            return 0, ln
    return n, i

def dec(data):
    """返回 [(field, wire, value)]，wire=0 int，wire=2 bytes。"""
    out = []; i = 0; n = len(data)
    while i < n:
        key, i = _read_vi(data, i)
        field, wire = key >> 3, key & 7
        if wire == 0:
            v, i = _read_vi(data, i); out.append((field, 0, v))
        elif wire == 2:
            ln, i = _read_vi(data, i)
            payload = data[i:i + ln]
            if len(payload) < ln:
                # 声明的长度比实际数据长：消息被截断，必须标记损坏而不是给出短 payload。
                out.append((0, 2, "truncated length-delimited field"))
                break
            out.append((field, 2, payload)); i += ln
        elif wire == 1:
            out.append((field, 1, data[i:i + 8])); i += 8
        elif wire == 5:
            out.append((field, 5, data[i:i + 4])); i += 4
        elif wire == 3:
            # D3-P2：wire 3/4 是已废弃的 group 语法。旧实现和未知 wire 一起静默 break，
            # 解析会在中途无标记停下，调用方拿到「前半段字段」当成完整消息（例如只看到
            # 第一页文件）。现在显式标记损坏，让上层走失败分支而不是半份数据。
            out.append((0, 3, "unsupported group wire type"))
            break
        elif wire == 4:
            out.append((0, 4, "unexpected end-group wire type"))
            break
        else:
            out.append((0, wire, "unknown wire type"))
            break
    return out

def _msg_fields(data):
    """同字段号合并为 dict{field:[values]}。

    field=0 是 dec() 的「数据损坏」哨兵（未知/不支持的 wire type），不能当成正常字段
    混进结果，否则调用方会把半份解析结果当完整消息。
    """
    d = {}
    for f, w, v in dec(data):
        if f == 0:
            continue
        d.setdefault(f, []).append(v)
    return d


def decode_ok(data):
    """dec(data) 是否完整解出（没有被截断/未知 wire type 打断）。"""
    try:
        return not any(f == 0 for f, _w, _v in dec(data))
    except Exception:
        return False

def _s(fields, fno, default=""):
    v = fields.get(fno)
    return v[0].decode("utf-8") if v else default

def _i(fields, fno, default=0):
    v = fields.get(fno)
    return v[0] if v else default

# ---------- gRPC-web 传输 ----------
_AUTH_RE = None


def _auth_failed(status, errmsg):
    """CD2 鉴权失败判定：status=16 或错误文案含 auth/token/unauthor。

    实测同一实例会返回两种文案：「No valid auth token」（完全没带 token）与
    「Invalid auth token」（带了但已失效）。旧实现只认前者，token 轮换后
    就再也不回退，CD2 全线静默失败。
    """
    global _AUTH_RE
    if str(status) == "16":
        return True
    if not errmsg:
        return False
    if _AUTH_RE is None:
        import re as _re
        _AUTH_RE = _re.compile(r"auth|token|unauthor", _re.I)
    return bool(_AUTH_RE.search(str(errmsg)))


def auth_ok():
    """探测 CD2 鉴权是否可用（启动自检/健康检查用）。返回 (ok, msg)。"""
    try:
        r = get_system_info()
    except Exception as e:
        return False, "CD2 不可达：%s" % str(e)[:80]
    st = str(r.get("status"))
    if st != "0":
        return False, "CD2 鉴权失败（status=%s %s）" % (st, r.get("errmsg") or "")
    return True, ""


def _tls_context():
    ctx = ssl.create_default_context()
    _verify = str(config.g("CD2_VERIFY_TLS", "1")).strip().lower() not in ("0", "false", "no", "off")
    if not _verify:
        # 仅自签证书环境显式关闭；默认保持证书与主机名校验。
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    return ctx


def grpc_web(method, msg_bytes=b"", token=None, timeout=30, stream=False, _fallback=False):
    # 优先使用配置的 API Key（CD2_TOKEN），未配置时回退到 sqlite 管理令牌
    tok = token if token is not None else (TOKEN or _sqlite_token())
    body = b"\x00" + struct.pack(">I", len(msg_bytes)) + msg_bytes
    req = urllib.request.Request(BASE + "/clouddrive.CloudDriveFileSrv/" + method,
                                 data=body, method="POST")
    req.add_header("Content-Type", "application/grpc-web+proto")
    req.add_header("Accept", "application/grpc-web+proto")
    req.add_header("x-grpc-web", "1")
    if tok:
        req.add_header("authorization", "Bearer " + tok)
    ctx = _tls_context() if BASE.startswith("https") else None
    status = None; errmsg = None; raw = b""
    try:
        r = urllib.request.urlopen(req, timeout=timeout, context=ctx)
        status = r.headers.get("grpc-status")
        errmsg = r.headers.get("grpc-message")
        raw = r.read()
    except urllib.error.HTTPError as e:
        status = e.headers.get("grpc-status") or str(e.code)
        errmsg = e.headers.get("grpc-message") or (e.read().decode("utf-8", "ignore")[:300])
        raw = b""
    except Exception as e:  # noqa
        return {"status": "EXC", "error": str(e), "data": [], "raw_frames": 0, "errmsg": None}
    frames = []; i = 0
    while i + 5 <= len(raw):
        flag = raw[i]; ln = struct.unpack(">I", raw[i + 1:i + 5])[0]; i += 5
        payload = raw[i:i + ln]; i += ln
        frames.append((flag, payload))
    datas = [p for (fl, p) in frames if fl == 0]
    trailers = b"".join(p for (fl, p) in frames if fl != 0)
    for line in trailers.decode("utf-8", "ignore").split("\r\n"):
        if line.lower().startswith("grpc-status:"):
            status = line.split(":", 1)[1].strip()
        if line.lower().startswith("grpc-message:"):
            errmsg = line.split(":", 1)[1].strip()
    # D3-P2：API Key 失效时回退到本机 sqlite 管理令牌，但只回退一次。
    # 旧实现用 token=None 递归重试，若 sqlite 里那个令牌同样失效，递归条件
    # （token is None and TOKEN）依旧成立，只是 `alt == TOKEN` 恰好挡住——一旦
    # CD2_TOKEN 与 sqlite 令牌都不对，或 sqlite 每次读回同一个坏值，就会无限递归
    # 直到 RecursionError。这里用显式 `_fallback` 标记做一次性回退，并且回退也失败时
    # 明确返回鉴权失败（fail-closed），不让调用方把空数据当成功。
    if token is None and not _fallback and TOKEN and _auth_failed(status, errmsg):
        alt = _sqlite_token()
        if alt and alt != TOKEN:
            r = grpc_web(method, msg_bytes, token=alt, timeout=timeout,
                         stream=stream, _fallback=True)
            if not _auth_failed(r.get("status"), r.get("errmsg")):
                return r
    return {"status": status, "data": datas, "raw_frames": len(frames),
            "errmsg": urllib.parse.unquote(errmsg) if errmsg else None}

# ---------- 业务方法 ----------
def get_system_info(token=None):
    r = grpc_web("GetSystemInfo", b"", token)
    d = _msg_fields(r["data"][0]) if r["data"] else {}
    return {"status": r["status"], "isLogin": bool(_i(d, 1)), "userName": _s(d, 2),
            "systemReady": bool(_i(d, 3)), "message": _s(d, 4)}

def get_mount_points(token=None):
    r = grpc_web("GetMountPoints", b"", token)
    out = []
    if r["data"]:
        d = _msg_fields(r["data"][0])
        for mp in d.get(1, []):
            m = _msg_fields(mp)
            out.append({"mountPoint": _s(m, 1), "sourceDir": _s(m, 2),
                        "localMount": bool(_i(m, 3)), "readOnly": bool(_i(m, 4)),
                        "isMounted": bool(_i(m, 9))})
    return {"status": r["status"], "mounts": out}

def _file(m):
    return {"id": _s(m, 1), "name": _s(m, 2), "fullPath": _s(m, 3),
            "size": _i(m, 4), "isDirectory": bool(_i(m, 30))}

def list_dir(path, token=None, force=False):
    msg = enc_str(1, path) + enc_bool(2, force) + enc_bool(3, False)
    r = grpc_web("GetSubFiles", msg, token, stream=True)
    files = []
    for payload in r["data"]:
        d = _msg_fields(payload)
        for fb in d.get(1, []):
            files.append(_file(_msg_fields(fb)))
    return {"status": r["status"], "files": files, "errmsg": r.get("errmsg")}

def create_folder(parent_path, folder_name, token=None):
    msg = enc_str(1, parent_path) + enc_str(2, folder_name)
    r = grpc_web("CreateFolder", msg, token)
    d = _msg_fields(r["data"][0]) if r["data"] else {}
    res = _msg_fields(d[2][0]) if d.get(2) else {}
    return {"status": r["status"], "success": bool(_i(res, 1)), "error": _s(res, 2),
            "paths": [x.decode() for x in res.get(3, [])]}

def add_shared_link(url, password, to_folder, token=None):
    msg = enc_str(1, url) + enc_str(2, password) + enc_str(3, to_folder)
    r = grpc_web("AddSharedLink", msg, token)
    return {"status": r["status"], "ok": r["status"] == "0", "errmsg": r.get("errmsg")}

def delete_path(path, token=None):
    msg = enc_str(1, path) + enc_bool(2, False)
    r = grpc_web("DeleteFile", msg, token)
    d = _msg_fields(r["data"][0]) if r["data"] else {}
    return {"status": r["status"], "success": bool(_i(d, 1)), "error": _s(d, 2), "errmsg": r.get("errmsg")}

def backup_get_all(token=None):
    r = grpc_web("BackupGetAll", b"", token)
    out = []
    if r["data"]:
        d = _msg_fields(r["data"][0])
        for bs in d.get(1, []):
            f = _msg_fields(bs)
            out.append({"raw_fields": list(f.keys()), "statusMessage": _s(f, 3)})
    return {"status": r["status"], "backups": out}

def rename_file(path, new_name, token=None):
    """重命名单个文件/目录。path=完整路径，new_name=新名字（不含目录）。"""
    msg = enc_str(1, path) + enc_str(2, new_name)
    r = grpc_web("RenameFile", msg, token)
    d = _msg_fields(r["data"][0]) if r["data"] else {}
    return {"status": r["status"], "success": bool(_i(d, 1)), "error": _s(d, 2),
            "resultPaths": [x.decode("utf-8", "ignore") for x in d.get(3, [])],
            "errmsg": r.get("errmsg")}


def move_file(paths, dest_path, token=None):
    """移动文件/目录到目标目录（dest_path 为目录）。"""
    if isinstance(paths, str):
        paths = [paths]
    msg = b"".join(enc_str(1, p) for p in paths) + enc_str(2, dest_path)
    r = grpc_web("MoveFile", msg, token)
    d = _msg_fields(r["data"][0]) if r["data"] else {}
    return {"status": r["status"], "success": bool(_i(d, 1)), "error": _s(d, 2),
            "resultPaths": [x.decode("utf-8", "ignore") for x in d.get(3, [])],
            "errmsg": r.get("errmsg")}


def find_file(path, parent_path="", token=None):
    """按完整路径查找文件/目录。"""
    msg = enc_str(1, parent_path) + enc_str(2, path)
    r = grpc_web("FindFileByPath", msg, token)
    d = _msg_fields(r["data"][0]) if r["data"] else {}
    return {"status": r["status"], "found": bool(d), "file": _file(d) if d else None}



# ================= 扩展：全面管理能力 =================
def _result(r):
    d = _msg_fields(r["data"][0]) if r["data"] else {}
    return {"status": r["status"], "success": bool(_i(d, 1)), "error": _s(d, 2),
            "resultPaths": [x.decode("utf-8", "ignore") for x in d.get(3, [])],
            "errmsg": r.get("errmsg")}

def _dbl(fields, fno, default=0.0):
    v = fields.get(fno)
    if not v:
        return default
    try:
        return struct.unpack("<d", v[0])[0]
    except Exception:
        return default

# ---- 状态 / 空间 ----
def get_space_info(path="/", token=None):
    r = grpc_web("GetSpaceInfo", enc_str(1, path), token)
    d = _msg_fields(r["data"][0]) if r["data"] else {}
    return {"status": r["status"], "total": _i(d, 1), "used": _i(d, 2), "free": _i(d, 3), "errmsg": r.get("errmsg")}

def get_all_tasks_count(token=None):
    r = grpc_web("GetAllTasksCount", b"", token)
    d = _msg_fields(r["data"][0]) if r["data"] else {}
    return {"status": r["status"], "download": _i(d, 1), "upload": _i(d, 2), "copy": _i(d, 6)}

def get_download_count(token=None):
    r = grpc_web("GetDownloadFileCount", b"", token)
    d = _msg_fields(r["data"][0]) if r["data"] else {}
    return {"status": r["status"], "count": _i(d, 1)}

def get_download_list(token=None):
    r = grpc_web("GetDownloadFileList", b"", token)
    out = []; gbps = 0.0
    if r["data"]:
        d = _msg_fields(r["data"][0]); gbps = _dbl(d, 1)
        for db in d.get(4, []):
            f = _msg_fields(db)
            out.append({"filePath": _s(f, 1), "fileLength": _i(f, 2), "bufferUsed": _i(f, 3),
                        "threads": _i(f, 4), "detail": _s(f, 6), "lastError": _s(f, 7),
                        "bytesPerSecond": _dbl(f, 8)})
    return {"status": r["status"], "globalBps": gbps, "downloads": out}

def get_upload_count(token=None):
    r = grpc_web("GetUploadFileCount", b"", token)
    d = _msg_fields(r["data"][0]) if r["data"] else {}
    return {"status": r["status"], "count": _i(d, 1)}

def get_upload_list(page=1, per=50, get_all=True, filt="", token=None):
    msg = enc_bool(1, get_all) + enc_int(2, per) + enc_int(3, page)
    if filt:
        msg += enc_str(4, filt)
    r = grpc_web("GetUploadFileList", msg, token)
    d = _msg_fields(r["data"][0]) if r["data"] else {}
    files = []
    for ub in d.get(2, []):
        f = _msg_fields(ub)
        files.append({"key": _s(f, 1), "destPath": _s(f, 2), "size": _i(f, 3),
                      "transfered": _i(f, 4), "status": _s(f, 5), "error": _s(f, 6)})
    return {"status": r["status"], "totalCount": _i(d, 1), "uploadFiles": files,
            "totalBytes": _i(d, 4), "finishedBytes": _i(d, 5)}

def get_copy_tasks(token=None):
    r = grpc_web("GetCopyTasks", b"", token)
    d = _msg_fields(r["data"][0]) if r["data"] else {}
    out = []
    for cb in d.get(1, []):
        f = _msg_fields(cb)
        out.append({"taskMode": _i(f, 2), "sourcePath": _s(f, 3), "destPath": _s(f, 4),
                    "status": _i(f, 5), "totalFiles": _i(f, 7), "uploadedFiles": _i(f, 10),
                    "totalBytes": _i(f, 12), "uploadedBytes": _i(f, 13), "paused": bool(_i(f, 14))})
    return {"status": r["status"], "copyTasks": out}

def get_cloud_apis(token=None):
    r = grpc_web("GetAllCloudApis", b"", token)
    d = _msg_fields(r["data"][0]) if r["data"] else {}
    out = []
    for cb in d.get(1, []):
        f = _msg_fields(cb)
        out.append({"name": _s(f, 1), "userName": _s(f, 2), "nickName": _s(f, 3),
                    "isLocked": bool(_i(f, 4)), "path": _s(f, 10)})
    return {"status": r["status"], "apis": out}

# ---- 文件操作（补充）----
def delete_permanent(path, token=None):
    return _result(grpc_web("DeleteFilePermanently", enc_str(1, path) + enc_bool(2, False), token))

def copy_file(paths, dest, conflict=1, token=None):
    if isinstance(paths, str):
        paths = [paths]
    msg = b"".join(enc_str(1, p) for p in paths) + enc_str(2, dest) + enc_int(3, conflict)
    return _result(grpc_web("CopyFile", msg, token))

def rename_files(pairs, token=None):
    """pairs=[(path, newName), ...]"""
    msg = b""
    for path, new in pairs:
        sub = enc_str(1, path) + enc_str(2, new)
        msg += _key(1, 2) + _vi(len(sub)) + sub
    return _result(grpc_web("RenameFiles", msg, token))

def search_files(path, keyword, fuzzy=False, token=None):
    msg = enc_str(1, path) + enc_str(2, keyword) + enc_bool(3, False) + enc_bool(4, fuzzy)
    r = grpc_web("GetSearchResults", msg, token, stream=True)
    files = []
    for payload in r["data"]:
        d = _msg_fields(payload)
        for fb in d.get(1, []):
            files.append(_file(_msg_fields(fb)))
    return {"status": r["status"], "files": files, "errmsg": r.get("errmsg")}

def file_detail(path, token=None):
    r = grpc_web("GetFileDetailProperties", enc_str(1, path), token)
    d = _msg_fields(r["data"][0]) if r["data"] else {}
    return {"status": r["status"], "fileCount": _i(d, 1), "folderCount": _i(d, 2),
            "totalSize": _i(d, 3), "isFaved": bool(_i(d, 4)), "isShared": bool(_i(d, 5)),
            "originalPath": _s(d, 6)}

def get_download_url(path, preview=False, token=None):
    r = grpc_web("GetDownloadUrlPath", enc_str(1, path) + enc_bool(2, preview), token)
    d = _msg_fields(r["data"][0]) if r["data"] else {}
    return {"status": r["status"], "url": _s(d, 1), "expiresIn": _i(d, 2)}

# ---- 离线下载 ----
_OFFLINE_SCHEMES = ("http://", "https://", "magnet:?")
_OFFLINE_MAX = 200


def _valid_offline_url(u):
    """D3-15：离线下载 URL 校验 —— 只接受 http(s)/magnet，且不含换行/空白注入。

    旧实现直接把调用方传入的 urls 原样拼进 AddOfflineFiles 消息：既可能被塞入
    file:/// 等本地协议让 CD2 去拉本机文件，也可能用换行伪造成多条任务。
    这里逐条白名单校验，异常项直接剔除而不是整批透传。
    """
    s = str(u or "").strip()
    if not s or any(c in s for c in "\r\n\t "):
        return None
    low = s.lower()
    if not low.startswith(_OFFLINE_SCHEMES):
        return None
    return s


def add_offline(urls, to_folder, token=None):
    if isinstance(urls, (list, tuple)):
        seq = list(urls)
    else:
        seq = [x for x in str(urls or "").splitlines() if x.strip()]
    clean = []
    for u in seq:
        v = _valid_offline_url(u)
        if v:
            clean.append(v)
    if not clean:
        return {"status": "invalid", "ok": False, "error": "没有合法的离线下载地址（仅支持 http/https/magnet）"}
    clean = clean[:_OFFLINE_MAX]
    payload = "\n".join(clean)
    return _result(grpc_web("AddOfflineFiles", enc_str(1, payload) + enc_str(2, to_folder), token))

def _offline_file(m):
    return {"name": _s(m, 1), "size": _i(m, 2), "url": _s(m, 3), "status": _i(m, 4),
            "infoHash": _s(m, 5), "fileId": _s(m, 6), "pct": _i(m, 9), "peers": _i(m, 10)}

def list_offline_all(cloud_name="", cloud_acc="", page=1, path="", token=None):
    msg = enc_str(1, cloud_name) + enc_str(2, cloud_acc) + enc_int(3, page) + enc_str(4, path)
    r = grpc_web("ListAllOfflineFiles", msg, token)
    d = _msg_fields(r["data"][0]) if r["data"] else {}
    files = [_offline_file(_msg_fields(x)) for x in d.get(6, [])]
    return {"status": r["status"], "pageNo": _i(d, 1), "pageCount": _i(d, 3),
            "totalCount": _i(d, 4), "offlineFiles": files}

def list_offline_by_path(path, token=None):
    r = grpc_web("ListOfflineFilesByPath", enc_str(1, path), token)
    d = _msg_fields(r["data"][0]) if r["data"] else {}
    files = [_offline_file(_msg_fields(x)) for x in d.get(1, [])]
    return {"status": r["status"], "offlineFiles": files}

def offline_quota(cloud_name="", cloud_acc="", path="", token=None):
    r = grpc_web("GetOfflineQuotaInfo", enc_str(1, cloud_name) + enc_str(2, cloud_acc) + enc_str(3, path), token)
    d = _msg_fields(r["data"][0]) if r["data"] else {}
    return {"status": r["status"], "total": _i(d, 1), "used": _i(d, 2), "left": _i(d, 3)}

def remove_offline(cloud_name="", cloud_acc="", info_hashes=None, path="", delete_files=False, token=None):
    msg = enc_str(1, cloud_name) + enc_str(2, cloud_acc) + enc_bool(3, delete_files)
    for h in (info_hashes or []):
        msg += enc_str(4, h)
    if path:
        msg += enc_str(5, path)
    return _result(grpc_web("RemoveOfflineFiles", msg, token))

def clear_offline(cloud_name="", cloud_acc="", path="", delete_files=False, token=None):
    msg = enc_str(1, cloud_name) + enc_str(2, cloud_acc) + enc_bool(4, delete_files) + enc_str(5, path)
    r = grpc_web("ClearOfflineFiles", msg, token)
    return {"status": r["status"], "ok": r["status"] == "0", "errmsg": r.get("errmsg")}

def restart_offline(cloud_name="", cloud_acc="", info_hash="", url="", parent_id="", path="", token=None):
    msg = (enc_str(1, cloud_name) + enc_str(2, cloud_acc) + enc_str(3, info_hash) +
           enc_str(4, url) + enc_str(5, parent_id) + enc_str(6, path))
    r = grpc_web("RestartOfflineTask", msg, token)
    return {"status": r["status"], "ok": r["status"] == "0", "errmsg": r.get("errmsg")}

# ---- 备份管理（覆盖旧实现，解析更完整）----
def backup_get_all(token=None):
    r = grpc_web("BackupGetAll", b"", token)
    out = []
    if r["data"]:
        d = _msg_fields(r["data"][0])
        for bs in d.get(1, []):
            f = _msg_fields(bs)
            b = _msg_fields(f[1][0]) if f.get(1) else {}
            dests = []
            for db in b.get(2, []):
                dd = _msg_fields(db)
                dests.append({"destinationPath": _s(dd, 1), "isEnabled": bool(_i(dd, 2))})
            out.append({"sourcePath": _s(b, 1), "destinations": dests,
                        "isEnabled": bool(_i(b, 6)), "fileSystemWatchEnabled": bool(_i(b, 7)),
                        "intervalSecs": _i(b, 8), "status": _i(f, 2), "statusMessage": _s(f, 3),
                        "watcherStatus": _i(f, 4), "watcherStatusMessage": _s(f, 5)})
    return {"status": r["status"], "backups": out}

def backup_get_status(source_path, token=None):
    r = grpc_web("BackupGetStatus", enc_str(1, source_path), token)
    d = _msg_fields(r["data"][0]) if r["data"] else {}
    b = _msg_fields(d[1][0]) if d.get(1) else {}
    return {"status": r["status"], "sourcePath": _s(b, 1), "runStatus": _i(d, 2),
            "statusMessage": _s(d, 3), "watcherStatus": _i(d, 4), "watcherStatusMessage": _s(d, 5)}

def backup_set_enabled(source_path, enabled, token=None):
    r = grpc_web("BackupSetEnabled", enc_str(1, source_path) + enc_bool(2, enabled), token)
    return {"status": r["status"], "ok": r["status"] == "0", "errmsg": r.get("errmsg")}

def backup_restart(source_path, token=None):
    r = grpc_web("BackupRestartWalkingThrough", enc_str(1, source_path), token)
    return {"status": r["status"], "ok": r["status"] == "0", "errmsg": r.get("errmsg")}


def _enc_bytes(field, b):
    if not b:
        return b""
    return _key(field, 2) + _vi(len(b)) + b

def create_file(parent_path, file_name, token=None):
    """在 CD2 parentPath 下新建空文件，返回 fileHandle（uint64）。"""
    r = grpc_web("CreateFile", enc_str(1, parent_path) + enc_str(2, file_name), token)
    d = _msg_fields(r["data"][0]) if r["data"] else {}
    return {"status": r["status"], "handle": _i(d, 1), "errmsg": r.get("errmsg")}

def write_file(file_handle, start_pos, buffer, close_file=False, token=None):
    """写入一段数据。返回 bytesWritten。"""
    msg = enc_int(1, file_handle) + enc_int(2, start_pos) + enc_int(3, len(buffer)) + \
          _enc_bytes(4, buffer) + enc_bool(5, close_file)
    # 大 buffer 时 grpc-web 单帧上限可能受限，调用方保证块大小
    r = grpc_web("WriteToFile", msg, token, timeout=120)
    d = _msg_fields(r["data"][0]) if r["data"] else {}
    return {"status": r["status"], "written": _i(d, 1), "errmsg": r.get("errmsg")}

def close_file(file_handle, token=None):
    r = grpc_web("CloseFile", enc_int(1, file_handle), token)
    d = _msg_fields(r["data"][0]) if r["data"] else {}
    return {"status": r["status"], "success": bool(_i(d, 1)), "error": _s(d, 2), "errmsg": r.get("errmsg")}


if __name__ == "__main__":
    import sys
    print("BASE", BASE, "TOKEN", (TOKEN[:8] + "…") if TOKEN else "(none)")
    print("GetSystemInfo:", get_system_info())
    print("GetMountPoints:", get_mount_points())
    print("list '/':", [f["name"] for f in list_dir("/")["files"]])
