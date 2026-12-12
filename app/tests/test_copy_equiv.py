"""task-14 golden 等价性测试：冻结 _copy_xl_group / _copy_ali_group / _copy_quark_group 在
重构前后的完整返回 dict。全部外部依赖用 monkeypatch 打桩，断言逐字段（整 dict）相等。

本文件在「重构前」先跑绿（证明 golden 正确），重构后仍须全绿（逐字节等价证明）。
"""
import services.transfer as T
import services.episodes as EP
import services.normalize as NZ


def _g(k, d=None):
    return {"PAN_COPY_CHUNK": "2", "PAN_XL_TIMEOUT": "5400",
            "PAN_ALI_TIMEOUT": "10800", "PAN_ALI_SAVE_TIMEOUT": "180",
            "PAN_ALI_ROOT": "SubHub", "STRM_SPOT_WAIT": "0"}.get(k, d)


def _item(name, size=100, **kw):
    d = {"name": name, "size": size}
    d.update(kw)
    return d


def _common(mp, cancel_seq=None):
    mp.setattr(T.config, "g", _g)
    mp.setattr(T, "_src_allowed", lambda k: True)
    mp.setattr(T.guards, "check_space", lambda need: (True, "ok"))
    mp.setattr(T.guards, "cross_dir_dupes", lambda cat, pn, bases: [])
    mp.setattr(T, "_observe_wait", lambda stage, t0: None)
    mp.setattr(T, "_tflog", lambda msg: None)
    mp.setattr(T, "_tferr", lambda stage, exc: "ERR:%s" % stage)
    mp.setattr(T, "_strm_spot_check", lambda *a, **k: None)
    mp.setattr(NZ, "_year_of", lambda *a, **k: 2024)
    mp.setattr(NZ, "reorganize_show", lambda *a, **k: None)
    mp.setattr(T._strm, "_strm_count_for", lambda cat, name: 0)
    mp.setattr(T._strm, "trigger", lambda cat, name: None)
    mp.setattr(T._strm, "trigger_and_wait", lambda cat, name: {"ok": True})
    seq = list(cancel_seq or [])
    mp.setattr(T, "is_cancelled", lambda *a, **k: (seq.pop(0) if seq else False))


def _run_xl(mp, *, picks, items, target, category="tv", ex=(), dirs=None,
            want=None, copy_ok=True, wait=None, rename=None, trigger_raise=False,
            ex_keys=(), cancel_seq=None):
    _common(mp, cancel_seq=cancel_seq)
    if dirs is None:
        dirs = [{"name": target, "path": "/123云盘/EMBY/%s/%s" % (category, target)}]
    mp.setattr(T, "_cd2_list_dirs", lambda catpath, retries=0: list(dirs))
    mp.setattr(T.cd2, "create_folder", lambda *a, **k: None)
    mp.setattr(T.cd2, "list_dir", lambda path, force=False: {"files": [{"name": n, "isDirectory": False} for n in ex]})
    mp.setattr(T, "_want_name_for", want or (lambda pn, base, rel=None: None))
    mp.setattr(EP, "existing_fast", lambda *a, **k: set(ex_keys))
    mp.setattr(T.cd2x, "copy_files", lambda srcs, dest: ({"ok": True} if copy_ok else {"ok": False}))
    mp.setattr(T, "_wait_copy_cancelable", wait or (lambda dest, names, to, stage=None: {"ok": True}))
    mp.setattr(T.cd2, "rename_file", rename or (lambda src, dst: {"success": True}))
    if trigger_raise:
        def _tr(cat, name):
            raise RuntimeError("boom")
        mp.setattr(T._strm, "trigger", _tr)
    t = {"items": items, "note": ""}
    return T._copy_xl_group(t, picks, category, target)


def _run_ali(mp, *, picks, items, target, category="tv", ex=(), pick_dir="PID",
             list_dir_seq=None, want=None, copy_ok=True, wait=None, rename=None,
             trigger_raise=False, ex_keys=(), cancel_seq=None):
    _common(mp, cancel_seq=cancel_seq)
    mp.setattr(T, "_ali_find_target", lambda cat, tn: (target, "/123云盘/EMBY/%s/%s" % (category, target)))
    def _cd2_ld(path, force=False):
        if path.startswith("/阿里云盘Open"):
            return {"files": [{"name": "f%d" % i, "isDirectory": False} for i in range(999)]}
        return {"files": [{"name": n, "isDirectory": False} for n in ex]}
    mp.setattr(T.cd2, "list_dir", _cd2_ld)
    mp.setattr(EP, "existing_fast", lambda *a, **k: set(ex_keys))
    mp.setattr(T, "_want_name_for", want or (lambda pn, base, rel=None: None))
    mp.setattr(T.aliyun, "ensure_folder", lambda parts: {"ok": True, "file_id": pick_dir})
    seq = list(list_dir_seq or [])
    def _ld(parent):
        return {"items": (seq.pop(0) if seq else [])}
    mp.setattr(T.aliyun, "list_dir", _ld)
    mp.setattr(T.aliyun, "save_share", lambda sc, rc, fids, parent: {"ok": True})
    mp.setattr(T.aliyun, "delete_file", lambda fid: True)
    mp.setattr(T.cd2x, "copy_files", lambda srcs, dest: ({"ok": True} if copy_ok else {"ok": False}))
    mp.setattr(T, "_wait_copy_cancelable", wait or (lambda dest, names, to, stage=None: {"ok": True}))
    mp.setattr(T.cd2, "rename_file", rename or (lambda src, dst: {"success": True}))
    if trigger_raise:
        def _tr(cat, name):
            raise RuntimeError("boom")
        mp.setattr(T._strm, "trigger", _tr)
    t = {"items": items, "shareCode": "abc:SHARE", "receiveCode": "", "note": ""}
    return T._copy_ali_group(t, picks, category, target)


def _run_quark(mp, *, picks, items, target, category="tv", existing=(), reuse=None,
               cancel_seq=None, tw=None):
    _common(mp, cancel_seq=cancel_seq)
    mp.setattr(T, "_quark_find_target", lambda cat, tn: (target, "FOLDER"))
    mp.setattr(T.pan123, "_list_dir", lambda fid: [{"FileName": n, "Type": 0} for n in existing])
    mp.setattr(EP, "existing_fast", lambda *a, **k: set())
    mp.setattr(EP, "_leaf_key", lambda node: node.get("k"))
    mp.setattr(EP, "_label", lambda k: "LBL:%s" % k)
    mp.setattr(T.pan123, "decode_md5", lambda x: x)
    reuse = reuse or {}
    def _up(fid, name, size, md5):
        if reuse.get(name):
            return {"Reuse": True, "Info": {"FileId": "fid-%s" % name}}
        return {"Reuse": False}
    mp.setattr(T.pan123, "upload_request", _up)
    mp.setattr(T.parallel, "pmap", lambda f, xs: [f(x) for x in xs])
    mp.setattr(T._strm, "trigger_and_wait", tw or (lambda cat, name: {"ok": True}))
    t = {"items": items, "note": ""}
    return T._copy_quark_group(t, picks, category, target)


_PF = [{"name": "01.mp4", "type": "file", "file_id": "F1"},
       {"name": "02.mp4", "type": "file", "file_id": "F2"},
       {"name": "03.mp4", "type": "file", "file_id": "F3"}]


# ─────────────────────────── XL ───────────────────────────

def test_xl_all_exist(monkeypatch):
    r = _run_xl(monkeypatch, picks=["a/01.mp4", "a/02.mp4"],
                items={"a/01.mp4": _item("01.mp4", fullPath="/t/01.mp4"),
                       "a/02.mp4": _item("02.mp4", fullPath="/t/02.mp4")},
                target="剧X", ex=["01.mp4", "02.mp4"])
    assert r == {"ok": True, "msg": "迅雷源复制：0 项，跳过 2", "moved": [],
                 "skipped": ["01.mp4（已存在）", "02.mp4（已存在）"],
                 "target": "/123云盘/EMBY/tv/剧X", "done": True, "strm_failed": []}


def test_xl_source_missing(monkeypatch):
    r = _run_xl(monkeypatch, picks=["a/01.mp4", "a/02.mp4"],
                items={"a/01.mp4": _item("01.mp4", fullPath=""),
                       "a/02.mp4": _item("02.mp4", fullPath="")},
                target="剧X")
    assert r == {"ok": True, "msg": "迅雷源复制：0 项，跳过 2", "moved": [],
                 "skipped": ["01.mp4（源缺失）", "02.mp4（源缺失）"],
                 "target": "/123云盘/EMBY/tv/剧X", "done": True, "strm_failed": []}


def test_xl_success_rename_fallback(monkeypatch):
    r = _run_xl(monkeypatch, picks=["a/01.mp4", "a/02.mp4"],
                items={"a/01.mp4": _item("01.mp4", fullPath="/t/01.mp4"),
                       "a/02.mp4": _item("02.mp4", fullPath="/t/02.mp4")},
                target="剧X",
                want=lambda pn, base, rel=None: {"01.mp4": "W1.mp4", "02.mp4": "W2.mp4"}.get(base),
                rename=lambda src, dst: {"success": src.endswith("01.mp4")})
    assert r == {"ok": True, "msg": "迅雷源复制：2 项", "moved": ["W1.mp4", "02.mp4"],
                 "skipped": [], "target": "/123云盘/EMBY/tv/剧X", "done": True, "strm_failed": []}


def test_xl_cancel_after_chunk(monkeypatch):
    r = _run_xl(monkeypatch, picks=["a/01.mp4", "a/02.mp4"],
                items={"a/01.mp4": _item("01.mp4", fullPath="/t/01.mp4"),
                       "a/02.mp4": _item("02.mp4", fullPath="/t/02.mp4")},
                target="剧X", cancel_seq=[False, True])
    assert r == {"ok": True, "stopped": True, "msg": "已按请求停止（已复制 2 项，未触发 strm）",
                 "moved": ["01.mp4", "02.mp4"], "skipped": [],
                 "target": "/123云盘/EMBY/tv/剧X", "done": True}


def test_xl_strm_trigger_raise(monkeypatch):
    r = _run_xl(monkeypatch, picks=["a/01.mp4"],
                items={"a/01.mp4": _item("01.mp4", fullPath="/t/01.mp4")},
                target="剧X", trigger_raise=True)
    assert r == {"ok": False, "msg": "迅雷源复制：1 项；strm 触发失败 1 项", "moved": ["01.mp4"],
                 "skipped": [], "target": "/123云盘/EMBY/tv/剧X", "done": True,
                 "strm_failed": ["ERR:strm_trigger_xl"]}


# ─────────────────────────── ALI ───────────────────────────

def test_ali_all_exist(monkeypatch):
    r = _run_ali(monkeypatch, picks=["a/01.mp4", "a/02.mp4"],
                 items={"a/01.mp4": _item("01.mp4", fileId="F1"),
                        "a/02.mp4": _item("02.mp4", fileId="F2")},
                 target="剧X", ex=["01.mp4", "02.mp4"])
    assert r == {"ok": True, "msg": "阿里云盘：2 项均已存在", "moved": [],
                 "skipped": ["01.mp4（已存在）", "02.mp4（已存在）"],
                 "target": "/123云盘/EMBY/tv/剧X", "done": True}


def test_ali_source_missing(monkeypatch):
    r = _run_ali(monkeypatch, picks=["a/01.mp4"],
                 items={"a/01.mp4": _item("01.mp4", fileId="")}, target="剧X")
    assert r == {"ok": True, "msg": "阿里云盘：1 项均已存在", "moved": [],
                 "skipped": ["01.mp4（源缺失）"],
                 "target": "/123云盘/EMBY/tv/剧X", "done": True}


def test_ali_success_rename_fallback(monkeypatch):
    r = _run_ali(monkeypatch, picks=["a/01.mp4", "a/02.mp4"],
                 items={"a/01.mp4": _item("01.mp4", fileId="F1"),
                        "a/02.mp4": _item("02.mp4", fileId="F2")},
                 target="剧X",
                 want=lambda pn, base, rel=None: {"01.mp4": "W1.mp4", "02.mp4": "W2.mp4"}.get(base),
                 list_dir_seq=[[], _PF[:2], _PF[:2]],
                 rename=lambda src, dst: {"success": src.endswith("01.mp4")})
    assert r == {"ok": True, "msg": "阿里云盘复制：2 项", "moved": ["W1.mp4", "02.mp4"],
                 "skipped": [], "target": "/123云盘/EMBY/tv/剧X", "done": True, "strm_failed": []}


def test_ali_cancel_after_chunk(monkeypatch):
    r = _run_ali(monkeypatch, picks=["a/01.mp4", "a/02.mp4", "a/03.mp4"],
                 items={"a/01.mp4": _item("01.mp4", fileId="F1"),
                        "a/02.mp4": _item("02.mp4", fileId="F2"),
                        "a/03.mp4": _item("03.mp4", fileId="F3")},
                 target="剧X", list_dir_seq=[[], _PF, _PF],
                 cancel_seq=[False, False, False, True])
    assert r == {"ok": True, "stopped": True, "msg": "已按请求停止（已复制 2 项，未触发 strm）",
                 "moved": ["01.mp4", "02.mp4"], "skipped": [],
                 "target": "/123云盘/EMBY/tv/剧X", "done": True}


def test_ali_strm_trigger_raise(monkeypatch):
    r = _run_ali(monkeypatch, picks=["a/01.mp4"],
                 items={"a/01.mp4": _item("01.mp4", fileId="F1")}, target="剧X",
                 list_dir_seq=[[], _PF[:1], _PF[:1]], trigger_raise=True)
    assert r == {"ok": False, "msg": "阿里云盘复制：1 项；strm 触发失败 1 项", "moved": ["01.mp4"],
                 "skipped": [], "target": "/123云盘/EMBY/tv/剧X", "done": True,
                 "strm_failed": ["ERR:strm_trigger_ali"]}


def test_ali_missing(monkeypatch):
    r = _run_ali(monkeypatch, picks=["a/01.mp4"],
                 items={"a/01.mp4": _item("01.mp4", fileId="F1")}, target="剧X",
                 list_dir_seq=[[], _PF[:1], []])
    assert r == {"ok": False, "msg": "阿里转存后文件未出现：01.mp4",
                 "moved": [], "skipped": [], "done": False}


# ─────────────────────────── QUARK ───────────────────────────

def test_quark_hit_miss_mix(monkeypatch):
    r = _run_quark(monkeypatch, picks=["a/01.mp4", "a/02.mp4", "a/03.mp4"],
                   items={"a/01.mp4": _item("01.mp4", k="S01E01", md5="m1"),
                          "a/02.mp4": _item("02.mp4", k="S01E02", md5="m2"),
                          "a/03.mp4": _item("03.mp4", k="S01E03", md5="m3")},
                   target="剧X", reuse={"01.mp4": True, "03.mp4": True})
    assert r == {"ok": True, "msg": "夸克秒传：2 项，1 项无 123 哈希未转存（不下载上传）",
                 "moved": ["01.mp4", "03.mp4"],
                 "moved_labels": ["LBL:S01E01", "LBL:S01E03"], "skipped": 1,
                 "no_reuse": 1, "no_reuse_labels": ["LBL:S01E02"],
                 "strm_failed": [], "strm": {"ok": True}, "done": True}


def test_quark_cancel(monkeypatch):
    r = _run_quark(monkeypatch, picks=["a/01.mp4", "a/02.mp4"],
                   items={"a/01.mp4": _item("01.mp4", k="S01E01", md5="m1"),
                          "a/02.mp4": _item("02.mp4", k="S01E02", md5="m2")},
                   target="剧X", reuse={"01.mp4": True, "02.mp4": True},
                   cancel_seq=[False, True, True])
    assert r == {"ok": True, "stopped": True, "msg": "已按请求停止（未触发 strm）",
                 "moved": ["01.mp4"], "moved_labels": ["LBL:S01E01"], "done": True}


def test_quark_tw_fail(monkeypatch):
    r = _run_quark(monkeypatch, picks=["a/01.mp4"],
                   items={"a/01.mp4": _item("01.mp4", k="S01E01", md5="m1")},
                   target="剧X", reuse={"01.mp4": True},
                   tw=lambda cat, name: {"ok": False, "error": "no growth"})
    assert r == {"ok": True, "msg": "夸克秒传：1 项；strm 未验收：no growth",
                 "moved": ["01.mp4"], "moved_labels": ["LBL:S01E01"], "skipped": 0,
                 "no_reuse": 0, "no_reuse_labels": [], "strm_failed": ["no growth"],
                 "strm": {"ok": False, "error": "no growth"}, "done": True}
