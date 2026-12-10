"""Effort changes reach a live Claude child without a respawn."""
import asyncio
from unittest.mock import AsyncMock

import pytest

from cc_remote.protocol import ERR_BAD_PROMPT, Error, Query, SetEffort, UserMsg
from cc_remote.wrapper.sdk import SdkHandle
from tests.test_claude_external import _ClaudeRunSdk
from tests.test_multisession import _mk_ctx, _mk_machine


class FakeCli:
    """The part of the Claude control plane that reports/changes effort."""

    def __init__(self, native="high", reject=False, ignore=False, no_settings=False):
        self._query = self
        self.native = native
        self.reject = reject
        self.ignore = ignore
        self.no_settings = no_settings
        self.calls = []
        self.metadata = []

    async def _send_control_request(self, request, timeout):
        self.calls.append(request)
        if request["subtype"] == "get_settings":
            if self.no_settings:
                raise RuntimeError("unknown control subtype")
            return {"applied": {"model": "claude-sonnet-5", "effort": self.native}}
        assert request["subtype"] == "apply_flag_settings"
        if self.reject:
            raise RuntimeError("unsupported setting")
        if not self.ignore:
            self.native = request["settings"]["effortLevel"]
        return {}

    def applies(self):
        return [c for c in self.calls if c["subtype"] == "apply_flag_settings"]


class LiveEffortSdk(_ClaudeRunSdk):
    """Turn-driving stub that uses the real live-effort implementation."""

    apply_effort_live = SdkHandle.apply_effort_live
    native_effort = SdkHandle.native_effort
    can_apply_effort_live = SdkHandle.can_apply_effort_live
    _refresh_native_effort = SdkHandle._refresh_native_effort
    _record_service_applied_effort = SdkHandle._record_service_applied_effort

    def __init__(self, cli, effort, applied):
        super().__init__()
        self.client = cli
        self.effort = effort
        self.applied_effort = applied
        self.display_effort = "model-default"
        self._native_effort_model = None
        self._native_settings_supported = None
        self._live_effort_unavailable = False
        self._control_request_lock = asyncio.Lock()
        self.service_metadata = None

    async def force_reconnect(self, **kwargs):
        await super().force_reconnect(**kwargs)
        # The respawned child is launched with --effort <desired>.
        self.client.native = self.effort
        self._live_effort_unavailable = False
        self._native_settings_supported = None
        await self._refresh_native_effort()


async def started(cli, effort, applied, tmp_path):
    """A resident session whose child has already read its native settings."""
    machine, transport = _mk_machine()
    ctx = _mk_ctx("sid", "sid")
    ctx.cwd = str(tmp_path.resolve())
    ctx.sdk = LiveEffortSdk(cli, effort, applied)
    await ctx.sdk._refresh_native_effort()
    machine.sessions[ctx.key] = ctx
    machine._watch_session = AsyncMock()
    machine._adopt_claude_broker_handle = AsyncMock()
    machine._prime_claude_ownership = AsyncMock(return_value=False)
    machine._prepare_claude_context_before_query = AsyncMock(return_value=None)
    return machine, transport, ctx


async def send(machine, ctx, msg_id="human", delivery="queue"):
    await machine._handle_query(Query(
        sid="sid", prompt="follow-up", msg_id=msg_id, delivery=delivery,
        cmd_id="cmd-" + msg_id, client_id="browser"))
    for _ in range(200):
        drain = ctx.queued_query_drain_task
        if drain is not None and not drain.done():
            await asyncio.wait_for(asyncio.shield(drain), 2)
        turn = ctx.turn_task
        if turn is not None and not turn.done():
            await asyncio.wait_for(asyncio.shield(turn), 2)
        if not ctx.queued_queries and ctx.turn_task is None:
            return
        await asyncio.sleep(0.005)


async def settle_spin(ctx):
    for _ in range(100):
        await asyncio.sleep(0)


def user_messages(transport):
    return [event for event in transport.sent if isinstance(event, UserMsg)]


@pytest.mark.asyncio
async def test_selecting_the_level_a_restarted_child_already_runs_does_not_reconnect(tmp_path):
    # After a wrapper restart the child is spawned without --effort: it runs
    # the saved level while the wrapper only knows the user's selection.
    cli = FakeCli(native="high")
    machine, transport, ctx = await started(cli, "high", None, tmp_path)
    ctx.claude_active_tasks.add("background-task")

    assert not machine._claude_effort_change_pending(ctx)
    assert not machine._claude_queued_reconnect_blocked(ctx)
    await send(machine, ctx)

    assert ctx.sdk.queries == 1 and ctx.sdk.reconnects == 0
    assert cli.applies() == []
    assert ctx.claude_active_tasks == {"background-task"}
    assert len(user_messages(transport)) == 1


@pytest.mark.asyncio
async def test_different_effort_is_applied_live_while_background_work_runs(tmp_path):
    cli = FakeCli(native="high")
    machine, transport, ctx = await started(cli, "medium", None, tmp_path)
    ctx.claude_active_tasks.add("background-task")

    # A live change must not hold the queue behind background work.
    assert machine._claude_effort_change_pending(ctx)
    assert not machine._claude_queued_reconnect_blocked(ctx)
    await send(machine, ctx)

    assert ctx.sdk.queries == 1 and ctx.sdk.reconnects == 0
    assert cli.applies() == [{"subtype": "apply_flag_settings",
                              "settings": {"effortLevel": "medium"}}]
    assert cli.native == "medium" and ctx.sdk.applied_effort == "medium"
    assert ctx.claude_active_tasks == {"background-task"}
    assert len(user_messages(transport)) == 1

    # Changing it again from a child that was launched with an explicit level.
    ctx.sdk.effort = "xhigh"
    await send(machine, ctx, msg_id="again")
    assert ctx.sdk.queries == 2 and ctx.sdk.reconnects == 0
    assert cli.native == "xhigh" and ctx.sdk.applied_effort == "xhigh"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["rejected", "not-confirmed"])
async def test_unconfirmed_live_change_falls_back_and_still_protects_background_work(
        tmp_path, failure):
    cli = FakeCli(native="high", reject=failure == "rejected",
                  ignore=failure == "not-confirmed")
    machine, transport, ctx = await started(cli, "medium", None, tmp_path)
    ctx.claude_active_tasks.add("background-task")
    attempts = 0
    immediate = machine._handle_immediate_query

    async def counted(context, cmd, **kwargs):
        nonlocal attempts
        attempts += 1
        return await immediate(context, cmd, **kwargs)

    machine._handle_immediate_query = counted
    await machine._handle_query(Query(
        sid="sid", prompt="held", msg_id="held", delivery="queue",
        cmd_id="enqueue", client_id="browser"))
    await settle_spin(ctx)

    # One rejected attempt, then the fallback guard keeps the child and queue.
    assert attempts == 1, "no spinning through rejected turns"
    assert len(cli.applies()) == 1
    assert ctx.sdk.queries == ctx.sdk.reconnects == 0
    assert [q.msg_id for q in ctx.queued_queries] == ["held"]
    assert ctx.claude_active_tasks == {"background-task"}
    assert machine._claude_queued_reconnect_blocked(ctx)
    assert not user_messages(transport)

    # Once the background work ends the usual reload applies the level.
    ctx.claude_active_tasks.clear()
    ctx.queued_query_wakeup.set()
    for _ in range(300):
        if not ctx.queued_queries and ctx.turn_task is None:
            break
        await asyncio.sleep(0.01)
    assert ctx.sdk.reconnects == 1 and ctx.sdk.queries == 1
    assert cli.native == "medium"
    assert len(user_messages(transport)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("timeout_on", ["apply_flag_settings", "get_settings"])
async def test_reselecting_old_effort_after_an_ambiguous_write_keeps_query_queued(
        tmp_path, timeout_on):
    class TimeoutCli(FakeCli):
        async def _send_control_request(self, request, timeout):
            result = await super()._send_control_request(request, timeout)
            if self.native == "medium" and request["subtype"] == timeout_on:
                raise TimeoutError
            return result

    cli = TimeoutCli(native="high")
    cli.call = AsyncMock()
    machine, transport, ctx = await started(cli, "high", "high", tmp_path)
    machine._persist_claude_session_controls = AsyncMock()
    ctx.sdk.service_metadata = {}
    ctx.claude_active_tasks.add("background-task")
    await machine._handle_set_effort(SetEffort(sid="sid", effort="medium"))
    await machine._handle_query(Query(
        sid="sid", prompt="held", msg_id="held", delivery="queue",
        cmd_id="enqueue", client_id="browser"))
    await settle_spin(ctx)

    assert cli.native == "medium"
    assert ctx.sdk.applied_effort is None and ctx.sdk.native_effort is None
    cli.call.assert_awaited_once_with(
        "metadata", {"value": {"applied_effort": None}}, timeout=10)

    await machine._handle_set_effort(SetEffort(sid="sid", effort="high"))
    ctx.queued_query_wakeup.set()
    await settle_spin(ctx)
    assert machine._claude_queued_reconnect_blocked(ctx)
    assert [q.msg_id for q in ctx.queued_queries] == ["held"]
    assert ctx.sdk.queries == ctx.sdk.reconnects == 0
    assert not user_messages(transport)

    ctx.claude_active_tasks.clear()
    ctx.queued_query_wakeup.set()
    await asyncio.wait_for(ctx.queued_query_drain_task, 2)
    assert ctx.sdk.queries == ctx.sdk.reconnects == 1
    assert ctx.sdk.applied_effort == cli.native == "high"
    assert len(user_messages(transport)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("unsupported", ["none", "minimal", "ultra"])
async def test_claude_rejects_unsupported_effort_before_saving_it(tmp_path, unsupported):
    cli = FakeCli(native="high")
    machine, transport, ctx = await started(cli, "high", "high", tmp_path)
    machine._save_claude_user_defaults = AsyncMock()
    machine._persist_claude_session_controls = AsyncMock()
    ctx.claude_active_tasks.add("background-task")
    ctx.announced_effort = "high"

    error = await machine._handle_set_effort(SetEffort(
        sid="sid", effort=unsupported, cmd_id="effort", client_id="browser"))
    assert isinstance(error, Error)
    assert error.code == ERR_BAD_PROMPT and error.request_id == "effort"
    assert error.to == "browser"
    assert ctx.sdk.effort == ctx.announced_effort == "high"
    machine._save_claude_user_defaults.assert_not_awaited()
    machine._persist_claude_session_controls.assert_not_awaited()
    await send(machine, ctx)
    assert ctx.sdk.queries == 1 and ctx.sdk.reconnects == 0
    assert cli.applies() == [] and len(user_messages(transport)) == 1

    # A handle that already holds an incompatible choice must wait for a
    # protected reconnect, instead of repeatedly starting queued turns.
    ctx.sdk.effort = unsupported
    assert not ctx.sdk.can_apply_effort_live
    assert machine._claude_queued_reconnect_blocked(ctx)


@pytest.mark.asyncio
async def test_unknown_native_effort_keeps_the_conservative_reload(tmp_path):
    cli = FakeCli(native="high", no_settings=True)
    machine, transport, ctx = await started(cli, "high", None, tmp_path)
    assert ctx.sdk.native_effort is None and not ctx.sdk.can_apply_effort_live
    ctx.claude_active_tasks.add("background-task")

    assert machine._claude_effort_change_pending(ctx)
    assert machine._claude_queued_reconnect_blocked(ctx)
    await machine._handle_query(Query(
        sid="sid", prompt="held", msg_id="held", delivery="queue",
        cmd_id="enqueue", client_id="browser"))
    await settle_spin(ctx)
    assert ctx.sdk.queries == ctx.sdk.reconnects == 0
    assert [q.msg_id for q in ctx.queued_queries] == ["held"]
    assert cli.applies() == []

    ctx.claude_active_tasks.clear()
    ctx.queued_query_wakeup.set()
    for _ in range(300):
        if not ctx.queued_queries and ctx.turn_task is None:
            break
        await asyncio.sleep(0.01)
    assert ctx.sdk.reconnects == 1 and ctx.sdk.queries == 1


@pytest.mark.parametrize("desired,applied,native,pending", [
    (None, None, "high", False),        # nothing selected, nothing launched
    ("high", "high", None, False),      # launched with the selected level
    ("high", None, "high", False),      # child runs the level that was selected
    ("medium", None, "high", True),     # genuine change
    ("high", None, None, True),         # native level unknown: stay conservative
    ("medium", "high", "high", True),   # explicit launch level differs
    (None, "high", "high", True),       # pre-existing behaviour is unchanged
])
def test_change_detection(desired, applied, native, pending):
    machine, _ = _mk_machine()
    ctx = _mk_ctx("sid", "sid")
    ctx.sdk = LiveEffortSdk(FakeCli(), desired, applied)
    ctx.sdk._native_settings_supported = native is not None
    ctx.sdk.display_effort = native or "model-default"
    assert machine._claude_effort_change_pending(ctx) is pending


@pytest.mark.asyncio
async def test_live_apply_rejects_unknown_levels_and_updates_service_record():
    cli = FakeCli(native="high")
    sdk = LiveEffortSdk(cli, "high", None)
    assert not await sdk.apply_effort_live("turbo")
    assert cli.calls == []

    recorded = []

    async def call(method, params, timeout):
        recorded.append((method, params, cli.native))

    cli.call = call
    sdk.service_metadata = {}
    assert await sdk.apply_effort_live("low")
    assert recorded == [
        ("metadata", {"value": {"applied_effort": None}}, "high"),
        ("metadata", {"value": {"applied_effort": "low"}}, "low"),
    ]
    assert sdk.applied_effort == "low" and sdk.native_effort == "low"


@pytest.mark.asyncio
async def test_live_apply_preserves_child_when_service_record_cannot_be_cleared():
    cli = FakeCli(native="high")
    cli.call = AsyncMock(side_effect=TimeoutError)
    sdk = LiveEffortSdk(cli, "medium", "high")
    sdk.service_metadata = {}
    await sdk._refresh_native_effort()

    assert not await sdk.apply_effort_live("medium")
    assert not sdk.can_apply_effort_live
    assert cli.applies() == []
    assert sdk.applied_effort == sdk.native_effort == cli.native == "high"
