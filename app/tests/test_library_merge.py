"""重复目录合并：源目录定位、sidecar 同迁同改名、旧目录回收。"""
from services import library_apply, normalize


class _Tree:
    """极简 123 目录树桩：dir_id -> items 列表（会真实反映移动/改名/回收）。"""

    def __init__(self, tree):
        self.tree = {str(k): [dict(x) for x in v] for k, v in (tree or {}).items()}
        self.moves = []
        self.renames = []
        self.trashed = []

    # ── pan123 接口 ──────────────────────────────────────────────
    def _list_dir(self, parent_id, *a, **kw):
        return [dict(x) for x in self.tree.get(str(parent_id), [])]

    list_dir = _list_dir

    def ensure_folder_path(self, parent_id, path):
        return "CAT1"

    def ensure_folder(self, parent_id, name):
        sid = "%s::%s" % (parent_id, name)
        self.tree.setdefault(sid, [])
        return sid

    def move_files(self, file_ids, parent_id):
        parent = str(parent_id)
        self.tree.setdefault(parent, [])
        for fid in [str(x) for x in file_ids]:
            for items in self.tree.values():
                for it in items:
                    if str(it.get("FileId")) == fid:
                        items.remove(it)
                        self.tree[parent].append(it)
                        break
        self.moves.append(([str(x) for x in file_ids], parent))
        return True

    def rename(self, file_id, name):
        for items in self.tree.values():
            for it in items:
                if str(it.get("FileId")) == str(file_id):
                    it["FileName"] = name
        self.renames.append((str(file_id), name))
        return True

    def trash_item(self, item):
        fid = str(item.get("FileId"))
        for did, items in list(self.tree.items()):
            for it in items:
                if str(it.get("FileId")) == fid:
                    items.remove(it)
        self.trashed.append(dict(item))
        return True


def _patch(monkeypatch, tree):
    t = _Tree(tree)
    monkeypatch.setattr(normalize.config, "g", lambda k, d=None: "EMBY1" if k == "EMBY_CID" else d)
    monkeypatch.setattr(normalize.pan123, "_list_dir", t._list_dir)
    monkeypatch.setattr(normalize.pan123, "ensure_folder_path", t.ensure_folder_path)
    monkeypatch.setattr(normalize.pan123, "ensure_folder", t.ensure_folder)
    monkeypatch.setattr(normalize.pan123, "move_files", t.move_files)
    monkeypatch.setattr(normalize.pan123, "rename", t.rename)
    monkeypatch.setattr(normalize.pan123, "trash_item", t.trash_item)
    return t


def _cat_tree():
    """EMBY 下有「日番」分类，里面是：规范名目录（空）+ 旧名目录（有文件与元数据）。"""
    return {
        "EMBY1": [{"FileId": "CAT1", "FileName": "日番", "Type": 1}],
        "CAT1": [
            {"FileId": "SHOW1", "FileName": "剧名 (2021)", "Type": 1},
            {"FileId": "SRC1", "FileName": "旧名 (2021)", "Type": 1},
        ],
        "SHOW1": [],
        "SRC1": [
            {"FileId": "V1", "FileName": "旧名 S01E01 1080p.组.mkv", "Size": 100, "Type": 0},
            {"FileId": "N1", "FileName": "旧名 S01E01 1080p.组.nfo", "Size": 10, "Type": 0},
            {"FileId": "T1", "FileName": "旧名 S01E01 1080p.组-thumb.jpg", "Size": 10, "Type": 0},
        ],
    }


def test_reorganize_prefers_source_dir_over_show_named_dir(monkeypatch):
    """源目录优先：合并重复目录时，规范名目录可能已被搬空，不能按规范名去找文件。"""
    _patch(monkeypatch, _cat_tree())
    r = normalize.reorganize_show("日番", "剧名 (2021)", year=2021, apply=False,
                                   source_name="旧名 (2021)")
    assert r["ok"] is True, r
    olds = [p["old"] for p in r["plans"]]
    assert "旧名 S01E01 1080p.组.mkv" in olds
    assert r["plans"][0]["new"].startswith("剧名 (2021) - S01E01")


def test_reorganize_moves_and_renames_sidecars(monkeypatch):
    """sidecar 要跟着视频搬进季目录并改名，否则旧目录清不空。"""
    t = _patch(monkeypatch, _cat_tree())
    r = normalize.reorganize_show("日番", "剧名 (2021)", year=2021, apply=True,
                                   source_name="旧名 (2021)")
    assert r["ok"] is True, r
    renamed = [nm for _, nm in t.renames]
    assert "剧名 (2021) - S01E01 [1080p].nfo" in renamed
    assert "剧名 (2021) - S01E01 [1080p]-thumb.jpg" in renamed
    # 两个元数据都要搬进 Season 1
    moved_to = {pid for ids, pid in t.moves if set(ids) & {"N1", "T1"}}
    assert moved_to == {"SHOW1::Season 1"}


def test_sidecar_name_helpers():
    stem = "剧名 (2021) - S01E01 [1080p]"
    assert normalize._sidecar_new_name("剧名 S01E01 1080p.组-320-10.bif", stem) == \
        stem + "-320-10.bif"
    assert normalize._sidecar_new_name("剧名 S01E01 1080p.组-thumb.jpg", stem) == \
        stem + "-thumb.jpg"
    assert normalize._sidecar_new_name("剧名 S01E01 1080p.组.nfo", stem) == stem + ".nfo"
    assert normalize._sidecar_episode("剧名 S01E01 1080p.组-320-10.bif") == (1, 1)
    assert normalize._sidecar_episode("season.nfo") is None
    assert normalize._sidecar_episode("剧名 S00E04 2160p.组.nfo") == (0, 4)


def test_merge_duplicate_moves_sidecars_and_trashes_dir():
    """重复目录：视频与元数据一起搬走，目录回收必须带 Type=1（否则当文件回收失败）。"""
    t = _Tree({
        "CAN1": [],
        "DUP1": [
            {"FileId": "V1", "FileName": "旧名 S01E01 1080p.组.mkv", "Size": 100, "Type": 0},
            {"FileId": "N1", "FileName": "旧名 S01E01 1080p.组.nfo", "Size": 10, "Type": 0},
        ],
    })
    ops = []
    entry = {"folder_id": "DUP1", "current_name": "旧名 (2021)",
             "episodes": [{"file_id": "V1", "parent_id": "DUP1",
                           "name": "旧名 S01E01 1080p.组.mkv", "season": 1}]}
    canonical = {"folder_id": "CAN1", "current_name": "剧名 (2021)", "category": "日番",
                 "match": {"target_name": "剧名 (2021)", "target_category": "日番", "year": 2021}}
    r = library_apply._merge_duplicate(entry, canonical, {}, lambda op, **kw: ops.append((op, kw)),
                                       pan=t, reorganize_fn=lambda *a, **kw: {"ok": True})
    assert r["ok"] is True, r
    moved = {kw.get("file_id") for op, kw in ops if op == "move"}
    assert {"V1", "N1"} <= moved
    assert any(str(it.get("FileId")) == "DUP1" and it.get("Type") == 1 for it in t.trashed)
