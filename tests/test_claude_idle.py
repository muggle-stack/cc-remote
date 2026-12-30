"""Exercise passive observation and opt-in Claude idle release and resume."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from claude_agent_sdk import AssistantMessage, ResultMessage

from cc_remote.claude_service.client import RemoteClient
from cc_remote.claude_service.server import Service
from cc_remote.protocol import (
    EMPTY_VIEW_SID, Delta, Hello, Ping, Pong, Query, SwitchSession, ToolUse, deserialize, serialize,
    CompactSession, DeleteSession, SetModel, SetEffort, SetPerm, SetAutoCompact,
    SetPermissionProfile, SetWebSearch, Takeover,
)
from cc_remote.session_messages import reference
from cc_remote.wrapper import claude_idle, claude_service, claude_sleep, idle_observation
from cc_remote.wrapper.codex_external import HolderScan, ProcessIdentity
from cc_remote.wrapper.resource_profiles import RESOURCE_PROFILES
from cc_remote.wrapper.sdk import SdkHandle
from cc_remote.wrapper.session_messages import SessionMessages
from tests.test_multisession import _mk_ctx, _mk_machine


def _resident(machine, sid):
    ctx = _mk_ctx(sid, sid)
    ctx.cwd = str(machine.cfg.state_dir)
    ctx.sdk = SdkHandle(machine.cfg, claude_config_dir=str(machine.cfg.state_dir / "account"),
                        isolate_account_env=True)
    ctx.sdk.permission_mode = "default"
    machine._register_resident(sid, ctx)
    machine._watch[sid] = dict(engine="claude", native_session_id=sid, cwd=ctx.cwd,
                               path=str(machine.cfg.state_dir / f"{sid}.jsonl"), file_id=(0, 1),
                               scan_complete=True, file_available=True, holders=set(), external=False)
    return ctx


def _idle(machine, sid="a"):
    ctx = _resident(machine, sid)
    ctx.sdk.client = object()
    # A resident's pump outlives the command that spawned it.
    ctx.sdk._message_pump_task = SimpleNamespace(done=lambda: False)
    ctx.sdk.disconnect = AsyncMock(side_effect=AssertionError("observation must never close a client"))
    return ctx


@pytest.fixture
def now(monkeypatch):
    clock = [1000]
    monkeypatch.setattr(idle_observation, "monotonic", lambda: clock[0])
    return clock


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", RESOURCE_PROFILES)
async def test_observes_both_windows_without_changing_residency_or_replay(mode, now):
    machine, transport = _mk_machine()
    ctx = _idle(machine, "private-session")
    machine._apply_resource_budget(RESOURCE_PROFILES[mode])
    await machine._emit(ctx, Delta(message_id="foo", text="private-text"))
    for now[0] in range(1000, 4601, 60):
        sample = await machine._claude_idle.sample(machine)
        assert sample["observe_only"]
        assert sample["observing"] == {"direct": 1}
        assert sample["candidates"] == {
            "low_memory": {"direct": 1} if now[0] >= 1900 else {},
            "balanced": {"direct": 1} if now[0] >= 4600 else {},
        }
    assert "private" not in json.dumps(sample)
    assert list(machine.sessions.values()) == [ctx]
    assert ctx.seq == ctx.buffer.tail_seq == len(transport.sent) == 1
    ctx.sdk.disconnect.assert_not_called()


@pytest.mark.asyncio
async def test_views_are_additive_and_never_retarget_pong_or_protect_cached_cursors(now):
    machine, transport = _mk_machine()
    a, b, c = [_idle(machine, sid) for sid in ("a", "b", "c")]
    machine.focused_sid = "b"
    machine._remember_session_alias("tmp-a", "a", a.cwd, engine="claude")
    observer = machine._claude_idle
    observer.observe_command(machine, Hello(role="client", client_id="pc", sid="a", cursors={"c": 5}))
    observer.observe_command(machine, SwitchSession(session_id="b", client_id="phone"))
    assert (await observer.sample(machine))["blocked"] == {"viewed": 2}
    assert c.idle_clock.since == 1000
    now[0] += 80
    async with b.emit_lock:
        await machine._dispatch_incoming_command(Ping(n=7, sid="tmp-a"))
        await asyncio.wait_for(machine._command_scheduler.drain(), 1)
    pong, = transport.sent
    assert isinstance(pong, Pong) and pong.sid == "b" and pong.n == 7 and pong.seq is None
    assert a.seq == b.seq == 0
    now[0] += 20
    assert (await observer.sample(machine))["blocked"] == {"viewed": 1}
    assert b.idle_clock.since == now[0]
    assert machine._focused_ctx() is b and not machine._session_can_evict("b", b)
    now[0] += 71
    assert (await observer.sample(machine))["blocked"] == {}
    assert a.idle_clock.since == now[0]
    observer.observe_command(machine, Ping(n=8))
    assert (await observer.sample(machine))["blocked"] == {"unknown_view": 3}
    assert a.idle_clock.since is b.idle_clock.since is c.idle_clock.since is None


@pytest.mark.asyncio
async def test_empty_tab_does_not_extend_or_cancel_another_clients_lease(now):
    machine, transport = _mk_machine()
    ctx = _idle(machine)
    machine._focus_session(ctx)
    observer = machine._claude_idle
    empty = Hello(role="client", client_id="empty", sid=EMPTY_VIEW_SID, cursors={"a": 1})
    observer.observe_command(machine, deserialize(serialize(empty)))
    assert ctx.idle_clock.viewed_until == 1090
    for elapsed in range(0, 3721, 20):
        now[0] = 1000 + elapsed
        observer.observe_command(machine, Ping(n=elapsed, sid=EMPTY_VIEW_SID))
        if elapsed % 60 == 0:
            sample = await observer.sample(machine)
            assert sample["blocked"] == ({"viewed": 1} if elapsed < 90 else {})
            # First eligible sample is 120s after focus. Count full windows from there.
            assert sample["candidates"] == {
                "low_memory": {"direct": 1} if elapsed >= 1020 else {},
                "balanced": {"direct": 1} if elapsed >= 3720 else {},
            }
    assert machine._focused_ctx() is ctx
    assert not transport.sent and ctx.seq == 0
    ctx.sdk.disconnect.assert_not_called()

    # A legacy tab can still be watching any resident. A modern empty view
    # must not clear that protection or renew it after the old tab has left.
    observer.observe_command(machine, Hello(role="client", client_id="old"))
    now[0] += 89
    await machine._dispatch_incoming_command(deserialize(serialize(Ping(n=42, sid=EMPTY_VIEW_SID))))
    await machine._command_scheduler.drain()
    assert (await observer.sample(machine))["blocked"] == {"unknown_view": 1}
    assert [(msg.type, msg.sid, msg.seq) for msg in transport.sent] == [("pong", "a", None)]
    now[0] += 1
    assert (await observer.sample(machine))["observing"] == {"direct": 1}
    assert ctx.idle_clock.since == now[0]


@pytest.mark.asyncio
async def test_cold_switch_starts_view_lease_when_session_becomes_resident(now, monkeypatch):
    machine, _ = _mk_machine()
    sid = str(uuid4())

    async def spawn(**kwargs):
        now[0] += 120
        return _idle(machine, sid)

    monkeypatch.setattr(machine, "_claude_catalog_session_info", lambda *args: None)
    monkeypatch.setattr(machine, "_spawn", spawn)
    await machine._dispatch_incoming_command(SwitchSession(session_id=sid, client_id="phone"))
    await machine._command_scheduler.drain()
    assert machine.focused_sid == sid
    assert machine.sessions[sid].idle_clock.viewed_until == now[0] + 90
    assert (await machine._claude_idle.sample(machine))["blocked"] == {"viewed": 1}
    now[0] += 90
    assert (await machine._claude_idle.sample(machine))["observing"] == {"direct": 1}


@pytest.mark.asyncio
async def test_gaps_user_activity_and_client_replacement_reset_clock(now):
    machine, transport = _mk_machine()
    ctx = _idle(machine)
    observer = machine._claude_idle
    await observer.sample(machine)
    now[0] += 3600
    assert not (await observer.sample(machine))["candidates"]["balanced"]
    assert ctx.idle_clock.since == now[0]
    await machine._set_state(ctx, "running")
    await machine._set_state(ctx, "idle")
    assert ctx.idle_clock.since is None
    await observer.sample(machine)
    now[0] += 60
    ctx.sdk.client = object()
    await observer.sample(machine)
    assert ctx.idle_clock.since == now[0]
    now[0] += 60
    client = ctx.sdk.client
    ctx.sdk.client = None
    ctx.sdk.client = client
    await observer.sample(machine)
    assert ctx.idle_clock.since == now[0]
    transport.connected = False
    assert (await observer.sample(machine))["blocked"] == {"disconnected": 1}
    assert ctx.idle_clock.since is None


@pytest.mark.asyncio
async def test_reasons_exclude_busy_unresumable_and_non_owned_workers():
    machine, _ = _mk_machine()
    _idle(machine, "approval").pending_asks["pending"] = object()
    _idle(machine, "queued").queued_queries.append(object())
    _idle(machine, "task").claude_active_tasks.add("task")
    _idle(machine, "agent").claude_agents = SimpleNamespace(runs={"x": SimpleNamespace(status="running")})
    _idle(machine, "goal").sdk.goal = {"status": "active"}
    _idle(machine, "callback").sdk._background_callbacks_pending = 1
    _idle(machine, "uncommitted").sdk._service_pending_commit = {"turn_id": "pending"}
    _idle(machine, "owned").sdk.is_claude_broker = True
    _idle(machine, "work").space = "work"
    _idle(machine, "side").btw = True
    _idle(machine, "tmp-temp")
    _idle(machine, "inactive").sdk.client = None
    _idle(machine, "live").state = "running"
    _idle(machine, "external")
    machine._watch["external"]["holders"].add(123)
    _idle(machine, "missing")
    machine._watch["missing"]["scan_complete"] = False
    _idle(machine, "codex").engine = "codex"
    async with _idle(machine, "locked").query_lock:
        sample = await machine._claude_idle.sample(machine)
    assert sample["blocked"] == {
        "question": 1, "queued": 1, "background": 2, "goal": 1, "sdk_busy": 3,
        "other_owner": 3, "not_resumable": 1, "active": 1, "ownership": 2, "operation": 1,
    }
    assert all(ctx.idle_clock.since is None for ctx in machine.sessions.values())


@pytest.mark.asyncio
async def test_receipts_unread_and_plan_data_are_observed_without_sending_or_acknowledging():
    machine, _ = _mk_machine()
    inbox = machine._session_messages = SessionMessages(machine)
    store = inbox.store
    assert not store.unsettled_participants() and not store.root.exists()
    for sid in ("from", "to", "receipt", "plan", "uncertain"):
        _idle(machine, sid)
    source, target = reference("claude", "from"), reference("claude", "to")
    row, _ = store.claim(source, "q", target, "private", queue=True)
    store.claim(source, "other", reference("claude", "uncertain"), "private")
    machine._session_presentation.mark_completion("claude", "receipt", "m1")
    machine._claude_plans.observe("plan", ToolUse(
        message_id="example", tool_use_id="plan-1", tool="ExitPlanMode", input={"plan": "private"}))
    sample = await machine._claude_idle.sample(machine)
    assert sample["blocked"] == {"message": 3, "unread": 1, "plan": 1}
    assert store.get(source, "q") == row
    assert machine._session_presentation.completion_unread("claude", "receipt")
    assert store.begin_delivery(row["message_id"])
    assert store.unsettled_participants() == {source, target, reference("claude", "uncertain")}
    machine._session_presentation.acknowledge_completion("claude", "receipt", "m1")
    assert (await machine._claude_idle.sample(machine))["blocked"] == {"message": 3, "plan": 1}
    store.root.chmod(0o755)
    assert (await machine._claude_idle.sample(machine))["blocked"] == {"unverified": 5}


@pytest.mark.asyncio
async def test_service_probed_once_without_lease_and_late_input_invalidates_sample(now, monkeypatch):
    machine, _ = _mk_machine()
    machine.cfg.claude_service_socket = "/fake"
    rows = []
    for sid, override in {
        "quiet": {}, "unacked": {"head": 3}, "active": {"turn": {}}, "steer": {"pending_steers": {"x": {}}},
        "task": {"task_seeds": [{"data": {"subtype": "task_started"}}]}, "callback": {"callbacks_pending": True},
        "failed": {"failure": "broken"}, "raced": {},
    }.items():
        _idle(machine, sid).sdk.service_metadata = {"service_id": sid}
        row = dict(id=sid, head=2, after=2, failure=None, callbacks_pending=False, pending_steers={},
                   task_seeds=[], turn=None)
        rows.append({**row, **override})
    direct = _idle(machine, "direct")
    observer = machine._claude_idle

    async def listing(socket, *, activity_only):
        observer.observe_command(machine, Query(sid="raced", prompt="new", msg_id="late"))
        client = direct.sdk.client
        direct.sdk.client = None
        direct.sdk.client = client
        return rows

    probe = AsyncMock(side_effect=listing)
    monkeypatch.setattr(claude_idle, "_list_sessions", probe)
    sample = await observer.sample(machine)
    probe.assert_awaited_once_with("/fake", activity_only=True)
    assert sample["blocked"] == {"service_unconfirmed": 6, "changed": 2}
    assert direct.idle_clock.since is None
    assert machine.sessions["quiet"].idle_clock.since == now[0]
    probe.side_effect = ConnectionError()
    assert (await observer.sample(machine))["blocked"] == {"service_unconfirmed": 8}
    assert machine.sessions["quiet"].idle_clock.since is None
    assert machine.sessions["direct"].idle_clock.since == now[0]


async def _eligible(now, *, mode="low_memory", minutes=15):
    machine, _ = _mk_machine()
    ctx = _idle(machine)
    machine._apply_resource_budget(RESOURCE_PROFILES[mode])
    machine._prime_claude_ownership = AsyncMock(return_value=False)
    for now[0] in range(1000, 1001 + minutes * 60, 60):
        await machine._claude_idle.sample(machine)
    return machine, ctx


@pytest.mark.asyncio
@pytest.mark.parametrize("event", ["brief", "stall", "view", "changed", "command"])
async def test_reconnect_preserves_only_verified_idle_time_and_waits_for_viewers(now, event):
    machine, ctx = await _eligible(now, mode="balanced", minutes=59)
    observer = machine._claude_idle
    clock = ctx.idle_clock
    machine.transport.connected = False
    now[0] += 20
    assert (await observer.sample(machine))["blocked"] == {"disconnected": 1}
    assert not observer.observed_for(clock, 60)
    now[0] += 120 if event == "stall" else 20
    machine.transport.connected = True
    await machine._on_transport_connected()
    if event == "view":
        observer.observe_command(machine, Ping(n=1, sid=ctx.key))
    elif event == "changed":
        ctx.sdk.client = object()
    elif event == "command":
        observer.observe_command(machine, Query(sid=ctx.key, prompt="hello", msg_id="m"))
    await observer.sample(machine)
    if event == "brief":
        assert now[0] - clock.since == 59 * 60
    else:
        assert clock.since in (None, now[0])
    now[0] += 60
    assert not (await observer.sample(machine))["candidates"]["balanced"]
    assert not await claude_sleep.try_sleep(machine, ctx.key)
    now[0] += 60
    assert bool((await observer.sample(machine))["candidates"]["balanced"]) == (event == "brief")


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,enabled,expected", [
    ("performance", True, 0), ("balanced", False, 0), ("low_memory", False, 0),
    ("low_memory", True, 1), ("balanced", True, 1),
])
async def test_sampler_releases_one_verified_worker_only_after_opt_in(now, mode, enabled, expected):
    machine, _ = _mk_machine()
    machine._prime_claude_ownership = AsyncMock(return_value=False)
    machine._apply_resource_budget(replace(RESOURCE_PROFILES[mode], claude_idle_reclaim=enabled))
    for sid in ("a", "b"):
        ctx = _idle(machine, sid)
        ctx.sdk.client = SimpleNamespace(_transport=SimpleNamespace(_process=object()))
        ctx.sdk.disconnect = AsyncMock(side_effect=lambda sdk=ctx.sdk: setattr(sdk, "client", None))
    for now[0] in range(1000, 1001 + (machine._resource_budget.observe_idle_seconds or 3600), 60):
        sample = await machine._claude_idle.sample(machine)
        await claude_sleep.maintain(machine, sample)
    assert sample["closed"] == sample["sleeping"] == expected
    assert sample["observe_only"] == (not expected)
    assert sum(c.sdk.disconnect.await_count for c in machine.sessions.values()) == expected
    assert len(machine.sessions) == 2


@pytest.mark.asyncio
async def test_automatic_close_skips_legacy_service_without_exit_verification(now, monkeypatch):
    machine, _ = _mk_machine()
    ctx = _idle(machine)
    ctx.sdk.service_metadata = {"service_id": "existing"}
    ctx.sdk.service_socket_override = "/tmp/legacy-test"
    machine._apply_resource_budget(replace(RESOURCE_PROFILES["low_memory"], claude_idle_reclaim=True))
    monkeypatch.setattr(claude_idle, "_service_ready", AsyncMock(return_value={"existing"}))
    for now[0] in range(1000, 1901, 60):
        sample = await machine._claude_idle.sample(machine)
    await claude_sleep.maintain(machine, sample)
    assert sample["unsupported_service"] == 1 and not sample["closed"]
    ctx.sdk.disconnect.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("replaced", [False, True])
async def test_unconfirmed_direct_close_requires_exact_process_exit_and_same_generation(now, replaced):
    machine, ctx = await _eligible(now, minutes=0)
    proc = SimpleNamespace(returncode=None)
    ctx.sdk.client = SimpleNamespace(_transport=SimpleNamespace(_process=proc))

    async def lost():
        ctx.sdk.client = None
        raise ConnectionError()

    ctx.sdk.disconnect = AsyncMock(side_effect=lost)
    for now[0] in range(1000, 1901, 60):
        await machine._claude_idle.sample(machine)
    assert not await claude_sleep.try_sleep(machine, ctx.key)
    sample = {}
    await claude_sleep.maintain(machine, sample)
    assert sample["unconfirmed"] == 1 and not sample["recovered"]
    proc.returncode = 0
    if replaced:
        ctx.sdk.client = object()
        ctx.sdk.client = None
    await claude_sleep.maintain(machine, sample)
    assert sample["unconfirmed"] == int(replaced)
    assert sample["recovered"] == int(not replaced)
    if not replaced:
        assert ctx.claude_sleep.closed_generation == ctx.sdk.client_generation


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,minutes", [
    ("performance", 61), ("balanced", 59), ("low_memory", 14),
])
async def test_sleep_requires_an_entire_observed_window(now, mode, minutes):
    machine, ctx = await _eligible(now, mode=mode, minutes=minutes)
    now[0] += 60  # Crossing a threshold between samples is not enough.
    assert not await claude_sleep.try_sleep(machine, ctx.key)
    machine._prime_claude_ownership.assert_not_awaited()
    ctx.sdk.disconnect.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    "view", "legacy", "query", "question", "queued", "background", "goal", "owner",
    "profile", "client", "replaced", "route", "transcript", "generation", "stale", "disconnect",
    "maintenance", "control",
])
async def test_idle_close_rechecks_after_metadata_read(now, change):
    machine, ctx = await _eligible(now)
    observer = machine._claude_idle
    entered, release = asyncio.Event(), asyncio.Event()

    async def pending(*args):
        entered.set()
        await release.wait()
        return {}

    observer.pending = pending
    task = asyncio.create_task(claude_sleep.try_sleep(machine, ctx.key))
    await asyncio.wait_for(entered.wait(), 2)
    assert not ctx.query_lock.locked()
    if change == "view":
        observer.observe_command(machine, Ping(n=1, sid=ctx.key))
    elif change == "legacy":
        observer.observe_command(machine, Ping(n=1))
    elif change == "query":
        observer.observe_command(machine, Query(sid=ctx.key, prompt="new", msg_id="second"))
    elif change == "question":
        ctx.pending_asks["pending"] = object()
    elif change == "queued":
        ctx.queued_queries.append(object())
    elif change == "background":
        ctx.claude_active_tasks.add("subagent")
    elif change == "goal":
        ctx.sdk.goal = {"status": "active"}
    elif change == "owner":
        machine._watch[ctx.key]["holders"].add(1)
    elif change == "profile":
        machine._apply_resource_budget(RESOURCE_PROFILES["performance"])
    elif change == "client":
        ctx.sdk.client = object()
    elif change == "replaced":
        _idle(machine, ctx.key)
    elif change == "route":
        ctx.claude_profile_id = "other"
    elif change == "transcript":
        machine._watch[ctx.key]["file_id"] = (1, 2)
    elif change == "generation":
        observer.last_sample = None
    elif change == "stale":
        now[0] += 136
    elif change == "disconnect":
        machine.transport.connected = False
    elif change == "maintenance":
        machine._ui_updates.guarded = lambda: True
    elif change == "control":
        await ctx.sdk._control_request_lock.acquire()
    release.set()
    assert not await task
    assert ctx.claude_sleep is None
    ctx.sdk.disconnect.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["plan", "delivery", "unread", "external", "failed"])
async def test_idle_close_rechecks_persisted_and_external_work(now, reason):
    machine, ctx = await _eligible(now, mode="balanced", minutes=60)
    if reason == "plan":
        machine._claude_plans.observe(ctx.key, ToolUse(
            message_id="example", tool_use_id="plan-1", tool="ExitPlanMode", input={"plan": "test"}))
    elif reason == "delivery":
        machine._session_messages = SessionMessages(machine)
        machine._session_messages.store.claim(
            reference("claude", "sender"), "q", reference("claude", ctx.key), "test", queue=True)
    elif reason == "unread":
        machine._session_presentation.mark_completion("claude", ctx.key, "done")
    elif reason == "external":
        machine._prime_claude_ownership.return_value = True
    else:
        machine._prime_claude_ownership.side_effect = OSError()
    assert not await claude_sleep.try_sleep(machine, ctx.key)
    machine._prime_claude_ownership.assert_awaited_once_with(ctx.key)
    assert ctx.idle_clock.since is None
    ctx.sdk.disconnect.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [True, False])
async def test_unknown_close_is_not_authority_to_resume_or_evict(now, cancel):
    machine, ctx = await _eligible(now)

    async def lose_reply():
        ctx.sdk.client = None
        raise asyncio.CancelledError() if cancel else ConnectionError()

    ctx.sdk.disconnect = AsyncMock(side_effect=lose_reply)
    ctx.sdk.resume_from_idle = AsyncMock()
    if cancel:
        with pytest.raises(asyncio.CancelledError):
            await claude_sleep.try_sleep(machine, ctx.key)
    else:
        assert not await claude_sleep.try_sleep(machine, ctx.key)
    assert not machine._session_can_evict(ctx.key, ctx)
    async with ctx.query_lock:
        assert not await claude_sleep.wake_for_query(machine, ctx)
    ctx.sdk.resume_from_idle.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["takeover", "delete"])
async def test_destructive_command_waits_for_idle_close_and_rechecks_exit(now, action):
    machine, _ = _mk_machine()
    sid = str(uuid4())
    ctx = _idle(machine, sid)
    sdk = ctx.sdk
    process = SimpleNamespace(returncode=None)
    sdk.client = SimpleNamespace(_transport=SimpleNamespace(_process=process))
    history = Path(ctx.cwd) / f"{sid}.jsonl"
    history.write_bytes(b"")
    stat = history.stat()
    machine._watch[sid].update(path=str(history), size=0, file_id=(stat.st_dev, stat.st_ino))
    machine._prime_claude_ownership = AsyncMock(return_value=False)
    machine._apply_resource_budget(RESOURCE_PROFILES["low_memory"])
    for now[0] in range(1000, 1901, 60):
        await machine._claude_idle.sample(machine)

    closing, finish = asyncio.Event(), asyncio.Event()

    async def lost_close():
        sdk.client = None
        closing.set()
        await finish.wait()
        raise ConnectionError()

    sdk.disconnect = AsyncMock(side_effect=lost_close)
    sdk.connect = AsyncMock(side_effect=lambda **kwargs: setattr(sdk, "client", object()))
    machine._adopt_claude_broker_handle = AsyncMock()
    machine._mirror_or_defer = AsyncMock()
    machine._handle_list_sessions = AsyncMock(return_value=None)
    machine._claude_catalog_delete_session = Mock(side_effect=lambda *a, **kw: history.unlink())
    machine._claude_forks.begin_delete = Mock(return_value=None)
    holder = ProcessIdentity(9876, 1234)
    machine._probe_claude_holders = AsyncMock(side_effect=[
        HolderScan({sid: {holder}}, True), HolderScan({}, True), HolderScan({}, True)])
    machine._terminate_external_claude_holders = AsyncMock(return_value=set())
    cmd = (Takeover(sid=sid, cmd_id="take") if action == "takeover"
           else DeleteSession(session_id=sid, engine="claude", cmd_id="delete"))
    async with asyncio.timeout(5):
        sleeping = asyncio.create_task(claude_sleep.try_sleep(machine, sid))
        await closing.wait()
        sdk.disconnect = AsyncMock()
        pending = asyncio.create_task(machine._handle(cmd))
        await asyncio.sleep(0)
        finish.set()
        assert not await sleeping
        error = await pending
        assert error is not None and error.code == "busy"
        assert machine._session_delete_busy(ctx)
        assert machine.sessions[sid] is ctx and history.exists()
        machine._terminate_external_claude_holders.assert_not_awaited()
        machine._claude_forks.begin_delete.assert_not_called()
        sdk.connect.assert_not_awaited()
        sdk.disconnect.assert_not_awaited()

        # No maintenance tick between the exact exit proof and this retry.
        process.returncode = 0
        assert await machine._handle(cmd.model_copy(update={"cmd_id": "retry"})) is None
        if action == "delete":
            assert sid not in machine.sessions and not history.exists()
            sdk.connect.assert_not_awaited()
        else:
            machine._terminate_external_claude_holders.assert_awaited_once_with({holder})
            assert ctx.claude_sleep is None and sdk.client is not None
            assert not ctx.needs_reload and ctx.write_state == "writable"
            sdk.connect.assert_awaited_once()


@pytest.mark.asyncio
async def test_delete_excludes_deferred_send_while_retiring_a_sleeper():
    machine, _ = _mk_machine()
    sid = str(uuid4())
    ctx = _resident(machine, sid)
    ctx.claude_sleep = claude_sleep.ClaudeSleep(
        claude_idle.resume_target(ctx, machine._watch[sid]), ctx.sdk.client_generation)
    machine._handle_list_sessions = AsyncMock(return_value=None)
    machine._claude_catalog_delete_session = Mock()
    closing, release = asyncio.Event(), asyncio.Event()

    async def pause():
        closing.set()
        await release.wait()

    ctx.sdk.disconnect = pause
    async with asyncio.timeout(5):
        deleting = asyncio.create_task(machine._handle_delete_session(
            DeleteSession(session_id=sid, engine="claude")))
        await closing.wait()
        queued = asyncio.create_task(machine._handle_query(
            Query(sid=sid, prompt="later", msg_id="pending", delivery="queue",
                  cmd_id="enqueue", client_id="browser")))
        await asyncio.sleep(0)
        release.set()
        assert await deleting is None
        assert (await queued).code == "not_running"
    assert not ctx.queued_queries and not machine._queued_query_count
    machine._claude_catalog_delete_session.assert_called_once()


@pytest.mark.asyncio
async def test_codex_only_controls_do_not_start_sleeping_claude(now):
    machine, ctx = await _eligible(now)
    ctx.sdk.disconnect = AsyncMock(side_effect=lambda: setattr(ctx.sdk, "client", None))
    assert await claude_sleep.try_sleep(machine, ctx.key)
    ctx.sdk.resume_from_idle = AsyncMock(return_value=False)
    for cmd in (SetPermissionProfile(sid=ctx.key, profile="default"),
                SetWebSearch(sid=ctx.key, mode="live")):
        error = await machine._handle(cmd)
        assert error.type == "error" and "只有 Codex" in error.message
    ctx.sdk.resume_from_idle.assert_not_awaited()
    assert ctx.claude_sleep.closed_generation == ctx.sdk.client_generation


@pytest.mark.asyncio
async def test_idle_disconnect_acquires_control_before_route(now):
    machine, ctx = await _eligible(now)
    sdk = ctx.sdk
    route = sdk.context_recovery_barrier

    @asynccontextmanager
    async def verify_order():
        assert sdk._permission_reconnect_lock.locked() and sdk._control_request_lock.locked()
        async with route() as quiet:
            yield quiet

    sdk.context_recovery_barrier = verify_order
    sdk.disconnect = AsyncMock(side_effect=lambda: setattr(sdk, "client", None))
    assert await claude_sleep.try_sleep(machine, ctx.key)
    assert not sdk.idle_controls_busy and not sdk._message_route_lock.locked()


@pytest.mark.asyncio
async def test_an_unfinished_sample_cannot_complete_an_idle_window(now):
    machine, ctx = await _eligible(now, minutes=14)
    entered, proceed = asyncio.Event(), asyncio.Event()

    async def delayed(*args):
        entered.set()
        await proceed.wait()
        return {}

    now[0] += 60
    machine._claude_idle.pending = delayed
    sample = asyncio.create_task(machine._claude_idle.sample(machine))
    await asyncio.wait_for(entered.wait(), 2)
    try:
        assert not await asyncio.wait_for(claude_sleep.try_sleep(machine, ctx.key), 1)
        machine._prime_claude_ownership.assert_not_awaited()
    finally:
        proceed.set()
        await sample


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["startup", "ownership", "cleanup", "cancel", "replaced", "new-write"])
async def test_failed_wake_never_sends_and_requires_confirmed_cleanup_for_retry(now, failure):
    machine, ctx = await _eligible(now)
    sdk = ctx.sdk

    async def disconnect():
        sdk.client = None

    sdk.disconnect = disconnect
    assert await claude_sleep.try_sleep(machine, ctx.key)
    machine._watch_session = AsyncMock()
    machine._adopt_claude_broker_handle = AsyncMock()
    sdk.query = AsyncMock()

    async def startup(**kwargs):
        assert kwargs["resume_id"] == ctx.session_id and kwargs["cwd"] == ctx.cwd
        sdk.client = object()
        if failure == "new-write":
            ctx.needs_reload = True
            return
        if failure == "ownership":
            machine._watch[ctx.key]["external"] = True
            return
        if failure == "replaced":
            async def swap(sid):
                sdk.client = object()
                return False
            machine._prime_claude_ownership = swap
            return
        if failure == "cleanup":
            sdk.disconnect = AsyncMock(side_effect=OSError())
        raise asyncio.CancelledError() if failure == "cancel" else OSError()

    sdk.connect = startup
    request = Query(sid=ctx.key, prompt="not accepted", msg_id="second")
    if failure == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await machine._handle_query(request)
    else:
        assert await machine._handle_query(request) is not None
    sdk.query.assert_not_awaited()
    if failure == "new-write":
        assert ctx.needs_reload
    sdk.connect = AsyncMock(side_effect=lambda **kw: setattr(sdk, "client", object()))
    machine._watch[ctx.key]["external"] = False
    async with ctx.query_lock:
        if failure in ("cleanup", "replaced"):
            assert sdk.client is not None
            assert not await claude_sleep.wake_for_query(machine, ctx)
            sdk.connect.assert_not_awaited()
        else:
            assert await claude_sleep.wake_for_query(machine, ctx)
            sdk.connect.assert_awaited_once()
    sdk.query.assert_not_awaited()
    if failure == "new-write":
        assert not ctx.needs_reload


# Stand in for the model CLI only. Run the pinned SDK, pipes, pump, service RPCs
# and actual child exit. A second executable can only recover the first prompt
# via the session file under its original working directory and --resume ID.
_CLI = """
import json, os, sys
from pathlib import Path
from uuid import uuid4

if "--version" in sys.argv:
    print("2.1.263 (Claude Code)")
    sys.exit(0)
resume = next((arg.removeprefix("--resume=") for arg in sys.argv if arg.startswith("--resume=")), None)
sid = resume or str(uuid4())
state = Path(sid + ".json")
history = json.loads(state.read_text()) if resume else []
with Path("children").open("a") as record:
    print(os.getpid(), file=record)
if "--autocompact" in sys.argv:
    Path("autocompact").write_text(sys.argv[sys.argv.index("--autocompact") + 1])
if Path("early-status").exists():
    print(json.dumps(dict(type="system", subtype="status", status=None)), flush=True)
for line in sys.stdin:
    frame = json.loads(line)
    if frame["type"] == "control_request":
        print(json.dumps(dict(type="control_response", response=dict(
            subtype="success", request_id=frame["request_id"], response={}))), flush=True)
    elif frame["type"] == "user":
        history.append(frame["message"]["content"])
        state.write_text(json.dumps(history))
        text = "/".join(history)
        user = "user-" + str(len(history))
        print(json.dumps(dict(type="user", uuid=user, session_id=sid, isReplay=True,
              parent_tool_use_id=None, message=frame["message"])), flush=True)
        print(json.dumps(dict(type="assistant", session_id=sid, parent_tool_use_id=None,
              user_message_uuid=user,
              message=dict(id="reply", model="fixture", role="assistant",
                           content=[dict(type="text", text=text)]))), flush=True)
        print(json.dumps(dict(type="result", subtype="success", session_id=sid,
              user_message_uuid=user, origin={"kind": "human"},
              duration_ms=1, duration_api_ms=0, num_turns=1, is_error=False,
              total_cost_usd=0, result=text)), flush=True)
"""


@asynccontextmanager
async def _prewarm_session(managed, monkeypatch, now, *, sleep=True):
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="cc-prewarm-") as root:
        directory = Path(root).resolve()
        monkeypatch.setenv("HOME", root)
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(directory / "account"))
        machine, _ = _mk_machine()
        cli = directory / "claude"
        cli.write_text(f"#!{sys.executable}\n" + _CLI)
        cli.chmod(0o700)
        machine.cfg.claude_bin = str(cli)
        machine.cfg.cc_cwd = str(directory)
        machine.cfg.resume_session_id = ""
        service = Service(directory)
        server = None
        if managed:
            machine.cfg.claude_service_socket = str(directory / "service.sock")
            server = await asyncio.start_unix_server(service.connection, machine.cfg.claude_service_socket)
        machine._apply_resource_budget(replace(RESOURCE_PROFILES["low_memory"], claude_idle_reclaim=True))
        ctx = None
        try:
            async with asyncio.timeout(12):
                ctx = await machine._spawn(None, cwd=str(directory), bootstrap=True)
                machine._focus_session(ctx)
                key = ctx.key
                assert key.startswith("tmp-") and not ctx.session_id
                for now[0] in range(1000, 2021, 60):
                    sample = await machine._claude_idle.sample(machine)
                if sleep:
                    await claude_sleep.maintain(machine, sample)
                    assert sample["closed"] == 1 and ctx.sdk.client is None and ctx.claude_sleep
                yield machine, ctx, service, directory, sample
        finally:
            if ctx:
                await ctx.sdk.disconnect()
            if server:
                server.close()
                await server.wait_closed()
                for worker in service.sessions.values():
                    await worker.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("managed", [False, True])
async def test_first_prompt_during_prewarm_close_keeps_its_route_and_runs_once(managed, monkeypatch, now):
    async with _prewarm_session(managed, monkeypatch, now, sleep=False) as (machine, ctx, _, directory, sample):
        key = ctx.key
        first = int((directory / "children").read_text())
        close = ctx.sdk.disconnect_if_idle
        send = None

        async def racing_close(native_id):
            nonlocal send
            assert native_id is None and ctx.query_lock.locked()
            send = asyncio.create_task(machine._handle_query(
                Query(sid=key, msg_id="first", prompt="only once")))
            await asyncio.sleep(0)
            assert not send.done()
            return await close(native_id)

        ctx.sdk.disconnect_if_idle = racing_close
        await claude_sleep.maintain(machine, sample)
        assert sample["closed"] == 1
        with pytest.raises(ProcessLookupError):
            os.kill(first, 0)
        assert await send is None
        await ctx.turn_task
        assert ctx.session_id and machine._ctx_for(key) is ctx
        assert ctx.key == machine.focused_sid == ctx.session_id
        assert json.loads((directory / (ctx.session_id + ".json")).read_text()) == ["only once"]
        assert len((directory / "children").read_text().splitlines()) == 2
        assert ctx.claude_sleep is None and not ctx.sdk.bootstrap_prewarm


@pytest.mark.asyncio
@pytest.mark.parametrize("managed", [False, True])
@pytest.mark.parametrize("control", ["model", "permission", "effort", "auto", "custom", "invalid"])
async def test_prewarm_first_control_wakes_once(managed, control, monkeypatch, now):
    async with _prewarm_session(managed, monkeypatch, now) as (machine, ctx, service, root, _):
        key, sdk = ctx.key, ctx.sdk
        sdk.get_model_context_window = AsyncMock(return_value=300_000)
        command = {
            "model": SetModel(sid=key, model="sonnet"),
            "permission": SetPerm(sid=key, mode="plan"),
            "effort": SetEffort(sid=key, effort="high"),
            "auto": SetAutoCompact(sid=key, mode="auto"),
            "custom": SetAutoCompact(sid=key, mode="custom", threshold_tokens=250_000),
            "invalid": SetAutoCompact(sid=key, mode="custom", threshold_tokens=400_000),
        }[control]
        result = await machine._handle(command)
        event = result[0] if isinstance(result, tuple) else result
        children = (root / "children").read_text().splitlines()
        if control == "invalid":
            assert event.code == "bad_prompt" and len(children) == 1
            assert ctx.claude_sleep and sdk.client is None and sdk.auto_compact_mode == "inherit"
            return
        assert event.type != "error" and ctx.claude_sleep is None and sdk.client is not None
        assert len(children) == 2 and ctx.key == key and ctx.session_id is None
        if managed:
            assert list(service.sessions) == [sdk.client.id]
        if control == "model":
            assert sdk.model == "sonnet"
        elif control == "permission":
            assert sdk.permission_mode == "plan"
        elif control == "effort":
            assert sdk.effort == "high"
        else:
            assert event.mode == event.applied_mode == control and not event.pending
            assert event.applied_threshold_tokens == command.threshold_tokens
            expected = str(command.threshold_tokens) if control == "custom" else "auto"
            assert (root / "autocompact").read_text() == expected
        assert await machine._handle_query(Query(sid=key, msg_id="first", prompt="once")) is None
        await ctx.turn_task
        assert json.loads((root / (ctx.session_id + ".json")).read_text()) == ["once"]


@pytest.mark.asyncio
async def test_prewarm_controls_cannot_bypass_lost_open(monkeypatch, now):
    async with _prewarm_session(True, monkeypatch, now) as (machine, ctx, service, root, _):
        original = service._open

        async def lose_open(*args):
            await original(*args)
            raise ConnectionError

        with monkeypatch.context() as patch:
            patch.setattr(service, "_open", lose_open)
            async with ctx.query_lock:
                assert not await claude_sleep.wake_for_query(machine, ctx)
        worker, = service.sessions.values()
        while worker.controller is not None:
            await asyncio.sleep(0)
        worker.submitted_turns.add("unsettled")
        key = ctx.key
        ctx.sdk.get_model_context_window = AsyncMock(return_value=300_000)
        for cmd in (SetModel(sid=key, model="sonnet"), SetPerm(sid=key, mode="plan"),
                    SetEffort(sid=key, effort="high"), SetAutoCompact(sid=key, mode="auto"),
                    SetAutoCompact(sid=key, mode="custom", threshold_tokens=250_000)):
            result = await machine._handle(cmd)
            assert (result[0] if isinstance(result, tuple) else result).code == "not_running"
            assert ctx.claude_sleep.closed_generation is None and ctx.sdk.client is None
            assert list(service.sessions) == [worker.id] and not worker.closed
        ctx.sdk.get_model_context_window.assert_not_awaited()
        assert len((root / "children").read_text().splitlines()) == 2
        assert ctx.sdk.auto_compact_mode == ctx.sdk.applied_auto_compact_mode == "inherit"
        worker.submitted_turns.clear()
        event = await machine._handle(SetAutoCompact(sid=key, mode="auto"))
        assert worker.closed and ctx.claude_sleep is None and len(service.sessions) == 1
        assert event.applied_mode == "auto" and not event.pending
        assert len((root / "children").read_text().splitlines()) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("managed", [False, True])
async def test_prewarm_startup_frame_waits_for_wake_commit(managed, monkeypatch, now):
    async with _prewarm_session(managed, monkeypatch, now) as (machine, ctx, service, root, _):
        sdk, key = ctx.sdk, ctx.key
        (root / "early-status").touch()
        reads, statuses = [], []
        start, resume = sdk._start_message_pump, sdk.resume_from_idle

        def track_reader():
            query = sdk.client._query
            receive = query.receive_messages

            async def read():
                reads.append(ctx.claude_sleep is None)
                async for data in receive():
                    if data.get("subtype") == "status":
                        statuses.append(ctx.claude_sleep is None)
                    yield data

            monkeypatch.setattr(query, "receive_messages", read)
            start()

        async def after_connect(*args, **kwargs):
            result = await resume(*args, **kwargs)
            if managed:
                worker = service.sessions[sdk.client.id]
                while not worker.journal.seq:
                    await asyncio.sleep(0)
            # Give the pump an opportunity to run before the final ownership check.
            await asyncio.sleep(0)
            return result

        monkeypatch.setattr(sdk, "_start_message_pump", track_reader)
        monkeypatch.setattr(sdk, "resume_from_idle", after_connect)
        async with ctx.query_lock:
            assert await claude_sleep.wake_for_query(machine, ctx)
        while not statuses or sdk.idle_activity_pending:
            await asyncio.sleep(0)
        assert reads == statuses == [True] and not sdk.bootstrap_prewarm
        if managed:
            assert service.sessions[sdk.client.id].ack == 1
        assert await machine._handle_query(Query(sid=key, msg_id="first", prompt="once")) is None
        await ctx.turn_task
        assert json.loads((root / (ctx.session_id + ".json")).read_text()) == ["once"]
        assert len((root / "children").read_text().splitlines()) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("managed", [False, True])
async def test_prewarm_rejected_wake_does_not_apply_compaction(managed, monkeypatch, now):
    async with _prewarm_session(managed, monkeypatch, now) as (machine, ctx, service, root, _):
        sdk = ctx.sdk
        if not managed:
            (root / "early-status").touch()
        with monkeypatch.context() as patch:
            patch.setattr(machine._ui_updates, "guarded", lambda: sdk.client is not None)
            result = await machine._handle(SetAutoCompact(sid=ctx.key, mode="auto"))
        assert isinstance(result, tuple) and result[0].code == "not_running"
        assert sdk.client is None and not service.sessions
        assert sdk.auto_compact_mode == sdk.applied_auto_compact_mode == "inherit"
        assert ctx.claude_sleep.closed_generation == sdk.client_generation
        assert (root / "autocompact").read_text() == "auto"
        (root / "autocompact").unlink()
        assert await machine._handle_query(Query(sid=ctx.key, msg_id="first", prompt="once")) is None
        await ctx.turn_task
        assert not (root / "autocompact").exists()
        assert json.loads((root / (ctx.session_id + ".json")).read_text()) == ["once"]


@pytest.mark.asyncio
async def test_prewarm_late_guard_keeps_ownership_of_a_refused_close(monkeypatch, now):
    async with _prewarm_session(True, monkeypatch, now) as (machine, ctx, service, root, _):
        sdk, key = ctx.sdk, ctx.key
        (root / "early-status").touch()
        resume = sdk.resume_from_idle

        async def after_status(*args, **kwargs):
            result = await resume(*args, **kwargs)
            while not service.sessions[sdk.client.id].journal.seq:
                await asyncio.sleep(0)
            return result

        with monkeypatch.context() as patch:
            patch.setattr(sdk, "resume_from_idle", after_status)
            patch.setattr(machine._ui_updates, "guarded", lambda: sdk.client is not None)
            result = await machine._handle_query(Query(sid=key, msg_id="denied", prompt="not sent"))
        assert result is not None and not list(root.glob("*.json"))
        worker, = service.sessions.values()
        assert worker.controller is not None and ctx.claude_sleep is None
        assert sdk.client.id == worker.id and not worker.submitted_turns
        while not worker.ack or sdk.idle_activity_pending:
            await asyncio.sleep(0)
        assert await machine._handle_query(Query(sid=key, msg_id="first", prompt="once")) is None
        await ctx.turn_task
        assert json.loads((root / (ctx.session_id + ".json")).read_text()) == ["once"]
        assert len((root / "children").read_text().splitlines()) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["cancel", "lost-reply"])
async def test_prewarm_interrupted_launch_never_publishes_an_unknown_worker(failure, monkeypatch, now):
    async with _prewarm_session(True, monkeypatch, now) as (machine, ctx, service, root, _):
        sdk, key = ctx.sdk, ctx.key
        resume, close = sdk.resume_from_idle, service._close_if_idle

        async def cancel(*args, **kwargs):
            await resume(*args, **kwargs)
            raise asyncio.CancelledError

        async def lost_reply(*args):
            assert await close(*args)
            raise ConnectionError

        with monkeypatch.context() as patch:
            cmd = SetAutoCompact(sid=key, mode="auto")
            if failure == "cancel":
                patch.setattr(sdk, "resume_from_idle", cancel)
                with pytest.raises(asyncio.CancelledError):
                    await machine._handle(cmd)
            else:
                patch.setattr(machine._ui_updates, "guarded", lambda: sdk.client is not None)
                patch.setattr(service, "_close_if_idle", lost_reply)
                result = await machine._handle(cmd)
                assert isinstance(result, tuple) and result[0].code == "not_running"
        assert not service.sessions and sdk.client is None
        assert ctx.claude_sleep and (ctx.claude_sleep.closed_generation is None) == (failure == "lost-reply")
        assert sdk.auto_compact_mode == sdk.applied_auto_compact_mode == "inherit"
        event = await machine._handle(SetPerm(sid=key, mode="plan"))
        assert event.type != "error" and sdk.permission_mode == "plan"
        assert ctx.claude_sleep is None and list(service.sessions) == [sdk.client.id]
        assert len((root / "children").read_text().splitlines()) == 3


@pytest.mark.asyncio
async def test_prewarm_unconfirmed_exit_keeps_original_key_after_early_frame(monkeypatch, now):
    async with _prewarm_session(True, monkeypatch, now) as (machine, ctx, service, root, _):
        sdk, key = ctx.sdk, ctx.key
        (root / "early-status").touch()
        resume = sdk.resume_from_idle

        async def fail_after_frame(*args, **kwargs):
            await resume(*args, **kwargs)
            worker = service.sessions[sdk.client.id]
            while not worker.journal.seq:
                await asyncio.sleep(0)
            raise OSError("lost wake")

        with monkeypatch.context() as patch:
            patch.setattr(sdk, "resume_from_idle", fail_after_frame)
            async with ctx.query_lock:
                assert not await claude_sleep.wake_for_query(machine, ctx)
        worker, = service.sessions.values()
        while worker.controller is not None:
            await asyncio.sleep(0)
        assert not worker.closed and worker.ack == 0 and worker.journal.seq == 1
        assert sdk.client is None and ctx.claude_sleep.closed_generation is None
        # A later change of eligibility must not erase the original exit proof.
        sdk.bootstrap_prewarm = False
        async with ctx.query_lock:
            assert not await claude_sleep.reconcile(machine, ctx)
            assert not await claude_sleep.wake_for_query(machine, ctx)
            assert len((root / "children").read_text().splitlines()) == 2
            await service.dispatch(worker.controller, "fixture-close", "close", {"session": worker.id})
            assert await claude_sleep.reconcile(machine, ctx)
            assert sdk.bootstrap_prewarm and ctx.claude_sleep.closed_generation == sdk.client_generation
        assert await machine._handle_query(Query(sid=key, msg_id="first", prompt="once")) is None
        await ctx.turn_task
        assert ctx.claude_sleep is None and len(service.sessions) == 1
        assert json.loads((root / (ctx.session_id + ".json")).read_text()) == ["once"]


async def _turn(machine, ctx, prompt):
    sdk = ctx.sdk
    sdk.next_turn_id = prompt
    await sdk.query(prompt)
    results = []
    async for message in sdk.receive_response():
        if isinstance(message, AssistantMessage):
            await machine._emit(ctx, Delta(message_id=prompt, text=message.content[0].text))
        terminal = isinstance(message, ResultMessage)
        if terminal:
            results.append((message.session_id, message.is_error))
        await sdk.ack_service_message(message, turn_id=prompt if terminal else None)
    assert results == [(ctx.session_id, False)]


async def _check_unrouted_event(sdk, worker, sid):
    # The transport has received the next event but the SDK has not routed it.
    # The service's acknowledged prefix must remain authoritative.
    client = sdk.client
    sdk.background_message_callback = AsyncMock()
    sdk.release_background_messages()
    async with sdk.context_recovery_barrier() as quiet:
        assert quiet
        seq = worker.journal.append({"type": "system", "subtype": "test_late_event", "session_id": sid})
        await worker.notify()
        while client.last_seq < seq:
            await asyncio.sleep(0)
        assert client.last_seq == seq and worker.ack == seq - 1
        assert not await client.close_if_idle(sid)
        assert not worker.closed and worker.journal.after(worker.ack)
    while worker.ack < seq or sdk.idle_activity_pending:
        await asyncio.sleep(0)
    sdk.background_message_callback.assert_awaited_once()


async def _failed_service_wake(machine, ctx, service, path, monkeypatch):
    sdk, sid, sleep = ctx.sdk, ctx.session_id, ctx.claude_sleep
    if path == "attached":
        # A different controller already opened this transcript.
        await sdk.connect(resume_id=sid, cwd=ctx.cwd)
        worker = service.sessions[sdk.client.id]
        await sdk.detach_for_shutdown()
        while worker.controller is not None:
            await asyncio.sleep(0)
        sdk.service_metadata.pop("service_id")
        sleep.closed_generation = sdk.client_generation
    with monkeypatch.context() as patch:
        if path == "startup":
            # The open reply arrived, but sdk.connect hasn't recorded service_id yet.
            patch.setattr(sdk, "_configure_model_fallback_policy", AsyncMock(side_effect=OSError()))
        else:
            patch.setattr(machine, "_prime_claude_ownership", AsyncMock(return_value=True))
        if path == "refused":
            patch.setattr(service, "_close_if_idle", AsyncMock(return_value=False))
        elif path == "lost-reply":
            close = service._close_if_idle

            async def lose_reply(*args):
                assert await close(*args)
                raise ConnectionError()

            patch.setattr(service, "_close_if_idle", lose_reply)
        async with ctx.query_lock:
            assert not await claude_sleep.wake_for_query(machine, ctx)
    assert ctx.claude_sleep is sleep and sdk.client is None
    if path in ("attached", "refused", "lost-reply"):
        assert sleep.closed_generation is None
        if path == "lost-reply":
            assert not service.sessions
        else:
            assert len(service.sessions) == 1
            assert not next(iter(service.sessions.values())).closed
        async with ctx.query_lock:
            assert not await claude_sleep.wake_for_query(machine, ctx)
    else:
        assert not service.sessions and "service_id" not in sdk.service_metadata
        assert sleep.closed_generation == sdk.client_generation


@pytest.mark.asyncio
@pytest.mark.parametrize("managed,path", [
    *((managed, path) for managed in (False, True)
      for path in ("history-first", "send-during-close", "queue", "takeover")),
    (True, "takeover-lost-open"), (False, "takeover-new-holder"),
    *((False, path) for path in ("model", "permission", "effort", "auto-compact", "compact")),
    (True, "permission"), (True, "lost-close"), (True, "lost-open"), (True, "before-open"),
    (True, "ownership"), (True, "startup"), (True, "attached"), (True, "refused"), (True, "lost-reply"),
    (True, "eviction-focus"), (True, "eviction-cancelled"), (True, "eviction-work"),
])
async def test_native_close_and_resume_in_isolation(managed, path, monkeypatch, now):
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="cc-idle-") as root:
        directory = Path(root)
        monkeypatch.setenv("HOME", root)
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(directory / "account"))
        machine, _ = _mk_machine()
        cli = directory / "claude"
        cli.write_text(f"#!{sys.executable}\n" + _CLI)
        cli.chmod(0o700)
        machine.cfg.claude_bin = str(cli)
        service = Service(directory)
        server = None
        if managed:
            machine.cfg.claude_service_socket = str(directory / "service.sock")
            server = await asyncio.start_unix_server(service.connection, machine.cfg.claude_service_socket)
        sid = str(uuid4())
        ctx = _resident(machine, sid)
        if path == "eviction-work":
            ctx.space, ctx.work_id = "work", "isolated-work"
            ctx.sdk.work_mode = True
            machine._work = Mock()
        claude_service.configure(machine, ctx)
        machine._apply_resource_budget(RESOURCE_PROFILES["low_memory"])
        machine._prime_claude_ownership = AsyncMock(return_value=False)
        machine._watch_session = AsyncMock()
        machine._adopt_claude_broker_handle = AsyncMock()
        history = Path(ctx.cwd) / (sid + ".json")
        history.write_text("[]")
        machine._watch[sid]["path"] = history
        if path.startswith("takeover"):
            stat = history.stat()
            machine._watch[sid].update(file_id=(stat.st_dev, stat.st_ino), size=stat.st_size)
            machine._mirror_or_defer = AsyncMock()
            machine._probe_claude_holders = AsyncMock(return_value=HolderScan({}, True))
        pids = Path(ctx.cwd) / "children"
        sdk = ctx.sdk
        try:
            async with asyncio.timeout(15):
                await sdk.connect(resume_id=sid, cwd=ctx.cwd)
                connected_generation = sdk.client_generation
                await _turn(machine, ctx, "one")
                last = ctx.seq
                assert last > 0
                if managed:
                    inventory = await claude_service._list_sessions(
                        machine.cfg.claude_service_socket, activity_only=True)
                    assert inventory == [{"id": sdk.client.id, "idle": True}]
                    assert (await claude_service._list_sessions(
                        machine.cfg.claude_service_socket))[0]["metadata"]["session_id"] == sid
                for now[0] in range(1000, 1901, 60):
                    sample = await machine._claude_idle.sample(machine)
                if path == "eviction-work":
                    assert sample["candidates"]["low_memory"] == {}
                    assert not await claude_sleep.try_sleep(machine, sid)
                else:
                    assert sample["candidates"]["low_memory"] == {"service" if managed else "direct": 1}, sample
                first = int(pids.read_text())
                os.kill(first, 0)
                if managed and path == "history-first":
                    client = sdk.client
                    worker = service.sessions[client.id]
                    await _check_unrouted_event(sdk, worker, sid)
                    assert client.description.pop("conditional_idle_close") is True
                    assert not await client.close_if_idle(sid)
                    client.description["conditional_idle_close"] = True
                    assert not await client.call("close_if_idle", {
                        "after": client.last_seq - 1, "native_id": sid})
                    assert not await client.close_if_idle("other")
                    pending = asyncio.get_running_loop().create_future()
                    worker.callbacks["pending"] = ({}, pending)
                    try:
                        assert not await client.close_if_idle(sid)
                    finally:
                        worker.callbacks.pop("pending")
                        pending.cancel()
                    close = client.close_if_idle

                    async def busy_at_close(native):
                        worker.turn = {"id": "new-work", "start_seq": worker.journal.seq}
                        try:
                            return await close(native)
                        finally:
                            worker.turn = None

                    client.close_if_idle = busy_at_close
                    assert not await claude_sleep.try_sleep(machine, sid)
                    assert sdk.client is client and client.ready.is_set() and not worker.closed
                    assert ctx.claude_sleep is None
                    os.kill(first, 0)
                    client.close_if_idle = close
                    for now[0] in range(1960, 2861, 60):
                        await machine._claude_idle.sample(machine)
                request = Query(sid=sid, prompt="two", msg_id="second",
                                cmd_id="send-two", client_id="browser",
                                delivery="queue" if path == "queue" else "immediate")
                if path == "send-during-close":
                    disconnect = sdk.disconnect
                    closing, release = asyncio.Event(), asyncio.Event()

                    async def paused():
                        closing.set()
                        await release.wait()
                        await disconnect()

                    sdk.disconnect = paused
                    sleeping = asyncio.create_task(claude_sleep.try_sleep(machine, sid))
                    await closing.wait()
                    assert ctx.query_lock.locked()
                    assert not await claude_sleep.try_sleep(machine, sid)
                    send = asyncio.create_task(machine._handle_query(request))
                    await asyncio.sleep(0)
                    assert not send.done() and json.loads(history.read_text()) == ["one"]
                    sdk.disconnect = disconnect
                    release.set()
                    assert await sleeping
                    assert await send is None
                else:
                    if path.startswith("eviction-"):
                        machine.cfg.max_concurrent_sessions = 1
                        machine.focused_sid = None
                        close = sdk.client.close_if_idle

                        async def refocus_during_close(native):
                            machine.focused_sid = native
                            assert await close(native)
                            if path == "eviction-cancelled":
                                raise asyncio.CancelledError()
                            return True

                        sdk.client.close_if_idle = refocus_during_close
                        watch = machine._watch.pop(sid)
                        assert not await machine._ensure_session_capacity()
                        assert ctx.claude_sleep is None and sdk.client is not None
                        machine._watch[sid] = watch
                        if path == "eviction-cancelled":
                            with pytest.raises(asyncio.CancelledError):
                                await machine._ensure_session_capacity()
                            assert ctx.claude_sleep.closed_generation is None
                            async with ctx.query_lock:
                                assert await claude_sleep.reconcile(machine, ctx)
                        else:
                            assert not await machine._ensure_session_capacity()
                    elif path == "lost-close":
                        close = service._close_if_idle

                        async def lose_close_response(*args):
                            assert await close(*args)
                            raise ConnectionError()

                        service._close_if_idle = lose_close_response
                        assert not await claude_sleep.try_sleep(machine, sid)
                        service._close_if_idle = close
                        assert ctx.claude_sleep.closed_generation is None and not service.sessions
                        instance = service.instance
                        service.instance = uuid4().hex
                        async with ctx.query_lock:
                            assert not await claude_sleep.reconcile(machine, ctx)
                            service.instance = instance
                            assert await claude_sleep.reconcile(machine, ctx)
                    else:
                        assert await claude_sleep.try_sleep(machine, sid)
                    assert sdk.client is None and not service.sessions
                    assert sdk.client_generation > connected_generation
                    assert machine.sessions[sid] is ctx and ctx.seq == last
                    closed_generation = sdk.client_generation
                    assert ctx.claude_sleep.closed_generation == closed_generation
                    assert not await claude_sleep.try_sleep(machine, sid)
                    # Neither visibility changes nor reading history wake a worker.
                    ctx.buffer.replay_from(last, cc_session_id=sid, state="idle")
                    machine._claude_idle.observe_command(machine, Ping(n=8, sid=sid))
                    assert sdk.client is None
                    if path.startswith("takeover"):
                        if path == "takeover-lost-open":
                            open_worker = RemoteClient._open

                            async def drop_open(client, *args, **kwargs):
                                assert not (await open_worker(client, *args, **kwargs))["attached"]
                                raise ConnectionError()

                            with monkeypatch.context() as patch:
                                patch.setattr(RemoteClient, "_open", drop_open)
                                failed = await machine._handle_takeover(Takeover(sid=sid, cmd_id="lost"))
                            assert failed.code == "cc_crash" and ctx.write_state == "read_only"
                            assert ctx.claude_sleep.closed_generation is None
                            worker, = service.sessions.values()
                            while worker.controller is not None:
                                await asyncio.sleep(0)
                        if path == "takeover-new-holder":
                            newer = ProcessIdentity(9877, 1235)
                            machine._probe_claude_holders.side_effect = [
                                HolderScan({}, True), HolderScan({sid: {newer}}, True)]
                            machine._terminate_external_claude_holders = AsyncMock()
                            failed = await machine._handle_takeover(Takeover(sid=sid, cmd_id="raced"))
                            assert failed.code == "cc_crash" and ctx.write_state == "read_only"
                            assert machine._is_external(sid) and sdk.client is None
                            assert ctx.claude_sleep.closed_generation == sdk.client_generation
                            machine._terminate_external_claude_holders.assert_not_awaited()
                            machine._probe_claude_holders.side_effect = None
                        assert await machine._handle_takeover(Takeover(sid=sid, cmd_id="take")) is None
                        assert ctx.claude_sleep is None and ctx.write_state == "writable"
                        assert sdk.client is not None and not ctx.needs_reload
                        assert json.loads(history.read_text()) == ["one"]
                        if managed:
                            assert list(service.sessions) == [sdk.client.id]
                        model = await machine._handle(SetModel(sid=sid, model="sonnet"))
                        assert model[0].type == "model" and model[0].model == "sonnet"
                    if path in ("lost-open", "before-open"):
                        original = RemoteClient._open

                        async def no_reply(client, *args, **kwargs):
                            assert (await original(client, *args, **kwargs))["attached"] is False
                            raise ConnectionError()

                        async with ctx.query_lock:
                            with monkeypatch.context() as patch:
                                if path == "before-open":
                                    patch.setattr(RemoteClient, "connect", AsyncMock(side_effect=OSError()))
                                else:
                                    patch.setattr(RemoteClient, "_open", no_reply)
                                assert not await claude_sleep.wake_for_query(machine, ctx)
                            assert sdk.client is None and json.loads(history.read_text()) == ["one"]
                            if path == "lost-open":
                                worker, = service.sessions.values()
                                while worker.controller is not None:
                                    await asyncio.sleep(0)
                                key = worker.idle_open_id
                                worker.idle_open_id = None
                                assert not await claude_sleep.reconcile(machine, ctx)
                                worker.idle_open_id = key
                                worker.turn = {"id": "external", "start_seq": 0}
                                assert not await claude_sleep.reconcile(machine, ctx)
                                worker.turn = None
                                # The real SDK waits for MCP initialization even
                                # before any user message has been accepted.
                                reply = asyncio.get_running_loop().create_future()
                                call = {"kind": "mcp", "name": "preview", "message": {"method": "tools/call"}}
                                worker.callbacks["busy"] = (call, reply)
                                assert not await claude_sleep.reconcile(machine, ctx)
                                assert not reply.done()
                                call["message"] = {"method": "initialize", "id": 3}
                                assert not await claude_sleep.reconcile(machine, ctx)
                                worker.initializers["preview"] = call["message"]
                            assert await claude_sleep.reconcile(machine, ctx)
                            assert not service.sessions
                            if path == "lost-open":
                                assert reply.cancelled()
                                # A CLI stopped before its first turn can write
                                # mode and cost metadata without a last prompt.
                                ctx.needs_reload = True
                    commands = {
                        "model": SetModel(sid=sid, model="sonnet"),
                        "permission": SetPerm(sid=sid, mode="acceptEdits"),
                        "effort": SetEffort(sid=sid, effort="high"),
                        "auto-compact": SetAutoCompact(sid=sid, mode="auto"),
                    }
                    if path in commands or path == "compact":
                        if path == "compact":
                            cmd = CompactSession(session_id=sid, engine="claude")
                            assert await machine._claude_code_context(cmd, "compact") is ctx
                        else:
                            result = await machine._handle(commands[path])
                            events = result if isinstance(result, tuple) else (result,)
                            assert all(getattr(e, "type", None) != "error" for e in events), result
                        assert ctx.claude_sleep is None and sdk.client is not None
                        assert json.loads(history.read_text()) == ["one"]
                        return
                    if path in ("ownership", "startup", "attached", "refused", "lost-reply"):
                        await _failed_service_wake(machine, ctx, service, path, monkeypatch)
                        assert json.loads(history.read_text()) == ["one"]
                        if path in ("attached", "refused"):
                            async with ctx.query_lock:
                                assert not await claude_sleep.reconcile(machine, ctx)
                            return
                    assert await machine._handle_query(request) is None
                    if path == "queue":
                        if ctx.queued_query_drain_task is not None:
                            await ctx.queued_query_drain_task
                        assert not ctx.queued_queries and not machine._queued_query_count
                    assert sdk.client_generation > closed_generation
                with pytest.raises(ProcessLookupError):
                    os.kill(first, 0)
                assert ctx.claude_sleep is None
                await ctx.turn_task
                assert json.loads(history.read_text()) == ["one", "two"]
                replay = ctx.buffer.replay_from(last, cc_session_id=sid, state="idle")
                assert [r.seq for r in replay if r.seq] == list(range(last + 1, ctx.seq + 1))
                assert [r.text for r in replay if r.type == "delta"] == ["one/two"]
                retried = path in ("ownership", "startup", "lost-reply", "lost-open",
                                   "takeover-lost-open", "takeover-new-holder")
                assert len(pids.read_text().splitlines()) == (3 if retried else 2)
        finally:
            try:
                await sdk.disconnect()
            finally:
                if server:
                    server.close()
                    await server.wait_closed()
                for worker in list(service.sessions.values()):
                    await worker.close()
            if pids.exists():
                for pid in pids.read_text().splitlines():
                    with pytest.raises(ProcessLookupError):
                        os.kill(int(pid), 0)
