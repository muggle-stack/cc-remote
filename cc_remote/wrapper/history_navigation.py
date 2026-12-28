"""Position index over canonical, source-bound history pages."""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from contextlib import contextmanager

from cc_remote.media_upload import chat_media_title
from cc_remote.protocol import History, NavigationTurn, TurnNavigationEntry, TurnNavigationPage
from cc_remote.wrapper.codex_rpc import codex_history_rpc_scope
from cc_remote.wrapper.history_store import history_rejections, materialize_history_turns


NAVIGATION_PAGE_TURNS = 48
NAVIGATION_TIMEOUT_SECONDS = 60
ARCHIVE_MAX_BYTES = 48 * 1024 * 1024
ARCHIVE_CHUNK_BYTES = 2 * 1024 * 1024
ARCHIVE_MAX_TURN_BYTES = 8 * 1024 * 1024


class HistoryNavigationUnavailable(Exception):
    pass


async def read_navigation_archive(
    sid: str, revision: str, read_page: Callable[[str | None, int], Awaitable[History]],
    read_full: Callable[[str | None, int], Awaitable[History]] | None = None,
) -> list[NavigationTurn]:
    """Build complete canonical text once, independently of the browser viewport."""
    older = None
    pages = []
    seen = set()
    size = 0
    while True:
        history = await read_page(older, NAVIGATION_PAGE_TURNS)
        if (history.session_id != sid or history.revision != revision
                or history.before != older or history.detail != "summary"
                or not history.authoritative or history.error):
            raise HistoryNavigationUnavailable
        page = []
        recovered = None
        for turn in history.turns:
            # An ordinary bounded summary can be rendered normally by the
            # history pager, but cannot prove an instant complete-text jump.
            clipped = {"prompt_truncated", "answer_truncated"}.intersection(turn.detailReasons)
            row_data = turn.model_dump()
            if clipped:
                if read_full is None:
                    raise HistoryNavigationUnavailable
                if recovered is None:
                    full = await read_full(older, NAVIGATION_PAGE_TURNS)
                    if (full.session_id != sid or full.revision != revision or full.before != older
                            or full.detail != "full" or not full.authoritative or full.error):
                        raise HistoryNavigationUnavailable
                    exact = await asyncio.to_thread(materialize_history_turns, full.events, complete_text=True)
                    recovered = {candidate["id"]: candidate for candidate in exact}
                match = recovered.get(turn.id)
                if match is None:
                    raise HistoryNavigationUnavailable
                if "prompt_truncated" in clipped:
                    row_data["prompt"] = match["prompt"]
                if "answer_truncated" in clipped:
                    row_data["blocks"] = match["blocks"]
                row_data["detailReasons"] = [r for r in turn.detailReasons if r not in clipped]
            row = NavigationTurn.model_validate(row_data)
            size += len(row.model_dump_json().encode("utf-8"))
            if size > ARCHIVE_MAX_BYTES:
                raise HistoryNavigationUnavailable
            page.append(row)
        pages.append(page)
        if not history.has_more:
            break
        older = history.oldest_id
        if not older or older in seen:
            raise HistoryNavigationUnavailable
        seen.add(older)
    return [turn for page in reversed(pages) for turn in page]


def archive_chunks(turns: list[NavigationTurn]) -> list[list[NavigationTurn]]:
    chunks = []
    chunk = []
    chunk_bytes = total = 0
    identities = set()
    for turn in turns:
        size = len(turn.model_dump_json().encode("utf-8"))
        # The largest permissible turn still fits within the existing
        # WebSocket frame budget. Smaller lists are sent incrementally.
        total += size
        if size > ARCHIVE_MAX_TURN_BYTES or total > ARCHIVE_MAX_BYTES or turn.id in identities:
            raise HistoryNavigationUnavailable
        identities.add(turn.id)
        if chunk and (chunk_bytes + size > ARCHIVE_CHUNK_BYTES or len(chunk) >= 512):
            chunks.append(chunk)
            chunk = []
            chunk_bytes = 0
        chunk.append(turn)
        chunk_bytes += size
    if chunk:
        chunks.append(chunk)
    return chunks


def _excerpt(value: str, limit: int) -> str:
    return " ".join(value.lstrip()[:limit].split())


def _entries(page: History) -> list[TurnNavigationEntry]:
    entries = []
    for turn in page.turns:
        prompt = chat_media_title(turn.prompt) or ""
        question = _excerpt(prompt, 180)
        if not question and not (prompt != turn.prompt or turn.files or turn.images or turn.imageRefs):
            continue
        answer = next((
            _excerpt(block["text"], 320)
            for block in reversed(turn.blocks)
            if block.get("kind") == "text"
            and block.get("channel") not in {"thinking", "commentary"}
            and not block.get("background") and block.get("delivery") != "async"
            and isinstance(block.get("text"), str) and block["text"].strip()
        ), "")
        entries.append(TurnNavigationEntry(
            id=turn.id, client_msg_id=turn.clientMsgId,
            question=question or "图片或附件", answer=answer,
        ))
    return entries


class HistoryNavigation:
    """Share in-flight index walks and keep completed indexes small and reusable.

    Pages carry exact seek cursors from the history reader, including pages with
    no human questions. Their links also allow scrolling forward after a jump.
    """

    def __init__(self):
        self._indexes: OrderedDict[tuple[str, str, str, int], tuple[TurnNavigationPage, ...]] = OrderedDict()
        self._pending: dict[tuple[str, str, str, int], asyncio.Task] = {}
        self._archives: dict[tuple[str, str, str | None], asyncio.Task] = {}
        self._archive_acks: dict[tuple, tuple[int, asyncio.Future]] = {}
        self._archive_deliveries: dict[tuple, asyncio.Task] = {}
        self._warm_native: tuple[str, str, asyncio.Task] | None = None
        self._recent_native: OrderedDict[str, None] = OrderedDict()

    def note_native_archive(self, sid: str) -> None:
        self._recent_native[sid] = None
        self._recent_native.move_to_end(sid)
        if len(self._recent_native) > 128:
            self._recent_native.popitem(last=False)

    def warm_native(self, sid: str, revision: str, build) -> None:
        if (sid not in self._recent_native or self._archives
                or (self._warm_native is not None and not self._warm_native[2].done())):
            return

        async def warm():
            try:
                async with asyncio.timeout(NAVIGATION_TIMEOUT_SECONDS), codex_history_rpc_scope():
                    await build()
            except Exception:
                # A speculative miss never changes the next explicit read.
                pass

        self._warm_native = (sid, revision, asyncio.create_task(warm()))

    async def wait_native_warm(self, sid: str, revision: str) -> None:
        pending = self._warm_native
        if pending is None or pending[:2] != (sid, revision) or pending[2].done():
            return
        try:
            await asyncio.shield(pending[2])
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise

    @contextmanager
    def archive_delivery(self, route: tuple):
        current = asyncio.current_task()
        previous = self._archive_deliveries.get(route)
        if previous and previous is not current:
            previous.cancel()
        elif previous is None and len(self._archive_deliveries) >= 4:
            raise HistoryNavigationUnavailable
        self._archive_deliveries[route] = current
        try:
            yield
        finally:
            if self._archive_deliveries.get(route) is current:
                self._archive_deliveries.pop(route)

    @contextmanager
    def expect_archive_ack(self, key: tuple, count: int):
        if key in self._archive_acks:
            raise HistoryNavigationUnavailable
        ack = asyncio.get_running_loop().create_future()
        self._archive_acks[key] = (count, ack)
        try:
            yield ack
        finally:
            self._archive_acks.pop(key)

    def acknowledge_archive(self, key: tuple, count: int) -> None:
        pending = self._archive_acks.get(key)
        if pending and pending[0] == count and not pending[1].done():
            pending[1].set_result(None)

    def invalidate(self, sid: str) -> None:
        if self._warm_native is not None and self._warm_native[0] == sid:
            self._warm_native[2].cancel()
            self._warm_native = None
        for key in list(self._indexes):
            if key[0] == sid:
                self._indexes.pop(key)
        for key in list(self._pending):
            if key[0] == sid:
                self._pending.pop(key).cancel()
        for key in list(self._archives):
            if key[0] == sid:
                self._archives.pop(key).cancel()

    async def close(self) -> None:
        tasks = {*self._pending.values(), *self._archives.values(), *self._archive_deliveries.values()}
        if self._warm_native is not None:
            tasks.add(self._warm_native[2])
            self._warm_native = None
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._indexes.clear()
        self._recent_native.clear()

    async def archive(self, sid: str, revision: str, owner_id: str | None, build):
        key = (sid, revision, owner_id)
        pending = self._archives.get(key)
        if pending is None:
            if len(self._archives) >= 2:
                raise HistoryNavigationUnavailable

            async def run():
                try:
                    async with asyncio.timeout(NAVIGATION_TIMEOUT_SECONDS), codex_history_rpc_scope():
                        return await build()
                finally:
                    if self._archives.get(key) is asyncio.current_task():
                        self._archives.pop(key)

            pending = asyncio.create_task(run())
            self._archives[key] = pending
        try:
            return await asyncio.shield(pending)
        except asyncio.CancelledError:
            if pending.cancelled() and not asyncio.current_task().cancelling():
                raise HistoryNavigationUnavailable from None
            raise

    async def read(
        self, sid: str, revision: str, before: str,
        read_page: Callable[[str, int], Awaitable[History]],
    ) -> tuple[TurnNavigationPage, ...]:
        # A failed transcript check leaves the revision alone, yet an index
        # walked before it, or still walking, may show the rejected branch.
        key = (sid, revision, before, history_rejections())
        cached = self._indexes.get(key)
        if cached is not None:
            self._indexes.move_to_end(key)
            return cached
        pending = self._pending.get(key)
        if pending is None:
            if len(self._pending) >= 4:
                raise HistoryNavigationUnavailable
            pending = asyncio.create_task(self._build(key, read_page))
            self._pending[key] = pending
        try:
            return await asyncio.shield(pending)
        except asyncio.CancelledError:
            if pending.cancelled() and not asyncio.current_task().cancelling():
                raise HistoryNavigationUnavailable from None
            raise

    async def _build(self, key, read_page) -> tuple[TurnNavigationPage, ...]:
        sid, revision, before, _ = key
        pages = []
        seen = set()
        try:
            # Reuse the read-only App Server pipe across the whole position walk.
            async with asyncio.timeout(NAVIGATION_TIMEOUT_SECONDS), codex_history_rpc_scope():
                while before:
                    if before in seen:
                        raise HistoryNavigationUnavailable
                    seen.add(before)
                    page = await read_page(before, NAVIGATION_PAGE_TURNS)
                    if (page.session_id != sid or page.revision != revision
                            or page.before != before or page.detail != "summary"
                            or not page.authoritative or page.error
                            or page.has_more and not page.oldest_id):
                        raise HistoryNavigationUnavailable
                    entries = _entries(page)
                    # Native steering can expose multiple turns per native
                    # record. Split large wire batches while retaining one seek.
                    for start in range(0, max(len(entries), 1), 256):
                        pages.append(TurnNavigationPage(
                            before=before, limit=NAVIGATION_PAGE_TURNS,
                            entries=entries[start:start + 256],
                        ))
                    before = page.oldest_id if page.has_more else None
            result = tuple(pages)
            if sum(len(p.entries) + 1 for p in result) <= 8_192:
                self._indexes[key] = result
                while (len(self._indexes) > 8 or sum(
                    len(p.entries) + 1
                    for index in self._indexes.values() for p in index
                ) > 16_384):
                    self._indexes.popitem(last=False)
            return result
        finally:
            if self._pending.get(key) is asyncio.current_task():
                self._pending.pop(key)
