from core.cache import LRUDict


def test_lru_eviction_and_order():
    d = LRUDict(3)
    for k in "abcd":
        d[k] = k
    assert len(d) == 3
    assert "a" not in d
    assert list(d.keys()) == ["b", "c", "d"]
    _ = d.get("b")                       # 访问后移动到最近
    assert list(d.keys()) == ["c", "d", "b"]
    assert d.get("zz", "def") == "def"
    d.setdefault("c", "x")               # 已存在不覆盖
    assert d["c"] == "c"
