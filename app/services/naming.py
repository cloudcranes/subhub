"""命名 / 目录列举 基础工具（独立模块，供 normalize 与 transfer 共享）。

历史上这些函数定义在 services/transfer.py，被 services/normalize.py 反向 import，
形成 normalize <-> transfer 的双向依赖。A-21：下沉到此独立模块，二者只保留单向依赖
（normalize / transfer 都依赖 naming；naming 不依赖任何 services 业务模块）。

本模块仅依赖 core/state 与 integrations（cd2 / pan），不 import transfer / normalize，
因此导入顺序任意都不会有循环。
"""
import threading
import time

from core import log
from integrations import cd2, pan


def _sub_keyword(sub):
    """从订阅/伪订阅 dict 取检索关键词：优先 keyword（list 取首项 / str），回落 name。"""
    kw = sub.get("keyword")
    if isinstance(kw, list) and kw:
        return kw[0]
    if isinstance(kw, str) and kw:
        return kw
    return sub.get("name") or ""


def _cs_folder_items(cid):
    """CloudSaver：列出某目录（cid）下的子项（文件夹）。异常时返回 []。"""
    try:
        r = pan.cs_folders(cid)
    except Exception:
        return []
    data = r.get("data") if isinstance(r, dict) else r
    if isinstance(data, dict):
        data = data.get("list") or data.get("folders") or []
    return data or []


def _cd2_list_dirs2(catpath, retries=0):
    """同 _cd2_list_dirs，但把 CD2 失败原因一并返回：返回 (dirs, err)。

    CD2 鉴权失效时 list_dir 只回 status=16 + 空 files，旧实现直接当成"目录为空"，
    调用方于是误判「目标剧目录不存在」→ 新建重复目录、跳过重名检查。
    这里把 err 交给调用方，让它显式失败而不是静默降级。
    """
    last = []
    err = ""
    for i in range(retries + 1):
        try:
            r = cd2.list_dir(catpath, force=True)
        except Exception as e:
            r = {"status": "EXC", "files": [], "errmsg": str(e)}
        st = str(r.get("status"))
        files = r.get("files", []) or []
        if st != "0":
            err = "status=%s %s" % (st, (r.get("errmsg") or "").strip())
            last = []
        else:
            err = ""
            last = [{"name": f.get("name"),
                     "path": f.get("fullPath") or (catpath.rstrip("/") + "/" + (f.get("name") or ""))}
                    for f in files if f.get("isDirectory")]
        if last or i == retries:
            return last, err
        time.sleep(1.5)
    return last, err


def _cd2_list_dirs(catpath, retries=0):
    """用 CD2(强制刷新) 列出某目录下的子目录，返回 [{name,path}]。

    带重试等待 CloudSaver 直写后 CD2 缓存刷新。
    D2-P2-4：CD2 失败不再静默返回 []（会被当成"目录为空"→新建重复目录）；
    失败时置线程局部标志 _LAST_CD2_ERR，调用方据此显式失败，与 _cd2_list_dirs2 口径一致。
    """
    _LAST_CD2_ERR.v = ""
    last = []
    for i in range(retries + 1):
        try:
            r = cd2.list_dir(catpath, force=True)
            files = r.get("files", []) or []
            if str(r.get("status")) != "0":
                # 兼容接口：返回 []，但记录失败原因，调用方须检查 last_cd2_error()
                _LAST_CD2_ERR.v = "status=%s %s" % (r.get("status"), (r.get("errmsg") or "").strip())
                log.warn("naming.cd2", None, "列目录失败 %s：%s" % (catpath, _LAST_CD2_ERR.v))
            else:
                _LAST_CD2_ERR.v = ""
        except Exception as e:
            _LAST_CD2_ERR.v = "EXC %s" % e
            log.warn("naming.cd2", e, "列目录异常 %s" % catpath)
            files = []
        last = [{"name": f.get("name"),
                 "path": f.get("fullPath") or (catpath.rstrip("/") + "/" + (f.get("name") or ""))}
                for f in files if f.get("isDirectory")]
        if last or i == retries:
            return last
        time.sleep(1.5)
    return last


_LAST_CD2_ERR = threading.local()


def last_cd2_error():
    """最近一次 _cd2_list_dirs（当前线程）的失败原因；空串表示成功。"""
    return str(getattr(_LAST_CD2_ERR, "v", "") or "")
