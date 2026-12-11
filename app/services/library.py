"""本地媒体库(STRM)检索：按片名匹配剧集目录，统计各季已有集号。"""
import os
import re

from core import config
from core.state import STRM_ROOT
from services import episodes
from services import normalize


def _norm(s):
    return re.sub(r"[\s\-_.·:：!！?？,，、'\"()（）\[\]【】]+", "", str(s or "")).lower()


def _strip_year(s):
    return re.sub(r"\s*[\(（](19|20)\d{2}[\)）]\s*$", "", str(s or "")).strip()


def _season_of(rel):
    m = re.search(r"[Ss]eason\s*(\d{1,2})", rel)
    if m:
        return int(m.group(1))
    m = re.search(r"第\s*(\d{1,2})\s*季", rel)
    if m:
        return int(m.group(1))
    return 0


def _series_dirs(root):
    """遍历 root/分类/剧集 两级，返回 [(relname, path)]。"""
    out = []
    try:
        cats = os.listdir(root)
    except Exception:
        return out
    for cat in cats:
        p1 = os.path.join(root, cat)
        if not os.path.isdir(p1):
            continue
        try:
            names = os.listdir(p1)
        except Exception:
            continue
        for name in names:
            p2 = os.path.join(p1, name)
            if os.path.isdir(p2):
                out.append((name, p2))
    return out


def find_series(title, root=None):
    root = root or config.g("STRM_ROOT", STRM_ROOT)
    nt = _norm(_strip_year(title))
    if not nt or not os.path.isdir(root):
        return None
    best = None
    best_sim = -1.0
    for name, path in _series_dirs(root):
        nn = _norm(_strip_year(name))
        if not nn:
            continue
        if nn == nt:
            return path
        if nt in nn or nn in nt:
            # 子串包含命中可能有多个（如「深夜食堂」vs「深夜食堂2」「深夜食堂 东京故事」）。
            # 原来只取第一个命中，会漏转/转错季。这里按相似度（长度接近 + 公共前缀）
            # 选最贴近标题的那个，而不是列表里第一个。
            _common = 0
            for a, b in zip(nt, nn):
                if a != b:
                    break
                _common += 1
            sim = _common / float(max(len(nt), len(nn)) or 1)
            if sim > best_sim:
                best_sim = sim
                best = path
    return best


def scan(title, root=None):
    """返回 {found, path, seasons:{int:[eps]}, count}。"""
    path = find_series(title, root)
    if not path:
        return {"found": False, "path": "", "seasons": {}, "count": 0}
    seasons = {}
    count = 0
    for dirpath, _dirs, files in os.walk(path):
        for fn in files:
            if not fn.lower().endswith(".strm"):
                continue
            count += 1
            rel = os.path.relpath(os.path.join(dirpath, fn), path)
            pairs = episodes.eps_from_filename(fn)
            base_season = _season_of(rel)
            if pairs:
                for s, e in pairs:
                    # D2-P2-15：episodes 解析出的季号保留 Season 0（特别篇），
                    # 不再 `s or base_season or 1` 把 S00 吞成父目录季/第1季。
                    _s = None
                    try:
                        _s = normalize._season_or_none(fn)
                    except Exception:
                        _s = None
                    if _s is not None:
                        sn = int(_s)
                    elif s not in (None, ""):
                        sn = int(s)
                    else:
                        sn = int(base_season) if base_season else 1
                    seasons.setdefault(sn, set()).add(int(e))
            else:
                # 兜底：优先用严格季解析；无季标记再退回首个数字，但跳过明显的年份（1900-2099）
                _sn = None
                try:
                    _sn = normalize._season_or_none(fn)
                except Exception:
                    _sn = None
                if _sn is not None:
                    # F-P2-15：文件名可能只有中文季标记（如「第二季」）而无 ASCII 数字，
                    # 此时 findall 为空，[-1] 会 IndexError → 500。无数字则跳过集号（不臆造）。
                    _digits = re.findall(r"\d{1,4}", fn)
                    if _digits:
                        seasons.setdefault(int(_sn), set()).add(int(_digits[-1]))
                else:
                    m = re.search(r"(?:^|[^0-9])(\d{1,4})(?:[^0-9]|$)", fn)
                    if m:
                        _num = int(m.group(1))
                        # 文件名里 4 位数在 1900-2099 且是本段唯一数字时按年份跳过
                        if not (1900 <= _num <= 2099 and len(re.findall(r"\d{1,4}", fn)) == 1):
                            seasons.setdefault(base_season or 1, set()).add(_num)
    return {
        "found": True,
        "path": os.path.relpath(path, config.g("STRM_ROOT", STRM_ROOT)),
        "seasons": {k: sorted(v) for k, v in seasons.items()},
        "count": count,
    }
