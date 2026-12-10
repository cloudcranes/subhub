# -*- coding: utf-8 -*-
"""局域网访问令牌：读取 / 首次生成 / 重置。

令牌来源优先级：
1) .env 的 SUBHUB_TOKEN（用户显式固定，本模块不覆盖）；
2) PERSIST_DIR 下 access_token.txt（首次自动生成，可在此重置）。

PERSIST_DIR 必须是 appcenter 升级不会替换的目录（SUBHUB_ENV/SUBHUB_DB 同级，即 PKGVAR）。
旧版本写在 APPDEST（core.state.HERE）下，升级即丢失、令牌重生成、已登录设备全部失效，
因此这里做一次性迁移。
"""
import os
import secrets

from core import config
from core.state import HERE, PERSIST_DIR

TOKEN_FILE = os.path.join(PERSIST_DIR, "access_token.txt")
_LEGACY_TOKEN_FILE = os.path.join(HERE, "access_token.txt")
_MIGRATED = False


def env_locked():
    return bool((config.g("SUBHUB_TOKEN", "") or "").strip())


def _write(s):
    d = os.path.dirname(TOKEN_FILE) or "."
    try:
        os.makedirs(d, exist_ok=True)
    except Exception:
        pass
    with open(TOKEN_FILE, "w") as f:
        f.write(str(s) + "\n")
    try:
        # A-16：访问令牌文件仅属主可读写
        os.chmod(TOKEN_FILE, 0o600)
    except Exception:
        pass


def _migrate_legacy():
    """一次性迁移：旧路径有令牌、新路径没有时复制过来，避免升级后令牌重生成。"""
    global _MIGRATED
    if _MIGRATED:
        return
    _MIGRATED = True
    try:
        if os.path.exists(TOKEN_FILE) or not os.path.exists(_LEGACY_TOKEN_FILE):
            return
        with open(_LEGACY_TOKEN_FILE, "r") as f:
            s = (f.read() or "").strip()
        if not s:
            return
        _write(s)
        print("[auth] migrated access token %s -> %s" % (_LEGACY_TOKEN_FILE, TOKEN_FILE), flush=True)
    except Exception as e:
        print("[auth] token migrate failed: %s" % e, flush=True)


def get_token():
    t = (config.g("SUBHUB_TOKEN", "") or "").strip()
    if t:
        return t
    _migrate_legacy()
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
