"""SubHub 全局状态与常量（被 services / api 共享）。

HERE 指向 app/ 目录（本文件位于 app/core/ 下，故取上两级）。
"""
import os

from core import config

# app/ 目录（本文件位于 app/core/ 下，取上两级）
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATIC = os.path.join(HERE, "static")


def _persist_dir():
    """可写持久化目录。

    appcenter 升级会整体替换 APPDEST（即 HERE），所以令牌、缓存、manifest、日志
    一律不能落在 HERE 下。优先用 SUBHUB_ENV / SUBHUB_DB 所在目录（PKGVAR），
    都没有时（开发/测试）回退 app/。
    """
    for key in ("SUBHUB_ENV", "SUBHUB_DB"):
        p = (os.environ.get(key) or "").strip()
        if p:
            d = os.path.dirname(os.path.abspath(p))
            if d and d != "/":
                return d
    return HERE


PERSIST_DIR = _persist_dir()
DATA_DIR = os.path.join(PERSIST_DIR, "data")


def migrate_legacy_data():
    """一次性把 APPDEST/data 迁到 PERSIST_DIR/data。

    appcenter 升级会整体替换 APPDEST，旧版本把 library_manifests / library_overrides /
    各类缓存都写在 APPDEST/data 下，升级即丢。只在目标文件不存在时复制，保留 manifest
    与 overrides 等不可再生的用户数据；失败不抛异常（缓存可重建，manifest 丢失才是真损失）。
    """
    src = os.path.join(HERE, "data")
    dst = DATA_DIR
    try:
        if os.path.abspath(src) == os.path.abspath(dst) or not os.path.isdir(src):
            return False
        os.makedirs(dst, exist_ok=True)
    except Exception:
        return False
    import shutil
    copied = 0
    for root, _dirs, files in os.walk(src):
        rel = os.path.relpath(root, src)
        target_root = dst if rel == "." else os.path.join(dst, rel)
        try:
            os.makedirs(target_root, exist_ok=True)
        except Exception:
            continue
        for fn in files:
            s = os.path.join(root, fn)
            d = os.path.join(target_root, fn)
            if os.path.exists(d):
                # C-P2-12：目标已存在时，若其不像有效 JSON（上次迁移中途被杀留下半截），
                # 重新迁移覆盖，避免「半截文件存在→永久跳过」。
                if fn.endswith(".json"):
                    try:
                        import json as _json
                        with open(d, "r", encoding="utf-8") as _f:
                            _json.load(_f)
                        continue  # 有效 JSON，跳过
                    except Exception:
                        pass  # 无效/半截，继续重新写
                else:
                    continue
            try:
                # C-P2-12：先写 tmp 再 os.replace 原子落盘，中途被杀不留半截目标文件。
                tmp = d + ".tmp"
                shutil.copy2(s, tmp)
                os.replace(tmp, d)
                copied += 1
            except Exception:
                try:
                    if os.path.exists(d + ".tmp"):
                        os.remove(d + ".tmp")
                except Exception:
                    pass
    if copied:
        print("[state] migrated %d legacy data file(s) %s -> %s" % (copied, src, dst), flush=True)
    return True


PORT = config.safe_int("PORT", 8788, 1, 65535)
# D6-P2-4：.env 里 PORT 的写法与注入的 PORT 不一致时，会在上面几行之前被 .env 覆盖，
# 导致 cmd/main 的端口探测(用注入值)与实际监听端口不符、启动校验误判。这里给一条可观测告警。
try:
    _inj_port = (os.environ.get("PORT") or "").strip()
    if _inj_port and str(PORT) != _inj_port:
        print("[state] WARN: .env PORT=%s 与注入 PORT=%s 不一致，以 .env 为准（cmd/main 端口探测可能失配）"
              % (PORT, _inj_port), flush=True)
except Exception:
    pass
AUTO = config.g("SUBHUB_AUTO", "0") == "1"   # 自动跑网盘订阅（默认关，可用 .env 开启）
AUTO_STATE = {"auto": AUTO}
MIGRATE_PY = os.environ.get("MIGRATE_PY") or config.g("MIGRATE_PY", "")
CD2_TOKEN = config.g("CD2_TOKEN", "")
# D6-P2：不再硬编码绝对路径（换部署环境即失效），空串表示未配置，
# 调用方（strm/substat/library）已用 config.g("STRM_ROOT", …) 覆盖，未配置时返回空并在下游安全失败。
STRM_ROOT = config.g("STRM_ROOT", "")

VIDEO_EXTS = {"mp4", "mkv", "mov", "avi", "flv", "m4v", "ts", "wmv", "rmvb",
              "webm", "mpg", "mpeg", "m2ts", "iso"}
_QMAP = [("4320p", "4320p"), ("2160p", "2160p"), ("4k", "2160p"), ("1080p", "1080p"),
         ("720p", "720p"), ("576p", "576p"), ("480p", "480p")]
_CN_NUM = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8,
           "九": 9, "十": 10}
