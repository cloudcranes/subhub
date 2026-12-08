# -*- coding: utf-8 -*-
"""局域网访问令牌：读取 / 首次生成 / 重置。

令牌来源优先级：
1) .env 的 SUBHUB_TOKEN（用户显式固定，本模块不覆盖）；
2) 应用目录下 access_token.txt（首次自动生成，可在此重置）。
"""
import os
import secrets

from core import config
from core.state import HERE

TOKEN_FILE = os.path.join(HERE, "access_token.txt")


def env_locked():
    return bool((config.g("SUBHUB_TOKEN", "") or "").strip())


def _write(s):
    with open(TOKEN_FILE, "w") as f:
        f.write(str(s) + "\n")
    try:
        # A-16：访问令牌文件仅属主可读写
        os.chmod(TOKEN_FILE, 0o600)
    except Exception:
        pass


def get_token():
    t = (config.g("SUBHUB_TOKEN", "") or "").strip()
    if t:
        return t
    try:
        if os.path.exists(TOKEN_FILE):
            s = (open(TOKEN_FILE, "r").read() or "").strip()
            if s:
                return s
        s = secrets.token_hex(16)
        _write(s)
        print("[auth] generated access token -> %s" % TOKEN_FILE, flush=True)
        return s
    except Exception as e:
        print("[auth] token file error: %s" % e, flush=True)
        return ""


def reset():
    """重新生成令牌。返回 (new_token, source)；被 .env 固定时 new_token=None。"""
    if env_locked():
        return None, "env"
    s = secrets.token_hex(16)
    _write(s)
    return s, "file"
