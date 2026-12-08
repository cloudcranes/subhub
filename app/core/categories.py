"""分类目标位置（可自定义）。

10 个固定分类，每个分类对应 123 云盘上的一个目标目录。默认沿用原有目录结构，
用户可在「设置 → 分类设置」里为每个分类指定自定义位置（必须位于 /123云盘/EMBY 下，
以保证 SmartStrm 的 EMBY → strm 映射仍然成立）。

存储：app/category_paths.json（仅保存覆盖项，缺省回落 DEFAULT_PATHS）。
"""
import json
import os
import tempfile

from core import config
from core.state import HERE

CATEGORIES = ["国漫", "日番", "国产剧", "欧美剧", "日韩剧", "纪录片",
              "演唱会", "华语电影", "外语电影", "动画电影"]

DEFAULT_PATHS = {
    "国漫": "/123云盘/EMBY/国漫",
    "日番": "/123云盘/EMBY/日番",
    "国产剧": "/123云盘/EMBY/国产剧",
    "欧美剧": "/123云盘/EMBY/欧美剧",
    "日韩剧": "/123云盘/EMBY/日韩剧",
    "纪录片": "/123云盘/EMBY/纪录片",
    "演唱会": "/123云盘/EMBY/演唱会",
    "华语电影": "/123云盘/EMBY/电影/华语电影",
    "外语电影": "/123云盘/EMBY/电影/外语电影",
    "动画电影": "/123云盘/EMBY/电影/动画电影",
}

_ROOT = "/123云盘"
_EMBY = "/123云盘/EMBY"
_DATA_DIR = os.path.dirname(os.environ.get("SUBHUB_DB") or "") or HERE
_FILE = os.environ.get("SUBHUB_CATEGORY_FILE") or os.path.join(_DATA_DIR, "category_paths.json")


def _key(cat):
    """把历史分类名（电影/华语电影 等）归一为 10 个分类键之一。"""
    s = str(cat or "").strip().strip("/")
    if s in DEFAULT_PATHS:
        return s
    if s.startswith("电影/"):
        sub = s.split("/", 1)[1]
        if sub in DEFAULT_PATHS:
            return sub
    return s


def _normalize(path):
    p = str(path or "").strip().rstrip("/")
    if not p:
        raise ValueError("路径不能为空")
    if ".." in p.split("/"):
        raise ValueError("路径不能包含 ..")
    if p.startswith("EMBY") or p == "EMBY":
        p = _ROOT + "/" + p
    if not p.startswith(_ROOT + "/"):
        raise ValueError("路径必须以 /123云盘/ 开头")
    if not (p == _EMBY or p.startswith(_EMBY + "/")):
        raise ValueError("路径必须位于 /123云盘/EMBY 下")
    # 多级路径逐段规范，去掉多余斜杠
    segs = [x for x in p.split("/") if x]
    return "/" + "/".join(segs)


def _load_overrides():
    try:
        with open(_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def paths():
    """返回 {分类: 当前路径}（10 个分类齐全）。"""
    out = dict(DEFAULT_PATHS)
    for k, v in _load_overrides().items():
        kk = _key(k)
        if kk in out:
            try:
                out[kk] = _normalize(v)
            except Exception:
                pass
    return out


def base(cat):
    """分类对应的 123 绝对目录；未知分类沿用旧规则 /123云盘/EMBY/<cat>。"""
    k = _key(cat)
    p = paths().get(k)
    if p:
        return p
    return _EMBY + "/" + str(cat or "").strip("/")


def rel(cat):
    """相对 EMBY 根目录的路径，如 电影/动画电影、日番（用于 ensure_folder_path(EMBY_CID, rel)）。"""
    p = base(cat)
    if p == _EMBY:
        return ""
    return p[len(_EMBY) + 1:] if p.startswith(_EMBY + "/") else p.lstrip("/")


def default_of(cat):
    return DEFAULT_PATHS.get(_key(cat), "")


def save(new_paths):
    """保存分类位置（整体覆盖 10 个分类；与默认值相同的项不落盘）。"""
    full = paths()
    for k, v in (new_paths or {}).items():
        kk = _key(k)
        if kk not in DEFAULT_PATHS:
            return False, "未知分类：%s" % k
        try:
            full[kk] = _normalize(v)
        except Exception as e:
            return False, "%s：%s" % (kk, e)
    clean = {k: v for k, v in full.items() if v != DEFAULT_PATHS[k]}
    try:
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(_FILE), prefix=".catpaths.", suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(clean, f, ensure_ascii=False, indent=2, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o644)
        os.replace(tmp, _FILE)
        return True, ""
    except Exception as e:
        try:
            os.unlink(tmp)
        except Exception:
            pass
        return False, "写入失败：%s" % e


def ensure(cat):
    """确保分类目标目录存在，返回 123 folder id。"""
    from integrations import pan123
    return pan123.ensure_folder_path(config.g("EMBY_CID", "6543013"), rel(cat))
