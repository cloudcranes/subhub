"""R4 第一梯队回归（audit-20261213）：

- resolve_review 必须真的解除复核（R4-A P1-1 / R4-C-02：原白名单写 'failed' 且不含 'done'，
  生产里命中 0 行却返回 ok=True → 复核永不解除 + 接口假成功）
- update_job 不再把 detail 清成 NULL，且 review=1 时保留 raw_name/category/path（R4-C-01）
- _find_review_item 以 raw_name 为主、job_id 只做组合与兜底（R4-C-02：原 job_id 优先会命中
  该 job 最后落账的行，修正写到错误台账行）
- sub_magnet 整季包兜底季号 0 归一到订阅季号（R4-F P1-1/P1-2：原实现被 season_no>0 过滤丢弃）
- match._title_match 包含方向（R4-F P1-11：原实现判反）
- episodes.local_strm_existing 走 categories.rel（R4-F P0-1：与 substat/strm 口径不一致）
"""
import json

import pytest


# ── 1. resolve_review 收口 ────────────────────────────────────────────
def _review_job(db, status="done"):
    jid = db.add_job("pan_run", "tg", status, "msg", sid=0)
    db.flag_review(jid, "待人工复核", {"raw_name": "X.mp4", "category": "tv", "path": "/p"})
    db.record_item("h1", "X.mp4", raw_name="X.mp4", job_id=int(jid))
    return jid


@pytest.mark.parametrize("status", ["done", "fail", "partial", "error", "skip",
                                    "interrupted", "manual_review", "stopped"])
def test_resolve_review_clears_review_for_terminal_status(fresh_db, status):
    """flag_review 不改 status，收尾还会把 job 写成 done/fail —— 这些状态都必须能解除复核。"""
    db = fresh_db
    jid = _review_job(db, status)
    res = db.resolve_review(jid, season=2, episode=3)
    assert res and res.get("ok") is True, res
    with db.connx() as c:
        jr = dict(c.execute("SELECT status, review, stage FROM job WHERE id=?",
                            (int(jid),)).fetchone())
    assert int(jr["review"]) == 0 and jr["status"] == "done" and jr["stage"] == "done", jr


@pytest.mark.parametrize("status", ["running", "queued", "pending"])
def test_resolve_review_refuses_while_rerunning(fresh_db, status):
    """job 正在重跑时不得把 running 覆盖成 done；复核保持开启并如实返回 ok=False。"""
    db = fresh_db
    jid = _review_job(db, status)
    res = db.resolve_review(jid, season=2, episode=3)
    assert res and res.get("ok") is False, res
    assert res.get("code") == "review_not_cleared", res
    with db.connx() as c:
        jr = dict(c.execute("SELECT status, review FROM job WHERE id=?", (int(jid),)).fetchone())
    assert int(jr["review"]) == 1, jr
    assert jr["status"] == status, jr


def test_resolve_review_second_call_reports_not_cleared(fresh_db):
    """复核已解除后再调一次：不得再返回 ok=True（rowcount 如实判定）。"""
    db = fresh_db
    jid = _review_job(db, "done")
    assert db.resolve_review(jid)["ok"] is True
    res2 = db.resolve_review(jid)
    assert res2 and res2.get("ok") is False, res2
    assert res2.get("code") == "review_not_cleared", res2


# ── 2. update_job detail 保护 ─────────────────────────────────────────
def test_update_job_none_detail_keeps_existing(fresh_db):
    db = fresh_db
    jid = db.add_job("pan_run", "tg", "queued", "m", detail={"a": 1})
    db.update_job(jid, "running", "go")          # detail=None → 不再清空
    with db.connx() as c:
        det = c.execute("SELECT detail FROM job WHERE id=?", (int(jid),)).fetchone()["detail"]
    assert json.loads(det) == {"a": 1}


def test_update_job_keeps_review_keys(fresh_db):
    """收尾 update_job(终态, msg, res) 不得抹掉 flag_review 写入的复核线索。"""
    db = fresh_db
    jid = db.add_job("pan_run", "tg", "running", "m", sid=0)
    db.flag_review(jid, "待人工复核", {"raw_name": "X.mp4", "category": "tv", "path": "/p"})
    db.update_job(jid, "done", "收尾", {"ok": True, "moved": 3})
    with db.connx() as c:
        det = json.loads(c.execute("SELECT detail FROM job WHERE id=?",
                                   (int(jid),)).fetchone()["detail"])
    assert det.get("raw_name") == "X.mp4", det
    assert det.get("category") == "tv" and det.get("path") == "/p", det
    assert det.get("ok") is True and det.get("moved") == 3, det


def test_update_job_does_not_leak_review_keys_when_not_reviewing(fresh_db):
    """非复核 job 不做补齐（避免把别的 job 的线索带进来）。"""
    db = fresh_db
    jid = db.add_job("pan_run", "tg", "running", "m", sid=0)
    db.update_job(jid, "done", "收尾", {"ok": True})
    with db.connx() as c:
        det = json.loads(c.execute("SELECT detail FROM job WHERE id=?",
                                   (int(jid),)).fetchone()["detail"])
    assert det == {"ok": True}, det


# ── 3. _find_review_item 关联优先级 ───────────────────────────────────
def test_find_review_item_prefers_raw_name_over_job_last_row(fresh_db):
    """同一 job 落账多行时，复核明细里的 raw_name 指向哪行就改哪行。"""
    db = fresh_db
    jid = db.add_job("pan_run", "tg", "done", "m", sid=0)
    db.record_item("hA", "A.mkv", raw_name="A", job_id=int(jid))
    db.record_item("hB", "B.mkv", raw_name="B", job_id=int(jid))   # 该 job 最后落账的行
    with db.connx() as c:
        it = db._find_review_item(c, 0, "A", "", job_id=int(jid))
    assert it is not None and it["name"] == "A.mkv", it


def test_find_review_item_falls_back_to_job_id(fresh_db):
    """raw_name/path 都拿不到时，仍按 job_id 兜底。"""
    db = fresh_db
    jid = db.add_job("pan_run", "tg", "done", "m", sid=0)
    db.record_item("hA", "A.mkv", raw_name="", job_id=int(jid))
    with db.connx() as c:
        it = db._find_review_item(c, 0, "", "", job_id=int(jid))
    assert it is not None and it["name"] == "A.mkv", it


# ── 4. sub_magnet 整季包兜底季号 ──────────────────────────────────────
def test_sub_magnet_pack_fallback_season_normalized(fresh_db, monkeypatch):
    """内层文件名无 SxxExx（兜底 season=0）时，必须归一到订阅季号而不是被过滤丢弃。"""
    from services import sub_magnet
    item = {"title": "剧A 第2季 1080p", "magnet": "magnet:?xt=urn:btih:abc",
            "size_bytes": 100,
            "files": [{"name": "第01集.mkv", "size_bytes": 100},
                      {"name": "第02集.mkv", "size_bytes": 200}]}
    monkeypatch.setattr(sub_magnet, "_enabled", lambda: True)
    monkeypatch.setattr(sub_magnet, "_search_items", lambda kw, sn: [item])
    monkeypatch.setattr(sub_magnet, "_show_dir", lambda sub: "剧A")
    monkeypatch.setattr(sub_magnet, "_max_pack_bytes", lambda: 0)
    monkeypatch.setattr(sub_magnet.episodes, "existing_episodes", lambda c, n: set())
    sub = {"id": 1, "name": "剧A", "category": "日番", "season": 2, "quality": "1080p"}
    plan = sub_magnet.plan_for_sub(sub)
    assert plan and plan.get("ok"), plan
    assert plan["covered"] == ["S02E01", "S02E02"], plan["covered"]
    g = plan["magnet"][0]
    assert g["pack"] is True, g
    assert [f["season"] for f in g["files"]] == [2, 2], g["files"]


# ── 5. match._title_match 包含方向 ────────────────────────────────────
def test_title_match_containment_direction():
    from services import match
    # 订阅名被候选标题完整包含 → 满分（原实现方向写反，拿不到这条捷径）
    assert match._title_match("三体 电视剧 全30集 4K 中字", "三体", "") == 1.0
    # 反向不成立：订阅名更长、候选标题只是其子串 → 不得给满分
    assert match._title_match("大陆", "斗罗大陆", "") < 1.0
    # 噪声词订阅名不启用包含捷径
    assert match._title_match("第二季 全集", "第二季", "") < 1.0


# ── 6. episodes.local_strm_existing 分类口径 ──────────────────────────
def test_local_strm_existing_uses_categories_rel(tmp_path, monkeypatch):
    """「华语电影」映射到 电影/华语电影，目录口径须与 substat/strm 一致。"""
    from core import categories, config
    from services import episodes
    rel = categories.rel("华语电影")
    if rel.startswith("EMBY/"):
        rel = rel[5:]
    rel = rel.strip("/")
    assert rel, "华语电影 应映射到 EMBY 下的相对路径"
    d = tmp_path / rel / "剧A (2026)" / "Season 1"
    d.mkdir(parents=True)
    (d / "剧A S01E03 1080p.strm").write_text("")
    monkeypatch.setitem(config.ENV, "STRM_ROOT", str(tmp_path))
    r = episodes.local_strm_existing("华语电影", ["剧A (2026)"])
    assert r == {(1, 3)}, r
