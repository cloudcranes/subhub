"""D4-P2-11：未预期异常（HTTP 500 类）回包的错误文案脱敏。

背景：多个 handler 直接把 `str(e)` 拼进 500 响应 / job.detail，向（可能未认证的）
调用方泄露本机绝对路径、上游错误片段、配置片段。

策略（分级）：
- 只对 **500 类未预期异常** 走 `safe_err()`：剥掉绝对路径，截断到合理长度，保留
  「异常类型 + 简述」，足以定位问题但不再回显完整堆栈/路径。
- **业务性失败**（200 + success:false，如上游返回「重命名失败：xxx」）是给已认证用户
  排错用的，保留原文，不经此函数。
"""

import os
import re

# 常见绝对路径（POSIX / Windows 盘符 / 容器路径），替换为 <path>
_PATH_RE = re.compile(
    r"(?:[A-Za-z]:[\\/](?:[^\s:'\"]+[\\/])*[^\s:'\"]+"  # Windows: C:\a\b
    r"|(?:/[\w.@\-+]+){2,})"                              # POSIX: /a/b/c (至少两段)
)
_MAX = 160


def safe_err(e, maxlen=_MAX):
    """把未预期异常脱敏为可安全回包给客户端的简短文案。

    - 剥掉绝对路径（换成 <path>）；
    - 落末截断到 maxlen；
    - 保留异常类型名，便于日志/前端粗分类。
    """
    try:
        name = type(e).__name__ if e is not None else "Error"
        msg = str(e or "").strip()
        if not msg:
            return name
        msg = _PATH_RE.sub("<path>", msg)
        # 折叠多余空白
        msg = re.sub(r"\s+", " ", msg)
        out = "%s: %s" % (name, msg)
        if len(out) > maxlen:
            out = out[: maxlen - 1] + "…"
        return out
    except Exception:
        return "内部错误"
