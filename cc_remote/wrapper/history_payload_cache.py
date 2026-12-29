"""Event-loop-owned history payloads. Measure once at insertion, never during a sample."""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, MutableMapping
from typing import TypeVar

K = TypeVar("K")
V = TypeVar("V")


class HistoryPayloadCache(MutableMapping[K, V]):
    """Values are immutable snapshots. Eviction must not invalidate a reader's local copy."""

    def __init__(self, entries: int, limit: int, measure: Callable[[V], int]):
        self._items: OrderedDict[K, tuple[V, int]] = OrderedDict()
        self._entries = entries
        self._measure = measure
        self.limit = limit
        self.bytes = 0
        self.hits = 0
        self.misses = 0
        self.evictions = 0
        self.oversized = 0

    def __len__(self):
        return len(self._items)

    def __iter__(self):
        return iter(self._items)

    def __getitem__(self, key: K) -> V:
        return self._items[key][0]

    def __delitem__(self, key: K):
        _, size = self._items.pop(key)
        self.bytes -= size

    def __setitem__(self, key: K, value: V):
        previous = self._items.get(key)
        if previous is not None and previous[0] is value:
            self._items.move_to_end(key)
            return
        size = self._measure(value)
        if previous is not None:
            del self[key]
        if size > self.limit:
            # A single uncacheable page must not flush unrelated hot sessions.
            self.oversized += 1
            return
        self._items[key] = value, size
        self.bytes += size
        self._trim()

    def lookup(self, key: K) -> V | None:
        item = self._items.get(key)
        if item is None:
            self.misses += 1
            return None
        self.hits += 1
        self._items.move_to_end(key)
        return item[0]

    def set_limit(self, limit: int):
        self.limit = limit
        self._trim()

    def _trim(self):
        while len(self._items) > self._entries or self.bytes > self.limit:
            _, (_, size) = self._items.popitem(last=False)
            self.bytes -= size
            self.evictions += 1
