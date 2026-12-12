"""教父资源站（www.xn--wcv59z.com）客户端。

站点使用 JS PoW 防护，登录后搜索页/详情页返回带 _obj 数据的 HTML；
本模块用标准库 requests + 纯 Python PoW 求解，解析搜索条目和网盘资源表。
只读取资源链接，不下载、不上传。
"""
import json
import os
import re
import threading
import time
import urllib.parse

import requests

from core.config import g
from core.cache import LRUDict

DEFAULT_BASE = "https://www.xn--wcv59z.com"
_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/139.0.0.0 Safari/537.36")
_LOCK = threading.RLock()
_SESSION = None
_DETAIL_CACHE = LRUDict(512)  # R-15 有界化
_SEARCH_CACHE = LRUDict(256)  # R-15 有界化
_TTL = 600


def _base():
    return (g("JIAOFU_BASE", DEFAULT_BASE) or DEFAULT_BASE).rstrip("/")


def _timeout():
    try:
        return max(5, int(g("JIAOFU_TIMEOUT", "25") or 25))
    except Exception:
        return 25


def _cookie_path():
    """Cookie 文件路径：优先 JIAOFU_COOKIE_FILE，其次 SUBHUB_ENV 同目录，最后 app 根目录。

    固定到同一路径是「复用同一环境」的前提：多个进程/多次重启共用同一份登录态，
    不会各自重新登录而在站点后台堆出大量登录设备。
    """
    p = (g("JIAOFU_COOKIE_FILE", "") or "").strip()
    if p:
        return p
    env = os.environ.get("SUBHUB_ENV") or ""
    root = os.path.dirname(env) if env else os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(root, "jiaofu_cookies.json")


def _login_state_path():
    return _cookie_path() + ".login.json"


def _login_min_interval():
    """两次真实登录（POST /user/login）之间的最小间隔秒数；0 表示不限制。"""
    try:
        return max(0, int(g("JIAOFU_LOGIN_MIN_INTERVAL", "900") or 900))
    except Exception:
        return 900


def _login_disabled():
    return str(g("JIAOFU_LOGIN_DISABLED", "0")).lower() in ("1", "true", "yes", "on")


def _read_login_state():
    try:
        with open(_login_state_path(), "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _write_login_state(d):
    try:
        p = _login_state_path()
        os.makedirs(os.path.dirname(p), exist_ok=True)
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False)
        try:
            os.chmod(tmp, 0o600)
        except Exception:
            pass
        os.replace(tmp, p)
    except Exception:
        pass


class _LoginFileLock:
    """跨进程互斥：同一台机器上多个进程不会同时向教父发起登录。"""

    def __init__(self):
        self._fd = None

    def __enter__(self):
        try:
            import fcntl
            p = _cookie_path() + ".lock"
            os.makedirs(os.path.dirname(p), exist_ok=True)
            self._fd = open(p, "a+")
            fcntl.flock(self._fd.fileno(), fcntl.LOCK_EX)
        except Exception:
            self._fd = None
        return self

    def __exit__(self, *exc):
        try:
            if self._fd is not None:
                import fcntl
                fcntl.flock(self._fd.fileno(), fcntl.LOCK_UN)
                self._fd.close()
        except Exception:
            pass
        self._fd = None
        return False


def reload_env():
    global _SESSION
    with _LOCK:
        _SESSION = None
        _DETAIL_CACHE.clear()
        _SEARCH_CACHE.clear()


def _new_session():
    s = requests.Session()
    s.headers.update({"User-Agent": _UA, "Accept-Language": "zh-CN,zh;q=0.9"})
    try:
        with open(_cookie_path(), "r", encoding="utf-8") as f:
            ck = json.load(f)
        if isinstance(ck, dict):
            s.cookies.update({str(k): str(v) for k, v in ck.items()})
    except Exception:
        pass
    return s


def _save_cookies(s):
    try:
        p = _cookie_path()
        os.makedirs(os.path.dirname(p), exist_ok=True)
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(s.cookies.get_dict(), f, ensure_ascii=False)
        try:
            os.chmod(tmp, 0o600)
        except Exception:
            pass
        os.replace(tmp, p)
    except Exception:
        pass


def _solve_pow(s, first):
    """对浏览器安全验证页求解 PoW；返回是否成功。"""
    m = re.search(r'window\.powChallengeId="([^"]+)"', first.text or "")
    if not m:
        return False
    cid = m.group(1)
    try:
        cr = s.get(_base() + "/res/pow", headers={"X-Pow-Id": cid}, timeout=_timeout())
        j = cr.json()
        N = int(str(j["N"]), 16)
        x = int(str(j["x"]), 16)
        t = int(j.get("t") or 0)
        y = pow(x, 1 << t, N)
        v = s.post(_base() + "/res/pow",
                   data={"y": format(y, "x"), "id": j.get("challenge_id") or cid},
                   timeout=_timeout())
        return bool(v.ok)
    except Exception:
        return False


def _get_raw(s, path):
    """单次请求（必要时解 PoW），不触发登录。"""
    url = _base() + path
    r = s.get(url, timeout=_timeout())
    if "浏览器安全验证" in (r.text or ""):
        # D3-P2：旧实现丢弃 _solve_pow 的返回值，PoW 求解失败也照样再 GET 一次，
        # 结果仍是验证页 → 上层把「验证页 HTML」当成正常响应去解析 _obj，得到空数据
        # 当作「无结果」。现在求解失败直接返回验证页并留痕；成功后若仍是验证页也留痕。
        if not _solve_pow(s, r):
            _magnet_log("PoW 求解失败（%s），返回验证页" % path)
            return r
        r2 = s.get(url, timeout=_timeout())
        if "浏览器安全验证" in (r2.text or ""):
            _magnet_log("PoW 通过后仍返回验证页（%s）" % path)
        return r2
    return r


def _login_state_of(text):
    """True=已登录 / False=明确未登录 / None=无法判断（不据此登录）。"""
    t = text or ""
    if '"u":{"n":' in t or "退出登录" in t:
        return True
    if "未登录，访问受限" in t:
        return False
    return None


def _looks_logged_out(r):
    if _login_state_of(getattr(r, "text", "")) is False:
        return True
    try:
        return str(r.url or "").rstrip("/").endswith("/user/login")
    except Exception:
        return False


def _get(s, path):
    """带登录态自愈的 GET：仅当响应明确未登录时才走一次受限登录。"""
    r = _get_raw(s, path)
    if _looks_logged_out(r):
        if _ensure_login(s):
            r = _get_raw(s, path)
    return r


def _probe_logged_in(s):
    try:
        r = _get_raw(s, "/")
    except Exception:
        return None
    st = _login_state_of(getattr(r, "text", ""))
    if st is None and _looks_logged_out(r):
        return False
    return st


def _logged_in_html(text):
    return ('"u":{"n":' in (text or "")) or ("未登录，访问受限" not in (text or "") and "退出登录" in (text or ""))


def _login(s):
    user = (g("JIAOFU_USER", "") or "").strip()
    pwd = (g("JIAOFU_PASS", "") or "").strip()
    if not user or not pwd:
        raise RuntimeError("教父资源站未配置账号密码")
    last = ""
    for attempt in range(2):
        if attempt:
            s.cookies.clear()
        _get_raw(s, "/user/login")
        r = s.post(_base() + "/user/login",
                   data={"username": user, "password": pwd, "cookietime": "10506240",
                         "siteid": "1", "dosubmit": "1"},
                   headers={"X-Requested-With": "XMLHttpRequest",
                            "Referer": _base() + "/user/login"},
                   timeout=_timeout())
        last = r.text or ""
        try:
            obj = r.json() or {}
        except Exception:
            obj = {}
        if obj.get("code") == 200:
            _save_cookies(s)
            return
        # 419 = PoW 过期，清 cookie 后重新挑战一次
        if "419" not in str(obj.get("code")) and "过期" not in str(obj.get("msg") or ""):
            break
    raise RuntimeError("教父资源站登录失败：%s" % last[:160])


def _ensure_login(s):
    """优先复用现有 Cookie；只有「明确未登录」或「完全没有 Cookie」时才真正登录一次。

    返回 True 表示当前会话可继续使用。冷却期内 Cookie 失效时抛错而不是继续登录，
    避免在教父后台不断新增登录设备。
    """
    state = _probe_logged_in(s)
    if state is True:
        return True
    if state is None and s.cookies.get_dict():
        # 探测结果不明确但已有 Cookie：复用，不新增登录设备；后续请求若明确未登录再走下面分支
        return True
    if _login_disabled():
        raise RuntimeError("教父登录态已失效，且 JIAOFU_LOGIN_DISABLED=1 禁止重新登录")
    with _LoginFileLock():
        state = _probe_logged_in(s)
        if state is True or (state is None and s.cookies.get_dict()):
            return True
        st = _read_login_state()
        last = float(st.get("last_login") or 0)
        gap = _login_min_interval()
        if gap and last and (time.time() - last) < gap:
            raise RuntimeError(
                "教父登录冷却中（上次登录 %s，最小间隔 %ss），现有 Cookie 已失效；"
                "如需立即登录可把 JIAOFU_LOGIN_MIN_INTERVAL 设为 0"
                % (time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(last)), gap))
        _login(s)
        st["last_login"] = time.time()
        st["count"] = int(st.get("count") or 0) + 1
        st["account"] = (g("JIAOFU_USER", "") or "").strip()
        _write_login_state(st)
        try:
            from core import log
            log.warn("jiaofu.login", None, "已重新登录教父（累计 %s 次）" % st["count"])
        except Exception:
            pass
        return True


def _session():
    global _SESSION
    with _LOCK:
        if _SESSION is not None:
            return _SESSION
        s = _new_session()
        try:
            _ensure_login(s)
            _save_cookies(s)
        except Exception:
            _SESSION = None
            raise
        _SESSION = s
        return s


def _extract_obj(html, name):
    marker = "_obj." + name + "="
    i = (html or "").find(marker)
    if i < 0:
        return None
    j = i + len(marker)
    depth = 0
    instr = False
    esc = False
    for k in range(j, len(html)):
        ch = html[k]
        if instr:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                instr = False
            continue
        if ch == '"':
            instr = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(html[j:k + 1])
                except Exception:
                    return None
    return None


def _get_retry(s, path, tries=2, sleep_base=0.8):
    """带退避的 GET：仅对超时/连接错误/5xx 重试，4xx 直接返回。"""
    last = None
    n = max(1, int(tries or 1))
    for i in range(n):
        try:
            r = _get(s, path)
            code = int(getattr(r, "status_code", 200) or 200)
            if code < 500:
                return r
            last = RuntimeError("jiaofu http %s: %s" % (code, path))
        except Exception as e:
            last = e
        if i + 1 < n:
            time.sleep(float(sleep_base) * (i + 1))
    if last is not None:
        raise last
    raise RuntimeError("jiaofu GET failed: %s" % path)


def _search_shows(keyword):
    key = ("search", str(keyword))
    now = time.time()
    hit = _SEARCH_CACHE.get(key)
    if hit and hit[1] and now - hit[0] < _TTL:
        return hit[1]
    out = []
    # 站点会话可能被风控/登录态失效：同进程内 _SESSION 会一直复用，表现为
    # /search 返回 200 但 _obj.search 为空；空结果时清会话重登一次再试。
    for attempt in range(2):
        s = _session()
        r = _get_retry(s, "/search?q=" + urllib.parse.quote(str(keyword)))
        obj = _extract_obj(r.text, "search") or {}
        data = obj.get("l") or {}
        ids = data.get("i") or []
        dirs = data.get("d") or []
        titles = data.get("title") or []
        names = data.get("name") or []
        years = data.get("year") or []
        infos = data.get("info") or []
        out = []
        for n, item_id in enumerate(ids):
            d = dirs[n] if n < len(dirs) else "tv"
            title = (titles[n] if n < len(titles) else "") + (names[n] if n < len(names) else "")
            out.append({"id": str(item_id), "dir": str(d), "title": title.strip(),
                        "year": years[n] if n < len(years) else None,
                        "info": infos[n] if n < len(infos) else ""})
        if out or attempt == 1:
            break
        _magnet_log("search_shows 空结果，重置会话重试：%s" % keyword)
        reload_env()
    if out:
        _SEARCH_CACHE[key] = (now, out)
    return out


def _detail_links(dir_name, item_id):
    key = ("detail", str(dir_name), str(item_id))
    now = time.time()
    hit = _DETAIL_CACHE.get(key)
    if hit and hit[1] and now - hit[0] < _TTL:
        return hit[1]
    s = _session()
    r = _get_retry(s, "/res/downurl/%s/%s" % (dir_name, item_id))
    try:
        obj = r.json()
    except Exception:
        obj = {}
    p = obj.get("panlist") or {}
    tnames = p.get("tname") or []
    urls = p.get("url") or []
    names = p.get("name") or []
    pwds = p.get("p") or []
    types = p.get("type") or []
    rows = []
    for n, url in enumerate(urls):
        if not isinstance(url, str) or not url:
            continue
        typ = types[n] if n < len(types) else -1
        provider = tnames[typ] if isinstance(typ, int) and 0 <= typ < len(tnames) else ""
        rows.append({"provider": provider, "url": url,
                     "pwd": str(pwds[n]).strip() if n < len(pwds) and str(pwds[n]).strip() not in ("无", "无提取码") else "",
                     "title": names[n] if n < len(names) else ""})
    _DETAIL_CACHE[key] = (now, rows)
    return rows


def _magnet_log(msg):
    try:
        from core import log
        log.warn("jiaofu.magnet", None, str(msg)[:200])
    except Exception:
        pass


_IH_RE = re.compile(r"(?i)btih:([0-9a-z]{32,40})")
_SIZE_UNITS = {"b": 1, "k": 1024, "kb": 1024, "kib": 1024,
               "m": 1024 ** 2, "mb": 1024 ** 2, "mib": 1024 ** 2,
               "g": 1024 ** 3, "gb": 1024 ** 3, "gib": 1024 ** 3,
               "t": 1024 ** 4, "tb": 1024 ** 4, "tib": 1024 ** 4}
# 教父的体积既可能是 "151.36MB" 也可能是 "3.51G"，故单位允许不带 B。
_SIZE_RE = re.compile(r"(?i)([\d.]+)\s*(TiB|TB|GiB|GB|MiB|MB|KiB|KB|B|[KMGT])\b")
_FILE_SIZE_TAIL_RE = re.compile(r"\s*[（(]\s*([\d.]+)\s*([KMGT]?i?B)\s*[)）]\s*$", re.I)
_SEASON_MARK_RE = re.compile(
    r"(?i)(?:第\s*([0-9一二三四五六七八九十]+)\s*季)"
    r"|(?:(?<![a-z0-9])S0?(\d{1,2})(?![0-9]))"
    r"|(?:season\s*(\d{1,2}))")
_CN_NUM = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}


def _ih(mag):
    """取 magnet 里的 infohash（小写），取不到返回空串。"""
    m = _IH_RE.search(str(mag or ""))
    return m.group(1).lower() if m else ""


def _size_bytes(text):
    """把 '3.51G' / '151.36MB' / '1234' 统一成字节数；解析失败返回 0。"""
    s = str(text or "").replace(",", "").strip()
    if not s:
        return 0
    m = _SIZE_RE.search(s)
    if not m:
        try:
            return int(float(s))
        except Exception:
            return 0
    try:
        n = float(m.group(1))
    except Exception:
        return 0
    return int(n * _SIZE_UNITS.get(m.group(2).lower(), 1))


def _parse_filelist(fl):
    """把 /bt 页的 filelist（["name.mkv (151.36MB)", ...]）解析成 [{name,size_bytes}]。"""
    out = []
    for x in (fl or []):
        if not isinstance(x, str):
            continue
        s = x.strip()
        if not s:
            continue
        size = 0
        m = _FILE_SIZE_TAIL_RE.search(s)
        if m:
            size = _size_bytes("%s%s" % (m.group(1), m.group(2)))
            s = s[:m.start()].strip()
        if s:
            out.append({"name": s, "size_bytes": size})
    return out


def _norm_key(s):
    return re.sub(r"[^\w]+", "", str(s or "").lower())


def _show_season(title, kw=""):
    """从 show 标题解析季号（'大理寺日志3' / '第3季' / 'S03'），解析不到返回 0。

    教父的续季常直接用「剧名+数字」命名（大理寺日志2 / 大理寺日志3），正则标记
    覆盖不到，故额外按「去掉关键词后剩下的纯数字」判定。
    """
    t = str(title or "")
    m = _SEASON_MARK_RE.search(t)
    if m:
        for g_ in m.groups():
            if not g_:
                continue
            if g_ in _CN_NUM:
                return _CN_NUM[g_]
            try:
                return int(g_)
            except Exception:
                return 0
    key = _norm_key(kw)
    rest = _norm_key(t)
    if key and rest.startswith(key):
        tail = rest[len(key):]
        if tail.isdigit() and 1 <= int(tail) <= 20:
            return int(tail)
    return 0


def _bt_detail(s, code, tries=3):
    """取 /bt/<code> 的 _obj.d；站点偶发返回不含数据的短页，故带退避重试。"""
    for n in range(max(1, int(tries or 1))):
        try:
            page = _get(s, "/bt/" + urllib.parse.quote(str(code)))
        except Exception as e:
            _magnet_log("bt/%s 失败：%s" % (code, e))
        else:
            d = _extract_obj(page.text, "d")
            if isinstance(d, dict) and d:
                return d
        if n + 1 < max(1, int(tries or 1)):
            time.sleep(0.6 * (n + 1))
    return {}


def _as_list(v):
    if v is None:
        return []
    if isinstance(v, (list, tuple)):
        return list(v)
    return [v]


def _detail_magnets(dir_name, item_id):
    """解析详情页 downlist 的磁力。

    两个来源合并去重：
    1. `downlist.list`（`m` infohash / `t` 标题 / `s` 大小 / `u` code）——**整季包磁力只有这里有**；
    2. `/bt/<code>` 的 `_obj.d` —— 逐集数组形式（magnet[]/filename[]/size[]），
       以及整季包的 `filelist`（用于判断包内含哪些集）。

    返回 [{title, magnet, size, size_bytes, filename, files, code}]；只保留 btih 磁力。
    """
    key = ("magnets", str(dir_name), str(item_id))
    now = time.time()
    hit = _DETAIL_CACHE.get(key)
    if hit and now - hit[0] < _TTL:
        return hit[1]
    s = _session()
    r = _get_retry(s, "/res/downurl/%s/%s" % (dir_name, item_id))
    try:
        obj = r.json()
    except Exception:
        obj = {}
    lst = ((obj.get("downlist") or {}).get("list") or {})
    codes = [str(x or "").strip() for x in _as_list(lst.get("u"))]
    hexes = [str(x or "").strip() for x in _as_list(lst.get("m"))]
    titles = [str(x or "").strip() for x in _as_list(lst.get("t"))]
    sizes = [str(x or "").strip() for x in _as_list(lst.get("s"))]
    out = []
    seen = set()

    def _add(mag, title, size, filename="", files=None, code=""):
        mag = str(mag or "").strip()
        if not mag.lower().startswith("magnet:?xt=urn:btih:"):
            return
        ih = _ih(mag)
        if not ih or ih in seen:
            return
        seen.add(ih)
        out.append({"title": str(title or "").strip(), "magnet": mag,
                    "size": str(size or "").strip(), "size_bytes": _size_bytes(size),
                    "filename": str(filename or "").strip(),
                    "files": list(files or []), "code": str(code or "")})

    for n, code in enumerate(codes):
        d = _bt_detail(s, code) if code else {}
        dtitle = str(d.get("title") or "").strip()
        files = _parse_filelist(d.get("filelist"))
        # downlist.list 里的磁力：整季包/单条都在这里，标题与大小也比 /bt 页完整，
        # 故先加它，/bt 页的数组形式只补 downlist 里没有的逐集磁力。
        hx = hexes[n] if n < len(hexes) else ""
        if hx and re.fullmatch(r"(?i)[0-9a-f]{40}|[0-9a-z]{32}", hx):
            t = titles[n] if n < len(titles) else ""
            sz = sizes[n] if n < len(sizes) else ""
            _add("magnet:?xt=urn:btih:" + hx.lower(), t or dtitle,
                 sz or str(d.get("s") or ""), "", files, code)
        mags = [x for x in _as_list(d.get("magnet")) if isinstance(x, str)]
        fns = _as_list(d.get("filename"))
        szs = _as_list(d.get("size"))
        for i, mag in enumerate(mags):
            fn = str(fns[i]).strip() if i < len(fns) and fns[i] else ""
            sz = szs[i] if i < len(szs) else ""
            title = fn or (dtitle + (" %02d" % (i + 1) if dtitle else ""))
            # 单条磁力时把 filelist 挂上去（整季包）；多条时 filelist 无法一一对应，丢弃。
            _add(mag, title, sz, fn, files if len(mags) == 1 else None, code)
    if out:
        _DETAIL_CACHE[key] = (now, out)
    return out


def _pick_shows(shows, kw, season, n_show):
    """按关键词相关性 + 季号挑 show；season>0 时季号不符的 show 直接丢弃。"""
    key = _norm_key(kw)
    scored = []
    for sh in (shows or []):
        title = str(sh.get("title") or "")
        if key and key not in _norm_key(title):
            continue
        sn = _show_season(title, kw)
        if season > 0 and sn and sn != season:
            continue
        score = 0
        nt = _norm_key(title)
        if key and nt == key:
            score += 6
        elif key and nt.startswith(key):
            # 同名续作/外传（七龙珠Z / 七龙珠超）仍保留，但排在精确同名之后。
            score += 3
        if season > 0 and sn == season:
            score += 10
        scored.append((score, sn, sh))
    if season > 0 and any(s >= 10 for s, _, _ in scored):
        # 已有明确命中该季的 show 时，丢弃不带季号的（多半是别的季/合集）。
        scored = [x for x in scored if x[1] == season]
    scored.sort(key=lambda x: -x[0])
    return [sh for _, _, sh in scored][:max(1, int(n_show or 1))]


def search_magnets(keyword, limit=50, season=0):
    """按关键词搜剧集，再取每个 show 详情下的磁力列表；单 show 失败只跳过。

    season>0 时只保留季号匹配的 show（如「大理寺日志3」），避免把 S1/S2 的
    逐集磁力当成目标季的候选。
    """
    if str(g("JIAOFU_ENABLED", "1")).lower() in ("0", "false", "no", "off", ""):
        return []
    kw = str(keyword or "").strip().strip("《》").strip()
    if not kw:
        return []
    try:
        season = int(season or 0)
    except Exception:
        season = 0
    try:
        n_show = int(g("JIAOFU_MAGNET_SHOWS", "12") or 12)
    except Exception:
        n_show = 12
    try:
        _all = _search_shows(kw)
        shows = _pick_shows(_all, kw, season, n_show)
        _magnet_log("search_magnets kw=%s all=%d picked=%d season=%d" % (kw, len(_all), len(shows), season))
    except Exception as e:
        _magnet_log("search_shows 失败：%s" % e)
        return []
    out = []
    seen = set()
    cap = max(1, int(limit or 50))
    for show in shows:
        try:
            rows = _detail_magnets(show.get("dir"), show.get("id"))
        except Exception as e:
            _magnet_log("detail_magnets %s/%s 失败：%s" % (show.get("dir"), show.get("id"), e))
            continue
        for n, row in enumerate(rows):
            mag = row.get("magnet") or ""
            ih = _ih(mag)
            if not mag or not ih or ih in seen:
                continue
            # 同一 show 可能混放多季（尤其站内没按季拆条的剧）：行内能解析出季号
            # 且全部不等于目标季时才丢弃；解析不出季号的行保留，避免误杀。
            if season > 0:
                seen_s, has_target = False, False
                _texts = [row.get("title"), row.get("filename")]
                _texts += [f.get("name") for f in (row.get("files") or []) if isinstance(f, dict)]
                for _t in _texts:
                    _sn = _show_season(_t, kw)
                    if not _sn:
                        continue
                    seen_s = True
                    if _sn == season:
                        has_target = True
                        break
                if seen_s and not has_target:
                    continue
            seen.add(ih)
            title = row.get("title") or ((show.get("title") or "") + (" %02d" % (n + 1)))
            out.append({"title": title, "magnet": mag, "size": row.get("size") or "",
                        "size_bytes": int(row.get("size_bytes") or 0),
                        "filename": row.get("filename") or "",
                        "files": row.get("files") or [],
                        "show": show.get("title") or "",
                        "source": "jiaofu", "category": "教父"})
            if len(out) >= cap:
                _magnet_log("search_magnets kw=%s out=%d" % (kw, len(out)))
                return out
    _magnet_log("search_magnets kw=%s out=%d" % (kw, len(out)))
    return out


def _norm_123(url):
    """把 123pan 分享地址统一成 www.123pan.com/s/<code>。"""
    u = urllib.parse.unquote(url or "")
    # D3-P2：旧正则 /123pan/(code) 不带主机约束，任意站点 /123pan/xxx 都会被当 123；
    # 第二条 `123[^/]*\.com/s/` 同样会命中 123abc.com、12306.cn 等无关域名。
    # 收敛为只认 123pan 家族主机（与 pan.SHARE_RE 同口径）。
    _host = r"(?:(?:[A-Za-z0-9\-]+\.)?(?:123pan\.(?:com|cn)|123684\.com|123865\.com|123912\.com))"
    m = re.search(r"https?://" + _host + r"/123pan/([A-Za-z0-9_-]+)", u)
    if not m:
        m = re.search(r"https?://" + _host + r"/s/([A-Za-z0-9_-]+)", u)
    if not m:
        return None, ""
    code = m.group(1)
    pwd = ""
    try:
        pwd = (urllib.parse.parse_qs(urllib.parse.urlparse(u).query).get("pwd") or [""])[0]
    except Exception:
        pass
    return "https://www.123pan.com/s/" + code, pwd


def search_links(keyword, provider="123", max_details=None):
    """搜索关键词，返回站内网盘链接列表（provider='123'/'quark'）。"""
    if str(g("JIAOFU_ENABLED", "1")).lower() in ("0", "false", "no", "off", ""):
        return []
    try:
        return _search_links_inner(keyword, provider, max_details)
    except Exception as e:
        # D3-P2：旧实现无外层兜底，_search_shows/_detail_links 抛错会直接冒到
        # 聚合搜索层，使「教父源不可用」变成整个搜索失败。这里降级为空结果 + 留痕。
        _magnet_log("search_links 失败（%s/%s）：%s" % (keyword, provider, e))
        return []


def _search_links_inner(keyword, provider, max_details):
    try:
        limit = int(g("JIAOFU_MAX_DETAILS", "6") or 6)
    except Exception:
        limit = 6
    if max_details is not None:
        limit = int(max_details)
    out = []
    seen = set()
    for show in _search_shows(keyword)[:max(1, limit)]:
        try:
            rows = _detail_links(show["dir"], show["id"])
        except Exception:
            continue
        for row in rows:
            p = row.get("provider") or ""
            if provider == "123":
                if "123" not in p:
                    continue
                url, pwd = _norm_123(row.get("url"))
                if not url:
                    continue
                if not pwd:
                    pwd = row.get("pwd") or ""
                key = ("123", url)
                if key in seen:
                    continue
                seen.add(key)
                out.append({"url": url, "pwd": pwd, "note": row.get("title") or show["title"],
                            "title": row.get("title") or show["title"], "channel": "教父",
                            "shareCode": url.rsplit("/", 1)[-1].split("?", 1)[0],
                            "receiveCode": pwd})
            else:
                if "夸克" not in p:
                    continue
                url = row.get("url") or ""
                m = re.search(r"https?://pan\.quark\.cn/s/([A-Za-z0-9]+)", url)
                if not m:
                    continue
                sid = m.group(1)
                if ("quark", sid) in seen:
                    continue
                seen.add(("quark", sid))
                out.append({"shareId": sid, "pwd": row.get("pwd") or "",
                            "note": row.get("title") or show["title"],
                            "url": url, "channel": "教父"})
    return out


def status():
    """轻量状态：只探测现有 Cookie，绝不触发登录（避免新增登录设备）。"""
    if not g("JIAOFU_USER", "") or not g("JIAOFU_PASS", ""):
        return {"configured": False, "ok": False, "account": "", "detail": "账号未配置"}
    st = _read_login_state()
    info = {"configured": True, "account": g("JIAOFU_USER", ""),
            "cookie_file": _cookie_path(),
            "login_count": int(st.get("count") or 0),
            "last_login": st.get("last_login") or 0}
    try:
        s = _new_session()
        state = _probe_logged_in(s)
        if state is True:
            info.update({"ok": True, "detail": "登录态正常（复用已有 Cookie）"})
        elif state is False:
            info.update({"ok": False, "detail": "Cookie 已失效，下次请求会按冷却策略重新登录"})
        else:
            info.update({"ok": True, "detail": "登录态未知（未触发登录）"})
        return info
    except Exception as e:
        info.update({"ok": False, "detail": "检测失败：%s" % str(e)[:120]})
        return info
