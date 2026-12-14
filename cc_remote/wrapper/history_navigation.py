"""Position index over canonical, source-bound history pages."""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Awaitable, Callable

from cc_remote.media_upload import chat_media_title
from cc_remote.protocol import History, TurnNavigationEntry, TurnNavigationPage
from cc_remote.wrapper.codex_rpc import codex_history_rpc_scope


NAVIGATION_PAGE_TURNS = 48
NAVIGATION_TIMEOUT_SECONDS = 60


class HistoryNavigationUnavailable(Exception):
    pass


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
        self._indexes: OrderedDict[tuple[str, str, str], tuple[TurnNavigationPage, ...]] = OrderedDict()
        self._pending: dict[tuple[str, str, str], asyncio.Task] = {}

    def invalidate(self, sid: str) -> None:
        for key in list(self._indexes):
            if key[0] == sid:
                self._indexes.pop(key)
        for key in list(self._pending):
            if key[0] == sid:
                self._pending.pop(key).cancel()

    async def close(self) -> None:
        tasks = list(self._pending.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._indexes.clear()

    async def read(
        self, sid: str, revision: str, before: str,
        read_page: Callable[[str, int], Awaitable[History]],
    ) -> tuple[TurnNavigationPage, ...]:
        key = (sid, revision, before)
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
        sid, revision, before = key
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
