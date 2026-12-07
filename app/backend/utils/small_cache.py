"""A few recent results kept in memory (least recently used out), shared by the threads of the server."""
from __future__ import annotations

import threading
from collections import OrderedDict
from typing import Any, Hashable, Optional


class SmallCache:
    def __init__(self, size: int = 8):
        self._size = int(size)
        self._items: "OrderedDict[Hashable, Any]" = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: Hashable) -> Optional[Any]:
        with self._lock:
            value = self._items.get(key)
            if value is not None:
                self._items.move_to_end(key)
            return value

    def put(self, key: Hashable, value: Any) -> None:
        with self._lock:
            self._items[key] = value
            self._items.move_to_end(key)
            while len(self._items) > self._size:
                self._items.popitem(last=False)
