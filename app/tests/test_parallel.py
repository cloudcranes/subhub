"""并发工具 pmap 与 save_manifest 并发改造的单测。"""
import time


def test_pmap_order_preserved():
    from core import parallel

    def fn(x):
        time.sleep((6 - x) * 0.01)  # 故意让前面的慢，验证保序
        return x * 2

    assert parallel.pmap(fn, [1, 2, 3, 4, 5], workers=4) == [2, 4, 6, 8, 10]


def test_pmap_exception_becomes_none():
    from core import parallel

    def fn(x):
        if x == 2:
            raise ValueError("boom")
        return x

    assert parallel.pmap(fn, [1, 2, 3], workers=2) == [1, None, 3]


def test_pmap_serial_and_empty():
    from core import parallel

    assert parallel.pmap(lambda x: x + 1, [1, 2], workers=1) == [2, 3]
    assert parallel.pmap(lambda x: x, []) == []


def test_pmap_concurrency_faster():
    from core import parallel

    def fn(x):
        time.sleep(0.1)
        return x

    t0 = time.time()
    parallel.pmap(fn, list(range(8)), workers=4)
    dt = time.time() - t0
    assert dt < 0.55, dt  # 串行需 ~0.8s；4 并发应显著更快


def test_save_manifest_concurrent(monkeypatch):
    from services import fast123
    from integrations import pan123

    calls = []
    monkeypatch.setattr(pan123, "ensure_folder_path", lambda base, d: 111)
    monkeypatch.setattr(pan123, "ensure_folder", lambda base, name: 111)

    def fake_up(pid, name, size, md5):
        calls.append(name)
        if str(name).startswith("a"):
            return {"Reuse": True, "Info": {"FileId": "9", "Size": size}}
        return {"Reuse": False}

    monkeypatch.setattr(pan123, "upload_request", fake_up)
    files = [
        {"name": "a.mp4", "rel": "a.mp4", "size": 10, "md5": "aa" * 16},
        {"name": "b.mp4", "rel": "b.mp4", "size": 20, "md5": "bb" * 16},
        {"name": "c.mp4", "rel": "sub/c.mp4", "size": 30, "md5": "cc" * 16},
        {"name": "d.mp4", "rel": "d.mp4", "size": 40, "md5": ""},  # 无 md5
    ]
    r = fast123.save_manifest(files, target_path="t")
    assert [x["name"] for x in r["reused"]] == ["a.mp4"]
    nd = r["need_download"]
    assert sorted(x["name"] for x in nd) == ["b.mp4", "c.mp4", "d.mp4"]
    assert any(x["reason"] == "无 md5，无法秒传" for x in nd)
    assert set(calls) == {"a.mp4", "b.mp4", "c.mp4"}  # d 无 md5 不请求
    assert r.get("ok") is True
