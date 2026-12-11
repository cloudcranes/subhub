"""公共层（A-31）：跨后端重复实现的单一来源。

收敛此前散落在各后端的 `_num/_on/_safe_name/_update/_fail` 以及 run_job 返回契约。
各后端保留同名薄封装转发到本模块，避免破坏既有测试桩与 monkeypatch。

统一 run_job 返回契约（JobResult）：
    ok(bool) / stopped(bool) / error(str) / msg(str) / detail(dict) / fallback(bool)
    - ok=False 时 error 必填；
    - stopped=True 表示被用户取消（非失败）；
    - fallback 仅下载类后端使用：True 允许上层回退重下，False 表示下载已完成/不应重下。
见 JOB_RESULT_KEYS / job_result()。
"""
import re

from core import config, db, log

# run_job 统一返回契约的键集合（文档化常量，供测试与归一化 helper 使用）。
JOB_RESULT_KEYS = ("ok", "stopped", "error", "msg", "detail", "fallback")


def num(key, default, lo=None, hi=None, getter=None):
    """读取数值配置：解析失败回落 default；可选 lo/hi 夹取范围。

    getter 可传入后端自有的配置读取器（如 qbt_vps._g），以便保留其
    字符串归一化语义与被 monkeypatch 的能力；缺省用 core.config.g。
    """
    g = getter or config.g
    try:
        v = float(g(key, str(default)) or default)
    except Exception:
        try:
            v = float(default)
        except Exception:
            return 0.0
    if lo is not None:
        v = max(lo, v)
    if hi is not None:
        v = min(hi, v)
    return v


def on(key, default="1"):
    """读取布尔开关：字符串去空白后等于 "1" 视为真；异常回落 default。"""
    try:
        return str(config.g(key, default) or default).strip() == "1"
    except Exception:
        return str(default) == "1"


_BAD_CHARS = '/\\:*?"<>|'
_WS_BAD = re.compile(r'[\\/:*?"<>|\r\n]+')


def safe_name(name, default="download", maxlen=180, style="underscore"):
    """文件名净化。

    style="underscore"（qbt）：逐个非法字符替换为 "_"，不压缩空白；
    style="space"（xunlei_local）：把连续非法字符/换行替换为单个空格。
    maxlen 为 None 时不截断。
    """
    s = str(name or "")
    if style == "space":
        s = _WS_BAD.sub(" ", s).strip()
    else:
        s = "".join("_" if c in _BAD_CHARS else c for c in s.strip())
    if maxlen:
        s = s[:maxlen]
    return s or default


def update_job(job_id, message, detail=None, status="running", coerce_int=False):
    """写任务状态（running 类进度）。job_id 为空则跳过；返回是否写入成功。"""
    try:
        if job_id:
            jid = int(job_id) if coerce_int else job_id
            db.update_job(jid, status, str(message)[:480], detail or {})
        return True
    except Exception as e:
        log.warn("common.update_job", e)
        return False


def fail_job(job_id, message, detail=None, fallback=None, coerce_int=False):
    """写任务失败并返回失败结果字典。

    fallback=None 时不包含 fallback 键（cd2_offline 旧行为）；
    fallback=True/False 时按传入值写入（qbt_vps 旧行为）。
    """
    out = {"ok": False, "error": str(message), "detail": detail or {}}
    if fallback is not None:
        out["fallback"] = bool(fallback)
    try:
        if job_id:
            jid = int(job_id) if coerce_int else job_id
            db.update_job(jid, "fail", str(message)[:480], detail or {})
    except Exception as e:
        log.warn("common.fail_job", e)
    return out


def job_result(ok=False, stopped=False, error="", msg="", detail=None, fallback=None):
    """构造统一 run_job 结果：仅收录非默认键，保持与旧返回结构的向后兼容。"""
    out = {"ok": bool(ok)}
    if stopped:
        out["stopped"] = True
    if error:
        out["error"] = str(error)
    if msg:
        out["msg"] = str(msg)
    if detail is not None:
        out["detail"] = detail
    if fallback is not None:
        out["fallback"] = bool(fallback)
    return out
