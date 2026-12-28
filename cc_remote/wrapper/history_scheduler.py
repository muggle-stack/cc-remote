"""Per-wrapper admission for expensive, read-only history work.

Only hold a permit around native reads / projection. Never wait for another
scheduled read, client delivery, navigation ACKs or a session command in it.
"""
from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import dataclass
from threading import BoundedSemaphore
from time import monotonic
from typing import Any, Callable, Coroutine, TypeVar


T = TypeVar("T")

# A single extra worker across engines. Never queue a history read for it.
VERIFY_HELPER = BoundedSemaphore(1)


class HistoryReadBusy(Exception):
    def __init__(self):
        super().__init__("历史读取繁忙，请稍后重试")


class HistoryReadDeferred(HistoryReadBusy):
    """An immediate-only read was not started. No side effects to retry."""


@dataclass(eq=False)
class _Request:
    engine: str
    sid: str
    background: bool
    ready: asyncio.Future
    queued_at: float


class HistoryScheduler:
    """One loop owns all state. Never spend global slots waiting on a busy sid."""

    def __init__(self, *, capacity=4, max_waiting=128, max_background=16):
        self.capacity = capacity
        self.max_waiting = max_waiting
        self.max_background = max_background
        self._queue: list[_Request] = []
        self._active: set[_Request] = set()
        self._workers: set[asyncio.Task] = set()
        self._closed = False
        # Only the head of each bounded producer class listens for capacity.
        # Other producers wait in asyncio.Lock's FIFO, retaining their own
        # preflight result instead of all restarting on every completion.
        self._admission = {False: asyncio.Lock(), True: asyncio.Lock()}
        self._changed = asyncio.Event()
        self._counts = Counter()

    def snapshot(self):
        return {
            **self._counts,
            "active": len(self._active),
            "waiting": len(self._queue),
            "background_waiting": sum(r.background for r in self._queue),
        }

    def can_prefetch(self) -> bool:
        # Speculation can be skipped. Necessary refreshes use the queue.
        return not self._closed and not self._queue and not self._active

    def has_spare_capacity_for_current_read(self) -> bool:
        return (self.capacity > 1 and len(self._active) == 1
                and not self._queue and not self._closed)

    def _eligible(self, request):
        if request.background and any(r.background for r in self._active):
            return False
        return self._eligible_for(request.engine, request.sid)

    def _eligible_for(self, engine, sid):
        same_engine = [r for r in self._active if r.engine == engine]
        limit = 1 if engine == "antigravity" else 2
        return (len(same_engine) < limit
                and not any(r.sid == sid for r in same_engine))

    def _dispatch(self):
        while not self._closed and len(self._active) < self.capacity:
            # FIFO within a class. Age queued refreshes to avoid starvation.
            now = monotonic()
            request = min(
                (r for r in self._queue if not r.ready.cancelled() and self._eligible(r)),
                key=lambda r: r.background and now - r.queued_at < 2,
                default=None,
            )
            if request is None:
                break
            self._queue.remove(request)
            self._active.add(request)
            request.ready.set_result(None)

    def _release(self, request):
        self._active.discard(request)
        self._dispatch()
        self._changed.set()
        self._changed.clear()

    def _full(self, background: bool) -> bool:
        return (len(self._queue) >= self.max_waiting
                or (background and sum(r.background for r in self._queue) >= self.max_background))

    def _blocked(self, request: _Request) -> bool:
        return len(self._active) >= self.capacity or not self._eligible(request)

    async def run(
        self, engine: str, sid: str, read: Callable[[], Coroutine[Any, Any, T]], *,
        background: bool = False, wait: bool = True, wait_for_space: bool = False,
    ) -> T:
        """Only already bounded producers may wait outside a saturated queue."""
        if self._closed:
            raise asyncio.CancelledError
        request = _Request(engine, sid, background,
                           asyncio.get_running_loop().create_future(), monotonic())
        # A queue full of pages for one blocked session must never bar a
        # different session from using an immediately available permit.
        if self._blocked(request):
            if not wait:
                self._counts["deferred"] += 1
                raise HistoryReadDeferred
            if self._full(background):
                if not wait_for_space:
                    self._counts["busy"] += 1
                    raise HistoryReadBusy
                self._counts["backpressure"] += 1
                async with self._admission[background]:
                    while not self._closed and self._blocked(request) and self._full(background):
                        await self._changed.wait()
                    if self._closed:
                        raise asyncio.CancelledError
                # No await between leaving the gate and reserving the slot.
        self._queue.append(request)
        self._dispatch()
        self._counts["peak_waiting"] = max(self._counts["peak_waiting"], len(self._queue))
        try:
            await request.ready
            if self._closed:
                raise asyncio.CancelledError
            started = monotonic()
            wait_ms = round((started - request.queued_at) * 1000)
            self._counts["wait_ms"] += wait_ms
            self._counts["max_wait_ms"] = max(self._counts["max_wait_ms"], wait_ms)
            self._counts[engine + "_reads"] += 1
            # Create in the requester's context, not the previous reader's callback.
            worker = asyncio.create_task(read())
        except BaseException:
            if request in self._queue:
                self._queue.remove(request)
            self._release(request)
            raise

        def finished(task):
            self._workers.discard(task)
            self._counts["read_ms"] += round((monotonic() - started) * 1000)
            if not task.cancelled() and task.exception() is not None:
                self._counts["failed"] += 1
            self._release(request)

        self._workers.add(worker)
        worker.add_done_callback(finished)
        # Cancelling a waiter cannot stop an already running to_thread. Keep
        # the slot charged until the native read actually completes.
        return await asyncio.shield(worker)

    async def to_thread(self, engine, sid, fn, /, *args, **kwargs):
        return await self.run(engine, sid, lambda: asyncio.to_thread(fn, *args, **kwargs))

    async def close(self):
        self._closed = True
        self._changed.set()
        for request in self._queue:
            request.ready.cancel()
        self._queue.clear()
        workers = list(self._workers)
        for worker in workers:
            worker.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
