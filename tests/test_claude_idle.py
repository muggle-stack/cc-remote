"""Observation is passive. Only this fixture exercises close and resume."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from claude_agent_sdk import AssistantMessage, ResultMessage

from cc_remote.claude_service.server import Service
from cc_remote.protocol import (
    EMPTY_VIEW_SID, Delta, Hello, Ping, Pong, Query, SwitchSession, ToolUse, deserialize, serialize,
)
from cc_remote.session_messages import reference
from cc_remote.wrapper import claude_idle, claude_service, idle_observation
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


# Stand in for the model CLI only. Run the pinned SDK, pipes, pump, service RPCs
# and actual child exit. A second executable can only recover the first prompt
# via the session file under its original working directory and --resume ID.
_CLI = """
import json, os, sys
from pathlib import Path

if "--version" in sys.argv:
    print("2.1.263 (Claude Code)")
    sys.exit(0)
sid = next(arg.removeprefix("--resume=") for arg in sys.argv if arg.startswith("--resume="))
state = Path(sid + ".json")
history = json.loads(state.read_text())
with Path("children").open("a") as record:
    print(os.getpid(), file=record)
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


@pytest.mark.asyncio
@pytest.mark.parametrize("managed", [False, True], ids=["direct", "service"])
async def test_native_close_and_resume_in_isolation(managed, monkeypatch, now):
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
        claude_service.configure(machine, ctx)
        history = Path(ctx.cwd) / (sid + ".json")
        history.write_text("[]")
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
                assert sample["candidates"]["low_memory"] == {"service" if managed else "direct": 1}, sample
                first = int(pids.read_text())
                os.kill(first, 0)
                # A deliberate close in this private test only, never from the observer.
                async with ctx.query_lock, sdk.context_recovery_barrier() as quiet:
                    assert quiet
                    await sdk.disconnect()
                assert sdk.client is None and not service.sessions
                assert sdk.client_generation > connected_generation
                closed_generation = sdk.client_generation
                with pytest.raises(ProcessLookupError):
                    os.kill(first, 0)
                assert machine.sessions[sid] is ctx and ctx.seq == last
                await sdk.force_reconnect(resume_id=sid, cwd=ctx.cwd, reason="isolated idle test")
                assert sdk.client_generation > closed_generation
                await _turn(machine, ctx, "two")
                assert json.loads(history.read_text()) == ["one", "two"]
                replay = ctx.buffer.replay_from(last, cc_session_id=sid, state="idle")
                assert [(r.seq, r.text) for r in replay if r.type == "delta"] == [(last + 1, "one/two")]
                assert len(pids.read_text().splitlines()) == 2
        finally:
            try:
                await sdk.disconnect()
            finally:
                if server:
                    server.close()
                    await server.wait_closed()
                for worker in list(service.sessions.values()):
                    await worker.close()
        for pid in pids.read_text().splitlines():
            with pytest.raises(ProcessLookupError):
                os.kill(int(pid), 0)
