"""Exercise the actual disk readers and disposable, connection-bound requests."""
import asyncio
from contextlib import closing
import json
import sqlite3
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from pydantic import ValidationError

from cc_remote import protocol as p
from cc_remote.antigravity_service import GeminiController
from cc_remote.config import WrapperConfig
from cc_remote.relay.pairing import RelayHub
from cc_remote.wrapper.antigravity_client import AcpError
from cc_remote.wrapper.machine import WrapperMachine
from cc_remote.wrapper.resource_profiles import RESOURCE_PROFILES
from cc_remote.wrapper import rollout_io, search_sources, session_search
from tests.test_antigravity_acp import (
    _DELETE_NATIVE_ID, _KEEP_NATIVE_ID, add_saved_conversation, delete_command, write_native_history,
)
from tests.test_antigravity_acp import managed_gemini, wire  # noqa: F401
from tests.test_claude_history_regressions import SID, _Transcript
from tests.test_claude_profiles import _profiles, _StubTransport, _write_transcript, NATIVE_ID
from tests.test_codex_detail_pages import _long_rollout
from tests.test_history_navigation_archive import _write_native_history
from tests.test_multisession import _mk_ctx, _mk_machine
from tests.test_relay_forward import ScriptedWs


def _command(query="needle", engine="claude", **overrides):
    fields = dict(engine=engine, space="code", request_id="req", query=query, session_ids=[NATIVE_ID],
                  client_id="tab", owner_id="owner", route_id="socket")
    return p.SearchSessions(**{**fields, **overrides})


def _list(machine, cmd, archived=False):
    rows = [p.SessionInfo(engine=cmd.engine, space=cmd.space, session_id=sid, tag="archived" if archived else None)
            for sid in cmd.session_ids]
    machine._session_search.remember(p.SessionList(
        engine=cmd.engine, space=cmd.space, sessions=rows, owner_id=cmd.owner_id, to=cmd.client_id))


async def _run(machine, tr, cmd, *, status="complete"):
    tr.sent.clear()
    await machine._dispatch_incoming_command(p.deserialize(p.serialize(cmd)))
    await asyncio.gather(*(read[-1] for read in machine._session_search.reads.values()))
    assert tr.sent[-1].status == status
    assert all((msg.request_id, msg.to, msg.owner_id, msg.route_id) ==
               (cmd.request_id, cmd.client_id, cmd.owner_id, cmd.route_id) for msg in tr.sent)
    assert all(not p.is_client_message(msg) for msg in tr.sent)
    return [hit for msg in tr.sent for hit in msg.hits]


@pytest.mark.asyncio
async def test_real_catalog_keeps_duplicate_claude_ids_in_their_own_accounts(tmp_path, monkeypatch):
    personal, company = tmp_path / "personal", tmp_path / "company"
    for home in (personal, company):
        _write_transcript(home, home.name + " needle")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(personal))
    cfg = WrapperConfig()
    cfg.state_dir = tmp_path / "state"
    cfg.claude_work_root = tmp_path / "work/claude"
    cfg.codex_work_root = tmp_path / "work/codex"
    cfg.claude_profiles_json = _profiles(personal, company)
    tr = _StubTransport()
    machine = WrapperMachine(cfg, tr)
    catalog = await machine._handle_list_sessions(p.ListSessions(
        engine="claude", space="code", client_id="tab", owner_id="owner"))
    assert len(catalog.sessions) == 2
    for row in catalog.sessions:
        cmd = _command(session_ids=[row.session_id])
        hits = await _run(machine, tr, cmd)
        assert [hit.question for hit in hits] == [row.claude_profile_id + " needle"]
        assert not await _run(machine, tr, cmd.model_copy(update={"space": "work"}))
    assert not machine.sessions
    await machine._session_search.close()


@pytest.mark.asyncio
async def test_search_claude_public_text_cache_and_source_change(monkeypatch, tmp_path):
    machine, tr = _mk_machine()
    _write_transcript(tmp_path, "昨天的 Café Needle 测试")
    source = tmp_path / "projects" / "-repo" / f"{NATIVE_ID}.jsonl"
    monkeypatch.setattr(machine, "_claude_transcript_path", lambda *a: str(source))
    cmd = _command()
    _list(machine, cmd)
    hits = await _run(machine, tr, cmd)
    assert len(hits) == 1 and "Café Needle" in hits[0].question and hits[0].answer == "world"
    assert tr.sent[-1].scanned == 1 and tr.sent[-1].incomplete == 0
    assert await _run(machine, tr, _command("cafe\u0301")) == hits
    _write_transcript(tmp_path, "new content")
    assert await _run(machine, tr, cmd) == []
    assert (await _run(machine, tr, _command("WORLD")))[0].question == "new content"
    assert machine._session_search.cache.bytes > 0
    machine._invalidate_history_pages(NATIVE_ID)
    assert not machine._session_search.cache
    await machine._session_search.close()


@pytest.mark.asyncio
async def test_device_search_budget_cancels_reads_discards_cache_and_keeps_catalog(monkeypatch):
    machine, tr = _mk_machine()
    search = machine._session_search
    cmd = _command()
    _list(machine, cmd)
    started, exited = Event(), Event()

    def read(machine, engine, sid, cached, stop):
        started.set()
        if stop.wait(3):
            exited.set()
        return search_sources.Document((), (("a", None, "needle", ""),), False, 10)

    monkeypatch.setattr(session_search, "read_document", read)
    for i in range(3):
        search.cache[("claude", "code", str(i))] = search_sources.Document((), (), False, 3 << 20)
    assert 6 << 20 < search.cache.bytes < 12 << 20
    machine._apply_resource_budget(RESOURCE_PROFILES["balanced"])
    assert 0 < search.cache.bytes <= search.cache.limit == 6 << 20
    assert search.expiry.when() <= asyncio.get_running_loop().time() + 45
    await search.submit(cmd)
    assert await asyncio.to_thread(started.wait, 2)
    machine._apply_resource_budget(RESOURCE_PROFILES["low_memory"])
    assert await asyncio.to_thread(exited.wait, 2)
    assert search.cache.limit == search.cache.bytes == 0 and search.expiry is None
    assert not tr.sent
    monkeypatch.setattr(session_search, "read_document", lambda *a, **kw: pytest.fail("body read"))
    for engine in ("claude", "codex", "antigravity"):
        tr.sent.clear()
        await search.submit(_command(engine=engine))
        [refusal] = tr.sent
        reply = p.deserialize(p.serialize(refusal))
        assert isinstance(reply, p.Error) and reply.code == "search_disabled"
        assert (reply.request_id, reply.to, reply.owner_id, reply.route_id) == ("req", "tab", "owner", "socket")
        assert not search.reads
    machine._apply_resource_budget(RESOURCE_PROFILES["performance"])
    assert search.cache.limit == 12 << 20
    monkeypatch.setattr(session_search, "read_document", lambda *a: search_sources.Document(
        (), (("a", None, "needle", ""),), False, 10))
    assert len(await _run(machine, tr, cmd)) == 1
    await search.close()


def test_repeating_a_scan_beyond_capacity_preserves_hot_search_documents():
    cache = session_search._SearchCache(16 * 1024)
    doc = search_sources.Document((), (), False, 512)
    for key in range(20):
        cache[key] = doc
    for key in range(20):
        cache[key] = cache.lookup(key) or doc
    assert cache.hits >= 12 and cache.bytes == cache.limit
    before = list(cache)
    cache["huge"] = search_sources.Document((), (), False, cache.limit)
    assert list(cache) == before and cache.oversized == 1
    # A new project can take over even during a continuous scan.
    for key in range(20, 420):
        cache[key] = doc
    assert not set(before).intersection(cache)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["timeout", "second_timeout", "rewrite"])
async def test_claude_deadline_resumes_from_last_whole_page_once(tmp_path, monkeypatch, change):
    machine, tr = _mk_machine()
    chat = _Transcript(tmp_path / f"{SID}.jsonl")
    for i in range(62):
        chat.user("needle" if i == 1 else f"message {i}")
        chat.say(f"reply {i}")
    path = chat.save()
    monkeypatch.setattr(machine, "_claude_transcript_path", lambda *args: path)
    original = search_sources.stream._window_page
    pages = []

    def page(native, source, window, before, **options):
        pages.append(before)
        if before and (len(pages) == 2 or change == "second_timeout"):
            options["check"].__self__.end = 0
            options["check"]()
        return original(native, source, window, before, **options)

    monkeypatch.setattr(search_sources.stream, "_window_page", page)
    read = session_search.read_document

    def change_before_resume(*args, **kw):
        result = read(*args, **kw)
        if change == "rewrite" and result.resume:
            chat.path.write_bytes(b"{}\n")
        return result

    monkeypatch.setattr(session_search, "read_document", change_before_resume)
    cmd = _command(session_ids=[SID])
    _list(machine, cmd)
    hits = await _run(machine, tr, cmd)
    if change == "timeout":
        assert [h.answer for h in hits] == ["reply 1"]
        assert tr.sent[-1].incomplete == 0
        assert len(next(iter(machine._session_search.cache.values())).rows()) == 62
    else:
        assert not hits and tr.sent[-1].incomplete == 1 and not machine._session_search.cache
    assert pages[0] is None and pages[1] and len(pages) == (2 if change == "rewrite" else 3)
    if len(pages) == 3:
        assert pages[1] == pages[2]
    await machine._session_search.close()


def test_oversize_claude_projection_requires_an_existing_unchanged_index(tmp_path, monkeypatch):
    from cc_remote.wrapper.history_store import HistoryIndexStore

    machine, _ = _mk_machine()
    machine._history_index = HistoryIndexStore(tmp_path / "index")
    chat = _Transcript(tmp_path / f"{SID}.jsonl")
    chat.user("needle")
    chat.say("saved")
    path = chat.save()
    monkeypatch.setattr(machine, "_claude_transcript_path", lambda *args: path)

    def read():
        return search_sources.read_document(machine, "claude", SID, None, Event())

    try:
        monkeypatch.setattr(search_sources, "_CLAUDE_SCAN_LIMIT", 1)
        with pytest.raises(ValueError, match="search budget"):
            read()
        monkeypatch.setattr(search_sources, "_CLAUDE_SCAN_LIMIT", 128 << 20)
        expected = read()
        monkeypatch.setattr(search_sources, "_CLAUDE_SCAN_LIMIT", 1)
        assert read() == expected
        chat.path.write_bytes(chat.path.read_bytes().replace(b"needle", b"edited"))
        with pytest.raises(ValueError, match="search budget"):
            read()
    finally:
        machine._history_index.close()


def _cold_claude(tmp_path, monkeypatch, mode):
    machine, tr = _mk_machine()
    machine._apply_resource_budget(RESOURCE_PROFILES[mode])
    chat = _Transcript(tmp_path / f"{SID}.jsonl")
    chat.user("first needle")
    chat.say("answer")
    chat.user("last needle")
    chat.say("latest")
    path = chat.save()
    monkeypatch.setattr(machine, "_claude_transcript_path", lambda *_: path)
    monkeypatch.setattr(search_sources, "_CLAUDE_SCAN_LIMIT", 1)
    monkeypatch.setattr(search_sources, "_CLAUDE_INDEX_SLICE", 1)
    cmd = _command(session_ids=[SID])
    _list(machine, cmd)
    return machine, tr, cmd, chat


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["balanced", "performance"])
async def test_large_claude_first_query_builds_and_reuses_offsets_without_open(tmp_path, monkeypatch, mode):
    machine, tr, cmd, chat = _cold_claude(tmp_path, monkeypatch, mode)
    search = machine._session_search
    assert (search._warm_timer is None) == (mode == "balanced")
    steps = []
    advance = session_search.advance_claude_index

    def step(*args):
        item = advance(*args)
        steps.append(item.offset)
        return item

    monkeypatch.setattr(session_search, "advance_claude_index", step)
    try:
        hits = await _run(machine, tr, cmd)
        assert [hit.question for hit in hits] == ["last needle", "first needle"]
        assert tr.sent[-1].incomplete == 0 and not machine.sessions
        assert len(steps) == 4 and sorted(set(steps)) == steps and steps[-1] == chat.path.stat().st_size
        search.cache.clear()
        assert await _run(machine, tr, cmd) == hits and len(steps) == 4
        chat.user("another needle")
        chat.say("new answer")
        chat.save()
        assert len(await _run(machine, tr, cmd)) == 3 and len(steps) == 6
    finally:
        await search.close()


@pytest.mark.asyncio
async def test_large_claude_search_refreshes_verified_ctime_without_rebuilding(tmp_path, monkeypatch):
    from cc_remote.wrapper import history_store

    machine, tr, cmd, chat = _cold_claude(tmp_path, monkeypatch, "performance")
    search = machine._session_search
    try:
        hits = await _run(machine, tr, cmd)
        assert len(hits) == 2
        before = chat.path.stat()
        chat.path.chmod(0o400)
        after = chat.path.stat()
        assert after.st_ctime_ns != before.st_ctime_ns
        assert (after.st_size, after.st_mtime_ns) == (before.st_size, before.st_mtime_ns)

        checks = []
        verify = history_store.prefix_digest

        def trace(source, size, **kwargs):
            checks.append(size)
            return verify(source, size, **kwargs)

        monkeypatch.setattr(history_store, "prefix_digest", trace)
        monkeypatch.setattr(history_store, "index_line", lambda *_: pytest.fail("rebuilt unchanged records"))
        assert await _run(machine, tr, cmd) == hits
        assert tr.sent[-1].incomplete == 0 and checks == [after.st_size]

        # A fresh reader has neither the search results nor a cached prefix digest.
        search.cache.clear()
        store = machine._history_index
        store.close()
        machine._history_index = history_store.HistoryIndexStore(store.path.parent)
        monkeypatch.setattr(session_search, "advance_claude_index", lambda *_: pytest.fail("stale index"))
        assert await _run(machine, tr, cmd) == hits
        assert tr.sent[-1].incomplete == 0 and checks == [after.st_size]
    finally:
        await search.close()
        machine._history_index.close()


@pytest.mark.asyncio
async def test_large_claude_resumes_after_batch_expiry_with_no_partial_hits(tmp_path, monkeypatch):
    machine, tr, cmd, chat = _cold_claude(tmp_path, monkeypatch, "balanced")
    search = machine._session_search
    advance = search._index_step
    steps = []

    async def pause(*args):
        if len(steps) == 2:
            steps.append(None)
            await asyncio.Event().wait()
        result = await advance(*args)
        steps.append(result.offset)
        return result

    monkeypatch.setattr(search, "_index_step", pause)
    monkeypatch.setattr(session_search, "_BATCH_SECONDS", 0.6)
    assert not await _run(machine, tr, cmd, status="busy")
    assert (tr.sent[-1].session_id, tr.sent[-1].scanned, tr.sent[-1].incomplete) == (SID, 0, 0)
    assert not search.cache
    with pytest.raises(search_sources.ClaudeIndexNeeded):
        search_sources.read_document(machine, "claude", SID, None, Event())
    monkeypatch.setattr(session_search, "_BATCH_SECONDS", 12)
    assert len(await _run(machine, tr, cmd)) == 2
    assert len(steps) == 5 and steps[1] < steps[3] < steps[4] == chat.path.stat().st_size
    await search.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["rewrite", "hide", "disable"])
async def test_large_claude_rechecks_access_and_snapshot_between_steps(tmp_path, monkeypatch, change):
    machine, tr, cmd, chat = _cold_claude(tmp_path, monkeypatch, "performance")
    search = machine._session_search
    advance = search._index_step
    after_step = asyncio.Event()

    async def changed(*args):
        progress = await advance(*args)
        if change == "hide":
            _list(machine, cmd, archived=True)
        elif change == "rewrite":
            chat.path.write_bytes(chat.path.read_bytes().replace(b"needle", b"erased"))
        else:
            machine._apply_resource_budget(RESOURCE_PROFILES["low_memory"])
        after_step.set()
        return progress

    monkeypatch.setattr(search, "_index_step", changed)
    if change == "disable":
        await search.submit(cmd)
        await asyncio.wait_for(after_step.wait(), 2)
        await search.close()
        assert not tr.sent
    else:
        assert not await _run(machine, tr, cmd)
        assert tr.sent[-1].incomplete == 1 and tr.sent[-1].catalog_stale == (change == "hide")
        assert not search.cache and after_step.is_set()
        await search.close()


@pytest.mark.asyncio
async def test_high_performance_warms_only_visible_idle_main_offsets(tmp_path, monkeypatch):
    machine, tr, cmd, _ = _cold_claude(tmp_path, monkeypatch, "low_memory")
    search = machine._session_search
    advance = search._index_step
    steps = []
    ready = asyncio.Event()

    async def observe(sid, *args, **kwargs):
        assert kwargs["idle"]
        item = await advance(sid, *args, **kwargs)
        steps.append(sid)
        if item and item.complete:
            ready.set()
        return item

    monkeypatch.setattr(search, "_index_step", observe)
    monkeypatch.setattr(session_search, "_IDLE_DELAY", .01)
    assert search._warm_timer is None
    machine._apply_resource_budget(RESOURCE_PROFILES["balanced"])
    assert search._warm_timer is None
    machine._private_btw_sessions["private"] = {}
    _list(machine, _command(session_ids=["private", "tmp-x", "btw-x", SID]))
    _list(machine, _command(client_id="other-tab", session_ids=["archive"]), archived=True)
    machine.sessions["busy"] = _mk_ctx("busy")
    machine.sessions["busy"].state = "running"
    machine._apply_resource_budget(RESOURCE_PROFILES["performance"])
    await asyncio.sleep(.05)
    assert not steps
    machine.sessions.clear()
    await asyncio.wait_for(ready.wait(), 3)
    assert steps == [SID] * 4 and not search.cache and not tr.sent
    monkeypatch.setattr(session_search, "advance_claude_index", lambda *_: pytest.fail("already warm"))
    assert len(await _run(machine, tr, cmd)) == 2
    await search.close()
    assert search._warming is None and search._warm_timer is None


@pytest.mark.asyncio
async def test_idle_claude_skips_fresh_indexes_without_spending_the_four_builds(tmp_path, monkeypatch):
    machine, tr, _, chat = _cold_claude(tmp_path, monkeypatch, "performance")
    search = machine._session_search
    ids = [str(uuid4()) for _ in range(9)]
    for sid in ids:
        (tmp_path / f"{sid}.jsonl").write_bytes(chat.path.read_bytes())
    monkeypatch.setattr(machine, "_claude_transcript_path", lambda _, sid: str(tmp_path / f"{sid}.jsonl"))
    monkeypatch.setattr(search_sources, "_CLAUDE_INDEX_SLICE", 1 << 20)
    _list(machine, _command(session_ids=ids))

    def ready():
        found = []
        for sid in ids:
            try:
                search_sources.read_document(machine, "claude", sid, None, Event())
            except search_sources.ClaudeIndexNeeded:
                continue
            found.append(sid)
        return found

    try:
        for count in (4, 8, 9):
            await search._warm_claude()
            assert ready() == ids[:count]
        assert not tr.sent and not search.cache
    finally:
        await search.close()


@pytest.mark.asyncio
async def test_disabling_background_build_yields_partial_index_to_normal_history(tmp_path, monkeypatch):
    from cc_remote.wrapper.history_store import HistoryIndexStore
    from cc_remote.wrapper.stream import transcript_compact_history_page

    machine, tr, _, chat = _cold_claude(tmp_path, monkeypatch, "balanced")
    search = machine._session_search
    entered, stopped = Event(), Event()
    advance = session_search.advance_claude_index

    def step(machine, sid, cancelled, previous):
        if previous:
            assert not previous.complete
            entered.set()
            if cancelled.wait(3):
                stopped.set()
        return advance(machine, sid, cancelled, previous)

    def page(store, before=None):
        return transcript_compact_history_page(
            SID, path=str(chat.path), limit=1, before=before, lazy_images=True,
            include_uncompacted=True, index_store=store, snapshot_size=chat.path.stat().st_size)

    clean = HistoryIndexStore(tmp_path / "control")
    monkeypatch.setattr(session_search, "advance_claude_index", step)
    monkeypatch.setattr(session_search, "_IDLE_DELAY", .01)
    try:
        machine._apply_resource_budget(RESOURCE_PROFILES["performance"])
        assert await asyncio.to_thread(entered.wait, 3)
        machine._apply_resource_budget(RESOURCE_PROFILES["low_memory"])
        assert await asyncio.to_thread(stopped.wait, 2)
        await search.close()
        assert not tr.sent and not search.cache and machine._history_scheduler.snapshot()["active"] == 0
        first = page(clean)
        assert first and first.has_more and first == page(machine._history_index)
        older = page(clean, first.oldest_cursor)
        assert older and older == page(machine._history_index, first.oldest_cursor)
    finally:
        await search.close()
        clean.close()


def test_claude_search_reuses_one_branch_and_joins_projected_parts(tmp_path, monkeypatch):
    from cc_remote.wrapper import claude_index

    machine, _ = _mk_machine()
    chat = _Transcript(tmp_path / f"{SID}.jsonl")
    # Small windows exercise the long-history limits without giant fixtures.
    monkeypatch.setattr(claude_index, "_MAX_WINDOW_ROWS", 12)
    for i in range(83):
        chat.user(f"question {i}")
        chat.say(f"settled {i}")
    chat.user("large")
    for i in range(14):
        chat.tool("Read", {"file_path": str(i)}, result="tool-private")
    chat.say("visible ending")
    path = chat.save()
    windows = []
    pages = []
    original = search_sources.stream._window_page

    def check_page(*args, **kwargs):
        windows.append(args[2])
        page = original(*args, **kwargs)
        pages.append(page.detail_part)
        return page

    monkeypatch.setattr(search_sources.stream, "_window_page", check_page)
    monkeypatch.setattr(machine, "_claude_transcript_path", lambda *args: path)
    doc = search_sources.read_document(machine, "claude", SID, None, Event())
    assert len(pages) > 12 and max(pages) >= 2
    assert all(window is windows[0] for window in windows)
    assert len(doc.turns) == 84 and not doc.incomplete
    assert doc.turns[0][2:] == ("large", "visible ending")
    assert doc.turns[-1][2:] == ("question 0", "settled 0")
    assert "tool-private" not in str(doc.turns)


def test_claude_search_keeps_verified_pages_when_an_older_turn_exceeds_limits(tmp_path, monkeypatch):
    machine, _ = _mk_machine()
    chat = _Transcript(tmp_path / f"{SID}.jsonl")
    for i in range(52):
        chat.user(f"question {i}")
        chat.say(f"answer {i}")
    path = chat.save()
    original = search_sources.stream._window_page

    def fail_older(native, source, window, before, **opts):
        if before:
            raise search_sources.stream.IndexLimit("single turn too large")
        return original(native, source, window, before, **opts)

    monkeypatch.setattr(search_sources.stream, "_window_page", fail_older)
    monkeypatch.setattr(machine, "_claude_transcript_path", lambda *args: path)
    doc = search_sources.read_document(machine, "claude", SID, None, Event())
    assert doc.incomplete and len(doc.turns) == 48
    assert doc.turns[0][2:] == ("question 51", "answer 51")
    with pytest.raises(ValueError, match="search budget"):
        search_sources._claude(machine, path, SID, (128 << 20) + 1, search_sources._Projection(Event()), active=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("partial_reply", [False, True])
async def test_search_claude_only_hides_the_active_head_turn(tmp_path, monkeypatch, partial_reply):
    machine, tr = _mk_machine()
    ctx = machine.sessions[NATIVE_ID] = _mk_ctx(NATIVE_ID, NATIVE_ID)
    ctx.state, ctx.claude_write_active = "running", True
    source = tmp_path / f"{NATIVE_ID}.jsonl"
    monkeypatch.setattr(machine, "_claude_transcript_path", lambda *a: str(source))
    # The newest page holds 48 turns. Its predecessor also ends at a page
    # boundary, but the turn there is complete even while Claude is writing.
    parent = None
    with source.open("w") as stream:
        for i in range(49):
            question = {0: "old needle", 47: "recent needle", 48: "pending needle"}.get(i, "other")
            messages = [{"role": "user", "content": question}]
            if i < 48 or partial_reply:
                messages.append({"role": "assistant", "model": "claude-test",
                                 "stop_reason": "end_turn" if i < 48 else None,
                                 "content": [{"type": "text", "text": "settled" if i < 48 else "provisional"}]})
            for msg in messages:
                uid = str(uuid4())
                print(json.dumps({"type": msg["role"], "message": msg, "uuid": uid,
                                  "parentUuid": parent, "sessionId": NATIVE_ID}), file=stream)
                parent = uid
    cmd = _command()
    _list(machine, cmd)
    settled = ["recent needle", "old needle"]
    assert [hit.question for hit in await _run(machine, tr, cmd)] == settled
    assert tr.sent[-1].incomplete == 0 and machine._session_search.cache
    assert not await _run(machine, tr, _command("provisional"))

    # SDK ResultMessage is not written to JSONL. Both transitions must
    # invalidate the cached interpretation without a file change.
    ctx.state, ctx.claude_write_active = "idle", False
    hits = await _run(machine, tr, cmd)
    assert [hit.question for hit in hits] == ["pending needle", *settled]
    assert hits[0].answer == ("provisional" if partial_reply else "")
    ctx.state, ctx.claude_write_active = "draining", True
    assert [hit.question for hit in await _run(machine, tr, cmd)] == settled
    await machine._session_search.close()


@pytest.mark.asyncio
async def test_search_is_scoped_before_disk_io(monkeypatch):
    machine, tr = _mk_machine()
    calls = []

    def record(*args):
        calls.append(args[2])
        raise ValueError("unavailable")

    monkeypatch.setattr(session_search, "read_document", record)
    cmd = _command()
    _list(machine, cmd)
    for override in ({"owner_id": "other"}, {"client_id": "other"}, {"space": "work"},
                     {"engine": "codex"}, {"session_ids": ["other"]}):
        assert not await _run(machine, tr, _command(**override))
        assert tr.sent[0].incomplete == 1 and tr.sent[0].catalog_stale
    machine._private_btw_sessions[NATIVE_ID] = {}
    assert not await _run(machine, tr, cmd)
    machine._private_btw_sessions.clear()
    _list(machine, cmd, archived=True)
    assert not await _run(machine, tr, cmd)
    assert calls == []
    assert not await _run(machine, tr, _command(include_archived=True))
    assert calls == [NATIVE_ID] and tr.sent[-1].incomplete == 1
    await machine._session_search.close()


@pytest.mark.asyncio
async def test_search_codex_projection_steer_hidden_tools_and_stale_cut(tmp_path, monkeypatch):
    machine, tr = _mk_machine()
    rollout = tmp_path / "sessions/rollout.jsonl"
    rollout.parent.mkdir()
    rollout.write_bytes(b"{}\n")
    projection = tmp_path / "source.jsonl"
    projection.write_bytes(rollout.read_bytes())
    _write_native_history(projection, [
        {"type": "userMessage", "id": "one", "content": [{"type": "text", "text": "first"}]},
        {"type": "agentMessage", "id": "comment", "phase": "commentary", "text": "secret"},
        {"type": "functionCallOutput", "id": "output", "text": "secret"},
        {"type": "userMessage", "id": "two", "clientId": "steer", "content": [{"type": "text", "text": "第二问"}]},
        {"type": "agentMessage", "id": "reply", "phase": "final_answer", "text": "答" * 800 + "needle"},
    ])
    monkeypatch.setattr(machine, "_codex_target", lambda sid: (SimpleNamespace(home=tmp_path, id="test"), "native"))
    monkeypatch.setattr(machine, "_codex_rollout_for_wire", lambda sid: str(rollout))
    cmd = _command(engine="codex", session_ids=["codex-native"])
    _list(machine, cmd)
    hits = await _run(machine, tr, cmd)
    assert len(hits) == 1 and hits[0].turn_id == "two" and hits[0].client_msg_id == "steer"
    assert hits[0].question == "第二问" and hits[0].answer.endswith("needle") and len(hits[0].answer) < 512
    assert not await _run(machine, tr, cmd.model_copy(update={"query": "secret"}))
    machine._private_codex_btw_threads[("test", "native")] = None
    assert not await _run(machine, tr, cmd)
    assert tr.sent[-1].incomplete == 1
    machine._private_codex_btw_threads.clear()
    rollout.write_bytes(b"{}\n{}\n")
    assert not await _run(machine, tr, cmd)
    await machine._session_search.close()


@pytest.mark.asyncio
async def test_immediate_equal_size_codex_rewrite_invalidates_cached_messages(tmp_path, monkeypatch):
    from tests.test_codex_detail_pages import _event, _user, _write

    machine, tr = _mk_machine()
    path = tmp_path / "sessions/test.jsonl"
    path.parent.mkdir()
    monkeypatch.setattr(machine, "_codex_target", lambda sid: (SimpleNamespace(home=tmp_path), "native"))
    monkeypatch.setattr(machine, "_codex_rollout_for_wire", lambda sid: str(path))
    cmd = _command(engine="codex", session_ids=["codex-native"])
    _list(machine, cmd)
    rows = _user("one", "user-1", "needle") + [_event({"type": "task_complete", "turn_id": "one"})]
    _write(path, rows)
    replacement = path.read_bytes().replace(b"needle", b"edited")
    try:
        assert (await _run(machine, tr, cmd))[0].question == "needle"
        path.write_bytes(replacement)
        edited = cmd.model_copy(update={"query": "edited", "request_id": "second"})
        assert (await _run(machine, tr, edited))[0].question == "edited"
        assert not await _run(machine, tr, cmd.model_copy(update={"request_id": "third"}))
    finally:
        await machine._session_search.close()


@pytest.mark.parametrize("change", ["metadata", "indexed", "rollback", "wrong-thread", "malformed", "partial"])
def test_codex_snapshot_catches_only_safe_changes(tmp_path, monkeypatch, change):
    machine, _ = _mk_machine()
    path = tmp_path / "sessions/test.jsonl"
    path.parent.mkdir()
    path.write_bytes(b"{}\n")
    _write_native_history(path, [
        {"id": "user-a", "type": "userMessage", "content": [{"type": "text", "text": "hello"}]},
        {"id": "answer-b", "type": "agentMessage", "text": "saved", "phase": "final_answer"},
    ])
    db = tmp_path / "thread_history_1.sqlite"
    (path.parent / db.name).rename(db)
    monkeypatch.setattr(machine, "_codex_target", lambda sid: (SimpleNamespace(home=tmp_path), "native"))
    monkeypatch.setattr(machine, "_codex_rollout_for_wire", lambda sid: str(path))
    original = search_sources._official_codex
    calls = []

    def concurrent(*args):
        ok = original(*args)
        calls.append(args[4].end)
        if len(calls) == 1:
            with path.open("ab") as f:
                f.write(b'{"type":"world_state","payload":{"full":true,"state":{}}}\n')
                f.write(b'{"type":"token_usage_record","payload":{"thread_id":"native"}}\n')
                f.write(b'{"type":"event_msg","payload":{"type":"token_count","info":{}}}\n')
                if change == "rollback":
                    f.write(b'{"type":"event_msg","payload":{"type":"thread_rolled_back"}}\n')
                elif change == "wrong-thread":
                    f.write(b'{"type":"token_usage_record","payload":{"thread_id":"other"}}\n')
                elif change == "malformed":
                    f.write(b'{"type":"world_state","payload":null}\n')
                elif change == "partial":
                    f.write(b'{"type":"token_usage_record"')
                elif change == "indexed":
                    f.write(b'{"type":"event_msg","payload":{"type":"task_complete"}}\n')
            if change == "indexed":
                with closing(sqlite3.connect(db)) as conn, conn:
                    conn.execute("UPDATE thread_history_projection_state SET next_rollout_byte_offset=?",
                                 (path.stat().st_size,))
                    conn.execute("UPDATE thread_items SET item_json=replace(item_json,'saved','caught up')")
        return ok

    monkeypatch.setattr(search_sources, "_official_codex", concurrent)

    def read(cached=None):
        return search_sources.read_document(machine, "codex", "codex-native", cached, Event())

    if change in {"rollback", "wrong-thread", "malformed", "partial"}:
        with pytest.raises(ValueError, match="changed transcript"):
            read()
        assert len(calls) == 1
        return
    doc = read()
    assert not doc.incomplete and doc.prefix.size == path.stat().st_size
    assert doc.turns[0][-1] == ("caught up" if change == "indexed" else "saved")
    with path.open("ab") as f:
        f.write(b'{"type":"token_usage_record","payload":{"thread_id":"native"}}\n')
    new = read(doc)
    assert new.turns == doc.turns and new.prefix.size > doc.prefix.size
    assert len(calls) == (2 if change == "indexed" else 1)
    assert len(set(calls)) == 1


@pytest.mark.parametrize("change", ["finish", "partial", "rollback", "replace", "cancel"])
def test_codex_rechecks_an_unfinished_write_during_index_retry(tmp_path, monkeypatch, change):
    path = tmp_path / "test.jsonl"
    path.write_bytes(b"{}\n")
    _write_native_history(path, [
        {"id": "one", "type": "userMessage", "content": [{"type": "text", "text": "hello"}]},
        {"id": "two", "type": "agentMessage", "text": "saved", "phase": "final_answer"},
    ])
    original = search_sources._official_codex
    reads = []
    waits = []
    cancelled = Event()

    def concurrent(*args):
        ok = original(*args)
        reads.append(ok)
        with path.open("ab") as stream:
            stream.write(b'{"type":"event_msg","payload":{"type":"task_complete"}}\n'
                         if len(reads) == 1 else b'{"type":"event_msg","payload":{"type":"')
        return ok

    def settle(timeout):
        waits.append(timeout)
        assert 0 < timeout <= .05
        assert reads == [True, False]
        if change == "cancel":
            cancelled.set()
        elif change != "partial":
            if change == "replace":
                replacement = tmp_path / "replacement"
                replacement.write_bytes(path.read_bytes())
                replacement.replace(path)
            with path.open("ab") as stream:
                stream.write(b'thread_rolled_back"}}\n' if change == "rollback" else b'token_count"}}\n')
        return cancelled.is_set()

    monkeypatch.setattr(search_sources, "_official_codex", concurrent)
    monkeypatch.setattr(cancelled, "wait", settle)

    def read():
        return search_sources._codex_document(SimpleNamespace(home=tmp_path), path, "codex-native",
                                               "native", search_sources._stamp(path), None,
                                               search_sources._Projection(cancelled))

    if change == "finish":
        doc = read()
        assert doc.incomplete and doc.prefix is None and doc.turns[0][-1] == "saved"
    else:
        with pytest.raises(InterruptedError if change == "cancel" else ValueError):
            read()
    assert reads == [True, False]
    assert len(waits) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["append", "rewrite", "rollback"])
async def test_only_completed_native_snapshot_survives_append_never_rewrite(tmp_path, monkeypatch, change):
    machine, tr = _mk_machine()
    path = tmp_path / "sessions/test.jsonl"
    path.parent.mkdir()
    path.write_bytes(b"{}\n")
    source = tmp_path / "source.jsonl"
    source.write_bytes(path.read_bytes())
    _write_native_history(source, [
        {"id": "user-a", "type": "userMessage", "content": [{"type": "text", "text": "needle"}]},
        {"id": "answer-b", "type": "agentMessage", "text": "saved", "phase": "final_answer"},
    ])
    monkeypatch.setattr(machine, "_codex_target", lambda sid: (SimpleNamespace(home=tmp_path), "native"))
    monkeypatch.setattr(machine, "_codex_rollout_for_wire", lambda sid: str(path))
    original = search_sources._official_codex

    def changing(*args):
        ok = original(*args)
        tail = (b'{"type":"event_msg","payload":{"type":"thread_rolled_back","num_turns":1}}\n'
                if change == "rollback" else b'{"type":"event_msg","payload":{"type":"task_started"}}\n')
        path.write_bytes((b"[]\n" if change == "rewrite" else path.read_bytes()) + tail)
        return ok

    monkeypatch.setattr(search_sources, "_official_codex", changing)
    cmd = _command(engine="codex", session_ids=["codex-native"])
    _list(machine, cmd)
    hits = await _run(machine, tr, cmd)
    assert [hit.answer for hit in hits] == (["saved"] if change == "append" else [])
    assert tr.sent[-1].incomplete == 1 and not machine._session_search.cache
    await machine._session_search.close()


@pytest.mark.asyncio
async def test_unindexed_codex_only_seeks_and_translates_bounded_tail(tmp_path, monkeypatch):
    machine, tr = _mk_machine()
    path = tmp_path / "sessions/fallback.jsonl"
    path.parent.mkdir()
    _long_rollout(path, newer=True)
    with path.open("r+b") as f:
        content = f.read()
        f.seek(32 * 1024**2)
        f.write(b"\n" + content)
    monkeypatch.setattr(machine, "_codex_target", lambda sid: (SimpleNamespace(home=tmp_path), "native"))
    monkeypatch.setattr(machine, "_codex_rollout_for_wire", lambda sid: str(path))
    cmd = _command("long question", engine="codex", session_ids=["codex-native"])
    _list(machine, cmd)
    original = search_sources._history_boundary_records
    reads = []

    def record(*args, **kwargs):
        reads.append(kwargs["max_scan_bytes"])
        return original(*args, **kwargs)

    monkeypatch.setattr(search_sources, "_history_boundary_records", record)
    hits = await _run(machine, tr, cmd)
    assert [hit.turn_id for hit in hits] == ["user-long"]
    assert tr.sent[-1].incomplete == 1 and reads == [8 * 1024**2]
    # Nothing recognizable within the tail. Do not chase the older marker.
    with path.open("r+b") as f:
        f.truncate(path.stat().st_size + 12 * 1024**2)
    assert not await _run(machine, tr, cmd)
    assert tr.sent[-1].incomplete == 1 and reads == [8 * 1024**2] * 3
    await machine._session_search.close()


@pytest.mark.asyncio
async def test_compressed_codex_read_limits_decode_and_uses_uncompressed_cursor(tmp_path, monkeypatch):
    machine, tr = _mk_machine()
    source = tmp_path / "source.jsonl"
    source.write_bytes(b"{}\n" * 500)
    _write_native_history(source, [
        {"id": "user-a", "type": "userMessage", "content": [{"type": "text", "text": "needle"}]},
        {"id": "answer-b", "type": "agentMessage", "text": "response", "phase": "final_answer"},
    ])
    compressed = tmp_path / "sessions/test.jsonl.zst"
    compressed.parent.mkdir()
    compressed.write_bytes(rollout_io.zstd.compress(source.read_bytes()))
    with pytest.raises(OSError, match="read limit"):
        rollout_io.bounded_rollout_size(compressed, decode_limit=128)
    monkeypatch.setattr(machine, "_codex_target", lambda sid: (SimpleNamespace(home=tmp_path), "native"))
    monkeypatch.setattr(machine, "_codex_rollout_for_wire", lambda sid: str(compressed))
    cmd = _command(engine="codex", session_ids=["codex-native"])
    _list(machine, cmd)
    hits = await _run(machine, tr, cmd)
    assert hits and hits[0].question == "needle"
    await machine._session_search.close()


@pytest.mark.asyncio
async def test_large_cold_codex_search_uses_aligned_projection_without_expanding_rollout(tmp_path, monkeypatch):
    machine, tr = _mk_machine()
    raw = b'{"type":"session_meta","payload":{"id":"native"}}\n' + b" " * (9 * 1024**2)
    source = tmp_path / "source.jsonl"
    source.write_bytes(raw)
    _write_native_history(source, [
        {"id": "user-a", "type": "userMessage", "content": [{"type": "text", "text": "needle"}]},
        {"id": "answer-b", "type": "agentMessage", "text": "saved", "phase": "final_answer"},
    ])
    compressed = tmp_path / "sessions/test.jsonl.zst"
    compressed.parent.mkdir()
    frame = rollout_io.zstd.compress(raw, options={rollout_io.zstd.CompressionParameter.checksum_flag: 1})
    compressed.write_bytes(frame)
    monkeypatch.setattr(machine, "_codex_target", lambda sid: (SimpleNamespace(home=tmp_path), "native"))
    monkeypatch.setattr(machine, "_codex_rollout_for_wire", lambda sid: str(compressed))
    cmd = _command(engine="codex", session_ids=["codex-native"])
    _list(machine, cmd)
    decode = search_sources.bounded_rollout_size
    monkeypatch.setattr(search_sources, "bounded_rollout_size", lambda *a, **kw: pytest.fail("unexpected decode"))
    hits = await _run(machine, tr, cmd)
    assert [hit.answer for hit in hits] == ["saved"] and not tr.sent[-1].incomplete
    monkeypatch.setattr(search_sources, "bounded_rollout_size", decode)
    # Do not use the first frame's length to approve a stale SQLite cursor.
    for changed in (frame[:-1], frame + rollout_io.zstd.compress(b"{}\n"),
                    rollout_io.zstd.compress(raw + b"\n")):
        compressed.write_bytes(changed)
        assert not await _run(machine, tr, cmd)
        assert tr.sent[-1].incomplete == 1
    await machine._session_search.close()


@pytest.mark.parametrize("raw", [b"x", b"abc" * 128, bytes(range(256)) * 1024])
def test_zstd_search_length_needs_a_single_known_frame(tmp_path, raw):
    path = tmp_path / "sample.jsonl.zst"
    path.write_bytes(rollout_io.zstd.compress(raw))
    assert rollout_io.single_frame_rollout_size(path, check=lambda: None) == len(raw)
    path.write_bytes(rollout_io.zstd.compress(raw, options={rollout_io.zstd.CompressionParameter.content_size_flag: 0}))
    assert rollout_io.single_frame_rollout_size(path, check=lambda: None) is None


@pytest.mark.parametrize("change", ["stable", "revoke", "rollback", "cancel", "append", "batch_timeout"])
@pytest.mark.asyncio
async def test_large_codex_preview_is_verified_then_replaced_or_withdrawn(tmp_path, monkeypatch, change):
    machine, tr = _mk_machine()
    path = tmp_path / "source.jsonl"
    path.write_bytes(b"{}\n")
    rollout = tmp_path / "sessions/source.jsonl"
    rollout.parent.mkdir()
    rollout.write_bytes(path.read_bytes())
    _write_native_history(path, [
        {"id": "old", "type": "userMessage", "content": [{"type": "text", "text": "old needle"}]},
        {"id": "old-final", "type": "agentMessage", "phase": "final_answer", "text": "older"},
    ])
    with closing(sqlite3.connect(tmp_path / "thread_history_1.sqlite")) as db, db:
        db.execute("INSERT INTO thread_turns VALUES ('native','new',1,'completed',111,119,8,'new','final')")
        for i, item in enumerate((
            {"id": "new", "type": "userMessage", "content": [{"type": "text", "text": "new needle"}]},
            {"id": "final", "type": "agentMessage", "phase": "final_answer", "text": "newer"},
        )):
            db.execute("INSERT INTO thread_items VALUES ('native','new',?,?,?,?)",
                       (item["id"], i + 2, item["type"], json.dumps(item)))
    monkeypatch.setattr(search_sources, "_EARLY_HIT_MIN_BYTES", 1)
    monkeypatch.setattr(machine, "_codex_target", lambda sid: (SimpleNamespace(home=tmp_path), "native"))
    monkeypatch.setattr(machine, "_codex_rollout_for_wire", lambda sid: str(rollout))
    cmd = _command(engine="codex", session_ids=["codex-native"])
    _list(machine, cmd)
    release, arrived = Event(), asyncio.Event()
    translate, send = search_sources._plain_codex_segment, tr.send

    def pause(items, out):
        if items[0]["id"] == "old":
            assert release.wait(3)
        return translate(items, out)

    async def receive(msg):
        await send(msg)
        if msg.status == "match":
            arrived.set()

    monkeypatch.setattr(search_sources, "_plain_codex_segment", pause)
    monkeypatch.setattr(tr, "send", receive)
    search = machine._session_search
    if change == "batch_timeout":
        monkeypatch.setattr(session_search, "_BATCH_SECONDS", 0.5)
    await search.submit(cmd)
    task = next(iter(search.reads.values()))[-1]
    try:
        await asyncio.wait_for(arrived.wait(), 2)
        assert [h.answer for h in tr.sent[0].hits] == ["newer"]
        assert not search.cache and not task.done()
        if change == "revoke":
            search.catalogs.clear()
        elif change in ("append", "rollback"):
            with rollout.open("ab") as file:
                kind = "thread_rolled_back" if change == "rollback" else "token_count"
                file.write(json.dumps({"type": "event_msg", "payload": {"type": kind}}).encode() + b"\n")
        elif change == "cancel":
            await search.submit(cmd.model_copy(update={"query": "", "session_ids": []}))
        elif change == "batch_timeout":
            await asyncio.wait_for(task, 2)
    finally:
        release.set()
    await asyncio.gather(task, return_exceptions=True)
    if change == "cancel":
        assert len(tr.sent) == 1 and not search.cache
    elif change == "batch_timeout":
        assert [frame.status for frame in tr.sent] == ["match", "match", "busy"]
        assert tr.sent[1].session_id == cmd.session_ids[0] and not tr.sent[1].hits
        assert tr.sent[2].scanned == tr.sent[2].incomplete == 0 and not search.cache
    else:
        assert [frame.status for frame in tr.sent] == ["match", "match", "complete"]
        if change in ("stable", "append"):
            final = tr.sent[1].hits
            assert [h.answer for h in final] == ["newer", "older"]
            assert await _run(machine, tr, cmd) == final
            assert len(tr.sent) == 2
            assert [h.answer for h in await _run(machine, tr, _command(
                "older", engine="codex", session_ids=cmd.session_ids))] == ["older"]
        else:
            assert tr.sent[1].hits == [] and tr.sent[-1].incomplete == 1
            assert tr.sent[-1].catalog_stale == (change == "revoke")
            assert not search.cache
    await search.close()


@pytest.mark.asyncio
async def test_preview_cap_is_not_a_source_failure_and_compact_cache_rechecks_source(tmp_path, monkeypatch):
    machine, tr = _mk_machine()
    path = tmp_path / "source.jsonl"
    path.write_bytes(b"{}\n")
    rollout = tmp_path / "sessions/source.jsonl"
    rollout.parent.mkdir()
    rollout.write_bytes(path.read_bytes())
    items = []
    for i in range(12):
        items.extend([
            {"id": f"user-{i}", "clientId": f"c-{i}", "type": "userMessage",
             "content": [{"type": "text", "text": f"needle {i} Cafe\u0301"}]},
            {"id": f"noise-{i}", "type": "agentMessage", "phase": "commentary", "text": "hidden"},
            {"id": f"final-{i}", "type": "agentMessage", "phase": "final_answer", "text": "答" * 7000},
        ])
    _write_native_history(path, items)
    monkeypatch.setattr(machine, "_codex_target", lambda sid: (SimpleNamespace(home=tmp_path), "native"))
    monkeypatch.setattr(machine, "_codex_rollout_for_wire", lambda sid: str(rollout))
    cmd = _command(engine="codex", session_ids=["codex-native"])
    _list(machine, cmd)
    hits = await _run(machine, tr, cmd)
    assert [hit.client_msg_id for hit in hits] == [f"c-{i}" for i in range(11, 3, -1)]
    assert tr.sent[-1].incomplete == 0
    cached = next(iter(machine._session_search.cache.values()))
    assert cached.packed and cached.size < 128 * 1024 and len(cached.rows()) == 12
    assert await _run(machine, tr, cmd.model_copy(update={"query": "café"})) == hits
    assert not await _run(machine, tr, cmd.model_copy(update={"query": "hidden"}))
    rollout.write_bytes(b"{}\n{}\n")
    assert not await _run(machine, tr, cmd)
    await machine._session_search.close()


@pytest.mark.parametrize("special", [
    {"phase": "final_answer"}, {"phase": "thinking"}, {"phase": "commentary"},
    {"phase": "final_answer", "delivery": "async"}, {}, {"phase": "final_answer", "id": "reply"},
])
def test_codex_search_matches_the_history_translator(special, tmp_path, monkeypatch):
    source = tmp_path / "source.jsonl"
    source.write_bytes(b"{}\n")
    _write_native_history(source, [
        {"id": "user", "type": "userMessage", "content": [{"type": "text", "text": "prompt"}]},
        {"id": "prior", "type": "agentMessage", "text": "earlier", **special},
        {"id": "reply", "type": "agentMessage", "phase": "final_answer", "text": "answer"},
    ])

    def project():
        out = search_sources._Projection(Event())
        assert search_sources._official_codex(tmp_path / "thread_history_1.sqlite", "codex-native",
                                             "native", source.stat().st_size, out, None, None)
        return out.turns

    actual = project()
    monkeypatch.setattr(search_sources, "_plain_codex_segment", lambda *_: False)
    assert actual == project()


@pytest.mark.asyncio
@pytest.mark.parametrize("removed", [False, True])
async def test_recheck_visibility_while_background_read_is_running(monkeypatch, removed):
    machine, tr = _mk_machine()
    cmd = _command()
    _list(machine, cmd)
    ready, proceed = Event(), Event()

    def read(*_args):
        ready.set()
        proceed.wait(3)
        if removed:
            raise FileNotFoundError
        return session_search.Document((), (("t", None, "needle", "answer"),), False, 100)

    monkeypatch.setattr(session_search, "read_document", read)
    run = asyncio.create_task(_run(machine, tr, cmd))
    assert await asyncio.to_thread(ready.wait, 2)
    _list(machine, cmd, archived=True)
    proceed.set()
    assert not await run
    assert tr.sent[-1].incomplete == 1 and tr.sent[-1].catalog_stale
    assert not machine._session_search.cache
    await machine._session_search.close()


@pytest.mark.asyncio
async def test_catalog_revocation_while_waiting_for_gate_is_reported(monkeypatch):
    machine, tr = _mk_machine()
    search = machine._session_search
    cmd = _command()
    _list(machine, cmd)
    entered = asyncio.Event()
    original = search._allowed

    def checked(cmd, sid):
        entered.set()
        return original(cmd, sid)

    monkeypatch.setattr(search, "_allowed", checked)
    monkeypatch.setattr(session_search, "read_document", lambda *_: pytest.fail("read after revocation"))
    async with search.gate:
        run = asyncio.create_task(_run(machine, tr, cmd))
        await asyncio.wait_for(entered.wait(), 2)
        _list(machine, cmd, archived=True)
    assert not await run
    assert tr.sent[-1].incomplete == 1 and tr.sent[-1].catalog_stale
    await search.close()


@pytest.mark.asyncio
async def test_search_gemini_without_acp(tmp_path, monkeypatch):
    machine, tr = _mk_machine()
    client = SimpleNamespace(launch=SimpleNamespace(environment={"HOME": str(tmp_path)}))
    write_native_history(client, NATIVE_ID)
    monkeypatch.setattr(machine._antigravity, "history_home", lambda ctx: tmp_path)
    monkeypatch.setattr(machine._antigravity, "opted_out", lambda: False)
    cmd = _command("saved answer", engine="antigravity", session_ids=["agy@" + NATIVE_ID])
    _list(machine, cmd)
    hits = await _run(machine, tr, cmd)
    assert hits and hits[0].answer == "saved answer" and hits[0].question == "saved question"
    assert not machine._antigravity.client
    await machine._session_search.close()


@pytest.mark.asyncio
async def test_gemini_search_tracks_full_reply_log_without_exposing_private_fields(tmp_path, monkeypatch):
    from cc_remote.wrapper import antigravity_history
    from cc_remote.wrapper.antigravity_stream import reply_variants

    machine, tr = _mk_machine()
    client = SimpleNamespace(launch=SimpleNamespace(environment={"HOME": str(tmp_path)}))
    monkeypatch.setattr(machine._antigravity, "history_home", lambda ctx: tmp_path)
    monkeypatch.setattr(machine._antigravity, "opted_out", lambda: False)
    step = dict(type="PLANNER_RESPONSE", status="DONE", source="MODEL", step_index=1,
                created_at="2027-01-02T09:13:09Z")
    answer = "a" * 2500 + "needle" + "b" * 2500
    log = write_native_history(client, NATIVE_ID, {"type": "USER_INPUT", "content": "question"},
                               dict(step, content=reply_variants(answer)[1], truncated_fields=["content"]))
    cmd = _command("needle", engine="antigravity", session_ids=["agy@" + NATIVE_ID])
    _list(machine, cmd)
    assert not await _run(machine, tr, cmd)
    assert tr.sent[-1].incomplete == 1
    full = log.with_name("transcript_full.jsonl")
    body = json.dumps(dict(step, content=answer, thinking="private-thought")) + "\n"
    full.write_text(body)
    hit, = await _run(machine, tr, cmd)
    assert "needle" in hit.answer
    assert tr.sent[-1].incomplete == 0
    assert not await _run(machine, tr, cmd.model_copy(update={"query": "private-thought"}))
    # A large full log only limits coverage when the matching reply is outside the window.
    monkeypatch.setattr(antigravity_history, "_MAX_TRANSCRIPT_BYTES", 8192)
    padding = "\n" * 8193
    full.write_text(body + padding)
    assert not await _run(machine, tr, cmd)
    assert tr.sent[-1].incomplete == 1
    full.write_text(padding + body)
    assert await _run(machine, tr, cmd)
    assert tr.sent[-1].incomplete == 0
    full.unlink()
    assert not await _run(machine, tr, cmd)
    assert tr.sent[-1].incomplete == 1
    assert not machine._antigravity.client
    await machine._session_search.close()


@pytest.mark.asyncio
async def test_busy_search_returns_resumable_cursor(monkeypatch):
    machine, tr = _mk_machine()
    cmd = _command(session_ids=["first", "retry", "later"])
    _list(machine, cmd)

    def read(machine, engine, sid, cached, stop):
        if sid == "retry":
            raise session_search.HistoryReadBusy()
        assert sid == "first"
        return session_search.Document((), (("id", None, "needle", ""),), False, 100)

    monkeypatch.setattr(session_search, "read_document", read)
    await machine._dispatch_incoming_command(cmd)
    await asyncio.gather(*(read[-1] for read in machine._session_search.reads.values()))
    assert [frame.status for frame in tr.sent] == ["match", "busy"]
    assert tr.sent[-1].scanned == 1 and tr.sent[0].session_id == "first"
    await machine._session_search.close()


@pytest.mark.asyncio
async def test_cancel_does_not_deliver_or_visit_later_sessions(monkeypatch):
    machine, tr = _mk_machine()
    entered = Event()
    calls = []

    def read(machine, engine, sid, cached, stop):
        calls.append(sid)
        entered.set()
        stop.wait(2)
        return session_search.Document((), (("turn", None, "needle", "answer"),), False, 100)

    monkeypatch.setattr(session_search, "read_document", read)
    cmd = _command(session_ids=["first", "later"])
    _list(machine, cmd)
    await machine._dispatch_incoming_command(cmd)
    assert await asyncio.to_thread(entered.wait, 2)
    await machine._dispatch_incoming_command(_command("", route_id="old"))
    assert machine._session_search.reads
    await machine._dispatch_incoming_command(_command(""))
    await machine._history_scheduler.close()
    assert not tr.sent and calls == ["first"]
    await machine._session_search.close()


@pytest.mark.asyncio
async def test_search_wire_bounds_and_legacy_wrapper():
    for override in ({"query": "a" * 129}, {"session_ids": ["s"] * 25}, {"engine": "dsh"}):
        with pytest.raises(ValidationError):
            _command(**override)
    hub = RelayHub(SimpleNamespace(client_queue_cap=4, client_queue_bytes=4096, max_clients=2))
    conn = SimpleNamespace(send=AsyncMock())
    hub._clients_for("default")["tab"] = conn
    hub._wrapper_ws = ScriptedWs()
    assert await hub._forward_client_msg(conn, "tab", _command())
    assert conn.send.await_args.args[0].status == "unsupported"
    assert not hub._wrapper_ws.sent
    hub._wrapper_ws.headers = {p.SESSION_SEARCH_HEADER.lower(): "1"}
    assert await hub._forward_client_msg(conn, "tab", _command())
    assert p.deserialize(hub._wrapper_ws.sent[-1]).query == "needle"


@pytest.mark.asyncio
async def test_service_home_and_delete_are_checked_across_browser_tabs(managed_gemini, monkeypatch):  # noqa: F811
    wrapper, tr, worker, _, client = managed_gemini
    sid = add_saved_conversation(client, _DELETE_NATIVE_ID)
    add_saved_conversation(client, _KEEP_NATIVE_ID)
    transcript = write_native_history(client, _DELETE_NATIVE_ID)
    cmd = _command("saved answer", engine="antigravity", session_ids=[sid])
    await wrapper._process_command(p.ListSessions(cmd_id="list", engine="antigravity", space="code",
                                                 client_id="tab", owner_id="owner"))
    # Avoid reading a real home even if the service lookup regresses.
    monkeypatch.setattr(wrapper._antigravity, "history_home", lambda ctx: transcript.parent / "missing")
    assert len(await _run(wrapper, tr, cmd)) == 1
    assert wrapper._session_search.cache
    await wrapper._process_command(delete_command(sid, owner_id="owner"))
    assert sid in worker._antigravity.deleted_sessions and transcript.exists()
    assert not await _run(wrapper, tr, cmd)
    assert not wrapper._session_search.cache
    await wrapper._session_search.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(("state", "status"), [("offline", "busy"), ("closing", "busy"), ("legacy", "unsupported")])
async def test_gemini_search_does_not_advance_or_attach_unavailable_service(monkeypatch, state, status):
    machine, tr = _mk_machine()
    cmd = _command(engine="antigravity", session_ids=["agy@" + NATIVE_ID, "agy@" + _KEEP_NATIVE_ID])
    _list(machine, cmd)
    controller = machine._gemini_controller = GeminiController("unused", machine)
    if state != "offline":
        controller.writer = SimpleNamespace(is_closing=lambda: state == "closing")
    controller.search_supported = state != "legacy"
    controller._connect = AsyncMock(side_effect=AssertionError("must not attach"))
    monkeypatch.setattr(session_search, "read_document", lambda *_: pytest.fail("unverified service home"))
    assert not await _run(machine, tr, cmd, status=status)
    controller._connect.assert_not_awaited()
    assert (tr.sent[-1].scanned, tr.sent[-1].incomplete) == (0, 0)
    await machine._session_search.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [AcpError("service", "offline"), "invalid-relative-home"])
async def test_gemini_service_failure_during_recheck_keeps_cursor(monkeypatch, tmp_path, failure):
    machine, tr = _mk_machine()
    cmd = _command(engine="antigravity", session_ids=["agy@" + NATIVE_ID, "agy@" + _KEEP_NATIVE_ID])
    _list(machine, cmd)
    controller = machine._gemini_controller = GeminiController("unused", machine)
    controller.search_supported = True
    controller.writer = SimpleNamespace(is_closing=lambda: False)
    controller.request = AsyncMock(side_effect=[str(tmp_path)] * 3 + [failure])
    doc = session_search.Document((), (("id", None, "needle", ""),), False, 100)
    monkeypatch.setattr(session_search, "read_document", lambda *args, **kwargs: doc)
    assert len(await _run(machine, tr, cmd, status="busy")) == 1
    assert tr.sent[0].session_id == cmd.session_ids[0]
    assert (tr.sent[-1].scanned, tr.sent[-1].incomplete) == (1, 0)
    assert len(machine._session_search.cache) == 1
    await machine._session_search.close()


@pytest.mark.asyncio
async def test_interrupted_delivery_does_not_double_count_a_partial_source(monkeypatch):
    machine, tr = _mk_machine()
    cmd = _command()
    _list(machine, cmd)
    doc = session_search.Document((), (("id", None, "needle", ""),), True, 100)
    monkeypatch.setattr(session_search, "read_document", lambda *_: doc)
    original = tr.send

    async def fail_match(frame):
        if frame.status == "match":
            raise TimeoutError
        await original(frame)

    monkeypatch.setattr(tr, "send", fail_match)
    assert not await _run(machine, tr, cmd, status="busy")
    assert (tr.sent[-1].scanned, tr.sent[-1].incomplete) == (0, 0)
    monkeypatch.setattr(tr, "send", original)
    assert await _run(machine, tr, cmd)
    assert (tr.sent[-1].scanned, tr.sent[-1].incomplete) == (1, 1)
    await machine._session_search.close()


@pytest.mark.asyncio
async def test_batch_timeout_retries_interrupted_session_instead_of_skipping_it(monkeypatch):
    machine, tr = _mk_machine()
    cmd = _command(session_ids=["first", "interrupted", "last"])
    _list(machine, cmd)
    monkeypatch.setattr(session_search, "_BATCH_SECONDS", .25)
    attempts = []

    def read(machine, engine, sid, cached, stop):
        attempts.append(sid)
        if sid == "interrupted" and attempts.count(sid) == 1:
            assert stop.wait(2)
        return session_search.Document((), (("id", None, "needle", ""),), False, 100)

    monkeypatch.setattr(session_search, "read_document", read)
    assert len(await _run(machine, tr, cmd, status="busy")) == 1
    assert attempts == ["first", "interrupted"]
    progress = tr.sent[-1]
    assert (progress.scanned, progress.incomplete) == (1, 0)
    more = cmd.model_copy(update={"session_ids": cmd.session_ids[progress.scanned:]})
    assert len(await _run(machine, tr, more)) == 2
    assert attempts == ["first", "interrupted", "interrupted", "last"]
    await machine._session_search.close()


@pytest.mark.asyncio
async def test_waiting_for_scheduler_does_not_consume_read_budget(monkeypatch):
    machine, tr = _mk_machine()
    cmd = _command()
    _list(machine, cmd)
    monkeypatch.setattr(session_search, "_READ_SECONDS", .6)
    scheduler = machine._history_scheduler
    block = asyncio.create_task(scheduler.run("claude", "other", lambda: asyncio.sleep(.4), background=True))

    def read(machine, engine, sid, cached, stop):
        assert not stop.wait(.4)
        return session_search.Document((), (("id", None, "needle", ""),), False, 100)

    monkeypatch.setattr(session_search, "read_document", read)
    assert len(await _run(machine, tr, cmd)) == 1
    assert tr.sent[-1].incomplete == 0
    await block
    await machine._session_search.close()


@pytest.mark.asyncio
async def test_timed_out_disk_read_advances_but_waiting_does_not(monkeypatch):
    machine, tr = _mk_machine()
    cmd = _command(session_ids=["slow", "next"])
    _list(machine, cmd)
    monkeypatch.setattr(session_search, "_READ_SECONDS", .15)
    entered, release, stopped = Event(), Event(), Event()

    def read(machine, engine, sid, cached, stop):
        if sid == "slow":
            entered.set()
            if stop.wait(2):
                stopped.set()
            release.wait(2)
        return session_search.Document((), (("id", None, "needle", ""),), False, 100)

    monkeypatch.setattr(session_search, "read_document", read)

    async def run(request):
        tr.sent.clear()
        await machine._dispatch_incoming_command(request)
        await asyncio.gather(*(item[-1] for item in machine._session_search.reads.values()))
        return [(f.status, f.scanned, f.incomplete) for f in tr.sent]

    more = cmd.model_copy(update={"session_ids": ["next"]})
    try:
        assert await run(cmd) == [("busy", 1, 1)]
        assert entered.is_set() and await asyncio.to_thread(stopped.wait, 1)
        assert await run(more) == [("busy", 0, 0)]
    finally:
        release.set()
    assert await _run(machine, tr, more)
    assert tr.sent[0].session_id == "next"
    await machine._session_search.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("warm", [False, True])
async def test_lagged_large_codex_projection_requires_valid_prefix_and_no_rollback(tmp_path, monkeypatch, warm):
    machine, tr = _mk_machine()
    path = tmp_path / "sessions/test.jsonl"
    path.parent.mkdir()
    with path.open("wb") as f:
        f.write(b'{"type":"session_meta","payload":{"id":"native"}}\n')
        f.seek(12 * 1024**2)
        f.write(b"\n")
        start = f.tell()
        f.write(b'{"type":"event_msg","payload":{"type":"task_started","turn_id":"task"}}\n')
        f.write(b'{"type":"event_msg","payload":{"type":"task_complete","turn_id":"task"}}\n')
    cut = path.stat().st_size
    _write_native_history(path, [
        {"id": "user-a", "type": "userMessage", "content": [{"type": "text", "text": "old needle"}]},
        {"id": "answer-b", "type": "agentMessage", "text": "saved", "phase": "final_answer"},
    ])
    db = tmp_path / "thread_history_1.sqlite"
    (path.parent / db.name).rename(db)
    if not warm:
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("ALTER TABLE thread_turns ADD COLUMN rollout_byte_offset INTEGER")
            conn.execute("ALTER TABLE thread_turns ADD COLUMN rollout_end_byte_offset INTEGER")
            conn.execute("UPDATE thread_turns SET rollout_byte_offset=?,rollout_end_byte_offset=?", (start, cut))
    monkeypatch.setattr(machine, "_codex_target", lambda sid: (SimpleNamespace(home=tmp_path), "native"))
    monkeypatch.setattr(machine, "_codex_rollout_for_wire", lambda sid: str(path))
    cmd = _command(engine="codex", session_ids=["codex-native"])
    _list(machine, cmd)
    if warm:
        assert await _run(machine, tr, cmd)
    with path.open("ab") as f:
        f.write(b"\n")
    assert [h.question for h in await _run(machine, tr, cmd)] == ["old needle"]
    assert tr.sent[-1].incomplete == 1
    with path.open("ab") as f:
        f.write(b'{"type":"response_item","payload":{"type":"function_call_output","output":"'
                + b"x" * (513 * 1024) + b'"}}\n')
    assert [h.question for h in await _run(machine, tr, cmd)] == ["old needle"]
    assert tr.sent[-1].incomplete == 1
    with path.open("ab") as f:
        f.write(b'{"type":"event_msg","payload":{"type":"thread_rolled_back","num_turns":1}}\n')
    assert not await _run(machine, tr, cmd)
    with path.open("r+b") as f:
        f.truncate(cut + 1)
        f.seek(start)
        f.write(b'{"type":"different"}\n')
    assert not await _run(machine, tr, cmd)
    await machine._session_search.close()
