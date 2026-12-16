"""A Claude parent can be idle while its background children are still active."""
import asyncio
from unittest.mock import AsyncMock

import pytest
from claude_agent_sdk.types import SystemMessage, TaskStartedMessage

from cc_remote.config import RelayConfig, WrapperConfig
from cc_remote.protocol import (
    MAX_QUERY_QUEUE_ITEMS, CancelQueuedQuery, CompactSession, CompletionState,
    Error, Interrupt, QueryQueueState, TurnEnd, TurnResult,
)
from cc_remote.relay.pairing import RelayHub
from cc_remote.wrapper.claude_agents import AgentRunProjection, ClaudeAgentRegistry
from cc_remote.wrapper.sdk import SdkHandle
from tests.test_claude_autocompact import _machine_with_sdk
from tests.test_claude_background_completion import FOLLOWUP_ANSWER, task_input
from tests.test_claude_compaction_flow import CompactClient, boundary, result, status
from tests.test_claude_steering import assistant, until
from tests.test_claude_effort_live import FakeCli, settle_spin, started, user_messages


def compact(cmd_id="request"):
    return CompactSession(session_id="sid", engine="claude", cmd_id=cmd_id, client_id="browser")


async def active_child(tmp_path):
    machine, transport, ctx = await started(FakeCli(), "high", "high", tmp_path)
    machine._claude_code_context = AsyncMock(return_value=ctx)
    ctx.claude_active_tasks.add("child")
    return machine, transport, ctx


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_manual_compact_waits_for_last_child_and_is_cancellable(tmp_path, cancel):
    machine, transport, ctx = await active_child(tmp_path)
    ctx.claude_active_tasks.add("sibling")
    assert await machine._handle_compact_session(compact()) is None
    assert await machine._handle_compact_session(compact("second-click")) is None
    await settle_spin(ctx)
    assert len(ctx.queued_queries) == 1
    pending = ctx.queued_queries[0]
    assert pending.prompt == "/compact"
    assert ctx.state == "idle" and ctx.sdk.queries == ctx.sdk.reconnects == 0
    assert not user_messages(transport)
    assert not any(isinstance(event, Error) for event in transport.sent)
    queue = [event for event in transport.sent if isinstance(event, QueryQueueState)]
    assert queue[-1].wait_reason == "claude_background_tasks"
    assert queue[-1].items[0].prompt_preview == "/compact"
    if cancel:
        await machine._handle_cancel_queued_query(CancelQueuedQuery(
            sid="sid", msg_id=pending.msg_id, client_id="browser", cmd_id="cancel"))
        assert not ctx.queued_queries
    ctx.claude_active_tasks.remove("child")
    ctx.queued_query_wakeup.set()
    await settle_spin(ctx)
    assert ctx.sdk.queries == 0
    ctx.claude_active_tasks.clear()
    ctx.queued_query_wakeup.set()
    drain = ctx.queued_query_drain_task
    if drain:
        await asyncio.wait_for(asyncio.shield(drain), 3)
    if ctx.turn_task:
        await asyncio.wait_for(asyncio.shield(ctx.turn_task), 3)
    assert not ctx.queued_queries
    assert ctx.sdk.queries == (0 if cancel else 1)
    assert [e.prompt for e in user_messages(transport)] == ([] if cancel else ["/compact"])
    assert ctx.sdk.reconnects == 0


@pytest.mark.asyncio
async def test_compact_without_queue_identity_reports_background_blocker(tmp_path):
    machine, transport, ctx = await active_child(tmp_path)
    error = await machine._handle_compact_session(compact(None))
    assert isinstance(error, Error) and error.code == "busy"
    assert "后台任务" in error.message and "重试" in error.message
    assert error.msg_id is None and error.to == "browser"
    assert not ctx.queued_queries and ctx.sdk.queries == 0


@pytest.mark.asyncio
async def test_queue_limit_rejects_compact_as_a_command_not_an_unknown_query(tmp_path):
    machine, transport, ctx = await active_child(tmp_path)
    machine._queued_query_count = MAX_QUERY_QUEUE_ITEMS
    error = await machine._handle_compact_session(compact())
    assert isinstance(error, Error) and error.code == "queue_full"
    assert error.to == "browser" and error.request_id == "request" and error.msg_id is None
    assert not ctx.queued_queries and not user_messages(transport)


@pytest.mark.asyncio
async def test_no_early_relay_push_unread_or_foreground_interrupt(tmp_path):
    machine, transport, ctx = await active_child(tmp_path)
    ctx.claude_agents = ClaudeAgentRegistry(65536)
    run = AgentRunProjection("agent-live", "tool")
    ctx.claude_agents.runs[run.run_id] = run
    notifications = []

    async def on_completion(machine_id, event):
        notifications.append((machine_id, event.turn_id))

    relay = RelayHub(RelayConfig(), on_live_turn_end=on_completion)

    async def answer(turn_id):
        await machine._emit(ctx, TurnEnd(
            turn_id=turn_id, result=TurnResult(subtype="success", duration_ms=12, is_error=False)))
        event = next(item for item in reversed(transport.sent) if isinstance(item, TurnEnd))
        assert event.turn_id == turn_id and event.seq is not None
        await relay._on_wrapper_msg(event, "test")
        await asyncio.gather(*tuple(relay._event_tasks))

    await answer("parent")
    error = await machine._handle_interrupt(Interrupt(sid=ctx.key, client_id="browser"))
    assert error.code == "not_running" and ctx.claude_active_tasks == {"child"}
    ctx.claude_active_tasks.clear()
    await answer("sibling")
    assert not notifications and not any(isinstance(e, CompletionState) for e in transport.sent)
    run.status = "succeeded"
    await answer("final")
    assert notifications == [("test", "final")]
    assert [e.completion_id for e in transport.sent if isinstance(e, CompletionState)] == ["final"]
    replay = ctx.buffer.replay_from(0, cc_session_id=ctx.session_id, state=ctx.state)
    terminals = [event for event in replay if isinstance(event, TurnEnd)]
    assert [event.turn_id for event in terminals] == ["parent", "sibling", "final"]
    assert all(event.notification_context is None for event in terminals)


@pytest.mark.asyncio
@pytest.mark.parametrize("late_child", [False, True])
async def test_native_child_and_callback_finish_before_queued_compaction(tmp_path, late_child):
    sdk = SdkHandle(WrapperConfig())
    sdk.refresh_goal = AsyncMock(return_value=None)
    sdk.applied_effort = sdk.effort
    sdk.applied_auto_compact_mode = sdk.auto_compact_mode
    sdk.applied_auto_compact_threshold_tokens = sdk.auto_compact_threshold_tokens
    sdk.force_reconnect = AsyncMock(side_effect=AssertionError("must preserve the child"))
    client = sdk.client = CompactClient([status(), boundary(), result()])
    machine, transport, ctx = _machine_with_sdk(sdk)
    ctx.cwd = str(tmp_path)
    machine._configure_claude_sdk_callbacks(ctx, sdk)
    sdk._start_message_pump()
    try:
        await client.queue.put({
            "type": "system", "subtype": "task_started", "task_id": "native-agent",
            "tool_use_id": "tool", "task_type": "local_agent", "uuid": "start",
            "description": "test", "session_id": ctx.key,
        })
        await until(lambda: ctx.claude_active_tasks == {"native-agent"} and not sdk._background_callbacks_pending)
        level = machine._background_process_sync(ctx)
        assert len(level.items) == 1 and level.items[0].kind == "agent"
        assert await machine._handle_compact_session(CompactSession(
            session_id=ctx.key, engine="claude", client_id="browser", cmd_id="request")) is None
        await settle_spin(ctx)
        assert machine._query_queue_state(ctx).wait_reason == "claude_background_tasks"
        assert not client.prompts

        await client.queue.put({
            "type": "system", "subtype": "task_notification", "task_id": "native-agent",
            "status": "completed", "output_file": "", "summary": "done",
            "uuid": "finished", "session_id": ctx.key,
        })
        await client.queue.put(task_input("injected", {"kind": "task-notification", "taskId": "native-agent"}))
        await client.queue.put(assistant(FOLLOWUP_ANSWER, [{"type": "text", "text": "verified"}]))
        await until(lambda: ctx.state == "running" and not sdk._background_callbacks_pending)
        assert not client.prompts and not machine._background_process_sync(ctx).items
        if late_child:
            # A second child appears after the queue check but before the
            # launch guard under the real SDK reader lock.
            guard = sdk.query_launch_guard

            def late_start():
                sdk.query_launch_guard = guard
                ctx.claude_active_tasks.add("late")
                guard()

            sdk.query_launch_guard = late_start
        await client.queue.put(result())
        if late_child:
            await until(lambda: "late" in ctx.claude_active_tasks and ctx.turn_task is None)
            assert not client.prompts and not user_messages(transport)
            assert len(ctx.queued_queries) == 1
            ctx.claude_active_tasks.remove("late")
            ctx.queued_query_wakeup.set()
        await until(lambda: ctx.claude_compaction_revision == 1 and ctx.turn_task is None)
        assert not ctx.queued_queries and client.prompts == ["/compact"]
        assert [m.prompt for m in user_messages(transport)] == ["/compact"]
        assert [e.phase for e in transport.sent
                if e.type == "process" and e.kind == "compaction"] == ["start", "end"]
        assert ctx.state == "idle" and not sdk.background_task_start_pending
        sdk.force_reconnect.assert_not_called()
    finally:
        await sdk._stop_message_pump()


@pytest.mark.asyncio
async def test_empty_native_level_releases_compact_without_a_task_notification(tmp_path):
    machine, transport, ctx = await active_child(tmp_path)
    ctx.claude_agents = ClaudeAgentRegistry(65536)
    await machine._on_claude_background_message(ctx, TaskStartedMessage(
        subtype="task_started", data={}, task_id="child", tool_use_id="launcher",
        task_type="local_agent", description="Review", uuid="start", session_id=ctx.key,
    ), "parent")
    assert await machine._handle_compact_session(compact()) is None
    await settle_spin(ctx)
    assert len(ctx.queued_queries) == 1
    await machine._on_claude_background_message(ctx, SystemMessage(
        subtype="background_tasks_changed", data={"tasks": []},
    ), "parent")
    assert not machine._background_process_sync(ctx).items
    assert not ctx.claude_active_tasks
    assert not machine._claude_has_background_work(ctx)
    await until(lambda: not ctx.queued_queries and not ctx.turn_task)
    assert [m.prompt for m in user_messages(transport)] == ["/compact"]
