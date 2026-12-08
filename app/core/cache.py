"""有界 LRU 字典：给进程内无界缓存加容量上限，避免长跑内存/句柄缓慢增长。

用法：把 `_X = {}` 换成 `_X = LRUDict(容量)`。支持 .get .pop .clear .items .keys
.values __getitem__ __setitem__ __contains__ __len__ __iter__，语义与 dict 基本一致，
读写内部加锁，容量超限时按最久未访问淘汰。
"""
import threading
from collections import OrderedDict


class LRUDict:
    def __init__(self, maxsize=1024):
        self._d = OrderedDict()
        try:
            self._max = max(1, int(maxsize))
        except Exception:
            self._max = 1024
        self._lk = threading.RLock()

    def __getitem__(self, k):
        with self._lk:
            v = self._d[k]
            self._d.move_to_end(k)
            return v

    def __setitem__(self, k, v):
        with self._lk:
            self._d[k] = v
            self._d.move_to_end(k)
            while len(self._d) > self._max:
                self._d.popitem(last=False)

    def __contains__(self, k):
        with self._lk:
            return k in self._d

    def __len__(self):
        with self._lk:
            return len(self._d)

    def __iter__(self):
        with self._lk:
            return iter(list(self._d.keys()))

    def get(self, k, default=None):
        with self._lk:
            if k in self._d:
                self._d.move_to_end(k)
                return self._d[k]
            return default

    def pop(self, k, default=None):
        with self._lk:
            return self._d.pop(k, default)

    def setdefault(self, k, default=None):
        with self._lk:
            if k in self._d:
                self._d.move_to_end(k)
                return self._d[k]
            self._d[k] = default
            while len(self._d) > self._max:
                self._d.popitem(last=False)
            return default

    def clear(self):
        with self._lk:
            self._d.clear()

    def items(self):
        with self._lk:
            return list(self._d.items())

    def keys(self):
        with self._lk:
            return list(self._d.keys())

    def values(self):
        with self._lk:
            return list(self._d.values())
