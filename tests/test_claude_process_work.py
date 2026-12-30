"""Native timers and detached tools outlive the assistant's human Result."""
import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from cc_remote import claude_process_work
from cc_remote.claude_process_work import ClaudeProcessWork
from cc_remote.claude_service.client import worker_busy_for_upgrade
from cc_remote.wrapper import claude_sleep
from tests.test_claude_idle import _eligible, _resident
from tests.test_claude_service import FakeClient, environment, released
from tests.test_multisession import _mk_machine


def use(name, call="use", **args):
    return {"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": call, "name": name, "input": args}], "model": "fixture"}}


def result(call="use", *, error=False, **data):
    return {"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": call, "is_error": error}]},
        "tool_use_result": data}


def trigger(command, state="started", **fields):
    return {"type": "command_lifecycle", "command_uuid": command, "state": state, **fields}


def with_reminder(frame):
    frame["message"]["content"].insert(0, {"type": "text", "text": "<system-reminder>fixture</system-reminder>"})
    return frame


@pytest.mark.parametrize("name,fields,cancel,args,confirmation", [
    ("ScheduleWakeup", {"scheduledFor": 1000}, "ScheduleWakeup", {"stop": True}, {"stopped": True}),
    ("CronCreate", {"id": "job", "recurring": True}, "CronDelete", {"id": "job"}, {"id": "job"}),
    ("CronCreate", {"id": "job", "recurring": True}, "CronList", {}, {"jobs": []}),
])
def test_reminders_do_not_steal_native_receipts(name, fields, cancel, args, confirmation):
    work = ClaudeProcessWork()
    work.observe(use(name))
    work.observe(with_reminder(result(**fields)))
    assert work.pending
    work.observe(use(cancel, "stop", **args))
    work.observe(with_reminder(result("stop", **confirmation)))
    assert not work.pending


@pytest.mark.parametrize("other", ["tool_result", "web_search_tool_result"])
def test_batched_native_result_is_never_attributed_by_guessing(other):
    work = ClaudeProcessWork()
    work.observe(use("ScheduleWakeup"))
    work.observe(result(scheduledFor=1000))
    work.observe(use("ScheduleWakeup", "stop", stop=True))
    receipt = result("stop", stopped=True)
    receipt["message"]["content"].append({"type": other, "tool_use_id": "unrelated"})
    work.observe(receipt)
    assert work.pending


def test_wakeup_waits_for_exact_delivery_and_does_not_cancel_a_rearm():
    work = ClaudeProcessWork()
    work.observe(use("ScheduleWakeup", delaySeconds=60, prompt="private"))
    assert work.pending
    work.observe(result(scheduledFor=1000))
    work.observe({"type": "result", "subtype": "success"})
    work.observe({"type": "system", "subtype": "background_tasks_changed", "tasks": []})
    work.observe(trigger("old", wakeup_source="loop_wakeup", scheduled_for=900))
    work.observe(trigger("old", "completed"))
    assert work.pending
    work.observe(trigger("tick", wakeup_source="loop_wakeup", scheduled_for=1000))
    work.observe(trigger("wrong", "completed"))
    assert work.pending
    work.observe(use("ScheduleWakeup", "new"))
    work.observe(result("new", scheduledFor=3000))
    work.observe(trigger("tick", "completed"))
    assert work.pending
    work.observe(trigger("next", wakeup_source="loop_wakeup", scheduled_for=3000))
    assert work.pending
    work.observe(trigger("next", "completed"))
    assert not work.pending


def test_stop_requires_matching_success_and_cannot_clear_a_later_wakeup():
    work = ClaudeProcessWork()
    work.observe(use("ScheduleWakeup"))
    work.observe(result(scheduledFor=1000))
    work.observe(use("ScheduleWakeup", "stop", stop=True))
    work.observe(use("ScheduleWakeup", "new"))
    work.observe(result("new", scheduledFor=3000))
    work.observe(result("stop", stopped=True))
    work.observe(use("ScheduleWakeup", "failed", stop=True))
    work.observe(result("failed", error=True, stopped=True))
    assert work.pending
    work.observe(use("ScheduleWakeup", "cancel", stop=True))
    work.observe(result("cancel", stopped=True, scheduledFor=0))
    assert not work.pending


@pytest.mark.parametrize("recurring", [False, True])
def test_cron_requires_a_due_one_shot_or_confirmed_deletion(recurring):
    work = ClaudeProcessWork()
    work.observe(use("CronCreate", recurring=recurring, durable=False))
    work.observe(result(id="job", recurring=recurring, nextFireAt=100001))
    for stamp in ("", "1970-01-01T00:01:39Z"):
        work.observe(trigger("early", wakeup_source="schedule_wakeup", written_at=stamp))
        work.observe(trigger("early", "completed"))
        assert work.pending
    # The CLI's timestamp may be just before the nominal tick.
    work.observe(trigger("now", wakeup_source="schedule_wakeup", written_at="1970-01-01T00:01:40Z"))
    assert work.pending
    work.observe(trigger("now", "completed"))
    assert work.pending == recurring
    if recurring:
        work.observe(use("CronDelete", "delete", id="job"))
        work.observe(result("delete", id="other"))
        assert work.pending
        work.observe(use("CronDelete", "confirm", id="job"))
        work.observe(result("confirm", id="job"))
        assert not work.pending


@pytest.mark.parametrize("name,field", [("Monitor", "taskId"), ("Bash", "backgroundTaskId")])
@pytest.mark.parametrize("end", ["task_updated", "task_notification"])
def test_missing_task_start_still_guards_detached_command(name, field, end):
    work = ClaudeProcessWork()
    work.observe(use(name, run_in_background=True))
    work.observe(result(**{field: "job"}))
    work.observe({"type": "system", "subtype": "task_notification", "task_id": "other", "status": "completed"})
    assert work.pending
    work.observe({"type": "system", "subtype": end, "task_id": "job",
                  **({"patch": {"status": "killed"}} if end == "task_updated" else {"status": "completed"})})
    assert not work.pending


def test_unrelated_or_failed_calls_are_not_permanent_pins():
    work = ClaudeProcessWork()
    work.observe(use("Bash", run_in_background=False))
    work.observe(use("mcp__external__CronCreate"))
    work.observe({**use("CronCreate"), "isReplay": True})
    work.observe(use("CronCreate"))
    work.observe(result(error=True))
    assert not work.pending
    work.observe(use("CronCreate", "pending"))
    work.observe(result("unrelated", error=True))
    assert work.pending
    work.observe(result("pending"))
    assert work.pending


def test_ambiguous_delivery_needs_confirmation_and_old_inventory_cannot_cancel_new_work():
    work = ClaudeProcessWork()
    for job in ("a", "b"):
        work.observe(use("CronCreate", job))
        work.observe(result(job, id=job, nextFireAt=1000, recurring=False))
    work.observe(trigger("tick", wakeup_source="schedule_wakeup", written_at="2026-12-30T02:36:00Z"))
    work.observe(trigger("tick", "completed"))
    work.observe(use("CronDelete", "cancel", id="b"))
    work.observe(result("cancel", id="b"))
    assert work.pending
    work.observe(use("CronList", "old"))
    work.observe(use("ScheduleWakeup", "later"))
    work.observe(result("later", scheduledFor=3000))
    work.observe(result("old", jobs=[]))
    assert work.pending
    work.observe(use("CronList", "current"))
    work.observe(result("current", jobs=[]))
    assert not work.pending


def test_monitor_terminal_before_tool_result_does_not_reopen_task():
    work = ClaudeProcessWork()
    work.observe(use("Monitor"))
    work.observe({"type": "system", "subtype": "task_started", "task_id": "job", "tool_use_id": "use"})
    assert work.pending
    work.observe({"type": "system", "subtype": "task_updated", "task_id": "job", "patch": {"status": "killed"}})
    work.observe(result(taskId="job"))
    assert not work.pending


@pytest.mark.parametrize("name,field", [("Monitor", "taskId"), ("Bash", "backgroundTaskId")])
@pytest.mark.parametrize("end", ["task_updated", "task_notification"])
def test_terminal_without_call_id_before_its_receipt(name, field, end):
    work = ClaudeProcessWork()
    work.observe(use(name, run_in_background=True))
    work.observe({"type": "system", "subtype": "task_started", "task_id": "job"})
    work.observe({"type": "system", "subtype": end, "task_id": "job",
                  **({"patch": {"status": "killed"}} if end == "task_updated" else {"status": "completed"})})
    assert work.pending  # Still waiting for this call's native task ID.
    work.observe(with_reminder(result(**{field: "job"})))
    assert not work.pending
    work.observe(use(name, "later", run_in_background=True))
    work.observe(with_reminder(result("later", **{field: "job"})))
    assert work.pending  # A reused ID cannot inherit the old terminal.
    work.observe({"type": "system", "subtype": "task_notification", "task_id": "job", "status": "completed"})
    assert not work.pending


@pytest.mark.parametrize("terminal", ["cancelled", "failed", "aborted", "error"])
def test_only_matching_terminal_releases_a_firing_command(terminal):
    work = ClaudeProcessWork()
    work.observe(use("ScheduleWakeup"))
    work.observe(with_reminder(result(scheduledFor=1000)))
    work.observe(trigger("tick", wakeup_source="loop_wakeup", scheduled_for=1000))
    work.observe(trigger("other", terminal))
    work.observe(trigger("tick", "unrecognized"))
    assert work.pending
    work.observe(trigger("tick", terminal))
    assert not work.pending


@pytest.mark.parametrize("cron", [False, True])
def test_unstarted_timer_requires_overdue_grace_and_two_quiet_checks(monkeypatch, cron):
    clock = [0]
    monkeypatch.setattr(claude_process_work, "time", SimpleNamespace(
        time=lambda: clock[0], monotonic=lambda: clock[0]))
    work = ClaudeProcessWork()
    work.observe(use("CronCreate" if cron else "ScheduleWakeup"))
    work.observe(result(id="job", recurring=False, nextFireAt=1000, scheduledFor=1000))
    for clock[0] in (1, 3600, 3601):
        work.recheck_overdue(idle=True)
        assert work.pending
    work.observe(trigger("tick", "queued"))
    clock[0] += 120
    work.recheck_overdue(idle=True)
    assert work.pending
    work.observe(trigger("tick", "cancelled"))  # Never started, no scheduled_for.
    work.recheck_overdue(idle=True)
    clock[0] += 70
    work.recheck_overdue(idle=False)
    work.recheck_overdue(idle=True)
    clock[0] += 59
    work.recheck_overdue(idle=True)
    assert work.pending
    clock[0] += 1
    work.recheck_overdue(idle=True)
    assert not work.pending


@pytest.mark.parametrize("kind", ["recurring", "unknown", "multiple", "started", "rearmed"])
def test_quiet_checks_do_not_expire_other_work(monkeypatch, kind):
    clock = [5000]
    monkeypatch.setattr(claude_process_work, "time", SimpleNamespace(
        time=lambda: clock[0], monotonic=lambda: clock[0]))
    work = ClaudeProcessWork()
    work.observe(use("CronCreate"))
    work.observe(result(id="job", recurring=kind == "recurring", nextFireAt=None if kind == "unknown" else 1))
    work.recheck_overdue(idle=True)
    if kind in ("started", "rearmed"):
        work.observe(trigger("tick", wakeup_source="schedule_wakeup", written_at="1970-01-01T00:00:01Z"))
    if kind in ("multiple", "rearmed"):
        work.observe(use("ScheduleWakeup", "next"))
        work.observe(result("next", scheduledFor=10_000_000 if kind == "rearmed" else 5))
    if kind == "rearmed":
        work.observe(trigger("tick", "cancelled"))
    for _ in range(3):
        clock[0] += 120
        work.recheck_overdue(idle=True)
        assert work.pending


@pytest.mark.asyncio
@pytest.mark.parametrize("managed", [False, True])
async def test_cli_owner_rechecks_quiet_even_after_wall_time_jump(monkeypatch, managed):
    clock = [0]
    monkeypatch.setattr(claude_process_work, "time", SimpleNamespace(
        time=lambda: clock[0] + (86400 if clock[0] else 0), monotonic=lambda: clock[0]))
    async with environment() as (service, attach):
        machine, _ = _mk_machine()
        sdk = _resident(machine, "native-session").sdk
        sdk.client = await attach() if managed else FakeClient(options=None)
        worker = service.sessions[sdk.client.id] if managed else None
        ledger = worker.process_work if worker else sdk._process_work
        sdk._start_message_pump()
        try:
            ledger.observe(use("ScheduleWakeup"))
            ledger.observe(result(scheduledFor=1000))

            def pending():
                if worker:
                    return worker_busy_for_upgrade(worker.description())
                return sdk.process_work_pending

            for clock[0] in (1, 121, 3602):
                assert pending()
            if worker:
                worker.turn = {"id": "other", "start_seq": 0}
            else:
                sdk._turn_active = True
            clock[0] += 70
            assert pending() and ledger.pending
            if worker:
                worker.turn = None
            else:
                sdk._turn_active = False
            assert pending()
            clock[0] += 60
            assert not pending() and not ledger.pending
        finally:
            await sdk.disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize("managed", [False, True])
@pytest.mark.parametrize("terminal", ["completed", "cancelled"])
async def test_command_lifecycle_survives_sdk_parsing_and_is_acknowledged_in_order(managed, terminal):
    async with environment() as (service, attach), asyncio.timeout(5):
        machine, _ = _mk_machine()
        sdk = _resident(machine, "native-session").sdk
        sdk.client = await attach() if managed else FakeClient(options=None)
        worker = service.sessions[sdk.client.id] if managed else None
        native = worker.client if managed else sdk.client
        sdk.background_message_callback = AsyncMock()
        sdk._start_message_pump()
        try:
            await native.queue.put(use("ScheduleWakeup"))
            await native.queue.put(with_reminder(result(scheduledFor=1000)))
            await native.queue.put(trigger("tick", wakeup_source="loop_wakeup", scheduled_for=1000))
            while not sdk.process_work_pending or not native.queue.empty():
                await asyncio.sleep(0)
            assert sdk.idle_observation_blocked
            await native.queue.put(trigger("tick", terminal))
            while (not native.queue.empty() or sdk.idle_observation_blocked
                   or (worker and worker.ack != worker.journal.seq)):
                await asyncio.sleep(0)
            assert not sdk.process_work_pending
            assert not sdk.message_pump_failed
        finally:
            await sdk.disconnect()


@pytest.mark.asyncio
async def test_service_owns_timer_after_ack_prune_and_controller_replacement():
    async with environment() as (service, attach), asyncio.timeout(5):
        first = await attach()
        worker = service.sessions[first.id]
        stream = first.receive_messages()
        terminal = {"type": "result", "subtype": "success"}
        for frame in (use("CronCreate", prompt="private"), result(id="task", recurring=True), terminal):
            await worker.client.queue.put(frame)
            await anext(stream)
            await first.call("ack", {"seq": first.last_seq})
        assert first.process_work_pending is True
        assert not worker.journal.after(0)
        assert worker_busy_for_upgrade(worker.description())
        assert not await first.close_if_idle("native-session")
        await first.detach()
        await released(worker)
        second = await attach()
        assert second.id == first.id and second.process_work_pending is True
        assert not await second.close_if_idle("native-session")
        assert not service._idle(worker)
        stream = second.receive_messages()
        for frame in (use("CronDelete", "cancel", id="task"), result("cancel", id="task"), terminal):
            await worker.client.queue.put(frame)
            await anext(stream)
            await second.call("ack", {"seq": second.last_seq})
        assert second.process_work_pending is False
        assert await second.close_if_idle("native-session")
        assert worker.client.closed


@pytest.mark.asyncio
async def test_terminal_task_patch_retires_the_services_replay_seed():
    async with environment() as (service, attach), asyncio.timeout(5):
        client = await attach()
        worker = service.sessions[client.id]
        stream = client.receive_messages()
        for frame in (use("Monitor"), {"type": "system", "subtype": "task_started", "task_id": "job"},
                      {"type": "system", "subtype": "task_updated", "task_id": "job",
                       "patch": {"status": "killed"}}, with_reminder(result(taskId="job"))):
            await worker.client.queue.put(frame)
            await anext(stream)
            await client.call("ack", {"seq": client.last_seq})
        assert not worker.task_seeds and not worker.process_work.pending
        assert worker_busy_for_upgrade(worker.description())  # Response still in progress.
        await worker.client.queue.put({"type": "result", "subtype": "success"})
        await anext(stream)
        await client.call("ack", {"seq": client.last_seq})
        assert not worker_busy_for_upgrade(worker.description())
        assert await client.close_if_idle("native-session")


@pytest.mark.asyncio
async def test_late_schedule_invalidates_idle_close_eviction_and_local_release(monkeypatch):
    from cc_remote.wrapper import idle_observation

    now = [1000]
    monkeypatch.setattr(idle_observation, "monotonic", lambda: now[0])
    machine, ctx = await _eligible(now)
    machine.cfg.max_concurrent_sessions = 1
    assert machine._session_can_evict(ctx.key, ctx)
    ctx.sdk._process_work.observe(use("ScheduleWakeup"))
    assert not await claude_sleep.try_sleep(machine, ctx.key)
    ctx.sdk._process_work.observe(result(scheduledFor=1000))
    assert (await machine._claude_idle.sample(machine))["blocked"] == {"native_work": 1}
    assert ctx.idle_clock.since is None
    assert not await machine._ensure_session_capacity()
    assert await machine.release_claude_session(machine._claude_profile().config_dir, ctx.key) == "busy"
    assert machine._ui_updates.busy_count() == 1
    ctx.sdk.disconnect.assert_not_called()
    ctx.sdk.client = object()
    assert machine._session_can_evict(ctx.key, ctx)
    assert machine._ui_updates.busy_count() == 0


@asynccontextmanager
async def managed_resident():
    async with environment() as (service, attach), asyncio.timeout(5):
        machine, _ = _mk_machine()
        client = await attach()
        ctx = _resident(machine, "native-session")
        ctx.sdk.client = client
        ctx.sdk.service_metadata = {"service_id": client.id}
        ctx.sdk._message_pump_task = asyncio.create_task(asyncio.Event().wait())
        machine.cfg.max_concurrent_sessions = 1
        try:
            assert machine._session_can_evict(ctx.key, ctx)
            yield machine, ctx, client, service.sessions[client.id]
        finally:
            await ctx.sdk._stop_message_pump()


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["path", "file_id", "scan_complete", "file_available"])
async def test_service_eviction_needs_a_resumable_transcript(missing):
    async with managed_resident() as (machine, ctx, client, worker):
        machine._prime_claude_ownership = AsyncMock(return_value=False)
        watch = machine._watch[ctx.key]
        value = watch.pop(missing)
        client.close_if_idle = AsyncMock(wraps=client.close_if_idle)
        assert not await machine._ensure_session_capacity()
        client.close_if_idle.assert_not_awaited()
        assert ctx.claude_sleep is None and not worker.closed and not ctx.retired
        watch[missing] = value
        assert await machine._ensure_session_capacity()
        assert worker.closed and ctx.retired


@pytest.mark.asyncio
async def test_work_capacity_close_verifies_workspace_and_worker_activity():
    async with managed_resident() as (machine, ctx, client, worker):
        ctx.space, ctx.work_id = "work", "isolated-work"
        ctx.sdk.work_mode = True
        for metadata in (client.metadata, worker.metadata, ctx.sdk.service_metadata):
            metadata.update(space=ctx.space, work_id=ctx.work_id)
        assert not await client.call("close_if_idle", {"after": 0, "native_id": ctx.session_id})
        assert not await client.call("close_if_idle", {
            "after": 0, "native_id": ctx.session_id, "space": "work", "work_id": "other"})
        worker.process_work.observe(use("CronCreate"))
        assert not ctx.sdk.process_work_pending and not await machine._ensure_session_capacity()
        assert not worker.closed and ctx.claude_sleep is None
        worker.process_work.observe(result(error=True))
        assert await machine._ensure_session_capacity()
        assert ctx.retired and worker.closed


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["eviction", "release", "freed"])
async def test_service_rechecks_a_stale_eviction_choice(operation):
    async with managed_resident() as (machine, ctx, client, worker):
        original = client.close_if_idle

        async def late_work(sid):
            # The controller's last batch still says idle.
            worker.process_work.observe(use("CronCreate"))
            if operation == "freed":
                machine.sessions.pop("leaving")
            return await original(sid)

        client.close_if_idle = late_work
        if operation == "release":
            assert await machine.release_claude_session(
                machine._claude_profile().config_dir, ctx.key) == "busy"
            assert ctx.key not in machine._released_claude_sessions
        elif operation == "freed":
            _resident(machine, "leaving")
            _resident(machine, "other")
            machine.cfg.max_concurrent_sessions = 3
            assert await machine._ensure_session_capacity()
            assert list(machine.sessions) == [ctx.key, "other"]
            return
        else:
            assert not await machine._ensure_session_capacity()
        assert machine.sessions[ctx.key] is ctx and not ctx.retired
        assert ctx.claude_sleep is None and not worker.closed and client.ready.is_set()
        client.close_if_idle = original
        other = _resident(machine, "other")
        other.sdk.disconnect = AsyncMock()
        machine.cfg.max_concurrent_sessions = 2
        assert await machine._ensure_session_capacity()
        other.sdk.disconnect.assert_awaited_once()
        assert list(machine.sessions) == [ctx.key]
        worker.process_work.observe(result(error=True))
        machine.cfg.max_concurrent_sessions = 1
        assert await machine._ensure_session_capacity()
        assert not machine.sessions and worker.closed


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["queued", "focused"])
async def test_service_close_keeps_a_newly_requested_session_resident(action):
    async with managed_resident() as (machine, ctx, client, worker):
        original = client.close_if_idle

        async def late_input(sid):
            if action == "queued":
                ctx.queued_queries.append(SimpleNamespace())
            else:
                machine.focused_sid = ctx.key
            return await original(sid)

        client.close_if_idle = late_input
        assert not await machine._ensure_session_capacity()
        assert machine.sessions[ctx.key] is ctx and not ctx.retired
        assert ctx.claude_sleep.closed_generation is not None
        assert worker.closed and ctx.sdk.client is None


@pytest.mark.asyncio
async def test_cancelled_local_release_can_retry_after_verifying_service_exit():
    async with managed_resident() as (machine, ctx, client, worker):
        original = client.close_if_idle

        async def cancel_after_close(sid):
            assert await original(sid)
            raise asyncio.CancelledError()

        client.close_if_idle = cancel_after_close
        account = machine._claude_profile().config_dir
        with pytest.raises(asyncio.CancelledError):
            await machine.release_claude_session(account, ctx.key)
        assert worker.closed and ctx.key not in machine._released_claude_sessions
        assert machine.sessions[ctx.key] is ctx and not machine._session_can_evict(ctx.key, ctx)
        assert ctx.claude_sleep.closed_generation is None
        async with ctx.query_lock:
            assert await claude_sleep.reconcile(machine, ctx)
        assert await machine.release_claude_session(account, ctx.key) == "released"
