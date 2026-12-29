"""Per-device admission for expensive, read-only history work.

Only hold a permit around native reads / projection. Never wait for another
scheduled read, client delivery, navigation ACKs or a session command in it.
"""
from __future__ import annotations

import asyncio
from collections import Counter
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from threading import BoundedSemaphore
from time import monotonic
from typing import Any, Callable, Coroutine, TypeVar


T = TypeVar("T")
_shared_reader: ContextVar[HistoryScheduler | None] = ContextVar("shared_history_reader", default=None)


async def history_rpc(call, /, *args, **kwargs):
    """Only a cancellable RPC, never the surrounding projection or disk work."""
    scheduler = _shared_reader.get()
    if scheduler is None:
        return await call(*args, **kwargs)
    if scheduler._closed:
        raise asyncio.CancelledError
    task = asyncio.current_task()
    scheduler._rpcs.add(task)
    try:
        return await call(*args, **kwargs)
    finally:
        scheduler._rpcs.discard(task)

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
    slot: int | None = None
    shared_wait: bool = False


class HistoryScheduler:
    """One loop owns all state. Never spend global slots waiting on a busy sid."""

    def __init__(self, *, capacity=4, max_waiting=128, max_background=16, shared_owner: Path | str | None = None):
        self._slots = None
        if shared_owner is not None:
            from cc_remote.wrapper.history_slots import HistorySlots

            self._slots = HistorySlots(shared_owner, capacity)
        self._retry: asyncio.TimerHandle | None = None
        self.capacity = capacity
        self.max_waiting = max_waiting
        self.max_background = max_background
        self._queue: list[_Request] = []
        self._active: set[_Request] = set()
        self._workers: set[asyncio.Task] = set()
        self._rpcs: set[asyncio.Task] = set()
        self._closed = False
        # Only the head of each bounded producer class listens for capacity.
        # Other producers wait in asyncio.Lock's FIFO, retaining their own
        # preflight result instead of all restarting on every completion.
        self._admission = {False: asyncio.Lock(), True: asyncio.Lock()}
        self._heads: dict[bool, _Request] = {}
        self._changed = asyncio.Event()
        self._counts = Counter()

    def snapshot(self):
        return {
            **self._counts,
            "active": len(self._active),
            "shared_permits": self._slots is not None,
            "waiting": len(self._queue),
            "background_waiting": sum(r.background for r in self._queue),
        }

    def can_prefetch(self) -> bool:
        # Speculation can be skipped. Necessary refreshes use the queue.
        return (not self._closed and not self._queue and not self._heads and not self._active
                and (self._slots is None or self._slots.peer_idle()))

    def has_spare_capacity_for_current_read(self) -> bool:
        return (self.capacity > 1 and len(self._active) == 1
                and not self._queue and not self._heads and not self._closed
                and (self._slots is None or self._slots.peer_idle()))

    def _eligible(self, request):
        if request.background and any(r.background for r in self._active):
            return False
        return self._eligible_for(request.engine, request.sid)

    def _eligible_for(self, engine, sid):
        same_engine = [r for r in self._active if r.engine == engine]
        limit = 1 if engine == "antigravity" else 2
        return (len(same_engine) < limit
                and not any(r.sid == sid for r in same_engine))

    def _admit(self, request, waiting=None):
        if len(self._active) >= self.capacity or not self._eligible(request):
            return False
        if self._slots is not None:
            request.slot = self._slots.take(request.background, waiting)
            if request.slot is None:
                if not request.shared_wait:
                    self._counts["shared_contention"] += 1
                    request.shared_wait = True
                return False
        self._active.add(request)
        request.ready.set_result(None)
        return True

    def _retry_shared(self):
        # flock has no readiness notification. One timer for this process,
        # only while waiting on the other process, never for speculative reads.
        if self._retry is None:
            self._retry = asyncio.get_running_loop().call_later(.02, self._wake)

    def _wake(self):
        self._retry = None
        self._dispatch()

    def _dispatch(self):
        if self._closed:
            return
        waiting = set()
        # FIFO within a class. Age queued refreshes to avoid starvation.
        now = monotonic()
        blocked = set()
        # Only one bounded producer per class may contend from outside the
        # queue. Include these heads in the same pass that renews reservations.
        candidates = [*self._queue, *self._heads.values()]
        for request in sorted(candidates, key=lambda r: r.background and now - r.queued_at < 2):
            if len(self._active) >= self.capacity:
                break
            if request.ready.done() or request.background in blocked or not self._eligible(request):
                continue
            if self._admit(request, waiting):
                if self._heads.get(request.background) is not request:
                    self._queue.remove(request)
            else:
                # A remote background reader must not block local foreground work.
                blocked.add(request.background)
                self._retry_shared()
        if self._slots is not None:
            self._slots.withdraw(waiting)
        # Cancelling a queued read can make room without admitting a worker.
        if any(head.ready.done() or not self._full(bg) for bg, head in self._heads.items()):
            self._changed.set()
            self._changed.clear()

    def _release(self, request):
        if request.slot is not None:
            self._slots.release(request.slot, request.background)
        self._active.discard(request)
        if self._closed and self._slots is not None and not self._active:
            self._slots.close()
        self._dispatch()

    def _full(self, background: bool) -> bool:
        return (len(self._queue) >= self.max_waiting
                or (background and sum(r.background for r in self._queue) >= self.max_background))

    async def _wait_for_space(self, request):
        background = request.background
        async with self._admission[background]:
            if self._closed:
                raise asyncio.CancelledError
            if not self._full(background):
                return
            self._heads[background] = request
            try:
                self._dispatch()
                while not self._closed and not request.ready.done() and self._full(background):
                    await self._changed.wait()
                if self._closed:
                    raise asyncio.CancelledError
            finally:
                del self._heads[background]

    async def _shared_read(self, read):
        if self._closed:
            raise asyncio.CancelledError
        token = _shared_reader.set(self)
        try:
            return await read()
        finally:
            _shared_reader.reset(token)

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
        if self._slots is not None and (self._queue or self._heads):
            self._dispatch()
        if not self._admit(request):
            if not wait:
                self._counts["deferred"] += 1
                raise HistoryReadDeferred
            if self._full(background):
                if not wait_for_space:
                    self._counts["busy"] += 1
                    raise HistoryReadBusy
                self._counts["backpressure"] += 1
                try:
                    await self._wait_for_space(request)
                except BaseException:
                    # A head may be cancelled after dispatch but before it
                    # resumes. Return any grant and drop stale reservations.
                    self._release(request)
                    raise
            # No await between leaving the gate and reserving the slot.
            if not request.ready.done():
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
            worker = asyncio.create_task(read() if self._slots is None else self._shared_read(read))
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
        if self._retry is not None:
            self._retry.cancel()
            self._retry = None
        self._changed.set()
        for request in self._queue:
            request.ready.cancel()
        self._queue.clear()
        workers = list(self._workers)
        if self._slots is None:
            for worker in workers:
                worker.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
            return

        self._slots.withdraw(set())
        if not self._active:
            self._slots.close()
        # Close precedes provider shutdown. Interrupt suspended RPCs now,
        # including those inside mixed reads, but never give back a permit
        # while a native thread still owns it. A later RPC sees _closed.
        for task in self._rpcs:
            task.cancel()
        await asyncio.shield(asyncio.gather(*workers, return_exceptions=True))
