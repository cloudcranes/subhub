"""集号/季号智能换算（v2.42.0）。

统一磁力、网盘拼图与命名整理三条链路的季集换算规则：
- 订阅级 `episode_offset` 手动偏移优先；
- 记住的人工纠偏（episode_correction）优先于自动算术；
- 订阅级 `season_map` 覆盖 TMDB 季集数；
- TMDB 自动换算（标准前季累计、TMDB 合并单季回退、全季绝对集号分季）；
- 库内同季已有绝对集号习惯时保留原样；
- 无法换算的越界集号跳过（fail-closed），无季集数据时 fail-open。

本模块不触网：`tmdb_counts` 延迟调用 `services.tmdb.details`（其自带缓存），
所有异常均吞掉并回退为空映射，避免规划链路因元数据故障中断。
"""
import json
import re

from core import log

_SEASON_MAP_PART_RE = re.compile(r"^(\d{1,3})\s*[:=：]\s*(\d{1,4})$")


def _int(v, default=0):
    try:
        return int(v)
    except Exception:
        return default


def parse_season_counts(raw):
    """把季集数覆盖解析为 {season: count}；支持 JSON 对象或 `1:28,2:10`。

    只保留正季号、正集数；空值或完全非法返回 {}。
    """
    if raw is None or raw == "":
        return {}
    if isinstance(raw, dict):
        data = raw
    else:
        s = str(raw).strip()
        if not s:
            return {}
        data = None
        if s[:1] in "{[":
            try:
                data = json.loads(s)
            except Exception:
                data = None
        if not isinstance(data, dict):
            data = {}
            for part in re.split(r"[,;，；\s]+", s):
                if not part:
                    continue
                m = _SEASON_MAP_PART_RE.match(part)
                if not m:
                    continue
                data[m.group(1)] = m.group(2)
    out = {}
    if isinstance(data, dict):
        for k, v in data.items():
            try:
                sn = int(k)
                cnt = int(v)
            except Exception:
                continue
            if 0 < sn <= 999 and cnt > 0:
                out[sn] = cnt
    return out


def normalize_season_map(raw):
    """校验并规范化 season_map 字符串；空值返回 ''；非法抛 ValueError。"""
    if raw is None:
        return ""
    if isinstance(raw, (dict, list)):
        raise ValueError("season_map 需为字符串，如 1:28,2:10 或 JSON 对象")
    s = str(raw).strip()
    if not s:
        return ""
    if s[:1] in "{[":
        try:
            data = json.loads(s)
        except Exception:
            raise ValueError("season_map JSON 无效")
        if not isinstance(data, dict):
            raise ValueError("season_map 需为 JSON 对象，如 {\"1\":28,\"2\":10}")
        counts = parse_season_counts(data)
        if len(counts) != len(data) or not counts:
            raise ValueError("season_map 需为正季号到正集数的对象，如 {\"1\":28,\"2\":10}")
    else:
        counts = parse_season_counts(s)
        parts = [p for p in re.split(r"[,;，；\s]+", s) if p]
        if not counts or len(counts) != len(parts):
            raise ValueError("season_map 格式无效，应为 1:28,2:10 或 JSON 对象")
    return json.dumps({str(k): counts[k] for k in sorted(counts)},
                      ensure_ascii=False, separators=(",", ":"))


def effective_season_map(sub):
    try:
        return parse_season_counts((sub or {}).get("season_map"))
    except Exception:
        return {}


def tmdb_counts(sub):
    """读取 TMDB 各季集数 {season: count}；无标题/TMDB 异常返回 {}。"""
    title = str((sub or {}).get("keyword") or (sub or {}).get("name") or "").strip()
    tid = _int((sub or {}).get("tmdb_id"), 0)
    if not title and not tid:
        return {}
    try:
        from services import tmdb
        detail = tmdb.details(title, (sub or {}).get("media_type") or "tv", tid) or {}
    except Exception as e:
        try:
            log.warn("episode_numbering.tmdb", e, title)
        except Exception:
            pass
        return {}
    out = {}
    for s in detail.get("seasons") or []:
        if not isinstance(s, dict):
            continue
        try:
            sn = int(s.get("season_number") or 0)
            cnt = int(s.get("episode_count") or 0)
        except Exception:
            continue
        if sn > 0 and cnt > 0:
            out[sn] = cnt
    return out


def effective_counts(sub, counts=None):
    """订阅季集数：season_map 覆盖 > 调用方给定 counts > TMDB。"""
    sm = effective_season_map(sub)
    if sm:
        return sm
    if counts is not None:
        out = {}
        try:
            items = counts.items() if isinstance(counts, dict) else []
            for k, v in items:
                sn, cnt = int(k), int(v or 0)
                if sn > 0 and cnt > 0:
                    out[sn] = cnt
        except Exception:
            out = {}
        return out
    return tmdb_counts(sub)


def _pair_set(pairs):
    out = set()
    for p in pairs or ():
        try:
            if isinstance(p, (tuple, list)) and len(p) >= 2:
                out.add((int(p[0]), int(p[1])))
            elif isinstance(p, (int, str)):
                out.add((1, int(p)))
        except Exception:
            continue
    return out


def show_norm(s):
    s = re.sub(r"\s*[（(]\s*(?:19|20)\d{2}\s*[)）]\s*$", "", str(s or ""))
    return re.sub(r"[^\w一-鿿]+", "", s.lower())


def show_keys(sub=None, title="", tmdb_id=0):
    out = []
    tid = _int((sub or {}).get("tmdb_id") if sub else tmdb_id, 0)
    if tid > 0:
        out.append("tmdb:%d" % tid)
    if sub:
        for x in (sub.get("name"), sub.get("keyword")):
            k = show_norm(x)
            if k:
                key = "name:" + k
                if key not in out:
                    out.append(key)
    else:
        k = show_norm(title)
        if k:
            out.append("name:" + k)
    return out


def _learned_rules(sub):
    keys = show_keys(sub)
    if not keys:
        return []
    try:
        from core import db
        return db.find_episode_corrections(keys) or []
    except Exception:
        return []


def _lookup_learned(rules, season, raw_ep):
    """精确 (show, season, from_episode) 优先；同季 ≥2 条同偏移规则时泛化偏移。"""
    if not rules:
        return None
    season = _int(season, 0)
    raw_ep = _int(raw_ep, 0)
    exact = []
    offsets = set()
    for r in rules:
        try:
            rs = _int(r.get("season"), 0)
            fe = _int(r.get("from_episode"), 0)
            ts = _int(r.get("to_season"), 0)
            te = _int(r.get("to_episode"), 0)
        except Exception:
            continue
        if fe <= 0 or te <= 0:
            continue
        if rs not in (season, 0):
            continue
        if fe == raw_ep:
            exact.append((ts, te))
        if rs == season and season > 0:
            offsets.add((ts if ts > 0 else season, te))
    if exact:
        ts, te = exact[0]
        return (ts if ts > 0 else season, te)
    # 同季多条同偏移：仅在至少 2 条且目标季一致时泛化，避免单次改名误伤整季。
    if season > 0:
        deltas = {}
        for rs in [season]:
            for r in rules:
                try:
                    if _int(r.get("season"), 0) != rs:
                        continue
                    fe = _int(r.get("from_episode"), 0)
                    te = _int(r.get("to_episode"), 0)
                    ts = _int(r.get("to_season"), 0)
                    if fe <= 0 or te <= 0:
                        continue
                    target_s = ts if ts > 0 else rs
                    deltas.setdefault((target_s, te - fe), 0)
                    deltas[(target_s, te - fe)] += 1
                except Exception:
                    continue
        for (target_s, delta), cnt in deltas.items():
            if cnt >= 2 and delta != 0:
                new_ep = raw_ep + delta
                if new_ep > 0:
                    return (target_s, new_ep)
    return None


def _abs_map(counts, raw):
    """按季顺序累计，把全剧绝对集号映射为 (season, episode)；越界返回 None。"""
    try:
        raw_i = int(raw)
    except Exception:
        return None
    cum = 0
    for sn in sorted(k for k, v in counts.items() if int(k) > 0 and int(v or 0) > 0):
        c = int(counts[sn])
        if raw_i <= cum:
            return None
        if raw_i <= cum + c:
            return (int(sn), raw_i - cum)
        cum += c
    return None


class Resolver:
    """一次规划内复用的编号解析器（缓存 counts / 纠偏规则 / 已有集）。"""

    def __init__(self, sub=None, counts=None, ex_pairs=None):
        self.sub = sub or {}
        self.sub_season = _int(self.sub.get("season"), 0)
        self.offset = _int(self.sub.get("episode_offset"), 0)
        self.season_map = effective_season_map(self.sub)
        if self.season_map:
            self.counts = self.season_map
            self.counts_source = "season_map"
        elif counts is not None:
            self.counts = effective_counts({}, counts)
            self.counts_source = "given"
        else:
            self.counts = tmdb_counts(self.sub)
            self.counts_source = "tmdb" if self.counts else "none"
        self.ex = _pair_set(ex_pairs)
        self.rules = _learned_rules(self.sub)

    def _res(self, season, episode, remapped_from=None, skipped=False,
             method="", reason=""):
        try:
            season = int(season or 0)
        except Exception:
            season = 0
        try:
            episode = int(episode or 0)
        except Exception:
            episode = 0
        return {"season": season, "episode": episode,
                "remapped_from": remapped_from, "skipped": bool(skipped),
                "method": method, "reason": reason}

    def _merged_fallback(self, season):
        """TMDB 合并单季回退：返回 (cur, prior_lib)；不满足条件返回 (0, 0)。"""
        prior_lib = 0
        prior_ok = True
        for sn in range(1, season):
            vals = [pe for (ps, pe) in self.ex if ps == sn and pe > 0]
            if not vals:
                prior_ok = False
                break
            prior_lib += max(vals)
        cur_vals = [pe for (ps, pe) in self.ex if ps == season and pe > 0]
        cur_lib = max(cur_vals) if cur_vals else 0
        total_tmdb = sum(int(c or 0) for c in self.counts.values())
        inferred = total_tmdb - prior_lib
        if (prior_ok and prior_lib > 0 and cur_lib > 0
                and inferred > 0 and inferred >= cur_lib
                and inferred - cur_lib <= 2):
            return inferred, prior_lib
        return 0, 0

    def resolve(self, season, episode, season_known=True):
        """解析一个原始 (季, 集)。

        season 允许 None 表示文件名/路径均无季标记；season_known=False 也按未知处理。
        返回 {season, episode, remapped_from, skipped, method, reason}。
        """
        raw = _int(episode, 0)
        if raw <= 0:
            return self._res(season if season is not None else 0, raw,
                             skipped=True, method="gate", reason="bad_episode")
        explicit_zero = (bool(season_known) and season not in (None, "")
                         and _int(season, -1) == 0)
        if explicit_zero:
            # 显式 S00 特别篇：保持原样，不参与正片换算。
            return self._res(0, raw, method="special")
        if season in (None, "") or not season_known:
            in_season = None
        else:
            in_season = _int(season, -1)
            if in_season <= 0:
                in_season = None
        label_season = in_season if in_season is not None else (self.sub_season or 1)
        target = self.sub_season

        if self.offset:
            new_ep = raw + self.offset
            out_s = in_season if in_season is not None else (target or 1)
            if new_ep <= 0:
                try:
                    log.warn("episode_numbering.episode_offset",
                             "S%02dE%d offset=%d invalid" % (out_s, raw, self.offset))
                except Exception:
                    pass
                return self._res(out_s, raw, skipped=True,
                                 method="episode_offset", reason="offset_invalid")
            remap = (out_s, raw) if new_ep != raw else None
            return self._res(out_s, new_ep, remapped_from=remap,
                             method="episode_offset")

        if in_season is None:
            if target > 0:
                # 无季标记：归入订阅限定季，后续按该季集数/合并单季/前季累计换算。
                work = target
            else:
                lr0 = _lookup_learned(self.rules, 0, raw)
                if self.counts:
                    mapped = _abs_map(self.counts, raw)
                    if mapped is not None:
                        ms, me = mapped
                        lr = _lookup_learned(self.rules, ms, raw)
                        if lr:
                            ts, te = lr
                            out_s = ts if ts > 0 else ms
                            remap = ((label_season, raw)
                                     if (out_s, te) != (label_season, raw) else None)
                            return self._res(out_s, te, remapped_from=remap,
                                             method="learned")
                        remap = ((label_season, raw)
                                 if (ms, me) != (label_season, raw) else None)
                        return self._res(ms, me, remapped_from=remap,
                                         method="absolute_all")
                    if lr0:
                        ts, te = lr0
                        out_s = ts if ts > 0 else label_season
                        remap = ((label_season, raw)
                                 if (out_s, te) != (label_season, raw) else None)
                        return self._res(out_s, te, remapped_from=remap,
                                         method="learned")
                    try:
                        log.warn("episode_numbering.episode_gate",
                                 "E%d out of range (total=%d) %s" % (
                                     raw, sum(int(c or 0) for c in self.counts.values()),
                                     self.sub.get("name") or ""))
                    except Exception:
                        pass
                    return self._res(label_season, raw, skipped=True,
                                     method="gate", reason="out_of_range")
                if lr0:
                    ts, te = lr0
                    out_s = ts if ts > 0 else label_season
                    remap = ((label_season, raw)
                             if (out_s, te) != (label_season, raw) else None)
                    return self._res(out_s, te, remapped_from=remap,
                                     method="learned")
                return self._res(label_season, raw, method="default")
        else:
            work = in_season

        # 记住的人工纠偏优先于所有自动算术（仅低于显式 episode_offset）。
        lr = _lookup_learned(self.rules, work, raw)
        if lr:
            ts, te = lr
            out_s = ts if ts > 0 else work
            remap = ((label_season, raw)
                     if (out_s, te) != (label_season, raw) else None)
            return self._res(out_s, te, remapped_from=remap, method="learned")

        if in_season is not None:
            if target > 0 and work != target:
                cur_w = _int(self.counts.get(work), 0)
                if self.counts and cur_w > 0 and raw > cur_w:
                    mapped = _abs_map(self.counts, raw)
                    if mapped and mapped[0] == target:
                        return self._res(target, mapped[1],
                                         remapped_from=(work, raw),
                                         method="absolute_cross_season")
                return self._res(work, raw, skipped=True,
                                 method="gate", reason="other_season")
            if target == 0 and self.counts:
                cur_w = _int(self.counts.get(work), 0)
                if cur_w > 0 and raw > cur_w:
                    mapped = _abs_map(self.counts, raw)
                    if mapped and (mapped[0] != work or mapped[1] != raw):
                        return self._res(mapped[0], mapped[1],
                                         remapped_from=(work, raw),
                                         method="absolute_cross_season")

        cur = _int(self.counts.get(work), 0)
        prior = 0
        merged = False
        if cur <= 0 and work > 1 and self.counts:
            cur, prior = self._merged_fallback(work)
            merged = cur > 0
        if cur <= 0:
            return self._res(work, raw, method="no_counts")
        if raw <= cur:
            return self._res(work, raw, method="in_range")
        if any(ps == work and pe > cur for (ps, pe) in self.ex):
            return self._res(work, raw, method="library_absolute")
        if prior <= 0 and not merged:
            for sn, cnt in self.counts.items():
                sn_i, cnt_i = _int(sn, 0), _int(cnt, 0)
                if 0 < sn_i < work and cnt_i > 0:
                    prior += cnt_i
        if prior > 0:
            rel = raw - prior
            if 1 <= rel <= cur:
                return self._res(work, rel, remapped_from=(label_season, raw),
                                 method=("merged_fallback" if merged else "absolute"))
        try:
            log.warn("episode_numbering.episode_gate",
                     "S%02dE%d out of range (tmdb=%d prior=%d) %s" % (
                         work, raw, cur, prior, self.sub.get("name") or ""))
        except Exception:
            pass
        return self._res(work, raw, skipped=True,
                         method="gate", reason="out_of_range")

def resolve_episode(sub, season, episode, counts=None, ex_pairs=None,
                    season_known=True):
    """单次换算便捷入口（返回 Resolver.resolve 的结果字典）。"""
    return Resolver(sub, counts=counts, ex_pairs=ex_pairs).resolve(
        season, episode, season_known=season_known)
