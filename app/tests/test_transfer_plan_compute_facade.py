"""A-32 Phase D：transfer 预演规划层 facade 拆分回归。

验证 services/transfer_plan_compute.py 迁出的 _sub_target_name / _plan_compute
仍以 transfer 为唯一 facade：
- transfer 上的旧名字就是 transfer_plan_compute 里的同一对象；
- 函数体内对模块级名字的访问全部走 transfer，monkeypatch transfer.<name> 仍然生效。
"""


def test_plan_compute_facade_reexports_same_objects():
    from services import transfer, transfer_plan_compute
    assert hasattr(transfer, "_sub_target_name") and hasattr(transfer, "_plan_compute")
    assert transfer._sub_target_name is transfer_plan_compute._sub_target_name
    # _plan_compute 在 transfer 末尾被 _plan_ctx_scoped 包裹（保持旧行为），
    # 其 __wrapped__ 应指向迁出实现。
    wrapped = getattr(transfer._plan_compute, "__wrapped__", None)
    assert wrapped is transfer_plan_compute._plan_compute


def test_plan_compute_routes_through_transfer_facade(monkeypatch):
    from services import transfer
    calls = {"plan_payload": [], "get": []}

    class _Cloud:
        def plan_payload(self, sub, tn, apply, ranking):
            calls["plan_payload"].append(tn)
            return None

    class _Dest:
        def candidates(self, sub):
            return []

    class _Reg:
        def get(self, name):
            calls["get"].append(name)
            return _Cloud()

        def dest(self):
            return _Dest()

    class _Episodes:
        @staticmethod
        def set_plan_context(*a, **k):
            pass

    monkeypatch.setattr(transfer, "_episodes", _Episodes())
    monkeypatch.setattr(transfer, "_quark_primary", lambda: False)
    monkeypatch.setattr(transfer, "_clouds", _Reg())
    monkeypatch.setattr(transfer, "_sub_target_name", lambda sub, fallback="未命名": "FACADE-NAME")
    monkeypatch.setattr(transfer, "_xl_stage_trees", lambda *a, **k: ([], []))
    monkeypatch.setattr(transfer, "_sub_keyword", lambda sub: "kw")
    monkeypatch.setattr(transfer, "_source_advice", lambda kw: ("", {}))
    monkeypatch.setattr(transfer, "_chan_report", lambda *a, **k: {})
    monkeypatch.setattr(transfer, "source_error_result",
                        lambda base: {"ok": False, "facade": True, "msg": base.get("msg")})

    r = transfer._plan_compute({"id": 1, "name": "x", "category": "日番", "season": 0})
    assert r.get("facade") is True
    assert calls["plan_payload"] == ["FACADE-NAME", "FACADE-NAME"]
    assert calls["get"] == ["quark", "aliyun"]
