"""Exercise Wrapper turn and queue delivery with simulated native SDK frames."""

import asyncio
import json
import os
import sqlite3
import time
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from claude_agent_sdk.types import ResultMessage

from cc_remote import activation
from cc_remote.claude_broker.client import BrokerClient
from cc_remote.claude_service.client import RemoteClient
from cc_remote.codex_daemon_restart import write_restart_state
from cc_remote.config import WrapperConfig
from cc_remote.protocol import (
    ArchiveSession, CommandAck, ConsumeRateLimitResetCredit, Error, History,
    Interrupt, Query, RateLimitResetResult, RateLimitUpdate, RollbackResult,
    RollbackSession, SetAutoContinue, StatusReport, SwitchSession, TurnEnd,
    UpdateQueuedQuery, UserMsg,
)
from cc_remote.wrapper import auto_continue, sdk as sdk_module
from cc_remote.wrapper import codex_sessions, machine as machine_module
from cc_remote.wrapper.auto_continue import (
    ClaudeQuotaTurn, ContinuationCancelled, ContinuationQuery,
)
from cc_remote.wrapper.claude_rate_limits import ClaudeRateLimitStore
from cc_remote.wrapper.codex_external import ProcessIdentity
from cc_remote.wrapper.codex_handle import CodexHandle
from cc_remote.wrapper.sdk import SdkHandle
from cc_remote.wrapper.updates import UIUpdates
from deploy.install_lock import acquire_install_lock
from tests.test_claude_autocompact import _machine_with_sdk
from tests.test_claude_external import _watch
from tests.test_claude_permission_state import _FakeClaudeClient
from tests.test_claude_rate_limits import _unified_event
from tests.test_claude_rewind import LATEST_TARGET_ID, SESSION_ID, TARGET_ID
from tests.test_claude_service import environment
from tests.test_claude_steering import NativeClient, assistant, result, until, user
from tests.test_codex_external import _RunTurnSdk, _event as _codex_rollout_event
from tests.test_codex_rollback_integration import _FakeJournal
from tests.test_multisession import _mk_ctx, _mk_machine


@pytest.fixture(autouse=True)
def _active_codex_catalog(monkeypatch):
    # Fake app-server threads have no native SQLite record unless a test adds it.
    monkeypatch.setattr(
        machine_module, "codex_thread_archive_states",
        lambda ids, **_options: dict.fromkeys(ids, False),
    )


async def _reserve_claude(feature, ctx, resets_at=None):
    turn = ClaudeQuotaTurn(progress=True)
    turn.note_rejection(RateLimitUpdate(
        limit_id="claude", reached_type="five_hour",
        primary={"resets_at": resets_at} if resets_at is not None else None,
    ))
    await feature.settle(
        ctx, SimpleNamespace(is_error=True, api_error_status=429, result=None, errors=None), turn,
    )


@pytest.fixture
def waiting_activation(tmp_path):
    receipt = {"schema": 1, "id": "a" * 32, "root": str(tmp_path), "phase": "waiting"}
    activation.save(tmp_path, receipt)
    descriptor = acquire_install_lock(tmp_path)
    try:
        yield tmp_path, receipt
    finally:
        os.close(descriptor)


@pytest.mark.asyncio
@pytest.mark.parametrize("cold", [False, True], ids=["resident", "cold"])
@pytest.mark.parametrize("during_quota_read", [False, True], ids=["already-admitted", "racing"])
async def test_continuation_waits_for_activation_to_release_admission(
    monkeypatch, waiting_activation, cold, during_quota_read,
):
    machine, _ = _mk_machine()
    root, receipt = waiting_activation
    updates = machine._ui_updates = UIUpdates(machine, root)
    ctx = _mk_ctx(SESSION_ID, SESSION_ID)
    machine.sessions[ctx.key] = ctx
    feature = machine._quota_auto_continue
    await feature.handle_set(SetAutoContinue(sid=ctx.key, enabled=True))
    await _reserve_claude(feature, ctx, int(time.time()) - 1)
    pending = feature._pending.copy()
    assert pending
    monkeypatch.setattr(machine, "_schedule_query_queue_drain", Mock())

    async def spawn(**_kwargs):
        machine.sessions[ctx.key] = ctx
        return ctx

    native_spawn = AsyncMock(side_effect=spawn)
    monkeypatch.setattr(machine, "_spawn", native_spawn)
    if cold:
        machine.sessions.pop(ctx.key)

    if during_quota_read:
        async with machine._claude_rate_limit_lock:
            dispatch = asyncio.create_task(feature.fire_due())
            await asyncio.sleep(0)
            assert not dispatch.done()
            assert await updates.reserve_activation(receipt["id"]) == {"status": "ready"}
        await asyncio.wait_for(dispatch, 3)
    else:
        assert await updates.reserve_activation(receipt["id"]) == {"status": "ready"}
        await feature.fire_due()

    assert updates.guarded()
    native_spawn.assert_not_awaited()
    assert feature._pending == pending
    assert not ctx.queued_queries

    activation.save(root, {**receipt, "phase": "unchanged"})
    await feature.fire_due()
    await feature.fire_due()
    assert [query.prompt for query in ctx.queued_queries] == ["继续"]
    assert native_spawn.await_count == int(cold)
    assert not feature._pending


@pytest.mark.asyncio
async def test_activation_waits_while_the_cold_session_is_connecting(monkeypatch, waiting_activation):
    machine, _ = _mk_machine()
    root, receipt = waiting_activation
    updates = machine._ui_updates = UIUpdates(machine, root)
    connecting, connected = asyncio.Event(), asyncio.Event()
    ctx = _mk_ctx(SESSION_ID, SESSION_ID)

    async def spawn(**_kwargs):
        connecting.set()
        await connected.wait()
        machine.sessions[ctx.key] = ctx
        return ctx

    monkeypatch.setattr(machine, "_spawn", spawn)
    resume = asyncio.create_task(machine._resume_cold_session(ctx.key, resume_id=ctx.session_id))
    try:
        await asyncio.wait_for(connecting.wait(), 3)
        assert ctx.key not in machine.sessions
        assert await updates.reserve_activation(receipt["id"]) == {"status": "busy"}
    finally:
        connected.set()
        assert await asyncio.wait_for(resume, 3) is ctx

    assert await updates.reserve_activation(receipt["id"]) == {"status": "ready"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("enabled", "progress", "window", "turn_off", "natural", "manual_stop", "continues"),
    [
        (False, True, "five_hour", False, False, False, False),
        (True, False, "five_hour", False, False, False, False),
        (True, True, "seven_day", False, False, False, False),
        (True, True, "five_hour", True, False, False, False),
        (True, True, "five_hour", False, True, False, False),
        (True, True, "five_hour", False, False, True, False),
        (True, True, "five_hour", False, False, False, True),
    ],
    ids=["default-off", "rejected-before-start", "weekly-limit", "switched-off", "natural", "stop", "resume"],
)
async def test_claude_turn_through_the_native_queue(
    monkeypatch, enabled, progress, window, turn_off, natural, manual_stop, continues,
):
    native = NativeClient()
    native.disconnect = AsyncMock()
    sdk = SdkHandle(WrapperConfig())
    sdk.client = native
    sdk.applied_auto_compact_mode = sdk.auto_compact_mode
    sdk.applied_effort = sdk.effort
    sdk.refresh_goal = AsyncMock(return_value=None)
    machine, transport, ctx = _machine_with_sdk(sdk)
    machine._configure_claude_sdk_callbacks(ctx, sdk)
    sdk._start_message_pump()
    profile = machine._claude_profile_for_ctx(ctx)
    feature = machine._quota_auto_continue
    now = int(time.time())
    quota = {
        "type": "rate_limit_event", "uuid": "quota", "session_id": ctx.session_id,
        "rate_limit_info": {"status": "rejected", "rateLimitType": window, "resetsAt": now + 60},
    }
    stop = {**result(), "session_id": ctx.session_id, "is_error": True,
            "api_error_status": 429, "result": "You've hit your limit"}

    def prompts():
        return [entry if isinstance(entry, str) else entry[0]["message"]["content"]
                for entry in native.inputs]

    try:
        assert not feature.enabled(profile.id)
        if enabled:
            await machine._handle_set_auto_continue(SetAutoContinue(sid=ctx.key, enabled=True))
        ctx.active_msg_id = "human"
        ctx.state = "running"
        runner = ctx.turn_task = asyncio.create_task(machine._run_turn(ctx, "任务"))
        await until(lambda: prompts() == ["任务"])
        await native.queue.put(user("native-human", "任务"))
        text = "第一部分已完成" if progress else "You've hit your limit"
        # The synthetic error can precede the quota notification.
        await native.queue.put({
            **assistant("output", [{"type": "text", "text": text}]),
            "session_id": ctx.session_id,
        })
        await native.queue.put(quota)
        if manual_stop:
            await until(lambda: any(
                isinstance(event, RateLimitUpdate) and event.reached_type == window
                for event in transport.sent))
            await machine._handle_interrupt(Interrupt(sid=ctx.key))
            assert native.interrupts == 1
        await native.queue.put({**result(), "session_id": ctx.session_id} if natural else stop)
        await asyncio.wait_for(runner, 5)
        assert bool(feature._pending) == (
            enabled and progress and window == "five_hour" and not natural and not manual_stop
        )

        if turn_off:
            await machine._handle_set_auto_continue(SetAutoContinue(sid=ctx.key, enabled=False))
        await feature.fire_due()
        assert prompts() == ["任务"]

        monkeypatch.setattr(auto_continue, "time", SimpleNamespace(time=lambda: now + 61))
        rate_store = machine._claude_rate_limit_stores[profile.id]
        original_snapshot = rate_store.snapshot
        monkeypatch.setattr(rate_store, "snapshot", lambda: original_snapshot(now=now + 61))
        await feature.fire_due()
        await feature.fire_due()
        if continues:
            await until(lambda: len(native.inputs) == 2)
            assert prompts() == ["任务", "继续"]
            await native.queue.put({**result(), "session_id": ctx.session_id})
            await until(lambda: ctx.turn_task is None)
        else:
            assert prompts() == ["任务"]
        assert not feature._pending
    finally:
        for task in (ctx.turn_task, ctx.queued_query_drain_task):
            if task and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        await sdk.detach_for_shutdown()


@pytest.mark.asyncio
async def test_task_result_does_not_settle_the_human_quota_turn():
    async with environment() as (service, attach):
        sdk = SdkHandle(WrapperConfig())
        sdk.applied_auto_compact_mode = sdk.auto_compact_mode
        sdk.applied_auto_compact_threshold_tokens = sdk.auto_compact_threshold_tokens
        sdk.applied_effort = sdk.effort
        sdk.refresh_goal = AsyncMock(return_value=None)
        machine, transport, ctx = _machine_with_sdk(sdk)
        client = sdk.client = await attach(session_id=ctx.session_id)
        worker = service.sessions[client.id]
        machine._configure_claude_sdk_callbacks(ctx, sdk)
        project = sdk.background_message_callback
        task_result_seen = asyncio.Event()

        async def project_task_result(message, turn_id):
            await project(message, turn_id)
            if isinstance(message, ResultMessage) and (message.origin or {}).get("kind") == "task-notification":
                task_result_seen.set()

        sdk.background_message_callback = project_task_result
        sdk._start_message_pump()
        await machine._handle_set_auto_continue(SetAutoContinue(sid=ctx.key, enabled=True))
        ctx.state, ctx.active_msg_id = "running", "human"
        runner = ctx.turn_task = asyncio.create_task(machine._run_turn(ctx, "任务"))
        pending = machine._quota_auto_continue._pending

        async def finish_task(task_id):
            task_result_seen.clear()
            origin = {"kind": "task-notification", "taskId": task_id}
            await worker.client.queue.put({
                **user(f"{task_id}-input", "background task finished"), "origin": origin,
            })
            await worker.client.queue.put({
                **result(), "uuid": f"{task_id}-result", "session_id": ctx.session_id,
                "origin": origin,
            })
            await asyncio.wait_for(task_result_seen.wait(), 3)

        try:
            await until(lambda: worker.client.prompts == ["任务"])
            await worker.client.queue.put(user("human-input", "任务"))
            await worker.client.queue.put(assistant("answer", [{"type": "text", "text": "已有进度"}]))
            await worker.client.queue.put({
                "type": "rate_limit_event", "uuid": "quota", "session_id": ctx.session_id,
                "rate_limit_info": {"status": "rejected", "rateLimitType": "five_hour",
                                    "resetsAt": int(time.time()) + 60},
            })
            await until(lambda: any(
                isinstance(event, RateLimitUpdate) and event.reached_type == "five_hour"
                for event in transport.sent))
            await finish_task("during-human")
            assert not runner.done()
            await worker.client.queue.put({
                **result(), "uuid": "human-result", "session_id": ctx.session_id,
                "origin": {"kind": "human"}, "is_error": True, "api_error_status": 429,
                "result": "You've hit your limit",
            })
            await asyncio.wait_for(runner, 5)
            reservation, = pending.values()

            await finish_task("after-human")
            assert list(pending.values()) == [reservation]
        finally:
            if not runner.done():
                runner.cancel()
                await asyncio.gather(runner, return_exceptions=True)
            await sdk.detach_for_shutdown()


@pytest.mark.asyncio
async def test_claude_autonomous_quota_waits_for_its_own_result():
    native = NativeClient()
    native.disconnect = AsyncMock()
    sdk = SdkHandle(WrapperConfig())
    sdk.client = native
    sdk.applied_auto_compact_mode = sdk.auto_compact_mode
    sdk.applied_auto_compact_threshold_tokens = sdk.auto_compact_threshold_tokens
    sdk.applied_effort = sdk.effort
    sdk.refresh_goal = AsyncMock(return_value=None)
    sdk.force_reconnect = AsyncMock(side_effect=AssertionError("must retain the simulated native client"))
    machine, _, ctx = _machine_with_sdk(sdk)
    machine._configure_claude_sdk_callbacks(ctx, sdk)
    project = sdk.background_message_callback
    projected_results = asyncio.Queue()

    async def project_result(message, turn_id):
        await project(message, turn_id)
        if isinstance(message, ResultMessage):
            projected_results.put_nowait(message.origin)

    sdk.background_message_callback = project_result
    sdk._start_message_pump()
    feature = machine._quota_auto_continue
    await machine._handle_set_auto_continue(SetAutoContinue(sid=ctx.key, enabled=True))
    owner = {"kind": "task-notification", "taskId": "own-task"}
    try:
        await native.queue.put({**user("own-task-input", "task finished"), "origin": owner})
        await native.queue.put(assistant("own-answer", [{"type": "text", "text": "已有进度"}]))
        await native.queue.put({
            "type": "rate_limit_event", "uuid": "quota", "session_id": ctx.session_id,
            "rate_limit_info": {"status": "rejected", "rateLimitType": "five_hour",
                                "resetsAt": int(time.time()) + 60},
        })
        await native.queue.put({
            **result(), "session_id": ctx.session_id, "is_error": True, "api_error_status": 429,
            "origin": {"kind": "task-notification", "taskId": "different-task"},
        })
        observed = await asyncio.wait_for(projected_results.get(), 3)
        assert observed["taskId"] == "different-task"
        assert not feature._pending
        await native.queue.put({
            **result(), "session_id": ctx.session_id, "is_error": True,
            "api_error_status": 429, "origin": owner,
        })
        assert await asyncio.wait_for(projected_results.get(), 3) == owner
        assert len(feature._pending) == 1
        sdk.force_reconnect.assert_not_awaited()
    finally:
        await sdk.detach_for_shutdown()


def test_only_the_account_switch_survives_restart(tmp_path):
    path = tmp_path / "claude-auto-continue.json"
    machine = object()
    feature = auto_continue.QuotaAutoContinue(machine, {"default": tmp_path})
    assert not feature.enabled("default")

    # Keep the setting from the previous implementation and discard any
    # previously saved reservations.
    path.write_text(json.dumps({"enabled": True, "pending": [{"sid": "old"}]}), encoding="utf-8")
    feature = auto_continue.QuotaAutoContinue(machine, {"default": tmp_path})
    assert feature.enabled("default")
    assert not feature._pending

    auto_continue._write_enabled(path, False)
    assert json.loads(path.read_text(encoding="utf-8")) == {"enabled": False}


@pytest.mark.asyncio
async def test_recovered_quota_resumes_both_sessions_once(monkeypatch):
    machine, _ = _mk_machine()
    feature = machine._quota_auto_continue
    now = int(time.time())
    for sid in ("first", "second"):
        ctx = _mk_ctx(sid, sid)
        machine.sessions[sid] = ctx
        profile = machine._claude_profile_for_ctx(ctx)
        monkeypatch.setattr(machine, "_handle_get_claude_status", AsyncMock())
        await feature.handle_set(SetAutoContinue(sid=sid, enabled=True))
        await _reserve_claude(feature, ctx, now)

    rate_store = machine._claude_rate_limit_stores[profile.id]
    monkeypatch.setattr(rate_store, "snapshot", lambda: (
        RateLimitUpdate(limit_id="claude", primary={"used_percent": 2}),
    ))
    sent = AsyncMock()
    monkeypatch.setattr(machine, "_handle_query", sent)
    await feature.fire_due()
    await feature.fire_due()

    assert [(call.args[0].sid, call.args[0].prompt) for call in sent.await_args_list] == [
        ("first", "继续"), ("second", "继续"),
    ]


@pytest.mark.asyncio
async def test_claude_cold_resume_retries_after_transient_failure(monkeypatch):
    machine, _ = _mk_machine()
    ctx = _mk_ctx("s1", "native-1")
    machine.sessions[ctx.key] = ctx
    profile = machine._claude_profile_for_ctx(ctx)
    feature = machine._quota_auto_continue
    monkeypatch.setattr(machine, "_handle_get_claude_status", AsyncMock())
    await feature.handle_set(SetAutoContinue(sid=ctx.key, enabled=True))
    now = int(time.time())
    monkeypatch.setattr(auto_continue, "time", SimpleNamespace(time=lambda: now))
    await _reserve_claude(feature, ctx, now)
    rate_store = machine._claude_rate_limit_stores[profile.id]
    monkeypatch.setattr(rate_store, "snapshot", lambda: ())
    machine.sessions.pop(ctx.key)
    async def spawn_once(**_options):
        if spawn.await_count == 1:
            return None
        machine.sessions[ctx.key] = ctx
        return ctx

    spawn = AsyncMock(side_effect=spawn_once)
    sent = AsyncMock()
    monkeypatch.setattr(machine, "_spawn", spawn)
    monkeypatch.setattr(machine, "_handle_query", sent)

    await feature.fire_due()
    await feature.fire_due()
    spawn.assert_awaited_once()
    sent.assert_not_awaited()
    assert feature._pending

    now += 31
    await feature.fire_due()
    await feature.fire_due()
    assert spawn.await_count == 2
    sent.assert_awaited_once()
    assert (sent.await_args.args[0].sid, sent.await_args.args[0].prompt) == (ctx.key, "继续")
    assert not feature._pending


@pytest.mark.asyncio
@pytest.mark.parametrize("auto_first", [True, False])
async def test_cold_auto_resume_and_web_switch_share_one_connection(monkeypatch, auto_first):
    machine, _ = _mk_machine()
    machine.cfg.claude_service_socket = ""
    machine._claude_broker_enabled = False
    sid = "11111111-1111-4111-8111-111111111111"
    ctx = _mk_ctx(sid, sid)
    ctx.cwd = str(machine.cfg.state_dir)
    machine.sessions[sid] = ctx
    feature = machine._quota_auto_continue
    profile = machine._claude_profile_for_ctx(ctx)
    monkeypatch.setattr(machine, "_handle_get_claude_status", AsyncMock())
    await feature.handle_set(SetAutoContinue(sid=sid, enabled=True))
    await _reserve_claude(feature, ctx, int(time.time()))
    machine.sessions.pop(sid)
    monkeypatch.setattr(machine._claude_rate_limit_stores[profile.id], "snapshot", lambda: ())
    monkeypatch.setattr(machine, "_claude_catalog_session_info", lambda *args: SimpleNamespace(cwd=ctx.cwd))
    monkeypatch.setattr(machine, "_claude_transcript_path", lambda *args: None)
    monkeypatch.setattr(machine, "_load_history", AsyncMock())
    monkeypatch.setattr(machine, "_watch_session", AsyncMock())
    monkeypatch.setattr(machine, "_prime_claude_ownership", AsyncMock(return_value=False))
    monkeypatch.setattr(machine, "_schedule_query_queue_drain", Mock())
    connect_started, release_connect, second_resume = (asyncio.Event() for _ in range(3))

    class Client(_FakeClaudeClient):
        created = []

        async def connect(self):
            connect_started.set()
            await release_connect.wait()

    monkeypatch.setattr(sdk_module, "ClaudeSDKClient", Client)
    monkeypatch.setattr(SdkHandle, "preflight", staticmethod(lambda _path: None))
    monkeypatch.setattr(SdkHandle, "refresh_goal", AsyncMock(return_value=None))
    resume = machine._resume_cold_session
    attempts = 0

    async def track_resume(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 2:
            second_resume.set()
        return await resume(*args, **kwargs)

    monkeypatch.setattr(machine, "_resume_cold_session", track_resume)

    async def web_switch():
        await machine._dispatch_incoming_command(SwitchSession(
            session_id=sid, engine="claude", cmd_id="switch", client_id="browser"))
        await machine._command_scheduler.drain()

    actions = (feature.fire_due, web_switch)
    if not auto_first:
        actions = actions[::-1]
    first = asyncio.create_task(actions[0]())
    second = None
    try:
        await asyncio.wait_for(connect_started.wait(), 3)
        second = asyncio.create_task(actions[1]())
        await asyncio.wait_for(second_resume.wait(), 3)
        release_connect.set()
        await asyncio.wait_for(asyncio.gather(first, second), 5)
        assert len(Client.created) == 1
        assert machine.focused_sid == sid
        resident = machine.sessions[sid]
        assert resident.sdk.client is Client.created[0]
        assert [request.prompt for request in resident.queued_queries] == ["继续"]
        assert not feature._pending
    finally:
        tasks = [task for task in (first, second) if task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await machine._command_scheduler.close()
        if resident := machine.sessions.get(sid):
            await resident.sdk.disconnect()


@pytest.mark.asyncio
async def test_disable_while_recovery_is_checking_quota(monkeypatch):
    machine, _ = _mk_machine()
    ctx = _mk_ctx("s1", "native-1")
    machine.sessions[ctx.key] = ctx
    profile = machine._claude_profile_for_ctx(ctx)
    feature = machine._quota_auto_continue
    monkeypatch.setattr(machine, "_handle_get_claude_status", AsyncMock())
    await feature.handle_set(SetAutoContinue(sid=ctx.key, enabled=True))
    await _reserve_claude(feature, ctx)
    sent = AsyncMock()
    monkeypatch.setattr(machine, "_handle_query", sent)

    # With neither a reset time nor fresh quota data, don't guess.
    await feature.fire_due()
    sent.assert_not_awaited()
    assert feature._pending

    rate_store = machine._claude_rate_limit_stores[profile.id]
    monkeypatch.setattr(rate_store, "snapshot", lambda: (
        RateLimitUpdate(limit_id="claude", primary={"used_percent": 2}),
    ))
    scan_started = asyncio.Event()
    original_fire = feature._fire_claude

    async def fire(*args):
        scan_started.set()
        await original_fire(*args)

    monkeypatch.setattr(feature, "_fire_claude", fire)
    async with machine._claude_rate_limit_lock:
        scan = asyncio.create_task(feature.fire_due())
        await scan_started.wait()
        await feature.handle_set(SetAutoContinue(sid=ctx.key, enabled=False))
    await asyncio.wait_for(scan, 3)

    sent.assert_not_awaited()
    assert not feature._pending


@pytest.mark.asyncio
async def test_claude_waits_for_later_human_turn_and_cancels_after_success(monkeypatch):
    machine, _ = _mk_machine()
    ctx = _mk_ctx("s1", "native-1")
    machine.sessions[ctx.key] = ctx
    feature = machine._quota_auto_continue
    monkeypatch.setattr(machine, "_handle_get_claude_status", AsyncMock())
    await feature.handle_set(SetAutoContinue(sid=ctx.key, enabled=True))
    await _reserve_claude(feature, ctx, int(time.time()))
    sent = AsyncMock()
    monkeypatch.setattr(machine, "_handle_query", sent)
    ctx.state = "running"
    await feature.fire_due()
    assert feature._pending

    await feature.settle(ctx, SimpleNamespace(is_error=False), ClaudeQuotaTurn())
    ctx.state = "idle"
    await feature.fire_due()
    sent.assert_not_awaited()
    assert not feature._pending


@pytest.fixture
def claude_quota_transcript(tmp_path, monkeypatch):
    machine, _ = _mk_machine()
    ctx = _mk_ctx(SESSION_ID, SESSION_ID)
    machine.sessions[ctx.key] = ctx
    path = tmp_path / f"{ctx.session_id}.jsonl"
    path.write_bytes(
        _native_claude_row("user", "older-prompt", "上一轮")
        + _native_claude_row("assistant", "earlier", "完成", "older-prompt", "end_turn")
    )
    watch = machine._watch[ctx.key] = _watch(path)
    monkeypatch.setattr(machine, "_claude_transcript_path", lambda *_args, **_kwargs: str(path))
    monkeypatch.setattr(machine, "_push_mirrored_history", AsyncMock())
    monkeypatch.setattr(machine, "_native_session_archived_state", AsyncMock(return_value=False))
    monkeypatch.setattr(machine, "_handle_get_status", AsyncMock())
    monkeypatch.setattr(machine, "_schedule_query_queue_drain", Mock())
    return machine, ctx, path, watch


def _native_claude_row(role, uid, content, parent=None, stop=None, **fields):
    return json.dumps({
        "type": role, "uuid": uid, "parentUuid": parent, "entrypoint": "cli",
        "message": {"role": role, "content": content, "stop_reason": stop},
        **fields,
    }).encode() + b"\n"


@pytest.mark.asyncio
@pytest.mark.parametrize(("outcome", "retires"), [
    ("success", True), ("api-error", False), ("interrupt", True),
    ("interrupt-without-parent", True), ("interrupt-other-turn", False),
    ("interrupt-sdk", False), ("interrupt-without-retry", False),
    ("background", False), ("old-turn", False),
])
async def test_native_claude_foreground_boundary_retires_only_the_old_reservation(
    claude_quota_transcript, outcome, retires,
):
    machine, ctx, path, watch = claude_quota_transcript
    feature = machine._quota_auto_continue
    now = int(time.time())
    await feature.handle_set(SetAutoContinue(sid=ctx.key, enabled=True))
    await _reserve_claude(feature, ctx, now)
    owner = {ProcessIdentity(101, 1001)}
    prompt = _native_claude_row("user", "new", "手动继续", "quota-error")
    tool = _native_claude_row("assistant", "tool", [{"type": "tool_use"}], "new", "tool_use")
    result = _native_claude_row("user", "result", [{"type": "tool_result"}], "tool")
    terminal = _native_claude_row("assistant", "done", "完成", "result", "end_turn")
    if outcome == "api-error":
        terminal = _native_claude_row("assistant", "error", "限额", "result", "end_turn", isApiErrorMessage=True)
    elif outcome == "interrupt":
        terminal = _native_claude_row("user", "stop", "[Request interrupted by user]", "result")
    elif outcome == "interrupt-without-parent":
        terminal = _native_claude_row("user", "stop", [{
            "type": "text", "text": "[Request interrupted by user for tool use]",
        }])
    elif outcome == "interrupt-other-turn":
        terminal = _native_claude_row("user", "stop", "[Request interrupted by user]", "older-prompt")
    elif outcome == "interrupt-sdk":
        terminal = _native_claude_row("user", "stop", "[Request interrupted by user]", "result",
                                      entrypoint="sdk-py", promptSource="sdk")
    elif outcome == "interrupt-without-retry":
        prompt = tool = result = b""
        terminal = _native_claude_row("user", "stop", "[Request interrupted by user]")
    elif outcome == "background":
        terminal = _native_claude_row("user", "task", "<task-notification>完成</task-notification>", "result", isMeta=True)
        terminal += _native_claude_row("assistant", "done", "后台结束", "task", "end_turn")
    elif outcome == "old-turn":
        terminal = _native_claude_row("assistant", "done", "上一轮", "older-prompt", "end_turn")

    with path.open("ab") as stream:
        stream.write(prompt + tool + result + terminal[:30])
    await machine._poll_claude_watch(ctx.key, watch, owner, now, ownership_scan_complete=True)
    assert ctx.write_state == "read_only" and feature._pending
    with path.open("ab") as stream:
        stream.write(terminal[30:])
    await machine._poll_claude_watch(ctx.key, watch, set(), now, ownership_scan_complete=True)
    assert ctx.write_state == "writable"
    assert bool(feature._pending) is not retires
    await feature.fire_due()
    assert [query.prompt for query in ctx.queued_queries] == ([] if retires else ["继续"])


@pytest.mark.asyncio
@pytest.mark.parametrize("at", ["cold", "queued", "native-write"])
@pytest.mark.parametrize("boundary", ["success", "rewind", "stop"])
async def test_cli_boundary_cancels_cold_or_queued_claude_resume(
    claude_quota_transcript, at, boundary, monkeypatch,
):
    machine, ctx, path, watch = claude_quota_transcript
    feature = machine._quota_auto_continue
    now = int(time.time())
    await feature.handle_set(SetAutoContinue(sid=ctx.key, enabled=True))
    await _reserve_claude(feature, ctx, now)
    if at == "cold":
        machine.sessions.pop(ctx.key)
        machine._watch.pop(ctx.key)
        spawn = AsyncMock(return_value=ctx)
        monkeypatch.setattr(machine, "_resume_cold_session", spawn)
    else:
        await feature.fire_due()
        automatic, = ctx.queued_queries
        await machine._handle_query(Query(
            sid=ctx.key, prompt="手动排队", msg_id="manual", delivery="queue",
            cmd_id="manual", client_id="browser",
        ))
    with path.open("ab") as stream:
        if boundary == "rewind":
            stream.write(json.dumps({
                "type": "last-prompt", "explicit": True, "rewound": True, "leafUuid": None,
            }).encode() + b"\n")
        else:
            stream.write(_native_claude_row("user", "new", "手动继续"))
            if boundary == "stop":
                stream.write(_native_claude_row("user", "stop", "[Request interrupted by user]", "new"))
            else:
                stream.write(_native_claude_row("assistant", "done", "完成", "new", "end_turn"))
    if at == "cold":
        await feature.fire_due()
        spawn.assert_not_awaited()
        assert not feature._pending
        return
    if at == "native-write":
        with pytest.raises(ContinuationCancelled):
            feature.begin_submission(ctx, automatic)
    await machine._poll_claude_watch(ctx.key, watch, set(), now, ownership_scan_complete=True)
    assert [query.msg_id for query in ctx.queued_queries] == ["manual"]


@pytest.mark.asyncio
@pytest.mark.parametrize("recovery", ["schedule", "new-observation"])
async def test_claude_weekly_exhaustion_holds_five_hour_reservation(claude_quota_transcript, tmp_path, monkeypatch, recovery):
    machine, ctx, _, _ = claude_quota_transcript
    feature = machine._quota_auto_continue
    profile = machine._claude_profile_for_ctx(ctx)
    store = machine._claude_rate_limit_stores[profile.id] = ClaudeRateLimitStore(tmp_path / "quota")
    observed = now = int(time.time())
    short_reset, weekly_reset = observed + 60, observed + 86_400
    await feature.handle_set(SetAutoContinue(sid=ctx.key, enabled=True))
    store.observe(_unified_event(observed, status="rejected", resetsAt=short_reset, unifiedWindows={
        "five_hour": {"utilization": 1, "resetsAt": short_reset},
        "seven_day": {"utilization": 1, "resetsAt": weekly_reset},
    }).rate_limit_info, now=observed)
    await _reserve_claude(feature, ctx, short_reset)
    snapshot = store.snapshot
    monkeypatch.setattr(store, "snapshot", lambda: snapshot(now=now))
    monkeypatch.setattr(auto_continue, "time", SimpleNamespace(time=lambda: now))

    now = short_reset + 1
    blocked, = snapshot(now=now)
    assert not blocked.reached_type and blocked.secondary.used_percent == 100
    await feature.fire_due()
    assert feature._pending and not ctx.queued_queries

    if recovery == "schedule":
        now = weekly_reset + 1
    else:
        now += 60
        store.observe(_unified_event(now, rateLimitType="seven_day", resetsAt=weekly_reset, unifiedWindows={
            "seven_day": {"utilization": 0.999, "resetsAt": weekly_reset},
        }).rate_limit_info, now=now)
        available, = snapshot(now=now)
        assert not available.reached_type and available.secondary.used_percent == 100
        reloaded = machine._claude_rate_limit_stores[profile.id] = ClaudeRateLimitStore(tmp_path / "quota")
        reloaded_snapshot = reloaded.snapshot
        monkeypatch.setattr(reloaded, "snapshot", lambda: reloaded_snapshot(now=now))
    await feature.fire_due()
    await feature.fire_due()
    assert not feature._pending and [query.prompt for query in ctx.queued_queries] == ["继续"]


def codex_windows(now, *, short=100, weekly=20, limit_id="codex", reached=None):
    return [{
        "limit_id": limit_id, "rate_limit_reached_type": reached,
        "primary": {"used_percent": weekly, "window_duration_mins": 10080, "resets_at": now + 1000},
        # The native 5h window is deliberately not in the primary slot.
        "secondary": {"used_percent": short, "window_duration_mins": 300, "resets_at": now + 60},
    }]


def test_codex_account_quota_falls_back_only_to_unambiguous_legacy_data():
    now = int(time.time())
    named, = codex_windows(now)
    legacy, = codex_windows(now, short=5, limit_id=None)
    spark, = codex_windows(now, limit_id="codex_bengalfox")
    select_quota = auto_continue.codex_quota_window

    assert select_quota([legacy, spark]) == (legacy, legacy["secondary"])
    assert select_quota([legacy, named, spark]) == (named, named["secondary"])
    assert select_quota([spark]) is None
    assert select_quota([legacy, {**legacy, "secondary": None}, spark]) is None
    assert select_quota([legacy, {**named, "secondary": None}, spark]) is None


class _QuotaCodexSdk(_RunTurnSdk):
    thread_id = "codex-session"

    def __init__(self, now, mode):
        super().__init__()
        self.mode = mode
        self.prompts = []
        self.limits = codex_windows(
            now, short=0 if mode == "weekly" else 100,
            weekly=100 if mode in {"weekly", "both-windows"} else 20,
            limit_id={"model-only": "model-only", "legacy-account": None}.get(mode, "codex"),
            reached="workspace_owner_credits_depleted" if mode == "credits" else None,
        )
        if mode in {"unrelated-weekly-full", "legacy-account"}:
            self.limits += codex_windows(now, short=0, weekly=100, limit_id="codex_bengalfox")
        self.last_goal = None
        if mode.startswith("goal-spontaneous"):
            self.last_goal = {
                "threadId": self.thread_id, "objective": "完成任务", "status": "usageLimited",
                "engine": "codex", "tokensUsed": 100, "timeUsedSeconds": 5, "createdAt": now,
            }
        self.get_rate_limits = AsyncMock(side_effect=lambda: self.limits)
        self.turn_history_revision = 0
        self.quota_turns = [
            {"id": "native-1", "status": "failed"},
            {"id": "native-0", "status": "failed"},
        ]

    async def _request(self, method, params):
        assert method == "thread/turns/list" and params["threadId"] == self.thread_id
        start = int(params["cursor"] or 0)
        end = start + params["limit"]
        return {"data": list(self.quota_turns[start:end]),
                "nextCursor": str(end) if end < len(self.quota_turns) else None}

    async def quota_continuation_superseded(self, interrupted_turn_id):
        return await CodexHandle.quota_continuation_superseded(self, interrupted_turn_id)

    def cached_rate_limits(self):
        return self.limits

    async def get_status(self):
        return {"thread": {"thread_id": self.thread_id}, "runtime": {}, "context": {}, "rate_limits": self.limits}

    async def set_goal(self, *, objective=None, status=None, token_budget=None):
        pytest.fail("Auto-continue must leave native Goal state alone")

    async def query(self, prompt, images=None, *, client_user_message_id=None, before_submit=None):
        if before_submit is not None:
            before_submit()
        self.prompts.append(prompt)
        return f"native-{len(self.prompts)}"

    async def receive_response(self):
        turn_id = f"native-{len(self.prompts)}"
        if self.mode != "pre-exhausted":
            method, content = {
                "reasoning-only": ("item/reasoning/summaryTextDelta", {"delta": "已核对上下文"}),
                "empty-reasoning": ("item/reasoning/summaryPartAdded", {}),
                "plan-text-only": ("item/plan/delta", {"delta": "先检查项目"}),
                "plan-only": ("turn/plan/updated", {"plan": [
                    {"step": "先检查项目", "status": "inProgress"},
                ]}),
            }.get(self.mode, ("item/agentMessage/delta", {"delta": "第一部分已完成"}))
            yield {"method": method, "params": {
                "turnId": turn_id, "itemId": f"output-{turn_id}", **content,
            }}
        if self.mode == "retry-success":
            yield {"method": "error", "params": {
                "turnId": turn_id, "willRetry": True, "error": {"codexErrorInfo": "usageLimitExceeded"},
            }}
        status, error = "failed", {"codexErrorInfo": "usageLimitExceeded"}
        if (len(self.prompts) > 1 or self.prompts == ["继续"]
                or self.mode in {"natural", "retry-success", "goal-spontaneous-success"}):
            status, error = "completed", None
        elif self.mode == "interrupted":
            status, error = "interrupted", None
        elif self.mode == "unrelated":
            error = {"codexErrorInfo": "serverOverloaded"}
        elif self.mode == "error-event":
            yield {"method": "error", "params": {
                "turnId": turn_id, "error": error, "willRetry": False,
            }}
            error = {"message": "Provider quota rejected this request"}
        yield {"method": "turn/completed", "params": {"turn": {
            "id": turn_id, "status": status, "error": error,
        }}}


@pytest.mark.asyncio
@pytest.mark.parametrize("later_stop", [False, True])
async def test_codex_quota_retry_binds_final_native_turn_after_repeated_compaction(
    monkeypatch, later_stop,
):
    machine, transport = _mk_machine()
    now = int(time.time())
    sdk = _QuotaCodexSdk(now, "limit")
    ctx = _mk_ctx(sdk.thread_id, sdk.thread_id)
    ctx.engine, ctx.sdk = "codex", sdk
    machine.sessions[ctx.key] = ctx
    feature = machine._quota_auto_continue
    machine.cfg.turn_reader_queue_cap = 16
    handle = CodexHandle(machine.cfg)
    handle.thread_id = ctx.session_id
    handle.turn_id, handle.turn_active = "native-1", True
    handle.remember_owned_turn_id(handle.turn_id)
    handle._open_managed_stream()

    async def notify(method, turn_id, **params):
        await handle._dispatch({
            "method": method,
            "params": {"threadId": handle.thread_id, "turnId": turn_id, **params},
        })

    async def native_stream():
        for before, after in (("native-1", "native-2"), ("native-2", "native-3")):
            await notify("thread/compacted", before)
            await notify("turn/completed", before, turn={"id": before, "status": "interrupted"})
            await notify("turn/started", after, turn={"id": after})
            await notify("item/completed", after, item={
                "id": f"answer-{after}", "type": "agentMessage", "text": "continued after compaction",
            })
        await notify("turn/completed", "native-3", turn={
            "id": "native-3", "status": "failed", "error": {"codexErrorInfo": "usageLimitExceeded"},
        })
        async for frame in handle.receive_response():
            yield frame

    monkeypatch.setattr(sdk, "receive_response", native_stream)
    monkeypatch.setattr(machine, "_prime_codex_ownership", AsyncMock(return_value=False))
    monkeypatch.setattr(machine, "_read_codex_restart_state_for_ctx", lambda _ctx: None)
    monkeypatch.setattr(machine, "_schedule_query_queue_drain", Mock())
    await feature.handle_set(SetAutoContinue(sid=ctx.key, enabled=True))
    ctx.state, ctx.active_msg_id = "running", "human"
    await asyncio.wait_for(machine._run_turn(ctx, "任务"), 3)

    terminal = next(event for event in transport.sent if isinstance(event, TurnEnd))
    assert terminal.turn_id == "native-1" and terminal.result.is_error
    reservation, = feature._pending.values()
    assert reservation.codex_interrupted_turn_id == "native-3"
    sdk.quota_turns = [
        {"id": "native-3", "status": "failed"},
        {"id": "native-2", "status": "interrupted"},
        {"id": "native-1", "status": "interrupted"},
    ]
    if later_stop:
        sdk.quota_turns.insert(0, {"id": "manual-stop", "status": "interrupted"})
    sdk.limits = codex_windows(now + 61, short=3)
    monkeypatch.setattr(auto_continue, "time", SimpleNamespace(time=lambda: now + 61))
    await feature.fire_due()
    assert [query.prompt for query in ctx.queued_queries] == ([] if later_stop else ["继续"])
    assert not feature._pending


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", [
    "newer-success", "paged-success", "older-success", "newer-failure", "unknown-anchor",
    "newer-stop", "older-stop", "interrupted-anchor", "completed-anchor",
])
async def test_cold_codex_resume_uses_original_native_turn(monkeypatch, outcome):
    machine, _ = _mk_machine()
    feature = machine._quota_auto_continue
    now = int(time.time())
    sdk = _QuotaCodexSdk(now, "limit")
    ctx = _mk_ctx(sdk.thread_id, sdk.thread_id)
    ctx.engine, ctx.sdk = "codex", sdk
    machine.sessions[ctx.key] = ctx
    await feature.handle_set(SetAutoContinue(sid=ctx.key, enabled=True))
    await feature.settle_codex(ctx, "native-1")
    machine.sessions.pop(ctx.key)

    anchor = {"id": "native-1", "status": "failed"}
    complete = {"id": "manual", "status": "completed"}
    stopped = {"id": "manual-stop", "status": "interrupted"}
    retry_failed = {"id": "manual-failed", "status": "failed"}
    sdk.quota_turns = {
        "newer-success": [retry_failed, complete, anchor],
        "paged-success": [{"id": f"retry-{i}", "status": "failed"} for i in range(33)] + [complete, anchor],
        "older-success": [anchor, complete],
        "newer-failure": [retry_failed, anchor, complete],
        "unknown-anchor": [complete],
        "newer-stop": [stopped, anchor],
        "older-stop": [anchor, stopped],
        "interrupted-anchor": [{**anchor, "status": "interrupted"}],
        "completed-anchor": [{**anchor, "status": "completed"}],
    }[outcome]
    sdk.limits = codex_windows(now + 61, short=3)

    async def open_session(_sid, **_options):
        machine.sessions[ctx.key] = ctx
        return ctx

    monkeypatch.setattr(machine, "_resume_cold_session", AsyncMock(side_effect=open_session))
    monkeypatch.setattr(machine, "_schedule_query_queue_drain", Mock())
    monkeypatch.setattr(auto_continue, "time", SimpleNamespace(time=lambda: now + 61))
    await feature.fire_due()
    machine._resume_cold_session.assert_awaited_once()
    assert bool(feature._pending) is (outcome == "unknown-anchor")
    expected = ["继续"] if outcome in {
        "older-success", "newer-failure", "older-stop", "interrupted-anchor",
    } else []
    assert [query.prompt for query in ctx.queued_queries] == expected


@pytest.fixture
def native_codex_archive(monkeypatch, tmp_path, _active_codex_catalog):
    path = tmp_path / "state_5.sqlite"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, archived INTEGER)")

    def set_archived(value: bool | None) -> None:
        with closing(sqlite3.connect(path)) as db, db:
            if value is None:
                db.execute("DELETE FROM threads")
            else:
                db.execute("INSERT OR REPLACE INTO threads VALUES (?, ?)",
                           (_QuotaCodexSdk.thread_id, int(value)))

    set_archived(False)
    monkeypatch.setattr(
        machine_module, "codex_thread_archive_states", codex_sessions.codex_thread_archive_states,
    )
    monkeypatch.setattr(machine_module.WrapperMachine, "_codex_home", lambda *_: str(tmp_path))
    return set_archived


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["before-resume", "during-resume", "sidebar", "unknown"])
async def test_codex_auto_continue_obeys_native_archive_before_admission(
    monkeypatch, native_codex_archive, stage,
):
    machine, _ = _mk_machine()
    feature = machine._quota_auto_continue
    now = int(time.time())
    sdk = _QuotaCodexSdk(now, "limit")
    ctx = _mk_ctx(sdk.thread_id, sdk.thread_id)
    ctx.engine, ctx.sdk = "codex", sdk
    machine.sessions[ctx.key] = ctx
    await feature.handle_set(SetAutoContinue(sid=ctx.key, enabled=True))
    await feature.settle_codex(ctx, "native-1")
    assert feature._pending
    machine.sessions.pop(ctx.key)

    async def resume(*_args, **_options):
        if stage == "during-resume":
            native_codex_archive(True)
        machine.sessions[ctx.key] = ctx
        return ctx

    native_resume = AsyncMock(side_effect=resume)
    monkeypatch.setattr(machine, "_resume_cold_session", native_resume)
    monkeypatch.setattr(machine, "_schedule_query_queue_drain", Mock())
    sdk.limits = codex_windows(now + 61, short=3)
    monkeypatch.setattr(auto_continue, "time", SimpleNamespace(time=lambda: now + 61))

    if stage == "sidebar":
        profile = machine._codex_profile_for_ctx(ctx)
        machine._codex_sidebar_archive_states[(profile.id, ctx.session_id)] = False
        native_codex_archive(True)
        await machine._poll_codex_sidebar_archive_states()
        native_codex_archive(False)
    elif stage != "during-resume":
        native_codex_archive(None if stage == "unknown" else True)

    await feature.fire_due()
    assert native_resume.await_count == int(stage == "during-resume")
    assert not ctx.queued_queries and not sdk.prompts
    assert bool(feature._pending) is (stage == "unknown")
    if stage == "unknown":
        native_codex_archive(False)
        monkeypatch.setattr(auto_continue, "time", SimpleNamespace(time=lambda: now + 100))
        await feature.fire_due()
        native_resume.assert_awaited_once()
        assert [query.prompt for query in ctx.queued_queries] == ["继续"]
        assert not feature._pending


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["rollout", "native-notification", "native-stop", "native-archive"])
async def test_codex_native_change_while_waiting_to_write_retires_queue(
    monkeypatch, tmp_path, native_codex_archive, source,
):
    machine, transport = _mk_machine()
    feature = machine._quota_auto_continue
    now = int(time.time())
    sdk = _QuotaCodexSdk(now, "limit")
    ctx = _mk_ctx(sdk.thread_id, sdk.thread_id)
    ctx.engine, ctx.sdk = "codex", sdk
    machine.sessions[ctx.key] = ctx
    rollout = tmp_path / "session.jsonl"
    if source == "rollout":
        rollout.write_bytes(_codex_rollout_event("task_started", "native-1"))
    monkeypatch.setattr(machine, "_codex_rollout_for_wire", lambda _sid: str(rollout) if rollout.exists() else None)
    monkeypatch.setattr(machine, "_watch_session", AsyncMock())
    monkeypatch.setattr(machine, "_prime_codex_ownership", AsyncMock(return_value=False))
    await feature.handle_set(SetAutoContinue(sid=ctx.key, enabled=True))
    await feature.settle_codex(ctx, "native-1")
    sdk.limits = codex_windows(now + 61, short=3)
    monkeypatch.setattr(auto_continue, "time", SimpleNamespace(time=lambda: now + 61))

    waiting, release = asyncio.Event(), asyncio.Event()
    native_query = sdk.query

    async def pause_native_write(*args, **kwargs):
        waiting.set()
        await release.wait()
        return await native_query(*args, **kwargs)

    monkeypatch.setattr(sdk, "query", pause_native_write)
    await feature.fire_due()
    drain = ctx.queued_query_drain_task
    try:
        await asyncio.wait_for(waiting.wait(), 3)
        if source == "rollout":
            with rollout.open("ab") as stream:
                stream.write(_codex_rollout_event("task_started", "manual"))
                stream.write(_codex_rollout_event("task_complete", "manual"))
        elif source in {"native-notification", "native-stop"}:
            sdk.turn_history_revision += 1
        else:
            native_codex_archive(True)
        if source != "native-archive":
            status = "interrupted" if source == "native-stop" else "completed"
            sdk.quota_turns.insert(0, {"id": "manual", "status": status})
        release.set()
        await asyncio.wait_for(drain, 3)
        assert not sdk.prompts and not ctx.queued_queries and not feature._pending
        assert not any(isinstance(event, UserMsg) for event in transport.sent)
    finally:
        release.set()
        for task in (ctx.turn_task, drain):
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_codex_retained_continuation_can_be_edited_after_stale_preflight(monkeypatch):
    machine, _ = _mk_machine()
    feature = machine._quota_auto_continue
    now = int(time.time())
    sdk = _QuotaCodexSdk(now, "limit")
    ctx = _mk_ctx(sdk.thread_id, sdk.thread_id)
    ctx.engine, ctx.sdk = "codex", sdk
    machine.sessions[ctx.key] = ctx
    monkeypatch.setattr(machine, "_schedule_query_queue_drain", Mock())
    monkeypatch.setattr(machine, "_codex_rollout_for_wire", lambda _sid: None)
    await feature.handle_set(SetAutoContinue(sid=ctx.key, enabled=True))
    await feature.settle_codex(ctx, "native-1")
    sdk.limits = codex_windows(now + 61, short=3)
    monkeypatch.setattr(auto_continue, "time", SimpleNamespace(time=lambda: now + 61))
    await feature.fire_due()
    original, = ctx.queued_queries
    assert isinstance(original, ContinuationQuery)

    reader = sdk._reader_task = asyncio.create_task(asyncio.Event().wait())
    try:
        assert await feature.prepare_codex_submission(ctx, original)
        sdk.turn_history_revision += 1
        with pytest.raises(ContinuationCancelled):
            feature.begin_submission(ctx, original)
        original.release_unsubmitted_attempt()

        edited = await machine._handle_update_queued_query(UpdateQueuedQuery(
            sid=ctx.key, msg_id=original.msg_id, prompt="继续并核对结果",
            cmd_id="edit-continue", client_id="browser",
        ))
        assert edited.updated
        replacement, = ctx.queued_queries
        assert isinstance(replacement, ContinuationQuery)
        assert replacement.msg_id == original.msg_id and replacement.prompt == "继续并核对结果"
        assert replacement._reservation == original._reservation
        assert ctx.queued_query_bytes == machine._queued_query_size(replacement)
        with pytest.raises(ContinuationCancelled):
            feature.begin_submission(ctx, replacement)
        assert await feature.prepare_codex_submission(ctx, replacement)
        feature.begin_submission(ctx, replacement)
    finally:
        reader.cancel()
        await asyncio.gather(reader, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("switch_at", ["before-preflight", "before-write", "never"])
async def test_codex_queued_continuation_stays_bound_to_original_account(monkeypatch, tmp_path, switch_at):
    machine, transport = _mk_machine()
    feature = machine._quota_auto_continue
    now = int(time.time())
    sdk = _QuotaCodexSdk(now, "natural")
    sdk.using_daemon_proxy = True
    ctx = _mk_ctx(sdk.thread_id, sdk.thread_id)
    ctx.engine, ctx.sdk = "codex", sdk
    previous_epoch, replacement_epoch = "a" * 32, "b" * 32
    ctx.codex_daemon_epoch = previous_epoch
    machine.sessions[ctx.key] = ctx
    marker = tmp_path / "codex-restart.json"
    monkeypatch.setattr(machine, "_codex_daemon_restart_path", marker)
    monkeypatch.setattr(machine, "_codex_legacy_daemon_restart_path", marker)
    write_restart_state(marker, epoch=previous_epoch, phase="ready")
    monkeypatch.setattr(machine, "_watch_session", AsyncMock())
    monkeypatch.setattr(machine, "_prime_codex_ownership", AsyncMock(return_value=False))

    await feature.handle_set(SetAutoContinue(sid=ctx.key, enabled=True))
    await feature.settle_codex(ctx, "native-1")
    sdk.limits = codex_windows(now + 61, short=3)
    monkeypatch.setattr(auto_continue, "time", SimpleNamespace(time=lambda: now + 61))
    schedule = machine._schedule_query_queue_drain
    monkeypatch.setattr(machine, "_schedule_query_queue_drain", Mock())
    await feature.fire_due()
    assert not feature._pending and not sdk.prompts
    assert [entry.prompt for entry in ctx.queued_queries] == ["继续"]

    expected_prompts = ["继续"] if switch_at == "never" else []
    if switch_at == "before-preflight":
        write_restart_state(marker, epoch=replacement_epoch, phase="ready")
        # A normal deferred query still runs after the same account handoff.
        manual = Query(sid=ctx.key, prompt="手动消息", msg_id="manual", delivery="queue",
                       cmd_id="manual", client_id="browser")
        await machine._handle_query(manual)
        expected_prompts = ["手动消息"]

    waiting_to_write, release_write = asyncio.Event(), asyncio.Event()
    native_query = sdk.query

    async def block_before_write(*args, **kwargs):
        waiting_to_write.set()
        await release_write.wait()
        return await native_query(*args, **kwargs)

    if switch_at == "before-write":
        monkeypatch.setattr(sdk, "query", block_before_write)
    schedule(ctx)
    drain = ctx.queued_query_drain_task
    assert drain is not None
    try:
        if switch_at == "before-write":
            await asyncio.wait_for(waiting_to_write.wait(), 3)
            # The context still points to the old generation. The native-write
            # guard must also consult the restart hook's current marker.
            assert ctx.codex_daemon_epoch == previous_epoch
            write_restart_state(marker, epoch=replacement_epoch, phase="restarting")
            release_write.set()
        await asyncio.wait_for(drain, 3)
        await until(lambda: ctx.turn_task is None)
        assert sdk.prompts == expected_prompts
        assert [event.prompt for event in transport.sent if isinstance(event, UserMsg)] == expected_prompts
        assert ctx.state == "idle" and not ctx.queued_queries and not feature._pending
        assert not ctx.queued_query_starting_msg_id and machine._queued_query_count == 0
        assert sdk.reconnects == int(switch_at == "before-preflight")
    finally:
        release_write.set()
        for task in (ctx.turn_task, drain):
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_disable_cancels_queued_automatic_prompts_only_for_the_account(monkeypatch, tmp_path):
    monkeypatch.setenv("CC_REMOTE_CODEX_PROFILES_JSON", json.dumps({
        "primary": {"label": "Primary", "home": str(tmp_path / "primary"), "default": True},
        "other": {"label": "Other", "home": str(tmp_path / "other")},
    }))
    machine, _ = _mk_machine()
    feature = machine._quota_auto_continue
    now = int(time.time())
    targets = []
    for profile in ("primary", "primary", "other"):
        sdk = _QuotaCodexSdk(now, "natural")
        sdk.thread_id = str(uuid4())
        sid = machine._codex_profiles.wire_session_id(profile, sdk.thread_id)
        ctx = _mk_ctx(sid, sdk.thread_id)
        ctx.engine, ctx.sdk, ctx.codex_profile_id = "codex", sdk, profile
        machine.sessions[sid] = ctx
        targets.append(ctx)
        await feature.handle_set(SetAutoContinue(sid=sid, enabled=True))
        await feature.settle_codex(ctx, "native-1")
        sdk.limits = codex_windows(now + 61, short=3)

    monkeypatch.setattr(auto_continue, "time", SimpleNamespace(time=lambda: now + 61))
    monkeypatch.setattr(machine, "_schedule_query_queue_drain", Mock())
    await feature.fire_due()
    assert not feature._pending
    assert all(isinstance(ctx.queued_queries[0], ContinuationQuery) for ctx in targets)
    first, second, other = targets
    ordinary = Query(sid=second.key, prompt="继续", msg_id="manual", delivery="queue",
                     cmd_id="manual", client_id="browser")
    await machine._handle_query(ordinary)
    other_queued = other.queued_queries[0]

    report = await feature.handle_set(SetAutoContinue(sid=first.key, enabled=False))
    assert report.auto_continue_enabled is False
    assert not first.queued_queries and second.queued_queries == [ordinary]
    assert other.queued_queries == [other_queued] and feature.enabled("other", "codex")
    assert machine._queued_query_count == 2
    assert machine._queued_query_bytes == second.queued_query_bytes + other.queued_query_bytes


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["admission", "native-preflight", "awaiting-receipt"])
async def test_disable_respects_the_native_submission_boundary(monkeypatch, stage):
    machine, transport = _mk_machine()
    feature = machine._quota_auto_continue
    now = int(time.time())
    sdk = _QuotaCodexSdk(now, "natural")
    ctx = _mk_ctx(sdk.thread_id, sdk.thread_id)
    ctx.engine, ctx.sdk = "codex", sdk
    machine.sessions[ctx.key] = ctx
    await feature.handle_set(SetAutoContinue(sid=ctx.key, enabled=True))
    await feature.settle_codex(ctx, "native-1")
    sdk.limits = codex_windows(now + 61, short=3)
    monkeypatch.setattr(auto_continue, "time", SimpleNamespace(time=lambda: now + 61))
    monkeypatch.setattr(machine, "_watch_session", AsyncMock())
    sdk.interrupt = AsyncMock()

    paused, release = asyncio.Event(), asyncio.Event()
    native_query = sdk.query

    async def block_admission(_sid):
        if stage == "admission" and asyncio.current_task() is ctx.queued_query_drain_task:
            paused.set()
            await release.wait()
        return False

    async def block_native_query(*args, **kwargs):
        if stage == "native-preflight":
            paused.set()
            await release.wait()
        turn_id = await native_query(*args, **kwargs)
        if stage == "awaiting-receipt":
            paused.set()
            await release.wait()
        return turn_id

    monkeypatch.setattr(machine, "_prime_codex_ownership", block_admission)
    monkeypatch.setattr(sdk, "query", block_native_query)
    await feature.fire_due()
    drain = ctx.queued_query_drain_task
    assert drain is not None
    submitted = stage == "awaiting-receipt"
    try:
        await asyncio.wait_for(paused.wait(), 3)
        assert len(ctx.queued_queries) == 1 and ctx.queued_query_starting_msg_id
        report = await feature.handle_set(SetAutoContinue(sid=ctx.key, enabled=False))
        assert report.auto_continue_enabled is False
        assert bool(ctx.queued_queries) is submitted
        # Turning the preference back on cannot revive the cancelled input.
        await feature.handle_set(SetAutoContinue(sid=ctx.key, enabled=True))
        release.set()
        await asyncio.wait_for(drain, 3)
        await until(lambda: ctx.turn_task is None)
        assert sdk.prompts == (["继续"] if submitted else [])
        assert sum(isinstance(event, UserMsg) for event in transport.sent) == int(submitted)
        assert ctx.state == "idle" and not ctx.queued_queries and not feature._pending
        sdk.interrupt.assert_not_awaited()
    finally:
        release.set()
        for task in (ctx.turn_task, drain):
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("proxy", [False, True], ids=["stdio", "proxy"])
async def test_codex_drops_cancelled_continuation_after_waiting_for_write_lock(tmp_path, proxy):
    handle = CodexHandle(WrapperConfig(), daemon_mode="off", codex_home=str(tmp_path))
    handle.thread_id, handle.model = "test-thread", "gpt-test"
    handle._using_daemon_proxy = proxy
    handle.proc = SimpleNamespace(stdin=SimpleNamespace(write=Mock(), drain=AsyncMock()), returncode=None)
    command = ContinuationQuery(sid=handle.thread_id, prompt="继续", msg_id="auto")

    async with handle._send_lock:
        query = asyncio.create_task(handle.query(command.prompt, before_submit=command.begin_submission))
        await until(lambda: bool(handle._pending))
        assert command.cancel()
    with pytest.raises(ContinuationCancelled):
        await asyncio.wait_for(query, 3)

    handle.proc.stdin.write.assert_not_called()
    assert not handle.turn_active and not handle.turn_start_pending and not handle._pending


@pytest.mark.asyncio
async def test_claude_service_drops_cancelled_continuation_before_ipc_write():
    sdk = SdkHandle(WrapperConfig())
    client = RemoteClient("unused.sock", options=None, metadata={})
    client.id = "worker"
    connection = client.connection
    connection.writer = SimpleNamespace(write=Mock(), drain=AsyncMock())
    connection.task = asyncio.get_running_loop().create_future()
    sdk.client, sdk.next_turn_id = client, "auto"
    sdk._start_message_pump()
    command = ContinuationQuery(sid=SESSION_ID, prompt="继续", msg_id="auto")
    try:
        async with connection.lock:
            query = asyncio.create_task(sdk.query(command.prompt, before_submit=command.begin_submission))
            await until(lambda: bool(connection.pending))
            assert command.cancel()
        with pytest.raises(ContinuationCancelled):
            await asyncio.wait_for(query, 3)
        connection.writer.write.assert_not_called()
        assert not connection.pending and not sdk._turn_active
    finally:
        connection.task.cancel()
        sdk._message_pump_task.cancel()
        await asyncio.gather(sdk._message_pump_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_claude_broker_drops_cancelled_continuation_before_command_write(monkeypatch):
    client = BrokerClient("unused.sock")
    writer = SimpleNamespace(write=Mock(), close=Mock(), wait_closed=AsyncMock())
    connecting, connected = asyncio.Event(), asyncio.Event()
    command = ContinuationQuery(sid=SESSION_ID, prompt="继续", msg_id="auto")

    async def open_socket():
        connecting.set()
        await connected.wait()
        return object(), writer

    monkeypatch.setattr(client, "_connect", open_socket)
    query = asyncio.create_task(client.send(SESSION_ID, command.prompt, before_submit=command.begin_submission))
    try:
        await asyncio.wait_for(connecting.wait(), 3)
        assert command.cancel()
    finally:
        connected.set()
    with pytest.raises(ContinuationCancelled):
        await asyncio.wait_for(query, 3)
    writer.write.assert_not_called()
    writer.wait_closed.assert_awaited_once()


@pytest.mark.asyncio
async def test_manual_retry_cancels_only_the_queued_automatic_prompt(monkeypatch):
    machine, transport = _mk_machine()
    now = int(time.time())
    sdk = _QuotaCodexSdk(now, "natural")
    ctx = _mk_ctx(sdk.thread_id, sdk.thread_id)
    ctx.engine, ctx.sdk = "codex", sdk
    machine.sessions[ctx.key] = ctx
    monkeypatch.setattr(machine, "_watch_session", AsyncMock())
    monkeypatch.setattr(machine, "_prime_codex_ownership", AsyncMock(return_value=False))
    feature = machine._quota_auto_continue
    await feature.handle_set(SetAutoContinue(sid=ctx.key, enabled=True))
    await feature.settle_codex(ctx, "native-1")
    sdk.limits = codex_windows(now + 61, short=3)
    monkeypatch.setattr(auto_continue, "time", SimpleNamespace(time=lambda: now + 61))

    drain_entered, release_drain = asyncio.Event(), asyncio.Event()
    original_refresh = machine._refresh_btw_availability

    async def pause_queue_worker(target):
        if asyncio.current_task() is target.queued_query_drain_task:
            drain_entered.set()
            await release_drain.wait()
        return await original_refresh(target)

    monkeypatch.setattr(machine, "_refresh_btw_availability", pause_queue_worker)
    await feature.fire_due()
    drain = ctx.queued_query_drain_task
    assert drain is not None
    try:
        await asyncio.wait_for(drain_entered.wait(), 3)
        assert [entry.prompt for entry in ctx.queued_queries] == ["继续"]
        assert not feature._pending and not sdk.prompts

        manual = Query(sid=ctx.key, prompt="继续", msg_id="user-queued", delivery="queue",
                       cmd_id="user-queued", client_id="browser")
        assert await machine._handle_query(manual) is None
        assert await machine._handle_query(Query(
            sid=ctx.key, prompt="手动重试", msg_id="manual-retry",
        )) is None
        await asyncio.wait_for(ctx.turn_task, 3)
        assert any(isinstance(event, TurnEnd) and not event.result.is_error
                   for event in transport.sent)
        assert sdk.prompts == ["手动重试"]
        assert ctx.queued_queries == [manual]
        assert machine._queued_query_count == 1
        assert machine._queued_query_bytes == ctx.queued_query_bytes == machine._queued_query_size(manual)

        release_drain.set()
        await asyncio.wait_for(drain, 3)
        await until(lambda: ctx.turn_task is None)
        assert sdk.prompts == ["手动重试", "继续"]
        assert not ctx.queued_queries and machine._queued_query_count == 0
    finally:
        release_drain.set()
        for task in (ctx.turn_task, drain):
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_preference_status_refresh_does_not_delay_stop(monkeypatch):
    machine, transport = _mk_machine()
    sdk = _QuotaCodexSdk(int(time.time()), "natural")
    ctx = _mk_ctx(sdk.thread_id, sdk.thread_id)
    ctx.engine, ctx.sdk, ctx.state = "codex", sdk, "running"
    ctx.active_msg_id = "running"
    machine.sessions[ctx.key] = ctx
    read_entered, release_read, stopped = asyncio.Event(), asyncio.Event(), asyncio.Event()
    native_get_status = sdk.get_status

    async def blocked_status():
        read_entered.set()
        await release_read.wait()
        return await native_get_status()

    async def interrupt():
        stopped.set()

    monkeypatch.setattr(sdk, "get_status", AsyncMock(side_effect=blocked_status))
    monkeypatch.setattr(sdk, "interrupt", AsyncMock(side_effect=interrupt), raising=False)
    cmd = SetAutoContinue(sid=ctx.key, enabled=True, cmd_id="preference", client_id="browser")
    await machine._dispatch_incoming_command(cmd)
    try:
        await asyncio.wait_for(read_entered.wait(), 3)
        assert machine._quota_auto_continue.enabled(machine._codex_profile_for_ctx(ctx).id, "codex")
        await machine._dispatch_incoming_command(cmd)
        await machine._dispatch_incoming_command(Interrupt(
            sid=ctx.key, cmd_id="stop", client_id="browser",
        ))
        await asyncio.wait_for(stopped.wait(), 3)
        assert ctx.state == "interrupting"
        assert not any(isinstance(event, StatusReport) for event in transport.sent)
    finally:
        release_read.set()
        await machine._command_scheduler.drain()
        await asyncio.gather(*machine._interactive_control_tasks.values())

    sdk.get_status.assert_awaited_once()
    assert any(isinstance(event, StatusReport) and event.request_id == cmd.cmd_id
               and event.auto_continue_enabled is True for event in transport.sent)
    assert any(isinstance(event, CommandAck) and event.cmd_id == cmd.cmd_id
               for event in transport.sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["resident", "cold", "queued", "native"])
async def test_claude_archive_cancels_waiting_and_queued_continuations(monkeypatch, tmp_path, stage):
    machine, _ = _mk_machine()
    ctx = _mk_ctx(SESSION_ID, SESSION_ID)
    machine.sessions[ctx.key] = ctx
    catalog = tmp_path / "claude"
    project = catalog / "projects" / "-tmp-cc-remote-test-cwd"
    project.mkdir(parents=True)
    transcript = project / f"{SESSION_ID}.jsonl"
    transcript.write_text(json.dumps({
        "type": "user", "sessionId": SESSION_ID, "uuid": "user-one",
        "cwd": ctx.cwd, "message": {"role": "user", "content": "任务"},
    }) + "\n")
    monkeypatch.setattr(machine, "_claude_config_root", lambda _profile: str(catalog))
    monkeypatch.setattr(machine, "_claude_catalog_root", lambda _profile: catalog)
    monkeypatch.setattr(machine, "_codex_rollout_for_wire", lambda _sid: None)
    monkeypatch.setattr(machine, "_handle_list_sessions", AsyncMock())
    monkeypatch.setattr(machine, "_resync_watch", Mock())
    monkeypatch.setattr(machine, "_spawn", AsyncMock())
    feature = machine._quota_auto_continue
    await feature.handle_set(SetAutoContinue(sid=ctx.key, enabled=True))
    await _reserve_claude(feature, ctx, int(time.time()) - 1)
    assert feature._pending
    archive = ArchiveSession(session_id=ctx.key, engine="claude", archived=True)
    if stage == "queued":
        monkeypatch.setattr(machine, "_schedule_query_queue_drain", Mock())
        await feature.fire_due()
        assert [entry.prompt for entry in ctx.queued_queries] == ["继续"]
        immediate = AsyncMock(side_effect=AssertionError("archived continuation was launched"))
        monkeypatch.setattr(machine, "_handle_immediate_query", immediate)
        async with machine._conversation_tree_mutation_lock("claude", ctx.key):
            drain = asyncio.create_task(machine._drain_query_queue(ctx))
            await asyncio.sleep(0)
            assert not drain.done()
            await machine._handle_archive_session_locked(archive)
        await asyncio.wait_for(drain, 3)
        immediate.assert_not_awaited()
    elif stage == "native":
        machine._claude_catalog_tag_session(machine._claude_profile_for_ctx(ctx), ctx.session_id, "archived")
    else:
        if stage == "cold":
            machine.sessions.pop(ctx.key)
        await machine._handle_archive_session(archive)

    assert json.loads(transcript.read_text().splitlines()[-1])["tag"] == "archived"
    await feature.fire_due()
    assert not feature._pending and not ctx.queued_queries
    assert machine._queued_query_count == 0
    machine._spawn.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["claude", "codex"])
@pytest.mark.parametrize("enrollment_in_flight", [False, True], ids=["waiting", "enrolling"])
async def test_stop_discards_only_the_target_session_reservation(
    monkeypatch, engine, enrollment_in_flight,
):
    machine, _ = _mk_machine()
    feature = machine._quota_auto_continue
    now = int(time.time())
    ctx = _mk_ctx("stopped-session", "stopped-session")
    other = _mk_ctx("other-session", "other-session")
    for session in (ctx, other):
        session.engine = engine
        session.sdk = _QuotaCodexSdk(now, "limit") if engine == "codex" else SimpleNamespace()
        machine.sessions[session.key] = session
    ctx.sdk.interrupt = AsyncMock()
    monkeypatch.setattr(machine, "_schedule_query_queue_drain", Mock())
    await feature.handle_set(SetAutoContinue(sid=ctx.key, enabled=True))

    async def reserve(session):
        if engine == "codex":
            await feature.settle_codex(session, "native-1")
        else:
            await _reserve_claude(feature, session, now + 60)

    await reserve(other)
    other_reservation = feature._pending.copy()
    assert len(other_reservation) == 1
    ctx.state = "running"
    queued = Query(sid=ctx.key, prompt="手动排队", msg_id="queued", delivery="queue",
                   cmd_id="queue", client_id="browser")
    assert await machine._handle_query(queued) is None
    stop = Interrupt(sid=ctx.key, cmd_id="stop", client_id="browser")
    if enrollment_in_flight:
        # The stop arrives after the quota result starts settling, but before
        # settlement can acquire the lock and register the reservation.
        async with feature._lock:
            settling = asyncio.create_task(reserve(ctx))
            await asyncio.sleep(0)
            assert not settling.done()
            await asyncio.wait_for(machine._handle_interrupt(stop), 3)
        await asyncio.wait_for(settling, 3)
    else:
        await reserve(ctx)
        assert len(feature._pending) == 2
        await machine._handle_interrupt(stop)

    ctx.sdk.interrupt.assert_awaited_once()
    assert feature._pending == other_reservation
    assert ctx.queued_queries == [queued]


@pytest.mark.asyncio
@pytest.mark.parametrize("spontaneous", [False, True], ids=["managed", "spontaneous"])
@pytest.mark.parametrize("mode", ["interrupted", "pre-exhausted"])
async def test_codex_continuation_reservation_after_native_stop_or_quota_failure(
    monkeypatch, spontaneous, mode,
):
    machine, _ = _mk_machine()
    now = int(time.time())
    sdk = _QuotaCodexSdk(now, mode)
    ctx = _mk_ctx(sdk.thread_id, sdk.thread_id)
    ctx.engine, ctx.sdk = "codex", sdk
    machine.sessions[ctx.key] = ctx
    feature = machine._quota_auto_continue
    monkeypatch.setattr(machine, "_prime_codex_ownership", AsyncMock(return_value=False))
    monkeypatch.setattr(machine, "_read_codex_restart_state_for_ctx", lambda _ctx: None)
    await feature.handle_set(SetAutoContinue(sid=ctx.key, enabled=True))
    await feature.settle_codex(ctx, "native-1")
    assert feature._pending

    ctx.state = "running"
    ctx.active_msg_id = "manual-retry"
    if spontaneous:
        ctx.codex_spontaneous_turn_id = "native-0"
        ctx.codex_spontaneous_anchor_id = ctx.active_msg_id
        task = ctx.codex_spontaneous_task = asyncio.create_task(machine._run_codex_spontaneous_turn(
            ctx, "native-0", announce_running=False, raw_stream=sdk.receive_response(),
        ))
    else:
        task = ctx.turn_task = asyncio.create_task(machine._run_turn(ctx, "继续之前的任务"))
    await asyncio.wait_for(task, 5)

    assert ctx.state == "idle"
    assert not ctx.interrupt_event.is_set()
    assert bool(feature._pending) is (mode == "pre-exhausted")


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["claude", "codex"])
@pytest.mark.parametrize("restore", ["conversation", "files"])
async def test_quota_reservations_follow_the_conversation_rollback_boundary(monkeypatch, engine, restore):
    machine, _ = _mk_machine()
    sid = SESSION_ID if engine == "claude" else "codex-session"
    ctx = _mk_ctx(sid, sid)
    ctx.engine = engine
    machine.sessions[sid] = ctx
    feature = machine._quota_auto_continue
    monkeypatch.setattr(machine, "_handle_get_status", AsyncMock())
    monkeypatch.setattr(machine, "_schedule_query_queue_drain", Mock())
    monkeypatch.setattr(machine, "_build_history", AsyncMock(return_value=History(
        session_id=sid, revision="rewound", events=[], has_more=False)))
    monkeypatch.setattr(machine, "_handle_list_sessions", AsyncMock())
    preflight_started, finish_preflight = asyncio.Event(), asyncio.Event()
    now = int(time.time())
    check_at = now
    monkeypatch.setattr(auto_continue, "time", SimpleNamespace(time=lambda: check_at))
    await feature.handle_set(SetAutoContinue(sid=sid, enabled=True))

    async def prepare_rewind(*args, **kwargs):
        preflight_started.set()
        await finish_preflight.wait()
        return False

    arguments = {}
    if engine == "claude":
        ctx.sdk = SimpleNamespace(
            prepare_conversation_rewind=AsyncMock(side_effect=prepare_rewind),
            rewind_conversation=AsyncMock(return_value=SimpleNamespace(prefill_text="removed task")),
            rewind_files=AsyncMock(), force_reconnect=AsyncMock(),
        )
        monkeypatch.setattr(machine, "_claude_code_context", AsyncMock(return_value=ctx))
        monkeypatch.setattr(machine, "_claude_rewind_selection", AsyncMock(return_value={
            "latest_user_message_id": LATEST_TARGET_ID, "num_turns": 1,
        }))
        monkeypatch.setattr(machine, "_prime_claude_ownership", AsyncMock(return_value=False))
        await _reserve_claude(feature, ctx, now + 60)
        store = machine._claude_rate_limit_stores[machine._claude_profile_for_ctx(ctx).id]
        monkeypatch.setattr(store, "snapshot", lambda: ())
        arguments = {"checkpoint_id": TARGET_ID, "latest_user_message_id": LATEST_TARGET_ID}
        ctx.sdk.preview_file_rewind = AsyncMock(return_value=True)
    else:
        sdk = ctx.sdk = _QuotaCodexSdk(now, "limit")
        sdk.rollback_thread = AsyncMock()
        ctx.codex_checkpoint = _FakeJournal() if restore == "files" else False
        monkeypatch.setattr(machine, "_codex_code_context", AsyncMock(return_value=ctx))
        monkeypatch.setattr(machine, "_codex_rollout_for_wire", Mock(return_value=None))
        monkeypatch.setattr(machine, "_prepare_codex_conversation_rollback", AsyncMock(side_effect=prepare_rewind))
        await feature.settle_codex(ctx, "native-1")
    assert len(feature._pending) == 1
    command = RollbackSession(session_id=sid, engine=engine, restore=restore, num_turns=1,
                              cmd_id="rewind", client_id="browser", **arguments)
    rollback = asyncio.create_task(machine._handle_rollback_session(command))
    try:
        if restore == "conversation":
            await asyncio.wait_for(preflight_started.wait(), 3)
            assert len(feature._pending) == 1
        check_at = now + 61
        if engine == "codex":
            sdk.limits = codex_windows(check_at, short=3)
        if restore == "conversation":
            await asyncio.wait_for(feature.fire_due(), 3)
            assert not ctx.queued_queries
        finish_preflight.set()
        outcome = await asyncio.wait_for(rollback, 3)
        events = outcome if isinstance(outcome, tuple) else (outcome,)
        receipt = next(event for event in events if isinstance(event, RollbackResult))
        assert getattr(receipt, restore) == "succeeded"

        await feature.fire_due()
        assert [query.prompt for query in ctx.queued_queries] == (["继续"] if restore == "files" else [])
        assert not feature._pending
        if engine == "codex" and restore == "files":
            # When dispatch wins the race, do not rewind underneath its queued input.
            busy = await machine._handle_rollback_session(command.model_copy(update={
                "restore": "conversation", "cmd_id": "queued-rewind",
            }))
            assert isinstance(busy, Error) and busy.code == "busy"
            sdk.rollback_thread.assert_not_awaited()
    finally:
        if not rollback.done():
            rollback.cancel()
            await asyncio.gather(rollback, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(("outcome", "remaining_used", "wakes"), [
    ("reset", 0, True),
    ("reset", 100, False),
    ("noCredit", 0, False),
])
async def test_reset_credit_rechecks_early_quota_for_the_same_account(monkeypatch, outcome, remaining_used, wakes):
    machine, _ = _mk_machine()
    now = int(time.time())
    sdk = _QuotaCodexSdk(now, "limit")
    reservation_ctx = _mk_ctx(sdk.thread_id, sdk.thread_id)
    coupon_ctx = _mk_ctx("redeem-in-another-session", "redeem-in-another-session")
    for ctx in (reservation_ctx, coupon_ctx):
        ctx.engine, ctx.sdk = "codex", sdk
        machine.sessions[ctx.key] = ctx
    feature = machine._quota_auto_continue
    monkeypatch.setattr(machine, "_schedule_query_queue_drain", Mock())
    original_reset = now + 3600
    sdk.limits[0]["secondary"]["resets_at"] = original_reset
    check_at = now
    monkeypatch.setattr(auto_continue, "time", SimpleNamespace(time=lambda: check_at))

    async def redeem(**kwargs):
        sdk.limits = codex_windows(check_at, short=remaining_used)
        return outcome

    sdk.consume_rate_limit_reset_credit = redeem
    await feature.handle_set(SetAutoContinue(sid=reservation_ctx.key, enabled=True))
    await feature.settle_codex(reservation_ctx, "native-1")
    key, = feature._pending
    stale_daemon_key = (*key[:2], "old-daemon")
    stale_daemon = auto_continue.Reservation(
        "old-daemon", reservation_ctx.cwd, "code", None, original_reset, daemon_epoch="older",
    )
    feature._pending[stale_daemon_key] = stale_daemon
    await feature._reschedule(key, feature._pending[key], original_reset)
    check_at += 1

    reply, _ = await machine._handle_consume_rate_limit_reset_credit(ConsumeRateLimitResetCredit(
        sid=coupon_ctx.key, cmd_id="redeem", client_id="browser", credit_id="test-credit"))
    assert isinstance(reply, RateLimitResetResult) and reply.outcome == outcome
    await feature.fire_due()
    await feature.fire_due()
    assert [query.prompt for query in reservation_ctx.queued_queries] == (["继续"] if wakes else [])
    assert not coupon_ctx.queued_queries
    assert (key in feature._pending) == (not wakes)
    assert feature._pending[stale_daemon_key] is stale_daemon


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["claude", "codex"])
async def test_quota_resume_retries_when_queue_rejects_a_read_only_session(monkeypatch, engine):
    machine, transport = _mk_machine()
    ctx = _mk_ctx("quota-session", "quota-session")
    ctx.engine = engine
    machine.sessions[ctx.key] = ctx
    feature = machine._quota_auto_continue
    monkeypatch.setattr(machine, "_handle_get_status", AsyncMock())
    monkeypatch.setattr(machine, "_schedule_query_queue_drain", Mock())
    await feature.handle_set(SetAutoContinue(sid=ctx.key, enabled=True))
    now = int(time.time())
    check_at = now + 61
    monkeypatch.setattr(auto_continue, "time", SimpleNamespace(time=lambda: check_at))
    owns_claude = Mock(return_value=True)
    monkeypatch.setattr(machine, "_is_external", owns_claude)
    if engine == "claude":
        await _reserve_claude(feature, ctx, now + 60)
        store = machine._claude_rate_limit_stores[machine._claude_profile_for_ctx(ctx).id]
        monkeypatch.setattr(store, "snapshot", lambda: ())
        await machine._sync_external_control(ctx, {})
    else:
        sdk = ctx.sdk = _QuotaCodexSdk(check_at, "limit")
        await feature.settle_codex(ctx, "native-1")
        sdk.limits = codex_windows(check_at, short=3)
        check_at += 61
        await machine._sync_external_control(ctx, {"scan_complete": False})

    assert ctx.state == "idle" and ctx.write_state == "read_only"
    await feature.fire_due()
    errors = [event for event in transport.sent if isinstance(event, Error)]
    assert [event.code for event in errors] == ["busy"]
    assert not ctx.queued_queries and feature._pending

    owns_claude.return_value = False
    await machine._sync_external_control(ctx, {"scan_complete": True})
    assert ctx.write_state == "writable"
    await feature.fire_due()
    assert not ctx.queued_queries
    check_at += 31
    await feature.fire_due()
    await feature.fire_due()
    assert [request.prompt for request in ctx.queued_queries] == ["继续"]
    assert not feature._pending


@pytest.mark.asyncio
@pytest.mark.parametrize(("mode", "continues"), [
    ("default-off", False),
    ("natural", False),
    ("retry-success", False),
    ("pre-exhausted", False),
    ("empty-reasoning", False),
    ("reasoning-only", True),
    ("plan-text-only", True),
    ("plan-only", True),
    ("interrupted", False),
    ("unrelated", False),
    ("weekly", False),
    ("both-windows", False),
    ("unrelated-weekly-full", True),
    ("legacy-account", True),
    ("account-weekly-full-after-reset", False),
    ("model-only", False),
    ("credits", False),
    ("limit", True),
    ("error-event", True),
    ("switched-off", False),
    ("account-switch", False),
    ("still-limited", False),
    ("rollover", True),
    ("read-error", True),
    ("newer-success", False),
    ("goal-spontaneous", True),
    ("goal-spontaneous-success", False),
])
async def test_codex_uses_native_turn_and_queue(monkeypatch, mode, continues):
    machine, _ = _mk_machine()
    now = int(time.time())
    sdk = _QuotaCodexSdk(now, mode)
    ctx = _mk_ctx(sdk.thread_id, sdk.thread_id)
    ctx.engine = "codex"
    ctx.sdk = sdk
    machine.sessions[ctx.key] = ctx
    feature = machine._quota_auto_continue
    profile = machine._codex_profile_for_ctx(ctx)
    claude_profile = machine._claude_profiles.default
    monkeypatch.setattr(machine, "_prime_codex_ownership", AsyncMock(return_value=False))
    monkeypatch.setattr(machine, "_read_codex_restart_state_for_ctx", lambda _ctx: None)

    # The same default profile id must never share switches across engines.
    assert not feature.enabled(profile.id, "codex")
    assert not feature.enabled(claude_profile.id, "claude")
    if mode != "default-off":
        report = await machine._handle_set_auto_continue(SetAutoContinue(sid=ctx.key, enabled=True))
        assert report.auto_continue_enabled is (None if mode == "model-only" else True)
    assert not feature.enabled(claude_profile.id, "claude")

    ctx.state = "running"
    ctx.active_msg_id = "human"
    spontaneous = mode.startswith("goal-spontaneous")
    if spontaneous:
        ctx.codex_spontaneous_turn_id = "native-0"
        ctx.codex_spontaneous_anchor_id = "human"
        task = ctx.codex_spontaneous_task = asyncio.create_task(machine._run_codex_spontaneous_turn(
            ctx, "native-0", announce_running=False, goal_prompt="完成任务", raw_stream=sdk.receive_response(),
        ))
    else:
        task = ctx.turn_task = asyncio.create_task(machine._run_turn(ctx, "任务"))
    try:
        await asyncio.wait_for(task, 5)
        prompts = [] if spontaneous else ["任务"]
        assert sdk.prompts == prompts
        await feature.fire_due()
        assert sdk.prompts == prompts

        if mode == "switched-off":
            await machine._handle_set_auto_continue(SetAutoContinue(sid=ctx.key, enabled=False))
        if mode == "account-switch":
            ctx.codex_daemon_epoch = "new-epoch"
        if mode == "newer-success":
            assert feature._pending
            ctx.state = "running"
            ctx.active_msg_id = "human-retry"
            task = ctx.turn_task = asyncio.create_task(machine._run_turn(ctx, "手动重试"))
            await asyncio.wait_for(task, 5)
            assert not feature._pending
            prompts.append("手动重试")

        check_at = now + 61
        monkeypatch.setattr(auto_continue, "time", SimpleNamespace(time=lambda: check_at))
        sdk.limits = codex_windows(check_at, short=3, limit_id=None if mode == "legacy-account" else "codex")
        if mode in {"unrelated-weekly-full", "legacy-account"}:
            sdk.limits += codex_windows(check_at, short=0, weekly=100, limit_id="codex_bengalfox")
        if mode == "account-weekly-full-after-reset":
            sdk.limits = codex_windows(check_at, short=3, weekly=100)
        if mode in {"still-limited", "rollover"}:
            sdk.limits = codex_windows(check_at)
        if mode == "read-error":
            sdk.get_rate_limits.side_effect = OSError("temporarily unavailable")
        await feature.fire_due()
        if mode in {"rollover", "read-error"}:
            assert sdk.prompts == prompts
            assert feature._pending
            check_at += 61
            sdk.get_rate_limits.side_effect = lambda: sdk.limits
            sdk.limits = codex_windows(check_at, short=3)
        await feature.fire_due()
        await feature.fire_due()
        if continues:
            await until(lambda: len(sdk.prompts) == len(prompts) + 1)
            await until(lambda: ctx.turn_task is None)
            assert sdk.prompts == [*prompts, "继续"]
        else:
            assert sdk.prompts == prompts
        if spontaneous:
            assert sdk.last_goal["status"] == "usageLimited"
        assert bool(feature._pending) is (mode in {"still-limited", "account-weekly-full-after-reset"})
    finally:
        for task in (ctx.turn_task, ctx.codex_spontaneous_task, ctx.queued_query_drain_task):
            if task and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
