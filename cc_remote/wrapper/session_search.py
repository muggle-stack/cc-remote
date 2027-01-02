"""Requester-scoped, expiring search over public sidebar sessions only."""
from __future__ import annotations

import asyncio
from collections import OrderedDict
import re
from threading import Event
from unicodedata import normalize

from cc_remote.protocol import Error, SearchSessions, SessionSearchHit, SessionSearchResult
from cc_remote.wrapper.antigravity_client import AcpError
from cc_remote.wrapper.history_payload_cache import HistoryPayloadCache
from cc_remote.wrapper.history_scheduler import HistoryReadBusy
from cc_remote.wrapper.resource_profiles import RESOURCE_PROFILES, ResourceBudget
from cc_remote.wrapper.search_sources import Document, read_document


_BATCH_SECONDS = 12
_READ_SECONDS = 6


def _excerpt(value: str, match) -> str:
    if len(value) <= 480:
        return value
    start = min(len(value) - 480, max(0, match.start() - 120)) if match else 0
    return ("…" if start else "") + value[start:start + 480] + ("…" if start + 480 < len(value) else "")


def _match_rows(rows, pattern: re.Pattern, cancelled: Event):
    hits = []
    seen = set()
    for tid, client, prompt, answer in rows:
        if cancelled.is_set():
            return []
        if tid in seen:
            continue
        question_match, answer_match = pattern.search(prompt), pattern.search(answer)
        if not question_match and not answer_match:
            continue
        hits.append(SessionSearchHit(
            turn_id=tid, client_msg_id=client, question=_excerpt(prompt, question_match),
            answer=_excerpt(answer, answer_match)))
        seen.add(tid)
        if len(hits) == 8:
            # Preview capacity is separate from whether the source was readable.
            break
    return hits


def _matches(document: Document, pattern: re.Pattern, cancelled: Event):
    return _match_rows(document.rows(), pattern, cancelled), document.incomplete or cancelled.is_set()


class _SourceTimeout(TimeoutError):
    """A single source exhausted its full budget after the worker started."""


class _SearchCache(HistoryPayloadCache):
    """A full sidebar scan should not displace every entry before its next hit."""

    def __init__(self, limit):
        super().__init__(256, limit, lambda doc: doc.size + 512)
        self.admissions = 0

    def __setitem__(self, key, value):
        new = key not in self._items
        super().__setitem__(key, value)
        if new and key in self._items:
            # Bimodal insertion. Reuse promotes a projection normally. Most
            # first touches compete at the cold end, with occasional hot
            # admission so a change of project can displace old projections.
            self.admissions += 1
            if self.admissions % 16:
                self._items.move_to_end(key, last=False)


def remember_catalog(machine, frame):
    search = getattr(machine, "_session_search", None)
    if search is not None:
        search.remember(frame)


class SessionSearch:
    def __init__(self, machine):
        self.machine = machine
        self.catalogs = OrderedDict()
        self.reads = {}
        self.budget = RESOURCE_PROFILES["performance"]
        self.cache = _SearchCache(self.budget.search_cache_bytes)
        self.expiry = None
        self.gate = asyncio.Lock()
        self.native_searches = set()

    def set_budget(self, budget: ResourceBudget):
        if self.budget.mode == budget.mode:
            return
        self.budget = budget
        self.cache.set_limit(budget.search_cache_bytes)
        self._expire()
        if not self.enabled:
            for _, _, cancelled, task in self.reads.values():
                cancelled.set()
                task.cancel()
            for task in self.native_searches:
                task.cancel()

    def _expire(self):
        if self.expiry:
            self.expiry.cancel()
            self.expiry = None
        if self.cache:
            self.expiry = asyncio.get_running_loop().call_later(self.budget.search_idle_seconds, self.cache.clear)

    @property
    def enabled(self):
        return self.budget.mode != "low_memory"

    async def native(self, read):
        # DSH streams are owned by the Host. Cancel just the child read so
        # a device mode change still produces a paired read_dsh response.
        if not self.enabled:
            return None
        task = asyncio.create_task(read())
        self.native_searches.add(task)
        try:
            return await task
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
            return None
        finally:
            self.native_searches.discard(task)

    def remember(self, frame):
        # Only retain IDs the authenticated requester has actually been shown.
        # Never interpret a browser-provided cwd, profile root or native id.
        if not frame.to:
            return
        key = (frame.owner_id, frame.to, frame.engine, frame.space)
        self.catalogs[key] = {
            row.session_id: row.tag == "archived" for row in frame.sessions
            if (row.engine or "claude") == frame.engine and row.space == frame.space
            and not row.session_id.startswith(("btw-", "tmp-"))
        }
        self.catalogs.move_to_end(key)
        while len(self.catalogs) > 32:
            self.catalogs.popitem(last=False)

    def invalidate(self, sid):
        for key in list(self.cache):
            if key[-1] == sid:
                del self.cache[key]

    def _listed(self, cmd, sid):
        key = (cmd.owner_id, cmd.client_id, cmd.engine, cmd.space)
        archived = self.catalogs.get(key, {}).get(sid)
        return archived is not None and (not archived or cmd.include_archived)

    def _allowed(self, cmd, sid):
        if not self._listed(cmd, sid):
            return False
        if sid in self.machine._private_btw_sessions:
            return False
        if cmd.engine == "codex" and self.machine._private_codex_btw_threads:
            profile, native = self.machine._codex_target(sid)
            if (profile.id, native) in self.machine._private_codex_btw_threads:
                return False
        ctx = self.machine.sessions.get(sid)
        if ctx and (ctx.engine != cmd.engine or ctx.space != cmd.space or ctx.btw):
            return False
        if cmd.engine == "antigravity":
            account = self.machine._antigravity.account(sid)
            if sid in account.deleted_sessions or account.owner.opted_out():
                return False
        return True

    async def _reply(self, cmd, status, **kwargs):
        await self.machine.transport.send(SessionSearchResult(
            request_id=cmd.request_id, engine=cmd.engine, space=cmd.space, status=status,
            to=cmd.client_id, owner_id=cmd.owner_id, route_id=cmd.route_id, **kwargs))

    async def submit(self, cmd: SearchSessions):
        if not cmd.client_id or not cmd.route_id:
            return
        key = (cmd.owner_id, cmd.client_id)
        query = normalize("NFC", cmd.query.strip())
        old = self.reads.get(key)
        if old and (query or old[:2] == (cmd.route_id, cmd.request_id)):
            self.reads.pop(key)
            old[2].set()
            old[3].cancel()
        if not query:
            return
        if not self.enabled:
            # The mode broadcast can race this request. Use a scoped rejection
            # understood by existing relays, reserving unsupported for upgrades.
            await self.machine.transport.send(Error(
                code="search_disabled", message="设备处于节省内存模式，仅可搜索会话信息。",
                request_id=cmd.request_id, to=cmd.client_id, owner_id=cmd.owner_id, route_id=cmd.route_id))
            return
        if len(self.reads) >= 4:
            await self._reply(cmd, "busy")
            return
        cancelled = Event()
        task = asyncio.create_task(self._run(cmd, re.compile(re.escape(query), re.I), cancelled))
        self.reads[key] = (cmd.route_id, cmd.request_id, cancelled, task)

        def done(completed):
            if self.reads.get(key, (None,))[-1] is completed:
                self.reads.pop(key)
            if not completed.cancelled():
                completed.exception()  # requester may have disconnected during delivery

        task.add_done_callback(done)

    async def _read(self, engine, sid, cached, cancelled, pattern, home, *, preview=None):
        loop = asyncio.get_running_loop()
        reading = False

        def started():
            nonlocal reading
            if not cancelled.is_set() and not budget.expired():
                # Queueing for the scheduler or thread pool must not consume
                # the file's budget. The outer batch deadline stays in force.
                budget.reschedule(loop.time() + _READ_SECONDS)
                reading = True

        def read():
            if cancelled.is_set():
                raise InterruptedError
            loop.call_soon_threadsafe(started)
            options = {"service_home": home} if home is not None else {}
            if preview:
                options["preview"] = preview
            doc = read_document(self.machine, engine, sid, cached, cancelled, **options)
            hits, partial = _matches(doc, pattern, cancelled)
            if not cancelled.is_set():
                doc = doc.for_cache()
            return doc, hits, partial

        try:
            async with asyncio.timeout(_READ_SECONDS) as budget:
                return await self.machine._history_scheduler.run(
                    engine, sid, lambda: asyncio.to_thread(read), background=True)
        except TimeoutError:
            if reading and budget.expired():
                raise _SourceTimeout from None
            raise

    async def _codex_read(self, cmd, sid, key, cancelled, pattern, send_preview):
        # Only the event loop can authorize or send a preview. The disk
        # worker continues in its existing transaction without waiting for IO.
        loop = asyncio.get_running_loop()
        first = loop.create_future()

        def preview(rows, unchanged):
            hits = _match_rows(rows, pattern, cancelled)
            if not hits:
                return False
            if not cancelled.is_set() and unchanged():
                loop.call_soon_threadsafe(first.set_result, hits)
            return True

        async def scan():
            async with self.gate:
                if not self._allowed(cmd, sid):
                    raise PermissionError
                return await self._read("codex", sid, self.cache.lookup(key), cancelled, pattern, None,
                                        preview=preview)

        worker = asyncio.create_task(scan())
        try:
            await asyncio.wait((first, worker), return_when=asyncio.FIRST_COMPLETED)
            if first.done() and not worker.done() and not cancelled.is_set() and self._allowed(cmd, sid):
                await send_preview(sid, first.result())
            return await worker
        except (Exception, asyncio.CancelledError):
            if not worker.done():
                worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
            raise

    async def _run(self, cmd, pattern, cancelled):
        scanned = incomplete = 0
        provisional = None
        sessions = dict.fromkeys(cmd.session_ids)
        stale = False
        controller = self.machine._gemini_controller if cmd.engine == "antigravity" else None

        async def send_preview(sid, hits):
            nonlocal provisional
            provisional = (sid, hits)
            await self._reply(cmd, "match", session_id=sid, hits=hits)

        async def withdraw_preview():
            nonlocal provisional
            if provisional is not None:
                await self._reply(cmd, "match", session_id=provisional[0], hits=[])
                provisional = None

        def allowed(sid):
            nonlocal stale
            if self._allowed(cmd, sid):
                return True
            stale |= not self._listed(cmd, sid)
            return False

        async def read_source(sid, key, home):
            async with self.gate:
                if not allowed(sid):
                    raise PermissionError
                cached = self.cache.lookup(key)
                return await self._read(cmd.engine, sid, cached, cancelled, pattern, home)

        try:
            async with asyncio.timeout(_BATCH_SECONDS):
                # Resume from the first session whose read or delivery did not finish.
                for scanned, sid in enumerate(sessions):
                    try:
                        if not allowed(sid):
                            incomplete += 1
                            continue
                        home = await controller.search_home(sid) if controller else None
                        if controller and (not allowed(sid) or home is None):
                            self.invalidate(sid)
                            incomplete += 1
                            continue
                        key = (cmd.engine, cmd.space, sid)
                        # One background session at a time across tabs. Relinquish
                        # admission between sessions and before sending any hits.
                        if cmd.engine == "codex":
                            doc, hits, partial = await self._codex_read(cmd, sid, key, cancelled, pattern, send_preview)
                        else:
                            doc, hits, partial = await read_source(sid, key, home)
                        current_home = await controller.search_home(sid) if controller else None
                        if not allowed(sid) or current_home != home:
                            self.invalidate(sid)
                            await withdraw_preview()
                            incomplete += 1
                            continue
                        if not doc.incomplete:
                            self.cache[key] = doc
                            self._expire()
                    except (HistoryReadBusy, TimeoutError, AcpError):
                        raise
                    except Exception:
                        # Bad/missing native sources are not proof of absence.
                        # Do not log terms, excerpts, local paths or parser errors.
                        await withdraw_preview()
                        stale |= not self._listed(cmd, sid)
                        incomplete += 1
                        continue
                    if (hits or provisional) and provisional != (sid, hits):
                        await self._reply(cmd, "match", session_id=sid, hits=hits)
                    provisional = None
                    # A deadline during delivery will retry this session.
                    incomplete += int(partial)
                scanned = len(sessions)
        except AcpError as exc:
            # Unlike an explicit denial (no HOME), a broken connection or an
            # older worker says nothing about this or any subsequent session.
            await self._reply(cmd, "unsupported" if exc.code == "search_upgrade" else "busy",
                              scanned=scanned, incomplete=incomplete, catalog_stale=stale)
            return
        except (TimeoutError, HistoryReadBusy) as exc:
            cancelled.set()
            # The timeout context has converted its own cancellation here.
            # Explicit cancellation of an obsolete request never takes this path.
            await withdraw_preview()
            # Keep the cursor on interrupted reads, including batch expiry.
            # The scheduler retains its permit until the disk worker exits.
            if isinstance(exc, _SourceTimeout):
                scanned += 1
                incomplete += 1
        await self._reply(cmd, "complete" if scanned == len(sessions) else "busy",
                          scanned=scanned, incomplete=incomplete, catalog_stale=stale)

    async def close(self):
        pending = list(self.reads.values())
        native = list(self.native_searches)
        for task in native:
            task.cancel()
        for _, _, cancelled, task in pending:
            cancelled.set()
            task.cancel()
        await asyncio.gather(*native, *(item[-1] for item in pending), return_exceptions=True)
        if self.expiry:
            self.expiry.cancel()
        self.cache.clear()
        self.catalogs.clear()
