"""task-66（v2.25.0 A-32 Phase E）subs 运行/停止/批量 handler 层 facade 拆分回归测试。

保证：9 个 handler 已迁到 api.subs_run，但 api.subs 仍是任务池/锁/全局的唯一持有者；
对 subs._precreate_transfer_job / _reserve_slots / _submit_run / _claim_active /
subs.transfer.* 的 monkeypatch 必须继续生效，_ROUTES 引用与顺序不变。
"""
_NAMES = ("_h_sub_run", "_h_sub_plan", "_precreate_transfer_job", "_h_transfer",
          "_h_batch_run", "_h_batch_enable", "_h_batch_delete",
          "_h_sub_stop", "_h_transfer_stop")


class _H:
    def __init__(self):
        self.code = None
        self.obj = None

    def _json(self, code, obj):
        self.code = code
        self.obj = obj


def test_names_identical_and_state_stays_in_facade():
    from api import subs, subs_run
    for n in _NAMES:
        assert getattr(subs, n) is getattr(subs_run, n), n
    for n in ("_RUN_POOL", "_PENDING", "_SLOTS", "_RUN_LK", "_RUN_ACTIVE",
              "_submit_run", "_submit_prepared", "_reserve_slots", "_release_slots",
              "_claim_active", "_untrack_pending", "_is_pending", "db", "log", "transfer"):
        assert not hasattr(subs_run, n), "subs_run 不应有独立 %s" % n


def test_routes_still_point_to_facade_objects():
    from api import subs, subs_run
    routed = [n for n in _NAMES if n != "_precreate_transfer_job"]  # 后者是 helper，无路由
    hits = [r for r in subs._ROUTES if len(r) > 2 and r[2] in [getattr(subs_run, n) for n in routed]]
    assert len(hits) == len(routed), [r[1] for r in hits]
    got = {r[2].__name__ for r in hits}
    assert got == set(routed), got
    # 路由路径/顺序不变：逐条与迁移前的既有断言集合一致
    paths = []
    for r in subs._ROUTES:
        p = r[1]
        for x in (p if isinstance(p, (list, tuple)) else [p]):
            paths.append(x if isinstance(x, str) else x.pattern)
    for p in ("/api/pan/subscriptions/batch/run", "/api/pan/subscriptions/batch/enable",
              "/api/pan/subscriptions/batch/delete", "/api/pan/transfer/stop",
              "/api/pan/transfer/cancel"):
        assert p in paths, p


def test_h_transfer_uses_patched_precreate_and_submit(monkeypatch):
    from api import subs
    seen = {}
    monkeypatch.setattr(subs, "_precreate_transfer_job", lambda name: 42)
    monkeypatch.setattr(subs, "_submit_run",
                        lambda fn, *a, **k: seen.update(a=a, k=k) or True)
    h = _H()
    assert subs._h_transfer(h, "/x", "POST", {}, {"shareCode": "sc1", "apply": True}, None) is True
    assert h.code == 200 and h.obj["job_id"] == 42 and h.obj["job"] == 42
    assert seen["k"].get("job_id") == 42


def test_h_sub_run_uses_patched_pool_functions(monkeypatch):
    from api import subs
    monkeypatch.setattr(subs.db, "get_pan_sub", lambda sid: {"id": sid, "name": "剧A"})
    monkeypatch.setattr(subs, "_claim_active", lambda sid: True)
    monkeypatch.setattr(subs, "_reserve_slots", lambda n: True)
    monkeypatch.setattr(subs.db, "add_job", lambda *a, **k: 77)
    monkeypatch.setattr(subs, "_submit_prepared", lambda fn, sid: True)
    h = _H()
    assert subs._h_sub_run(h, "/x", "POST", {}, {}, type("M", (), {"group": lambda s, i: "3"})()) is True
    assert h.code == 200 and h.obj["job_id"] == 77 and h.obj["started"] is True


def test_h_batch_run_uses_patched_slots(monkeypatch):
    from api import subs
    rows = [{"id": 1, "name": "A", "enabled": 1}, {"id": 2, "name": "B", "enabled": 1}]
    monkeypatch.setattr(subs.db, "list_pan_subs", lambda: [dict(r) for r in rows])
    monkeypatch.setattr(subs, "_claim_active", lambda sid: True)
    monkeypatch.setattr(subs, "_reserve_slots", lambda n: 1)   # 只放行 1 个
    monkeypatch.setattr(subs, "_untrack_pending", lambda sid: None)
    monkeypatch.setattr(subs.db, "add_pan_run_jobs", lambda pairs: [(p[0], 100 + p[0]) for p in pairs])
    monkeypatch.setattr(subs, "_submit_prepared", lambda fn, sid: True)
    h = _H()
    assert subs._h_batch_run(h, "/x", "POST", {}, {}, None) is True
    assert h.obj["started"] == [1] and h.obj["skipped_full"] == [2]


def test_h_sub_stop_uses_patched_request_cancel(monkeypatch):
    from api import subs
    seen = {}
    monkeypatch.setattr(subs.db, "get_pan_sub", lambda sid: {"id": sid, "run_started_at": "T"})
    monkeypatch.setattr(subs, "_is_pending", lambda sid: False)
    monkeypatch.setattr(subs.transfer, "request_cancel", lambda sid: seen.update(sid=sid) or True)
    monkeypatch.setattr(subs.db, "set_pan_sched", lambda *a, **k: None)
    monkeypatch.setattr(subs.db, "add_job", lambda *a, **k: 1)
    h = _H()
    assert subs._h_sub_stop(h, "/x", "POST", {}, {"id": 5}, None) is True
    assert seen["sid"] == 5 and h.obj["running"] is True


def test_h_transfer_stop_d28_cleanup_via_facade(monkeypatch):
    from api import subs
    seen = {}
    monkeypatch.setattr(subs.transfer, "request_cancel_job",
                        lambda jid: seen.update(cancel=jid) or None)
    monkeypatch.setattr(subs.transfer, "clear_cancel_job",
                        lambda jid: seen.update(clear=jid) or None)
    monkeypatch.setattr(subs.db, "get_job", lambda jid: {"id": jid, "status": "done"})
    h = _H()
    assert subs._h_transfer_stop(h, "/x", "POST", {}, {"job_id": 9}, None) is True
    assert seen == {"cancel": 9, "clear": 9}, seen
    assert h.obj["scope"] == "single" and h.obj["id"] == 9


# v2.57.0：订阅统一由 MoviePilot 管理，batch/enable 与 batch/delete 直接 403。
def test_batch_delete_disabled_403():
    from api import subs_run
    h = _H()
    assert subs_run._h_batch_delete(h, "/x", "POST", {}, {"ids": "12"}, None) is True
    assert h.code == 403 and "MoviePilot" in h.obj.get("error", "")


def test_batch_enable_disabled_403():
    from api import subs_run
    h = _H()
    assert subs_run._h_batch_enable(h, "/x", "POST", {}, {"ids": "12"}, None) is True
    assert h.code == 403 and "MoviePilot" in h.obj.get("error", "")


def test_batch_delete_missing_ids_still_403():
    from api import subs_run
    h = _H()
    subs_run._h_batch_delete(h, "/x", "POST", {}, {}, None)
    assert h.code == 403 and "MoviePilot" in h.obj.get("error", "")
