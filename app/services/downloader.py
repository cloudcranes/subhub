"""Quark 下载队列 —— 类似 qBittorrent 的任务管理器（P1：下载到本地目录，不入库）。

设计：
- download_task 表存任务状态；本模块一个调度线程 + 若干工作线程并发下载。
- 支持断点续传（HTTP Range/206）、暂停/继续/取消、实时速度与剩余时间。
- 夸克直链带登录态会过期，故每个任务开始前现取 download_url。
"""

import os
import re
import time
import shutil
import json
import glob
import threading

import requests

from core import db, config, metrics, log
from integrations import quark

_UA = getattr(quark, "UA", "Mozilla/5.0")
_ACTIVE = set()
_LK = threading.Lock()
_STARTED = False

VIDEO_EXT = {".mp4", ".mkv", ".ts", ".m4v", ".avi", ".mov", ".flv", ".wmv",
             ".webm", ".rmvb", ".rm", ".mpg", ".mpeg", ".m2ts", ".iso"}


def _cfg(key, default):
    v = config.g(key, "")
    if v in (None, ""):
        v = os.environ.get(key)
    return v if v not in (None, "") else default


def root_dir():
    return _cfg("DOWNLOAD_ROOT", "/vol2/@team/Downloads/quark")


def max_active():
    try:
        return max(1, int(_cfg("DOWNLOAD_MAX_ACTIVE", "2")))
    except Exception:
        return 2


def speed_limit_bps():
    """每秒字节上限，0 表示不限速。"""
    try:
        kb = int(_cfg("DOWNLOAD_SPEED_KB", "0"))
        return kb * 1024 if kb > 0 else 0
    except Exception:
        return 0


_SESSION = None          # 全局"种子"会话：只保存/刷新登录态（__puus），不参与并发请求
_SESS_LK = threading.Lock()
_TLS = threading.local()


def _seed_static(sess):
    """把配置里的 QUARK_COOKIE 灌入给定会话。"""
    ck = (config.g("QUARK_COOKIE", "") or "").strip()
    for part in ck.split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            try:
                sess.cookies.set(k.strip(), v.strip(), domain=".quark.cn")
            except Exception:
                pass


def _global_session():
    """进程内唯一的种子会话（仅锁内创建），由 _run_one 刷新 __puus 后供各线程复制 cookie。"""
    global _SESSION
    with _SESS_LK:
        if _SESSION is None:
            s = requests.Session()
            _seed_static(s)
            _SESSION = s
        return _SESSION


def _new_session():
    """新建一个独立 Session，并复制种子会话里已刷新的动态 cookie（__puus 等）。"""
    s = requests.Session()
    _seed_static(s)
    with _SESS_LK:
        src = _SESSION
        cookies = [(c.name, c.value, c.domain, c.path) for c in src.cookies] if src is not None else []
    for (n, v, d, p) in cookies:
        try:
            s.cookies.set(n, v, domain=d, path=p)
        except Exception:
            try:
                s.cookies.set(n, v)
            except Exception:
                pass
    return s


def _get_session():
    """每线程独立的会话（消除多线程共享同一 Session 的 Cookie/连接池竞态，R-05）；
    首次使用时从种子会话复制最新登录态，保证分片连接也能拿到 __puus。"""
    sess = getattr(_TLS, "session", None)
    if sess is None:
        sess = _new_session()
        _TLS.session = sess
    return sess


def _refresh_puus(sess):
    """调用一次 file/sort，让服务端下发新的 __puus（否则直链 CDN 报 require login/auth not found）。"""
    try:
        sess.get("https://drive-pc.quark.cn/1/clouddrive/file/sort",
                 headers={"User-Agent": _UA, "Referer": "https://pan.quark.cn/",
                          "Origin": "https://pan.quark.cn"},
                 params={"pr": "ucpro", "fr": "pc", "uc_param_str": "", "pdir_fid": "0",
                         "_page": "1", "_size": "1", "_fetch_total": "1",
                         "_sort": "file_type:asc,updated_at:desc"},
                 timeout=20)
    except Exception:
        pass


def _now():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _q(sql, args=()):
    # D6-P2-3：复用 db 的线程本地连接（统一 PRAGMA/WAL 语义），不再每次新建连接。
    c = db._tls_conn()
    return [dict(r) for r in c.execute(sql, args).fetchall()]


def _exec(sql, args=()):
    # D6-P2-3：复用线程本地连接；显式提交（该函数语义为「立即落盘」）。
    c = db._tls_conn()
    cur = c.execute(sql, args)
    c.commit()
    return cur.lastrowid


def _one(tid):
    r = _q("SELECT * FROM download_task WHERE id=?", (tid,))
    return r[0] if r else None


def _set(tid, **kv):
    if not kv:
        return
    kv["updated"] = _now()
    sets = ",".join("%s=?" % k for k in kv)
    _exec("UPDATE download_task SET %s WHERE id=?" % sets, list(kv.values()) + [tid])


def _set_if_downloading(tid, **kv):
    """R4-C-04：只有任务仍处 downloading 时才允许写入，返回是否生效（1/0）。

    收尾段的取消复查（`_st_post`）与最终 `_set(status="done")` 之间存在窗口：用户在此
    窗口点「停止」→ control() 已写 cancelled 并删分片，worker 随后把 status 覆盖成 done，
    取消被吞成「完成」。这里用 SQL 条件写 `WHERE id=? AND status='downloading'` 关闭该窗口。

    生效与否通过回读判定：`_exec` 只返回 lastrowid，不给 rowcount；写入后若状态没变成
    目标值，说明条件未命中（任务已被取消 / 被 watchdog 复位 / 行已不存在）。
    """
    if not kv:
        return 0
    kv["updated"] = _now()
    sets = ",".join("%s=?" % k for k in kv)
    _exec("UPDATE download_task SET %s WHERE id=? AND status='downloading'" % sets,
          list(kv.values()) + [tid])
    cur = _one(tid) or {}
    want = str(kv.get("status") or "")
    if want and str(cur.get("status") or "") != want:
        return 0
    return 1


def _claim_dl(tid):
    """A-04：DB 原子 CAS 抢占下载任务——仅当仍为 queued 时改为 downloading，并写入
    run_owner/run_started_at。多进程同时调度同一任务时只有抢到者返回 True，其余放弃，
    避免多进程重复下载同一文件。"""
    owner = db.current_owner()
    c = db._tls_conn()
    try:
        cur = c.execute(
            "UPDATE download_task SET status='downloading', run_owner=?, run_started_at=?, "
            "speed=0, eta=0, msg='获取直链…' WHERE id=? AND status='queued'",
            (owner, _now(), tid))
        c.commit()
        return cur.rowcount > 0
    except Exception:
        try:
            c.rollback()
        except Exception:
            pass
        return False


def _release_dl(tid, owner=None):
    """A-04：释放下载任务的 run_owner（终态/pause 后调用），owner 不匹配时不误清他人租约。"""
    try:
        if owner is None:
            _exec("UPDATE download_task SET run_owner=NULL WHERE id=?", (tid,))
        else:
            _exec("UPDATE download_task SET run_owner=NULL WHERE id=? AND run_owner=?", (tid, owner))
    except Exception:
        pass


def _dl_touch(tid):
    """A-04：下载期间心跳续约（刷新 run_started_at），供其它进程/清理判断存活性。"""
    try:
        _exec("UPDATE download_task SET run_started_at=? WHERE id=? AND run_owner=?",
              (_now(), tid, db.current_owner()))
    except Exception:
        pass


def _safe_rel(rel):
    parts = []
    for p in str(rel or "").replace("\\", "/").split("/"):
        p = p.strip()
        if not p or p in (".", ".."):
            continue
        parts.append(re.sub(r'[<>:"|?*\x00-\x1f]', "_", p))
    return "/".join(parts) or "download.bin"


def _is_video(name):
    return os.path.splitext(name or "")[1].lower() in VIDEO_EXT


def _ep_no(name):
    try:
        from services import episodes
        ps = episodes.eps_from_filename(name or "")
        if ps:
            return ps[0][1]
    except Exception:
        pass
    m = re.search(r"(?:^|[^0-9])(\d{1,4})(?:[^0-9]|$)", name or "")
    if m:
        v = int(m.group(1))
        if 0 < v <= 2000:
            return v
    return 0


def add_from_share(url, pwd="", subdir="", name="", rename=False, season=0, title="", skip_existing=False, skip_123=None):
    """解析夸克分享并把其中的视频文件加入下载队列。返回统计。"""
    ps = quark.parse_share(url or "", pwd or "")
    if not ps:
        return {"ok": False, "error": "无法识别的夸克分享链接"}
    sid, passwd = ps["shareId"], ps.get("pwd", "")
    pv = quark.preview_share(sid, passwd)
    if not pv.get("success"):
        return {"ok": False, "error": pv.get("error") or "分享解析失败"}
    st = pv.get("stoken") or ""
    tree = pv.get("tree") or []
    files = [n for n in tree if not n.get("isDir") and _is_video(n.get("name")) and int(n.get("size") or 0) > 0]
    if not files:
        return {"ok": False, "error": "该分享中没有可下载的视频文件", "share_id": sid}
    # 顶层目录名（分享根文件夹）
    top_name = ""
    for n in tree:
        rel0 = (n.get("rel") or n.get("name") or "").strip("/")
        if n.get("isDir") and "/" not in rel0:
            top_name = rel0
            break
    if not top_name and tree:
        top_name = ((tree[0].get("rel") or tree[0].get("name") or "").strip("/").split("/")[0])

    base = os.path.join(root_dir(), _safe_rel(name or subdir or top_name or sid))
    added, skipped = 0, 0
    _season = 0
    try:
        _season = int(season or 0)
    except Exception:
        _season = 0
    # 跳过本地媒体库已存在的集
    _lib_set = set()
    if skip_existing:
        try:
            from services import library
            lib = library.scan(title or name or top_name)
            for _sn, _eps in (lib.get("seasons") or {}).items():
                for _e in _eps:
                    _lib_set.add((int(_sn), int(_e)))
        except Exception:
            _lib_set = set()
    _skip123_set = set()
    try:
        for _nm in (skip_123 or []):
            if _nm:
                _skip123_set.add(str(_nm))
    except Exception:
        _skip123_set = set()
    for f in files:
        rel = (f.get("rel") or f.get("name") or "")
        parts = [x for x in rel.split("/") if x]
        if parts and parts[0] == top_name:
            parts = parts[1:]
        leaf = parts[-1] if parts else rel
        if _skip123_set and leaf in _skip123_set:
            skipped += 1
            continue
        _ep = _ep_no(leaf)
        _s = _season
        if _lib_set:
            _m = re.search(r"[Ss](\d{1,2})[Ee](\d{1,4})", leaf)
            if _m:
                _s = int(_m.group(1))
            if _ep and ((_s, _ep) in _lib_set or (0, _ep) in _lib_set):
                skipped += 1
                continue
        if rename and title:
            ep = _ep_no(leaf)
            if ep:
                ext = os.path.splitext(leaf)[1] or ""
                if _season > 0:
                    leaf = "%s S%02dE%02d%s" % (title, _season, ep, ext)
                else:
                    leaf = "%s E%02d%s" % (title, ep, ext)
                parts = parts[:-1] + [leaf] if parts else [leaf]
        save_path = os.path.join(base, *[_safe_rel(x) for x in parts]) if parts else os.path.join(base, _safe_rel(leaf))
        # 已存在同名文件：只有大小一致才算「已完成」，否则视为半成品/旧版本重下。
        # D3-P2：旧实现只要 os.path.isfile 就跳过，同名但大小不同（不同画质/上次中断留下的
        # 残缺文件）会永久占位，任务永远不入库而队列显示 skipped。
        if os.path.isfile(save_path):
            try:
                _local_sz = os.path.getsize(save_path)
            except Exception:
                _local_sz = -1
            _want_sz = int(f.get("size") or 0)
            if not _want_sz or _local_sz == _want_sz:
                skipped += 1
                continue
            try:
                os.remove(save_path)
            except Exception as e:
                try:
                    log.warn("downloader.stale_remove", e, save_path)
                except Exception:
                    pass
                skipped += 1
                continue
        # 已在队列中则跳过（含 error：失败过的同一文件不能重复插入，
        # 否则每轮补集都会多一条 error 记录，队列与统计一起膨胀）。
        dup = _q("SELECT id FROM download_task WHERE share_id=? AND fid=? AND status IN "
                 "('queued','downloading','paused','done','error')", (sid, f.get("fid") or ""))
        if dup:
            skipped += 1
            continue
        _exec("INSERT INTO download_task(created,updated,source,share_id,stoken,fid,share_fid_token,"
              "file_name,size,save_path,status,downloaded,speed,eta,msg) "
              "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
              (_now(), _now(), "quark", sid, st, f.get("fid") or "", f.get("shareFidToken") or "",
               f.get("rel") or f.get("name") or "", int(f.get("size") or 0), save_path,
               "queued", 0, 0, 0, "排队中"))
        added += 1
    return {"ok": True, "share_id": sid, "added": added, "skipped": skipped, "total": len(files)}


_PROBE_RE = None


def _probe_pat():
    global _PROBE_RE
    if _PROBE_RE is None:
        _PROBE_RE = re.compile(r"^(_subhub_probe|_qprobe_|_zz_probe)", re.I)
    return _PROBE_RE


def _trash_probe_folder(pan123, folder_id, name="_subhub_probe"):
    """把临时探针目录移入 123 回收站（目录 Type=1，trash_item 走 S3KeyFlag='0'）。"""
    if not folder_id:
        return False
    try:
        ok = pan123.trash_item({"FileId": folder_id, "Type": 1,
                                "FileName": name or "_subhub_probe", "S3KeyFlag": "0"})
        if not ok:
            try:
                metrics.inc("probe_cleanup_fail")
            except Exception:
                pass
        return ok
    except Exception as e:
        try:
            metrics.inc("probe_cleanup_fail")
        except Exception:
            pass
        try:
            log.err("probe_cleanup", e)
        except Exception:
            pass
        return False


def sweep_probe_folders():
    """清理历史遗留的探针目录（_subhub_probe / _qprobe_* / _zz_probe*）。

    范围：123 根目录一级 + EMBY 各分类目录一级（这两处是探测目录的落点），
    只删目录、不碰任何文件，删之无损。
    """
    from integrations import pan123
    pat = _probe_pat()
    removed = 0

    def _sweep(parent_id):
        n = 0
        try:
            items = pan123._list_dir(str(parent_id))
        except Exception as e:
            try:
                log.err("probe_sweep_list", e)
            except Exception:
                pass
            return 0
        for it in items:
            if int(it.get("Type") or 0) != 1:
                continue
            nm = it.get("FileName") or ""
            if pat.match(nm):
                if _trash_probe_folder(pan123, it.get("FileId"), nm):
                    n += 1
        return n

    removed += _sweep("0")
    try:
        root_items = pan123._list_dir("0")
    except Exception:
        root_items = []
    emby = next((i for i in root_items
                 if (i.get("FileName") or "") == "EMBY" and int(i.get("Type") or 0) == 1), None)
    if emby:
        try:
            cats = pan123._list_dir(str(emby.get("FileId")))
        except Exception:
            cats = []
        for c in cats:
            if int(c.get("Type") or 0) == 1:
                removed += _sweep(c.get("FileId"))
    if removed:
        try:
            metrics.inc("probe_swept", removed)
        except Exception:
            pass
    return removed


def check_123(url, pwd="", names=None):
    """下载前预检：对分享内每个视频文件，用夸克 md5+size 向 123 云盘 upload_request 探测能否秒传。
    命中 Reuse 即该文件已在 123（可秒传，无需下载）；命中的探针文件随即移入回收站。
    探针目录 _subhub_probe 是临时目录，探测结束（含异常）一律回收，不在 123 留痕。
    返回 {ok,total,reuse,need_download,files:[{name,size,md5,reuse,err}]}。
    """
    from integrations import pan123
    from core import parallel
    ps = quark.parse_share(url or "", pwd or "")
    if not ps:
        return {"ok": False, "error": "无法识别的夸克分享链接"}
    sid, passwd = ps["shareId"], ps.get("pwd", "")
    pv = quark.preview_share(sid, passwd)
    if not pv.get("success"):
        return {"ok": False, "error": pv.get("error") or "分享解析失败"}
    st = pv.get("stoken") or ""
    tree = pv.get("tree") or []
    vids = [n for n in tree if not n.get("isDir") and _is_video(n.get("name")) and int(n.get("size") or 0) > 0]
    if names:
        _ns = set(str(x) for x in names)
        vids = [n for n in vids if (n.get("name") or "") in _ns]
    if not vids:
        return {"ok": False, "error": "没有可检测的视频文件"}
    # D3-P2：旧实现静默截断到 300 条，调用方会以为「只有这些文件」→ 超出的集永远不预检、
    # 也永远不进入秒传路径。现在把截断事实透出，让上层显式告警而不是假装完整。
    _all_n = len(vids)
    vids = vids[:300]
    truncated = _all_n > len(vids)
    if truncated:
        try:
            print("[downloader] check_123 预检截断：共 %d 个视频，只检测前 %d 个"
                  % (_all_n, len(vids)), flush=True)
        except Exception:
            pass
    try:
        links = quark.get_file_links(sid, st, vids)
    except Exception as e:
        return {"ok": False, "error": "取文件哈希失败：%s" % e}
    try:
        probe = pan123.ensure_folder("0", "_subhub_probe")
    except Exception as e:
        return {"ok": False, "error": "123 探针目录创建失败：%s" % e}
    def _probe_one(n):
        key = str(n.get("fid") or "")
        lk = links.get(key) or links.get(n.get("fid")) or {}
        md5 = pan123.decode_md5(lk.get("md5") or lk.get("hash") or "")
        size = int(n.get("size") or lk.get("size") or 0)
        reuse = False
        err = ""
        if not md5:
            err = "无 md5"
        else:
            try:
                d = pan123.upload_request(probe, n.get("name") or "", size, md5)
                info = d.get("Info") or {}
                fid = str(info.get("FileId") or d.get("FileId") or "")
                reuse = bool(d.get("Reuse") and fid and fid != "0")
                if reuse:
                    try:
                        pan123.trash_item({"FileId": info.get("FileId") or fid,
                                           "Size": info.get("Size") or size,
                                           "S3KeyFlag": info.get("S3KeyFlag"),
                                           "Etag": info.get("Etag") or md5})
                    except Exception:
                        pass
            except Exception as e:
                err = str(e)
        return {"name": n.get("name") or "", "size": size, "md5": md5, "reuse": reuse, "err": err}

    out = []
    try:
        out = [r for r in parallel.pmap(_probe_one, vids) if r is not None]
    finally:
        # 探针目录是临时产物：无论探测成功、失败还是异常，都必须回收，
        # 绝不在 123 云盘留下 _subhub_probe 目录（含其中可能残留的 0 字节占位项）。
        _trash_probe_folder(pan123, probe)
    reuse_n = sum(1 for r in out if r.get("reuse"))
    try:
        metrics.inc("fast_checks", 1)
        metrics.inc("fast_reuse", reuse_n)
        metrics.inc("fast_miss", len(out) - reuse_n)
    except Exception:
        pass
    return {"ok": True, "total": len(out), "reuse": reuse_n,
            "need_download": len(out) - reuse_n, "files": out, "probe_folder": "",
            "truncated": truncated, "skipped_files": (_all_n - len(vids)) if truncated else 0}


def list_tasks(limit=300):
    rows = _q("SELECT * FROM download_task ORDER BY id DESC LIMIT ?", (int(limit),))
    stats = {
        "queued": 0, "downloading": 0, "paused": 0, "done": 0, "error": 0, "cancelled": 0,
        "total_speed": 0,
    }
    for r in rows:
        s = r.get("status") or "queued"
        stats[s] = stats.get(s, 0) + 1
        if s == "downloading":
            stats["total_speed"] += int(r.get("speed") or 0)
    return {"items": rows, "stats": stats, "root": root_dir(),
            "max_active": max_active(), "speed_limit_kb": int(_cfg("DOWNLOAD_SPEED_KB", "0") or 0)}


def _cleanup_part_files(save_path):
    """A-27：取消任务时清理全部分片与续传元数据。

    多连接下载会生成 save_path.part、save_path.part0..partN，以及续传元数据
    save_path.partmeta；旧的 cancel 只删 .part，导致 .partN / .partmeta 残留。
    这里用 glob.escape 保证路径中的特殊字符被正确转义，".part*" 覆盖 .part、.partN 与 .partmeta。
    """
    base = save_path or ""
    if not base:
        return
    try:
        for p in glob.glob(glob.escape(base) + ".part*"):
            try:
                if os.path.isfile(p):
                    os.remove(p)
            except Exception:
                pass
    except Exception:
        pass
    meta = base + ".partmeta"
    try:
        if os.path.isfile(meta):
            os.remove(meta)
    except Exception:
        pass


def control(tid, action):
    r = _one(tid)
    if not r:
        return {"ok": False, "error": "任务不存在"}
    st = r.get("status")
    if action == "pause":
        if st in ("queued", "downloading"):
            _set(tid, status="paused", speed=0, eta=0, msg="已暂停")
    elif action == "resume":
        if st in ("paused", "error"):
            _set(tid, status="queued", err="", msg="已恢复，排队中")
    elif action == "cancel":
        save_path = r.get("save_path") or ""
        if st in ("queued", "downloading", "paused", "error"):
            _set(tid, status="cancelled", speed=0, eta=0, msg="已取消")
            _cleanup_part_files(save_path)
    elif action == "retry":
        if st in ("error", "cancelled"):
            _set(tid, status="queued", err="", downloaded=0, speed=0, eta=0, msg="重新排队")
    else:
        return {"ok": False, "error": "未知操作"}
    return {"ok": True}


def clear_done():
    try:
        _exec("DELETE FROM download_task WHERE status IN ('done','cancelled')")
    except Exception as e:
        log.err("downloader.clear_done", e)
        return {"ok": False, "error": "清理失败：数据库繁忙，请稍后重试"}
    return {"ok": True}


def _dispatch():
    ma = max_active()
    with _LK:
        slots = ma - len(_ACTIVE)
    if slots <= 0:
        return
    rows = _q("SELECT * FROM download_task WHERE status='queued' ORDER BY id ASC LIMIT ?", (max(4, slots * 3),))
    for r in rows:
        with _LK:
            if len(_ACTIVE) >= ma:
                break
            if r["id"] in _ACTIVE:
                continue
            _ACTIVE.add(r["id"])
        try:
            threading.Thread(target=_run_one, args=(r["id"],), daemon=True).start()
        except Exception as e:
            # C-P2-27：Thread.start() 失败（如资源耗尽）必须回滚 _ACTIVE 占位，
            # 否则该 id 永远占着槽位、此后再也不被调度（泄漏且不重试）。
            with _LK:
                _ACTIVE.discard(r["id"])
            try:
                log.warn("downloader.dispatch", e, "id=%s" % r["id"])
            except Exception:
                pass


def _loop():
    _wd_tick = 0
    _spin_err = 0
    while True:
        try:
            _dispatch()
            _spin_err = 0
        except Exception as e:
            # D1-P2：调度循环空转不能静默——首次与每 60 次打日志，避免日志刷屏
            _spin_err += 1
            if _spin_err == 1 or _spin_err % 60 == 0:
                log.err("downloader.loop", e)
        # P3 watchdog：每 ~60s 扫一次 downloading 行，把「owner 进程已死」或
        # 「心跳 run_started_at 已超 STALL 秒未刷新」的任务复位为 queued，
        # 避免进程崩溃/线程卡死后任务永久停在 downloading（既不重试也不报错）。
        _wd_tick += 1
        if _wd_tick % 60 == 1:
            try:
                _reap_stalled_downloads()
            except Exception as e:
                # D1-P2：watchdog 自身失败必须留痕，否则「任务永久 downloading」将无从排查。
                log.err("downloader.watchdog", e)
        time.sleep(1.0)


def _reap_stalled_downloads():
    """P3：回收卡死的下载任务。

    - 本进程内仍在 _ACTIVE 的任务一律跳过（线程还活着，不能为同一行再起线程）。
    - owner 进程已不存在（崩溃/被杀）→ 直接复位 queued。
    - owner 存活但心跳超过阈值（默认 DOWNLOAD_STALL_SECONDS=1800）未刷新 → 视为线程卡死，
      复位 queued 交由 _claim_dl 重新抢占；下载循环与分片合并都会续心跳（R5C-02）。
    """
    try:
        stall = int(_cfg("DOWNLOAD_STALL_SECONDS", "1800") or 1800)
    except Exception:
        stall = 1800
    now_t = time.time()
    try:
        rows = _q("SELECT id, run_owner, run_started_at FROM download_task WHERE status='downloading'")
    except Exception:
        return
    for r in rows:
        # R5C-02：本进程仍有登记线程（_ACTIVE 持有）时直接跳过——线程活着就不该被复位，
        # 否则 _dispatch 会为同一行再起一个线程，两个线程同时写同一目标文件。
        # docstring 早就这么写，但旧实现先 discard 再复位，注释与代码相反。
        with _LK:
            if r["id"] in _ACTIVE:
                continue
        ow = r.get("run_owner")
        try:
            alive = bool(db._pid_alive(ow)) if ow else False
        except Exception:
            alive = False
        stale_hb = False
        rs = r.get("run_started_at")
        if rs:
            try:
                stale_hb = (now_t - time.mktime(time.strptime(rs, "%Y-%m-%d %H:%M:%S"))) > stall
            except Exception:
                stale_hb = False
        if (not alive) or stale_hb:
            try:
                with _LK:
                    _ACTIVE.discard(r["id"])   # 本进程内若仍持槽，一并释放，避免永久占槽
            except Exception:
                pass
            try:
                _exec("UPDATE download_task SET status='queued', speed=0, eta=0, "
                      "msg='watchdog 恢复（%s）', run_owner=NULL WHERE id=? AND status='downloading'"
                      % ("owner 已退出" if not alive else "心跳超时"), (r["id"],))
            except Exception:
                pass


def _supports_range(url):
    try:
        sess = _get_session()
        with sess.get(url, headers={"User-Agent": _UA, "Referer": "https://pan.quark.cn/",
                                    "Range": "bytes=0-1"}, stream=True, timeout=20) as r:
            return r.status_code == 206
    except Exception:
        return False


def _merge_parts(parts, path, tid=None):
    """把多个分片原子合并到最终 path：先写 path+'.tmp'，成功后 os.replace。

    失败时删除 .tmp，绝不留下半截最终文件（避免前端/播放器读到不完整文件）。
    成功返回 True；失败抛原始异常（调用方负责清理 parts 并置错误）。
    R5C-02：合并大文件可能超过 DOWNLOAD_STALL_SECONDS，期间必须续心跳（_dl_touch），
    否则 watchdog 会把仍存活的合并任务判成卡死、复位 queued 再起一个线程写同一文件。
    """
    tmp = path + ".tmp"
    last_touch = time.time()
    try:
        with open(tmp, "wb") as out:
            for p in parts:
                with open(p, "rb") as f:
                    while True:
                        chunk = f.read(1024 * 1024)
                        if not chunk:
                            break
                        out.write(chunk)
                        if tid is not None and (time.time() - last_touch) >= 30:
                            _dl_touch(tid)
                            last_touch = time.time()
        os.replace(tmp, path)
        return True
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass
        raise


def _dl_meta_rm(meta_path):
    try:
        os.remove(meta_path)
    except Exception:
        pass


def _dl_resume_plan(path, parts, ranges, total, conn, url):
    """A-03：计算可安全续传的已下载字节数，并校验/写入分片 sidecar 元数据。

    只有当现存 .partN 与本次下载的 total / 连接数 / Range 布局 / 直链完全一致，
    且每个分片大小不超过其 Range 容量时才复用；否则视为残留/串片，整片清理重下，
    防止静默拼出大小相同但内容错误的文件。返回 (done, meta_path)。
    """
    meta_path = path + ".partmeta"
    layout = [[a, (b if b is not None else -1)] for (a, b) in ranges]

    def _read():
        try:
            with open(meta_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return None

    def _write():
        try:
            with open(meta_path, "w", encoding="utf-8") as f:
                json.dump({"total": total, "conn": conn, "layout": layout,
                           "url": url, "ts": time.time(), "v": 1}, f)
        except Exception:
            pass

    def _ok(om):
        if not isinstance(om, dict):
            return False
        try:
            if int(om.get("total") or 0) != int(total or 0):
                return False
            if int(om.get("conn") or 0) != conn:
                return False
            if om.get("url") != url:
                return False
            if om.get("layout") != layout:
                return False
        except Exception:
            return False
        for i, p in enumerate(parts):
            if not os.path.isfile(p):
                continue
            a, b = ranges[i]
            cap = (b - a + 1) if b is not None else None
            if cap is not None and os.path.getsize(p) > cap:
                return False
        return True

    om = _read()
    done = [os.path.getsize(p) if os.path.isfile(p) else 0 for p in parts]
    if total and sum(done) > total:
        for p in parts:
            try: os.remove(p)
            except Exception: pass
        done = [0] * conn
        _dl_meta_rm(meta_path)
    elif sum(done) > 0 and not _ok(om):
        # 有残留分片但无有效元数据 / 与当前下载布局不符 → 拒绝复用，整片清理重下
        for p in parts:
            try: os.remove(p)
            except Exception: pass
        done = [0] * conn
        _dl_meta_rm(meta_path)
    _write()
    return done, meta_path


def _download_file(tid, url, path, total):
    """多连接分片下载单个文件；单文件多 Range 连接可绕开夸克单流限速。"""
    conn = max(1, int(_cfg("DOWNLOAD_CONNECTIONS", "6") or 6))
    if not total or total < 8 * 1024 * 1024:
        conn = 1
    elif conn > 1 and not _supports_range(url):
        conn = 1
    limit = speed_limit_bps()
    _owner = db.current_owner()
    if conn == 1:
        parts = [path + ".part"]
    else:
        parts = [path + ".part%d" % i for i in range(conn)]
    chunk = (total // conn) if conn > 1 else total
    ranges = []
    for i in range(conn):
        a = i * chunk
        b = (a + chunk - 1) if i < conn - 1 else (total - 1 if total else None)
        ranges.append((a, b))
    # A-03：分片续传元数据校验（不符则整片清理重下，防静默拼出损坏文件）。
    done, meta_path = _dl_resume_plan(path, parts, ranges, total, conn, url)
    counts = list(done)
    lock = threading.Lock()
    stop = {"f": False}
    err = {"e": None}

    # FIX-P1-3：令牌桶限速下沉到读取循环（原本在监控线程里 sleep，无法真正压制 worker，
    # 多 worker 仍会超速）。这里按「累计字节 / 目标时长」做全局配速，所有 worker 共享。
    _thr = {"bytes": 0.0, "t0": time.time()}

    def _throttle(nbytes):
        if not limit or nbytes <= 0:
            return
        with lock:
            _thr["bytes"] += nbytes
            target = _thr["bytes"] / float(limit)   # 该字节量应耗时的秒数
            elapsed = time.time() - _thr["t0"]
            delay = target - elapsed
        while delay > 0 and not stop["f"]:
            d = delay if delay < 0.2 else 0.2
            time.sleep(d)
            delay -= d

    def worker(i):
        a, b = ranges[i]
        p = parts[i]
        start = a + done[i]
        if b is not None and start > b:
            return
        headers = {"User-Agent": _UA, "Referer": "https://pan.quark.cn/"}
        if conn > 1 or done[i] > 0:
            headers["Range"] = "bytes=%d-%s" % (start, "" if b is None else str(b))
        try:
            sess = _get_session()
            with sess.get(url, headers=headers, stream=True, timeout=(20, 60)) as resp:
                if resp.status_code == 416:
                    # D3-P2：416 只说明「这个 Range 起点越界」，不代表分片已完整。
                    # 旧实现直接 return，让该分片静默记为 0 字节完成 → 最终 tot != total
                    # 报 size-mismatch，或（当 total 未知时）把残缺文件当成功入库。
                    # 现在把该分片判为失败并终止整次下载，交给上层重试。
                    raise IOError("HTTP 416 Range 越界（start=%d）" % start)
                if resp.status_code not in (200, 206):
                    raise IOError("HTTP %s" % resp.status_code)
                if resp.status_code == 200 and conn > 1:
                    raise IOError("server-no-range")
                if resp.status_code == 200 and done[i] > 0:
                    # A-10：服务器忽略 Range 返回 200 全量（或单连接续传被降级），必须整份
                    # 重写、计数清零；否则 counts 仍从 done 累加，落盘正确但 tot>total 会被
                    # 误判 size-mismatch 且从不重下。
                    with lock:
                        counts[i] = 0
                    done[i] = 0
                    mode = "wb"
                else:
                    mode = "ab" if (done[i] > 0 and resp.status_code == 206) else "wb"
                with open(p, mode) as f:
                    for c in resp.iter_content(1024 * 512):
                        if not c:
                            continue
                        if stop["f"]:
                            return
                        f.write(c)
                        with lock:
                            counts[i] += len(c)
                        _throttle(len(c))
        except Exception as e:
            err["e"] = str(e)
            stop["f"] = True

    ths = [threading.Thread(target=worker, args=(i,), daemon=True) for i in range(conn)]
    for t in ths:
        t.start()
    t0 = time.time(); last = t0; last_tot = sum(done)
    while any(t.is_alive() for t in ths):
        time.sleep(1.0)
        with lock:
            tot = sum(counts)
        cur = time.time()
        spd = int((tot - last_tot) / max(1e-6, cur - last))
        last, last_tot = cur, tot
        eta = int((total - tot) / spd) if (total and spd > 0) else 0
        _set(tid, downloaded=tot, speed=spd, eta=eta)
        _dl_touch(tid)
        st = _one(tid)
        if not st or st.get("status") != "downloading":
            stop["f"] = True
            for t in ths:
                t.join(timeout=5)
            if st and st.get("status") == "cancelled":
                for p in parts:
                    try: os.remove(p)
                    except Exception: pass
            _set(tid, speed=0, eta=0)
            return st.get("status") if st else "paused"
    for t in ths:
        t.join(timeout=5)
    # C-P2-26：合并窗口内到达的取消不能被忽略——合并前复查状态。
    _st_pre = _one(tid)
    if _st_pre and _st_pre.get("status") == "cancelled":
        for p in parts:
            try: os.remove(p)
            except Exception: pass
        _dl_meta_rm(meta_path)
        _set(tid, speed=0, eta=0)
        return "cancelled"
    if stop["f"] and err["e"]:
        _set(tid, status="error", err=err["e"], speed=0, eta=0, msg="下载异常：%s" % err["e"])
        return "error"
    with lock:
        tot = sum(counts)
    if total and tot != total:
        # A-10：大小不符时清理分片与元数据，避免下次错误续传拼出损坏文件。
        for p in parts:
            try:
                os.remove(p)
            except Exception:
                pass
        _dl_meta_rm(meta_path)
        _set(tid, status="error", err="size-mismatch", speed=0, eta=0,
             msg="大小校验失败 %d/%d" % (tot, total))
        return "error"
    if conn == 1:
        os.replace(parts[0], path)
        _dl_meta_rm(meta_path)
    else:
        # FIX-P1-3：多连接分片原子合并；合并失败清理分片与半成品，绝不残留最终文件。
        try:
            _merge_parts(parts, path, tid=tid)
        except Exception as e:
            log.err("downloader.merge", e, path)
            for p in parts:
                try: os.remove(p)
                except Exception: pass
            _dl_meta_rm(meta_path)
            _set(tid, status="error", err="merge-failed", speed=0, eta=0, msg="合并失败：%s" % e)
            return "error"
        for p in parts:
            try: os.remove(p)
            except Exception: pass
        _dl_meta_rm(meta_path)
    # C-P2-26：合并完成、置 done 前再复查一次，避免 merge 期间到达的取消被吞成 done。
    _st_post = _one(tid)
    if _st_post and _st_post.get("status") == "cancelled":
        try: os.remove(path)
        except Exception: pass
        _dl_meta_rm(meta_path)
        _set(tid, speed=0, eta=0)
        return "cancelled"
    sz = os.path.getsize(path) if os.path.isfile(path) else 0
    if not _set_if_downloading(tid, status="done", downloaded=sz, speed=0, eta=0,
                               msg="完成（%s）" % _human(sz)):
        # R4-C-04：写 done 前任务已不在 downloading（用户取消 / watchdog 复位），
        # 不得把已取消任务复活成 done。保留现状并留痕，由调用方按实际状态收尾。
        _cur = _one(tid) or {}
        log.warn("downloader.done_skipped",
                 "tid=%s status=%s（任务已不在 downloading，done 写入被丢弃）"
                 % (tid, _cur.get("status")))
        return str(_cur.get("status") or "unknown")
    return "done"


def _run_one(tid):
    _owner = db.current_owner()
    try:
        # A-04：DB CAS 抢占，只有把 queued 成功切成 downloading 的进程才继续；
        # 其余（他进程已抢到 / 已不是 queued）直接退出。
        if not _claim_dl(tid):
            return
        r = _one(tid)
        if not r:
            return
        node = {"fid": r.get("fid") or "", "shareFidToken": r.get("share_fid_token") or ""}
        try:
            links = quark.get_file_links(r["share_id"], r.get("stoken") or "", [node])
        except Exception as e:
            _set(tid, status="error", err=str(e), msg="取文件信息失败：%s" % e)
            return
        info = links.get(r.get("fid")) or {}
        url = info.get("downloadUrl") or ""
        if not url:
            _set(tid, status="error", err="no_url", msg="未取到直链（分享可能失效或需刷新夸克 Cookie）")
            return
        total = int(info.get("size") or r.get("size") or 0)
        path = r.get("save_path") or os.path.join(root_dir(), _safe_rel(r.get("file_name")))
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        _set(tid, msg="下载中", size=total)
        # 刷新"种子"会话的 __puus，随后各下载线程创建独立会话时会复制到最新登录态
        _refresh_puus(_global_session())
        _download_file(tid, url, path, total)
    except Exception as e:
        log.err("downloader.run_one", e, str(tid))
        _set(tid, status="error", err=str(e), speed=0, eta=0, msg="下载异常：%s" % e)
    finally:
        with _LK:
            _ACTIVE.discard(tid)
        _release_dl(tid, _owner)


def _human(n):
    try:
        n = float(n or 0)
    except Exception:
        return "0B"
    for u in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or u == "TB":
            return ("%.1f%s" % (n, u)) if u != "B" else ("%d%s" % (n, u))
        n /= 1024.0


def start():
    global _STARTED
    with _LK:
        if _STARTED:
            return
        _STARTED = True
    # A-04：进程重启后只回收「孤儿」下载行（无 owner 或 owner 进程已死），
    # 不再无条件复位所有 downloading——否则多进程部署下会把别的存活进程正在下载的任务踢回队列导致双跑。
    try:
        rows = _q("SELECT id, run_owner FROM download_task WHERE status='downloading'")
        for _r in rows:
            _ow = _r.get("run_owner")
            alive = False
            if _ow:
                try:
                    alive = bool(db._pid_alive(_ow))
                except Exception:
                    alive = False
            if not alive:
                _exec("UPDATE download_task SET status='queued', speed=0, eta=0, msg='重启恢复', "
                      "run_owner=NULL WHERE id=?", (_r.get("id"),))
    except Exception as e:
        log.err("downloader.start.recover", e)
    threading.Thread(target=_loop, daemon=True, name="dlq").start()
    # 启动即清扫历史遗留探针目录（_subhub_probe/_qprobe_*/_zz_probe*），后台执行、失败不影响启动
    try:
        threading.Thread(target=sweep_probe_folders, daemon=True, name="probe-sweep").start()
    except Exception:
        pass
