"""A session resumed after leaving the pool continues its event sequence."""
import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from cc_remote.protocol import Fast, StateEvent, SwitchSession, UserMsg
from cc_remote.wrapper import machine as machine_module
from cc_remote.wrapper.ringbuffer import RingBuffer
from tests.test_multisession import _mk_ctx, _mk_machine


def _claude(machine):
    sid = "11111111-1111-4111-8111-111111111111"
    ctx = _mk_ctx(sid, sid)
    ctx.sdk = SimpleNamespace(disconnect=AsyncMock())
    ctx.claude_profile_id = machine._claude_profile().id
    machine._register_resident(sid, ctx)
    return ctx


class _FreshClaude:
    permission_mode = "bypassPermissions"
    effort = applied_effort = model = None

    def __init__(self, *_args, **_kwargs):
        pass

    @staticmethod
    def preflight(_binary):
        return None

    async def connect(self, **_kwargs):
        return None

    async def disconnect(self):
        return None


@pytest.mark.asyncio
async def test_resumed_session_continues_its_event_sequence(monkeypatch, tmp_path):
    # A browser drops events at or below the last sequence it saw.
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    machine, transport = _mk_machine()
    machine.cfg.max_concurrent_sessions = 1
    ctx = _claude(machine)
    ctx.seq = 41
    assert await machine._ensure_session_capacity()
    assert ctx.key not in machine.sessions
    monkeypatch.setattr(machine_module, "SdkHandle", _FreshClaude)
    monkeypatch.setattr(machine_module, "get_session_info",
                        lambda *_a, **_k: SimpleNamespace(cwd=str(tmp_path)))
    await machine._handle_switch_session(SwitchSession(
        session_id=ctx.key, engine="claude", client_id="browser"))
    resumed = machine.sessions[ctx.key]
    await machine._emit(resumed, StateEvent(state="running"))
    frames = [m.seq for m in transport.sent if m.sid == ctx.key and m.seq is not None]
    assert frames == list(range(42, resumed.seq + 1))
    assert resumed.buffer.tail_seq == resumed.seq > 41
    await machine._command_scheduler.close()
    await machine._history_scheduler.close()


@pytest.mark.asyncio
async def test_retired_session_is_not_preloaded_as_new_events(monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    machine, _ = _mk_machine()
    ctx = _claude(machine)
    ctx.cwd = str(tmp_path)
    ctx.seq = 41
    async with ctx.emit_lock:
        assert not machine._session_can_evict(ctx.key, ctx)
        assert await machine.release_claude_session(str(tmp_path), ctx.session_id) == "busy"
    assert await machine.release_claude_session(str(tmp_path), ctx.session_id) == "released"
    monkeypatch.setattr(machine_module, "SdkHandle", _FreshClaude)
    monkeypatch.setattr(machine_module, "get_session_info",
                        lambda *_a, **_k: SimpleNamespace(cwd=str(tmp_path)))
    preloaded = []

    async def preload(context, session_id):
        preloaded.append(session_id)

    monkeypatch.setattr(machine, "_load_history", preload)
    resumed = await machine._resume_released_claude_session(ctx.key)
    assert resumed.seq == 41
    assert preloaded == []
    assert resumed.buffer.replay_from(
        41, cc_session_id=ctx.session_id, state="idle")[1].type == "replay_end"

    other = "0b7c6f6e-52f0-4c4e-9d2a-6f1f7c3a9b11"
    await machine._spawn(resume_id=other, cwd=str(tmp_path))
    assert preloaded == [other]
    await machine._command_scheduler.close()


def test_resumed_ring_reports_only_what_the_viewer_missed():
    ring = RingBuffer(8, 4096)
    ring.resume_after(41)
    kwargs = dict(cc_session_id="s", state="idle")
    current = ring.replay_from(41, **kwargs)
    assert [frame.type for frame in current] == ["replay_start", "replay_end"]
    assert not current[0].truncated and current[-1].to_seq == 41
    assert ring.replay_from(12, **kwargs)[0].truncated


@pytest.mark.asyncio
async def test_late_disconnect_event_cannot_take_the_new_residents_first_seq():
    machine, transport = _mk_machine()
    ctx = _claude(machine)
    await machine._emit(ctx, StateEvent(state="idle"))
    cursor = ctx.seq
    transport.sent.clear()

    async def late_update():
        await machine._emit(ctx, StateEvent(state="idle"))

    ctx.sdk.disconnect.side_effect = late_update
    await machine._detach_idle_session(ctx.key)
    replacement = _mk_ctx(ctx.key, ctx.session_id)
    machine._register_resident(ctx.key, replacement)
    await machine._emit(replacement, StateEvent(state="running"))
    assert [(m.state, m.seq) for m in transport.sent] == [("running", cursor + 1)]
    await machine._command_scheduler.close()


def _codex_machine(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    machine, transport = _mk_machine()
    sid = "4e7f0df3-bf90-49c1-80b9-0ee564bf82eb"
    monkeypatch.setattr(machine, "_codex_resume_cwd_for_wire", lambda _: str(tmp_path))
    monkeypatch.setattr(machine_module, "codex_session_settings", lambda *a, **kw: {})
    monkeypatch.setattr(machine, "_watch_session", AsyncMock())
    monkeypatch.setattr(machine, "_prime_codex_ownership", AsyncMock(return_value=False))
    monkeypatch.setattr(machine, "_resolve_codex_session_effort", AsyncMock(return_value=None))
    return machine, transport, sid


@pytest.mark.asyncio
async def test_codex_reconnect_event_before_registration_and_retry(tmp_path, monkeypatch):
    machine, transport, sid = _codex_machine(tmp_path, monkeypatch)
    old = _mk_ctx(sid, sid)
    old.engine = "codex"
    old.sdk = SimpleNamespace(disconnect=AsyncMock())
    machine._register_resident(sid, old)
    await machine._emit(old, StateEvent(state="running"))
    await machine._detach_idle_session(sid)
    transport.sent.clear()
    callbacks = []

    async def connect(handle, **kwargs):
        callbacks.append(handle.runtime_event_callback)
        handle.thread_id = kwargs["resume_id"]
        await handle.runtime_event_callback(Fast(on=True))
        if len(callbacks) == 1:
            raise RuntimeError("test reconnect failure")

    monkeypatch.setattr(machine_module.CodexHandle, "connect", connect)
    assert await machine._spawn(resume_id=sid, engine="codex") is None
    resumed = await machine._spawn(resume_id=sid, engine="codex")
    assert resumed is not None
    # A final callback from the failed attempt must not race the replacement.
    await callbacks[0](Fast(on=False))
    await machine._emit(resumed, StateEvent(state="running"))
    frames = [m.seq for m in transport.sent if m.sid == sid and m.seq is not None]
    assert frames == [2, 3, 4]
    assert resumed.buffer.tail_seq == resumed.seq == frames[-1]
    await machine._command_scheduler.close()


@pytest.mark.asyncio
async def test_replay_cursors_are_bounded_and_keyed_by_account(monkeypatch, tmp_path):
    from tests.test_claude_profiles import NATIVE_ID, _profiles

    personal = tmp_path / "personal"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(personal))
    monkeypatch.setenv("CC_REMOTE_CLAUDE_PROFILES_JSON", _profiles(personal, tmp_path / "company"))
    monkeypatch.setattr(machine_module, "_RETIRED_SEQS_MAX", 2)
    machine, _ = _mk_machine()
    a, b = (machine._claude_wire_sid(p, NATIVE_ID) for p in ("personal", "company"))
    machine._remember_replay_cursor(a, 12)
    machine._remember_replay_cursor("old", 13)
    machine._remember_replay_cursor(a, 14)
    machine._remember_replay_cursor(b, 15)
    assert list(machine._retired_seqs) == [a, b]
    for key, seq in ((b, 15), (a, 14)):
        ctx = _mk_ctx(key, NATIVE_ID)
        machine._register_resident(key, ctx)
        assert ctx.buffer.tail_seq == ctx.seq == seq
    assert not machine._retired_seqs
    await machine._command_scheduler.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("uncertain", [False, True])
async def test_codex_archive_retires_before_disconnect_and_reopen(monkeypatch, uncertain):
    from tests.test_codex_session_archive import _ArchiveHandle, _archive_command, _prepare, _resident

    machine, tr = _mk_machine()
    handle = _ArchiveHandle("root", archived_ids=("root", "child"))
    handle.archive_candidates = (("root", False), ("child", False))
    handle.parents = {"root": None, "child": "root"}
    root = _resident(machine, "root", handle)
    child = _resident(machine, "child", _ArchiveHandle("child"))
    root.seq, child.seq = 40, 12

    async def late_update():
        await machine._emit(root, Fast(on=False))

    handle.disconnect = AsyncMock(side_effect=late_update)
    cmd = _archive_command()
    if uncertain:
        await machine._retire_uncertain_codex_archive_contexts(
            root, "root", machine._codex_profile(), ("child",))
    else:
        _prepare(machine, monkeypatch)
        await machine._handle_archive_session(cmd)
        control = SimpleNamespace(unarchive_thread=AsyncMock(), disconnect=AsyncMock())
        monkeypatch.setattr(machine, "_codex_shared_control_for_wire", AsyncMock(return_value=control))
        await machine._handle_archive_session(cmd.model_copy(update={"archived": False}))
        control.unarchive_thread.assert_awaited_once_with("root")

    handle.disconnect.assert_awaited_once()
    assert not machine.sessions
    for old, previous in ((root, 40), (child, 12)):
        ctx = _mk_ctx(old.key, old.session_id)
        ctx.engine = "codex"
        machine._register_resident(old.key, ctx)
        await machine._emit(ctx, StateEvent(state="running"))
        assert [m.seq for m in tr.sent if m.sid == old.key and m.seq is not None] == [previous + 1]
        assert old.retired and ctx.buffer.tail_seq == previous + 1
    await machine._command_scheduler.close()


@pytest.mark.asyncio
async def test_archive_during_emit_cannot_issue_the_next_sequence_twice(monkeypatch):
    machine, tr = _mk_machine()
    sid = "4e7f0df3-bf90-49c1-80b9-0ee564bf82eb"
    ctx = _mk_ctx(sid, sid)
    ctx.engine, ctx.seq = "codex", 40
    machine._register_resident(sid, ctx)
    started, finish = threading.Event(), threading.Event()

    def pause_lookup(*args, **kwargs):
        started.set()
        finish.wait(5)

    monkeypatch.setattr(machine._timed_tasks, "source", pause_lookup)
    task = asyncio.create_task(machine._emit(ctx, UserMsg(msg_id="old", prompt="old")))
    try:
        assert await asyncio.to_thread(started.wait, 2)
        assert ctx.emit_lock.locked()
        # Archive holds the queue lock. Waiting for emit_lock here would
        # reverse the lock order used by queue publication.
        async with ctx.queued_query_lock:
            await asyncio.wait_for(machine._reconcile_loaded_codex_archive(
                ctx, sid, machine._codex_profile(), (), (sid,)), 2)
        new = _mk_ctx(sid, sid)
        new.engine = "codex"
        machine._register_resident(sid, new)
        await machine._emit(new, StateEvent(state="running"))
    finally:
        finish.set()
        await task
    assert [(m.type, m.seq) for m in tr.sent if m.sid == sid] == [("state", 41)]
    await machine._command_scheduler.close()


@pytest.mark.asyncio
async def test_stale_codex_recovery_keeps_bootstrap_controls_cursor(tmp_path, monkeypatch):
    machine, tr, sid = _codex_machine(tmp_path, monkeypatch)
    lease = SimpleNamespace(session_id=sid, turn_id="stale")
    monkeypatch.setattr(machine._codex_turn_leases, "list", lambda: [lease])
    monkeypatch.setattr(machine, "_recover_codex_owned_turn", AsyncMock())

    async def connect(handle, **kwargs):
        handle.thread_id = kwargs["resume_id"]

    async def disconnect(handle):
        await handle.runtime_event_callback(Fast(on=False))

    monkeypatch.setattr(machine_module.CodexHandle, "connect", connect)
    monkeypatch.setattr(machine_module.CodexHandle, "disconnect", disconnect)
    await machine._restore_codex_owned_turns()
    assert not machine.sessions
    first = [m for m in tr.sent if m.sid == sid and m.seq is not None]
    assert first and first[-1].type == "fast"
    resumed = await machine._spawn(resume_id=sid, engine="codex")
    await machine._emit(resumed, StateEvent(state="running"))
    assert resumed.seq == first[-1].seq + 1
    assert sum(m.type == "fast" for m in first) == 1
    await machine._command_scheduler.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["failed", "connect", "effort", "persist"])
async def test_failed_or_cancelled_spawn_fences_callbacks_before_disconnect(
    stage, tmp_path, monkeypatch,
):
    machine, tr, sid = _codex_machine(tmp_path, monkeypatch)
    callbacks = []
    closes = []
    reached = asyncio.Event()

    async def block(*args, **kwargs):
        reached.set()
        await asyncio.Future()

    async def connect(handle, **kwargs):
        callbacks.append(handle.runtime_event_callback)
        handle.thread_id = kwargs["resume_id"]
        await handle.runtime_event_callback(Fast(on=True))
        if stage == "failed":
            raise RuntimeError("connection failed")
        if stage == "connect":
            await block()

    async def disconnect(handle):
        closes.append(handle)
        await handle.runtime_event_callback(Fast(on=False))

    monkeypatch.setattr(machine_module.CodexHandle, "connect", connect)
    monkeypatch.setattr(machine_module.CodexHandle, "disconnect", disconnect)
    if stage == "effort":
        monkeypatch.setattr(machine, "_resolve_codex_session_effort", block)
    if stage == "persist":
        monkeypatch.setattr(machine, "_persist_codex_session_controls", block)
    task = asyncio.create_task(machine._spawn(resume_id=sid, engine="codex"))
    if stage == "failed":
        assert await task is None
    else:
        await asyncio.wait_for(reached.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    await callbacks[0](Fast(on=False))
    assert len(closes) == 1
    assert not machine.sessions
    assert [m.seq for m in tr.sent if m.sid == sid and m.seq is not None] == [1]
    assert machine._retired_seqs[sid] == 1
    await machine._command_scheduler.close()


@pytest.mark.asyncio
async def test_early_frame_on_first_claude_connect_does_not_skip_preload(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    machine, _ = _mk_machine()
    sid = "11111111-1111-4111-8111-111111111111"
    monkeypatch.setattr(machine_module, "SdkHandle", _FreshClaude)
    monkeypatch.setattr(machine_module, "get_session_info",
                        lambda *a, **kw: SimpleNamespace(cwd=str(tmp_path)))

    async def early_event(ctx):
        await machine._emit(ctx, StateEvent(state="idle"))

    monkeypatch.setattr(machine, "_persist_claude_session_controls", early_event)
    preload = AsyncMock()
    monkeypatch.setattr(machine, "_load_history", preload)
    ctx = await machine._spawn(resume_id=sid, cwd=str(tmp_path))
    assert ctx.seq == 1
    preload.assert_awaited_once_with(ctx, sid)
    await machine._command_scheduler.close()


@pytest.mark.asyncio
async def test_bootstrap_retry_keeps_failed_replay_out_of_fresh_session(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    machine, tr = _mk_machine()
    sid = "11111111-1111-4111-8111-111111111111"
    machine._remember_replay_cursor(sid, 40)
    contexts = []
    configure = machine._configure_claude_sdk_callbacks

    def bind(ctx, sdk):
        contexts.append(ctx)
        configure(ctx, sdk)

    class RetryClaude(_FreshClaude):
        async def connect(self, *, resume_id, **kwargs):
            if resume_id:
                await machine._emit(contexts[-1], StateEvent(state="idle"))
                raise RuntimeError("failed resume")

        async def disconnect(self):
            await machine._emit(contexts[-1], Fast(on=False))

    monkeypatch.setattr(machine_module, "SdkHandle", RetryClaude)
    monkeypatch.setattr(machine_module, "get_session_info",
                        lambda *a, **kw: SimpleNamespace(cwd=str(tmp_path)))
    monkeypatch.setattr(machine, "_configure_claude_sdk_callbacks", bind)
    monkeypatch.setattr(machine, "_preload_claude_history", lambda *_: pytest.fail("read stale history"))
    ctx = await machine._spawn(resume_id=sid, bootstrap=True, cwd=str(tmp_path))
    failed, fresh = contexts
    assert ctx is fresh and failed.sdk is ctx.sdk
    assert failed.retired and not ctx.retired
    assert ctx.session_id is None and ctx.key.startswith("tmp-")
    await machine._emit(failed, Fast(on=False))
    assert machine._retired_seqs[sid] == 41
    assert [m.seq for m in tr.sent if m.sid == sid and m.seq is not None] == [41]
    assert [m.seq for m in tr.sent if m.sid == ctx.key and m.seq is not None] == list(
        range(1, ctx.seq + 1))
    assert 0 < ctx.seq < 41
    await machine._command_scheduler.close()
