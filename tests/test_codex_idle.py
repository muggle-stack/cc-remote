"""Passive Codex observation and explicitly initiated subscription transitions."""
import asyncio
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from cc_remote.protocol import (
    ClearGoal, Delta, EMPTY_VIEW_SID, ForkSession, ForkSessionWorktree, GetHistory, GetStatus,
    Ping, Query, ReorderQueuedQueries, SetCodexContext, SetGoal, StartReview, StopBackgroundAgent,
)
from cc_remote.session_messages import reference
from cc_remote.wrapper import idle_observation
from cc_remote.wrapper.codex_handle import CodexHandle
from cc_remote.wrapper.codex_sleep import try_sleep
from cc_remote.wrapper.command_router import COMMAND_HANDLER_NAMES
from cc_remote.wrapper.process_scan import ProcessIdentity
from cc_remote.wrapper.resource_profiles import RESOURCE_PROFILES
from cc_remote.wrapper.session_messages import SessionMessages
from tests.test_codex_profiles import _context, _machine

pytestmark = pytest.mark.asyncio


def _sql(path, sql, *values):
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(sql, values)


def _resident(machine, native, account="primary"):
    key = machine._codex_wire_sid(account, native)
    ctx = _context(key, native, account)
    home = Path(machine._codex_profile_for_ctx(ctx).home)
    if not (home / "state_5.sqlite").exists():
        home.mkdir(exist_ok=True)
        _sql(home / "state_5.sqlite",
             "CREATE TABLE threads(id TEXT PRIMARY KEY, rollout_path, cwd, archived, source)")
        _sql(home / "goals_1.sqlite", "CREATE TABLE thread_goals(thread_id TEXT PRIMARY KEY, status)")
        _sql(home / "goals_1.sqlite",
             "CREATE TABLE thread_goal_continuation_deferrals(thread_id TEXT PRIMARY KEY)")
        _sql(home / "queue_1.sqlite", "CREATE TABLE queued_items(thread_id TEXT PRIMARY KEY)")
    path = str(home / f"{native}.jsonl")
    _sql(home / "state_5.sqlite", "INSERT INTO threads VALUES(?, ?, ?, 0, 'cli')", native, path, ctx.cwd)
    sdk = ctx.sdk = CodexHandle(machine.cfg, cwd=ctx.cwd, codex_home=str(home))
    sdk.thread_id = native
    sdk.bound_codex_home = str(home)
    sdk._daemon_process_identity = ProcessIdentity(42, 99)
    sdk._using_daemon_proxy = True
    sdk._daemon_proxy_established = True
    sdk.proc = SimpleNamespace(returncode=None)
    sdk._reader = SimpleNamespace(done=lambda: False)
    sdk._initial_idle = True
    sdk.disconnect = AsyncMock(side_effect=AssertionError("must not stop a proxy"))
    sdk._request = AsyncMock(side_effect=AssertionError("must not wake a thread"))
    ctx.codex_background_scope = (str(home), native)
    ctx.codex_background_processes = {}
    machine._register_resident(key, ctx)
    machine._watch[key] = dict(
        engine="codex", path=path, native_session_id=native, codex_profile_id=account,
        file_available=True, scan_complete=True, file_id=(1, 2), file_times=(3, 4), size=100,
        holders=set(), private_holders={sdk.bound_daemon_identity},
    )
    return ctx


@pytest.fixture
def observed(tmp_path, monkeypatch):
    machine, _ = _machine(tmp_path)
    now = [1000]
    monkeypatch.setattr(idle_observation, "monotonic", lambda: now[0])

    async def sample(elapsed=0, *, refresh=True):
        now[0] += elapsed
        if refresh:
            for key, ctx in machine.sessions.items():
                machine._watch[key]["idle_checked_at"] = now[0]
                ctx.codex_tasks_checked = ctx.codex_agents_checked = now[0]
        return await machine._codex_idle.sample(machine)

    return machine, sample


@pytest.mark.parametrize("mode", RESOURCE_PROFILES)
async def test_thresholds_never_release_a_subscription_or_touch_replay(observed, mode):
    machine, sample = observed
    ctx = _resident(machine, "private-thread")
    machine._apply_resource_budget(RESOURCE_PROFILES[mode])
    await machine._emit(ctx, Delta(message_id="message", text="private"))
    for minute in range(61):
        report = await sample(60 if minute else 0)
        assert report["observe_only"]
        assert report["observing"] == {"shared": 1}
        assert report["candidates"] == {
            "low_memory": {"shared": 1} if minute >= 15 else {},
            "balanced": {"shared": 1} if minute >= 60 else {},
        }
    assert "private" not in json.dumps(report)
    assert machine._watch[ctx.key]["private_holders"] == {ctx.sdk.bound_daemon_identity}
    assert list(machine.sessions.values()) == [ctx]
    assert ctx.seq == ctx.buffer.tail_seq == len(machine.transport.sent) == 1
    ctx.sdk.disconnect.assert_not_called()
    ctx.sdk._request.assert_not_called()


async def test_multi_device_views_and_native_account_isolation(observed):
    machine, sample = observed
    a = _resident(machine, "same")
    b = _resident(machine, "same", "stack")
    machine._focus_session(a)
    await machine._dispatch_incoming_command(Ping(n=1, sid=b.key))
    await machine._dispatch_incoming_command(Ping(n=2, sid=EMPTY_VIEW_SID))
    await machine._command_scheduler.drain()
    assert (await sample())["blocked"] == {"viewed": 2}
    assert (await sample(91))["observing"] == {"shared": 2}
    assert machine.focused_sid == a.key
    machine._codex_idle.observe_command(machine, Ping(n=3))
    assert (await sample())["blocked"] == {"unknown_view": 2}
    home = Path(a.sdk.codex_home)
    _sql(home / "goals_1.sqlite", "INSERT INTO thread_goals VALUES('same','active')")
    assert (await sample(91))["blocked"] == {"goal": 1}
    assert b.idle_clock.since is not None and a.idle_clock.since is None
    _sql(home / "goals_1.sqlite", "UPDATE thread_goals SET status='complete'")
    assert (await sample())["blocked"] == {}
    _sql(home / "goals_1.sqlite", "INSERT INTO thread_goal_continuation_deferrals VALUES('same')")
    assert (await sample())["blocked"] == {"goal": 1}
    _sql(home / "goals_1.sqlite", "DELETE FROM thread_goal_continuation_deferrals")
    _sql(home / "queue_1.sqlite", "INSERT INTO queued_items VALUES('same')")
    assert (await sample())["blocked"] == {"queued": 1}
    _sql(home / "state_5.sqlite", "UPDATE threads SET archived=1")
    assert (await sample())["blocked"] == {"not_resumable": 1}
    (home / "queue_2.sqlite").touch()
    assert (await sample())["blocked"] == {"metadata_unavailable": 1}
    (home / "queue_2.sqlite").unlink()
    (home / "goals_1.sqlite").unlink()
    assert (await sample())["blocked"] == {"metadata_unavailable": 1}
    assert not (home / "goals_1.sqlite").exists()
    assert b.idle_clock.since is not None


async def test_deliveries_questions_and_turn_leases_are_not_consumed(observed):
    machine, sample = observed
    a, b, c, d, e, f = [_resident(machine, name) for name in "abcdef"]
    machine._session_messages = SessionMessages(machine)
    store = machine._session_messages.store
    sender, receiver = (reference("codex", ctx.key) for ctx in (a, b))
    row, _ = store.claim(sender, "q", receiver, "private", queue=True)
    machine._session_presentation.mark_completion("codex", c.key, "m")
    machine._codex_turn_leases.claim(d.key, "turn", "message")
    e.sdk._pending_server_request_ids.add(3)
    f.codex_background_processes = {"hidden-task": object()}
    report = await sample()
    assert report["blocked"] == {
        "message": 2, "unread": 1, "turn_lease": 1, "question": 1, "background": 1,
    }
    assert store.get(sender, "q") == row
    assert machine._session_presentation.completion_unread("codex", c.key)
    assert machine._codex_turn_leases.list()[0].session_id == d.key
    assert not machine.transport.sent



async def test_incomplete_activity_and_unsupported_owners(observed):
    machine, sample = observed
    work, side, direct, stale, question, other, pending, private, partial, mismatch = [
        _resident(machine, name) for name in "abcdefghij"]
    work.space = "work"
    side.btw = True
    direct.sdk._using_daemon_proxy = False
    stale.sdk._initial_idle = False
    question.pending_model_ask_id = "ask"
    other.sdk.last_thread_status = {"type": "active"}
    pending.sdk._pending[1] = object()
    machine._watch[private.key]["private_holders"].add(ProcessIdentity(42, 100))
    machine._watch[partial.key]["partial"] = b"incomplete"
    mismatch.sdk.bound_codex_home = "wrong-account"
    assert (await sample())["blocked"] == {
        "other_owner": 3, "proxy_unconfirmed": 1, "question": 1, "native_active": 1,
        "operation": 1, "ownership": 3,
    }


async def test_stale_or_missing_watch_and_task_snapshots(observed):
    machine, sample = observed
    ctx = _resident(machine, "thread")
    ctx.sdk.codex_home = None  # legacy default, the real child environment was recorded on bind
    assert (await sample())["observing"] == {"shared": 1}
    for field, reason in (("codex_tasks_checked", "task_snapshot_unavailable"),
                          ("codex_agents_checked", "agent_scan_unverified")):
        setattr(ctx, field, None)
        assert (await sample(refresh=False))["blocked"] == {reason: 1}
        assert ctx.idle_clock.since is None
        await sample()
    assert (await sample(31, refresh=False))["blocked"] == {"ownership": 1}
    machine._watch[ctx.key]["scan_complete"] = False
    assert (await sample())["blocked"] == {"ownership": 1}
    machine._watch[ctx.key]["scan_complete"] = True
    ctx.sdk.last_goal = {"status": "paused"}
    assert (await sample())["blocked"] == {"goal": 1}
    ctx.sdk.last_goal = {"status": "complete"}
    async with ctx.launch_lock:
        assert (await sample())["blocked"] == {"operation": 1}
    ctx.codex_goal_mutation = True
    assert (await sample())["blocked"] == {"goal": 1}


async def test_between_samples_activity_generation_and_gaps_restart_clock(observed):
    machine, sample = observed
    ctx = _resident(machine, "mine")
    await sample()
    for target in ("other", "mine"):
        await ctx.sdk._dispatch({
            "method": "thread/queue/changed", "params": {"threadId": target, "items": []}})
        await sample(60)
        assert ctx.idle_clock.since == (1000 if target == "other" else 1120)
    machine._watch[ctx.key]["size"] += 1
    await sample(60)
    assert ctx.idle_clock.since == 1180
    await sample(136)
    assert ctx.idle_clock.since == 1316
    await machine._set_state(ctx, "running")
    await machine._set_state(ctx, "idle")
    await sample(60)
    assert ctx.idle_clock.since == 1376
    machine._watch[ctx.key]["private_holders"].clear()
    ctx.sdk._daemon_process_identity = ProcessIdentity(42, 101)
    await sample(60)
    assert ctx.idle_clock.since == 1436
    machine.transport.connected = False
    assert (await sample(60))["blocked"] == {"disconnected": 1}
    assert ctx.idle_clock.since is None


async def test_new_activity_during_worker_read_invalidates_observation(observed, monkeypatch):
    machine, sample = observed
    a, b, c = [_resident(machine, name) for name in "abc"]
    await sample()
    observer = machine._codex_idle
    pending = observer.pending

    async def change(machine, bindings):
        result = await pending(machine, bindings)
        observer.observe_command(machine, Ping(n=3, sid=a.key))
        b.sdk.last_thread_status = {"type": "active"}
        machine.sessions.pop(c.key)
        return result

    monkeypatch.setattr(observer, "pending", change)
    report = await sample(60)
    assert report["blocked"] == {"changed": 3}
    assert all(ctx.idle_clock.since is None for ctx in (a, b, c))


@pytest.fixture
def scanning(observed, monkeypatch):
    # Advance only the observer and the background poller's clock, never asyncio's.
    monkeypatch.setattr("cc_remote.wrapper.machine.time",
                        SimpleNamespace(monotonic=idle_observation.monotonic))
    return observed


async def _defer_agent_scan(machine):
    # Take the only background slot, just as an unrelated history read would.
    await machine._history_scheduler.run(
        "claude", "other", machine._refresh_codex_background_processes, background=True)
    assert machine._history_scheduler.snapshot()["deferred"] == 1


async def test_deferred_scan_keeps_fresh_clocks_and_retries_next_poll(scanning):
    machine, sample = scanning
    residents = [_resident(machine, sid) for sid in "abcd"]
    await sample()
    await machine._refresh_codex_background_processes()
    for ctx in residents:
        ctx.idle_clock.since = 1000 - 50 * 60
    await sample(2, refresh=False)
    await _defer_agent_scan(machine)
    assert all(ctx.codex_agents_checked == 1000 for ctx in residents)
    assert all(ctx.idle_clock.since == 1000 - 50 * 60 for ctx in residents)
    report = await sample(refresh=False)
    assert report["candidates"] == {"low_memory": {"shared": 4}, "balanced": {}}
    # The 15s idle backoff from the last success must not suppress this retry.
    await machine._refresh_codex_background_processes(periodic=True)
    assert all(ctx.codex_agents_checked == 1002 for ctx in residents)
    assert all(ctx.idle_clock.since == 1000 - 50 * 60 for ctx in residents)


@pytest.mark.parametrize("deferred", [True, False])
async def test_scan_gap_resets_clock_even_if_it_recovers_between_samples(scanning, deferred):
    machine, sample = scanning
    fresh, expired, rebound = [_resident(machine, sid) for sid in "abc"]
    await sample()
    fresh.codex_agents_checked = 970
    expired.codex_agents_checked = 969
    rebound.codex_background_scope = ("/previous/account", rebound.session_id)
    if deferred:
        await _defer_agent_scan(machine)
        assert rebound.codex_agents_checked is None
        assert expired.codex_agents_checked != 1000
    else:
        await machine._refresh_codex_background_processes()
        assert expired.codex_agents_checked == 1000
    assert fresh.idle_clock.since == 1000
    assert expired.idle_clock.since is None and rebound.idle_clock.since is None
    if deferred:
        assert (await sample(refresh=False))["blocked"] == {
            "agent_scan_stale": 1, "agent_scan_unverified": 1}


@pytest.mark.parametrize("archived", [0, 1])
async def test_missing_agent_rollout_is_diagnosed_only_for_its_parent(scanning, archived):
    machine, sample = scanning
    parent, other = [_resident(machine, sid) for sid in ("parent", "other")]
    await sample()
    home = Path(parent.sdk.codex_home)
    source = {"subagent": {"thread_spawn": {"parent_thread_id": parent.session_id}}}
    _sql(home / "state_5.sqlite", "INSERT INTO threads VALUES('child', ?, '', ?, ?)",
         str(home / "sessions" / "missing.jsonl"), archived, json.dumps(source))
    await machine._refresh_codex_background_processes()
    report = await sample(refresh=False)
    assert report["blocked"] == {"agent_file_missing": 1}
    assert parent.idle_clock.since is None and other.idle_clock.since == 1000
    assert not parent.codex_background_processes and "missing.jsonl" not in json.dumps(report)


@pytest.mark.parametrize("source,reason", [
    ("codex_agent_activity.CodexAgentActivity.read_with_progress", "agent_catalog_unavailable"),
    ("codex_tasks.read_task_activity", "task_snapshot_unavailable"),
])
async def test_failed_scan_invalidates_previous_success_immediately(scanning, monkeypatch, source, reason):
    machine, sample = scanning
    ctx = _resident(machine, "thread")
    await sample()

    def broken(*args):
        raise sqlite3.OperationalError("catalog read failed")

    with monkeypatch.context() as patch:
        patch.setattr(f"cc_remote.wrapper.{source}", broken)
        await machine._refresh_codex_background_processes()
    assert ctx.idle_clock.since is None
    assert (await sample(refresh=False))["blocked"] == {reason: 1}
    await machine._refresh_codex_background_processes(periodic=True)
    assert (await sample(2, refresh=False))["observing"] == {"shared": 1}
    assert ctx.idle_clock.since == 1002


@pytest.mark.parametrize("model,kwargs", [
    (StartReview, dict(target="uncommittedChanges")),
    (SetCodexContext, dict(max_context_tokens=50000)),
    (ReorderQueuedQueries, dict(expected=["1", "2"], order=["2", "1"], client_id="test", cmd_id="r")),
    (StopBackgroundAgent, dict(cmd_id="test", run_id="foo", stop_id="bar")),
    (ForkSession, dict(request_id="q", last_turn_id="t")),
    (ForkSessionWorktree, dict(request_id="q")),
])
async def test_interactive_command_resets_only_the_target_clock(observed, model, kwargs):
    machine, _ = observed
    a, b = [_resident(machine, "same", profile) for profile in ("primary", "stack")]
    machine.focused_sid = a.key
    if model is StopBackgroundAgent:
        a.engine = b.engine = "claude"
    field = "session_id" if "session_id" in model.model_fields else "sid"
    command = model(**{field: b.key}, **kwargs)
    a.idle_clock.since = b.idle_clock.since = 1
    for observer in (machine._claude_idle, machine._codex_idle):
        observer.observe_command(machine, GetHistory(session_id=b.key))
    assert a.idle_clock.since == b.idle_clock.since == 1
    for observer in (machine._claude_idle, machine._codex_idle):
        observer.observe_command(machine, command)
    assert b.idle_clock.since is None and a.idle_clock.since == 1


async def test_observed_commands_are_real_router_names():
    assert idle_observation._ACTIVITY_COMMANDS <= COMMAND_HANDLER_NAMES.keys()


@pytest.fixture
def subscription(scanning):
    machine, sample = scanning
    ctx = _resident(machine, "native", "stack")
    machine._apply_resource_budget(RESOURCE_PROFILES["low_memory"])
    machine._prime_codex_ownership = AsyncMock(return_value=False)
    sdk = ctx.sdk
    server = sdk.bound_daemon_identity
    sdk.daemon_manager = SimpleNamespace(current_process_identity=lambda: server)

    async def rpc(method, params=None):
        if method == "thread/read":
            return {"thread": {"id": "native", "status": {"type": "idle"}}}
        if method == "thread/turns/list":
            return {"data": [{"id": "last", "status": "completed"}]}
        if method == "thread/unsubscribe":
            assert params == {"threadId": "native"}
            return {"status": "unsubscribed"}
        if method == "account/read":
            return {"account": {"type": "apiKey"}}
        assert method == "config/read", method
        return {"config": {}}

    async def rebound(resume_id, cwd, reason):
        assert resume_id == "native" and cwd == ctx.cwd
        sdk.idle_activity = object()
        sdk._generation += 1
        sdk.last_thread_status = {"type": "idle"}

    sdk.force_reconnect = AsyncMock(side_effect=rebound)
    sdk._request = AsyncMock(side_effect=rpc)
    sdk.query = AsyncMock(side_effect=AssertionError("resume must never submit input"))
    return machine, ctx, sample


async def _observe_window(sample, minutes=15):
    await sample()
    for _ in range(minutes):
        await sample(60)


def _methods(ctx):
    return [call.args[0] for call in ctx.sdk._request.call_args_list]


@pytest.mark.parametrize("mode,minutes", [("performance", 61), ("balanced", 60), ("low_memory", 15)])
async def test_unsubscribe_keeps_replay_and_requires_an_explicit_wake(subscription, mode, minutes):
    machine, ctx, sample = subscription
    machine._apply_resource_budget(RESOURCE_PROFILES[mode])
    await machine._emit(ctx, Delta(message_id="m", text="retained"))
    ring, sdk = ctx.buffer, ctx.sdk
    await _observe_window(sample, minutes-1)
    assert not await try_sleep(machine, ctx.key)
    assert not _methods(ctx)
    await sample(60)
    if mode == "performance":
        assert not await try_sleep(machine, ctx.key)
        assert not _methods(ctx)
        return
    assert await try_sleep(machine, ctx.key)
    assert not await try_sleep(machine, ctx.key)
    assert _methods(ctx) == ["thread/read", "thread/turns/list", "thread/unsubscribe"]
    assert machine.sessions[ctx.key] is ctx and ctx.sdk is sdk
    assert ctx.seq == ring.tail_seq == 1 and ctx.buffer is ring
    assert (await sample(60))["blocked"] == {"resubscribe_required": 1}
    machine._focus_session(ctx)
    status = await machine._handle_get_status(GetStatus(sid=ctx.key))
    assert status.type == "status_report"
    machine._recover_unleased_codex_goal = AsyncMock()
    machine._recover_unleased_codex_callback = AsyncMock()
    assert not await machine._recover_codex_owned_turn(ctx, ctx.key)
    machine._recover_unleased_codex_goal.assert_not_awaited()
    machine._recover_unleased_codex_callback.assert_not_awaited()
    sdk.force_reconnect.assert_not_awaited()
    sdk.disconnect.assert_not_awaited()
    assert ctx.codex_sleep is not None
    assert await machine._ensure_codex_daemon_generation(ctx, reason="query preflight")
    assert ctx.codex_sleep is None and ctx.idle_clock.since is None
    assert await machine._ensure_codex_daemon_generation(ctx, reason="final query preflight")
    sdk.force_reconnect.assert_awaited_once()
    sdk.query.assert_not_called()
    frames = ring.replay_from(0, cc_session_id=ctx.session_id, state=ctx.state)
    assert [f.text for f in frames if f.type == "delta"] == ["retained"]
    assert not frames[0].rebuild


@pytest.mark.parametrize("change", [
    "view", "busy", "replacement", "profile", "daemon", "goal", "turn", "approval",
    "unavailable", "queue", "incomplete", "new_sample", "policy", "maintenance", "unbound",
])
async def test_sleep_rechecks_authority_after_preflight(subscription, change):
    machine, ctx, sample = subscription
    await _observe_window(sample)
    sdk = ctx.sdk

    async def activity(thread):
        assert not ctx.query_lock.locked() and not ctx.codex_daemon_generation_lock.locked()
        if change == "view":
            ctx.idle_clock.renew_view()
        elif change == "busy":
            ctx.state = "running"
        elif change == "replacement":
            machine.sessions.pop(ctx.key)
        elif change == "profile":
            machine._codex_profile_revision += 1
        elif change == "daemon":
            sdk.daemon_manager.current_process_identity = lambda: ProcessIdentity(42, 100)
        elif change == "goal":
            sdk.last_goal = {"status": "active"}
        elif change == "turn":
            return "idle", {"status": "inProgress"}
        elif change == "approval":
            sdk._pending_server_request_ids.add(1)
        elif change == "unavailable":
            raise OSError()
        elif change == "queue":
            ctx.queued_query_starting_msg_id = "arrived"
        elif change == "incomplete":
            machine._watch[ctx.key]["scan_complete"] = False
        elif change == "new_sample":
            await sample(1)
        elif change == "policy":
            machine._apply_resource_budget(RESOURCE_PROFILES["performance"])
        elif change == "maintenance":
            machine._ui_updates.guarded = lambda: True
        elif change == "unbound":
            sdk._daemon_proxy_established = False
        return "idle", None

    sdk.read_shared_thread_activity = AsyncMock(side_effect=activity)
    assert not await try_sleep(machine, ctx.key)
    sdk.read_shared_thread_activity.assert_awaited_once()
    assert ctx.codex_sleep is None and "thread/unsubscribe" not in _methods(ctx)
    sdk.disconnect.assert_not_called()


@pytest.mark.parametrize("pending", ["lease", "unread", "goal", "queue", "external", "agent"])
async def test_sleep_rechecks_durable_and_background_work(subscription, pending):
    machine, ctx, sample = subscription
    await _observe_window(sample)
    home = Path(ctx.sdk.codex_home)
    if pending == "lease":
        machine._codex_turn_leases.claim(ctx.key, "turn", "message")
    elif pending == "unread":
        machine._session_presentation.mark_completion("codex", ctx.key, "msg")
    elif pending == "goal":
        _sql(home / "goals_1.sqlite", "INSERT INTO thread_goals VALUES('native','active')")
    elif pending == "queue":
        _sql(home / "queue_1.sqlite", "INSERT INTO queued_items VALUES('native')")
    elif pending == "external":
        machine._prime_codex_ownership.return_value = True
    elif pending == "agent":
        ctx.codex_background_processes = {"child": object()}
    assert not await try_sleep(machine, ctx.key)
    assert "thread/unsubscribe" not in _methods(ctx)
    assert ctx.codex_sleep is None


@pytest.mark.parametrize("outcome", ["timeout", "cancel", "bad_reply", "notSubscribed", "notLoaded"])
async def test_unconfirmed_unsubscribe_requires_a_new_subscription(subscription, outcome):
    machine, ctx, sample = subscription
    await _observe_window(sample)
    sdk = ctx.sdk
    rpc = sdk._request.side_effect

    async def lost(method, params):
        if method != "thread/unsubscribe":
            return await rpc(method, params)
        assert ctx.codex_sleep is not None and ctx.query_lock.locked()
        if outcome == "cancel":
            raise asyncio.CancelledError()
        if outcome == "timeout":
            raise TimeoutError()
        return None if outcome == "bad_reply" else {"status": outcome}

    sdk._request.side_effect = lost
    if outcome == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await try_sleep(machine, ctx.key)
    else:
        assert not await try_sleep(machine, ctx.key)
    assert not ctx.query_lock.locked() and not ctx.codex_daemon_generation_lock.locked()
    assert ctx.codex_sleep is not None and not await try_sleep(machine, ctx.key)
    assert _methods(ctx).count("thread/unsubscribe") == 1
    assert await machine._ensure_codex_daemon_generation(ctx, reason="query preflight")
    sdk.force_reconnect.assert_awaited_once()
    sdk.query.assert_not_called()


@pytest.mark.parametrize("change", [
    "owner", "generation", "thread", "cwd", "account", "path", "archived", "replacement",
    "maintenance", "no_receipt", "late_owner", "approval", "rebind_failed", "not_shared",
])
async def test_unsafe_resume_rejects_query_before_acceptance(subscription, change):
    machine, ctx, sample = subscription
    await _observe_window(sample)
    assert await try_sleep(machine, ctx.key)
    sdk, sleep, seq = ctx.sdk, ctx.codex_sleep, ctx.seq
    if change == "owner":
        machine._prime_codex_ownership.return_value = True
    elif change == "generation":
        machine._codex_profile_revision += 1
    elif change == "thread":
        sdk.thread_id = "other"
    elif change == "cwd":
        sdk._cwd = "other"
    elif change == "account":
        sdk.codex_home = "/other"
    elif change == "path":
        machine._watch[ctx.key]["file_id"] = (3, 4)
    elif change == "archived":
        _sql(Path(sdk.codex_home) / "state_5.sqlite", "UPDATE threads SET archived=1")
    elif change == "replacement":
        ctx.sdk = CodexHandle(machine.cfg)
    elif change == "maintenance":
        machine._ui_updates.guarded = lambda: True
    elif change == "no_receipt":
        sdk._initial_idle = False
    elif change == "late_owner":
        machine._prime_codex_ownership.side_effect = [False, True]
    elif change == "approval":
        sdk._pending_server_request_ids.add(1)
    elif change == "rebind_failed":
        sdk.force_reconnect.side_effect = RuntimeError("no daemon")
    elif change == "not_shared":
        sdk._using_daemon_proxy = sdk._daemon_proxy_established = False
    error = await machine._handle_query(Query(
        sid=ctx.key, prompt="do not send", msg_id="blocked", client_id="client"))
    assert error.type == "error" and error.msg_id == "blocked" and error.to == "client"
    assert ctx.codex_sleep is sleep and ctx.state == "idle" and ctx.seq == seq
    assert ctx.turn_task is None and ctx.active_msg_id is None
    sdk.query.assert_not_called()
    if change not in {"late_owner", "rebind_failed", "no_receipt"}:
        sdk.force_reconnect.assert_not_called()


@pytest.mark.parametrize("identity", ["same", "missing", "reused_pid", "another_writer"])
async def test_retry_after_failed_proxy_open_verifies_original_server(subscription, identity):
    machine, ctx, sample = subscription
    await _observe_window(sample)
    sdk = ctx.sdk
    assert await try_sleep(machine, ctx.key)
    server = sdk.bound_daemon_identity
    holders = machine._watch[ctx.key]["private_holders"]
    assert holders == {server}
    rebound = sdk.force_reconnect.side_effect

    async def fail_after_disconnect(*args, **kwargs):
        # The real reconnect closes the old proxy before starting the next.
        sdk.proc = sdk._reader = None
        await CodexHandle.disconnect(sdk)
        raise ConnectionError("new proxy unavailable")

    sdk.force_reconnect.side_effect = fail_after_disconnect
    error = await machine._handle_query(Query(sid=ctx.key, prompt="first", msg_id="not-sent"))
    assert error.type == "error" and error.msg_id == "not-sent"
    assert ctx.codex_sleep is not None and sdk.bound_daemon_identity is None
    if identity == "missing":
        sdk.daemon_manager.current_process_identity = lambda: None
    elif identity == "reused_pid":
        sdk.daemon_manager.current_process_identity = lambda: ProcessIdentity(42, 100)
    elif identity == "another_writer":
        holders.add(ProcessIdentity(43, 99))
    before = holders.copy()

    async def open_proxy(*args, **kwargs):
        sdk._dead = False
        sdk._daemon_process_identity = server
        sdk._using_daemon_proxy = True
        sdk.proc = SimpleNamespace(returncode=None)
        sdk._reader = SimpleNamespace(done=lambda: False)
        await rebound(*args, **kwargs)

    sdk.force_reconnect.side_effect = open_proxy
    ok = await machine._ensure_codex_daemon_generation(ctx, reason="explicit retry")
    assert ok == (identity == "same")
    assert (ctx.codex_sleep is None) == ok
    assert sdk.force_reconnect.await_count == (2 if ok else 1)
    assert machine._watch[ctx.key]["private_holders"] == before
    assert not ctx.queued_queries
    sdk.query.assert_not_called()


async def test_concurrent_wakes_after_lost_response_share_one_new_generation(subscription):
    machine, ctx, sample = subscription
    await _observe_window(sample)
    sdk = ctx.sdk
    assert await try_sleep(machine, ctx.key)
    rebound = sdk.force_reconnect.side_effect
    sdk.force_reconnect.side_effect = TimeoutError()
    result = await machine._handle_query(Query(sid=ctx.key, prompt="first", msg_id="unsent"))
    assert result.type == "error" and ctx.codex_sleep is not None
    ready, proceed = asyncio.Event(), asyncio.Event()

    async def pause(*args, **kwargs):
        ready.set()
        await proceed.wait()
        await rebound(*args, **kwargs)

    sdk.force_reconnect.side_effect = pause
    first = asyncio.create_task(machine._ensure_codex_daemon_generation(ctx, reason="first"))
    await asyncio.wait_for(ready.wait(), 1)
    assert not machine._session_can_evict(ctx.key, ctx)
    second = asyncio.create_task(machine._ensure_codex_daemon_generation(ctx, reason="second"))
    proceed.set()
    assert await asyncio.gather(first, second) == [True, True]
    assert sdk.force_reconnect.await_count == 2  # One failure and one successful rebind.
    assert ctx.codex_sleep is None and not ctx.queued_queries
    sdk.query.assert_not_called()


async def test_late_user_intent_during_unsubscribe_waits_for_resume(subscription):
    machine, ctx, sample = subscription
    await _observe_window(sample)
    sdk = ctx.sdk
    sent, release = asyncio.Event(), asyncio.Event()
    rpc = sdk._request.side_effect

    async def pause(method, params):
        if method == "thread/unsubscribe":
            sent.set()
            await release.wait()
        return await rpc(method, params)

    sdk._request.side_effect = pause
    closing = asyncio.create_task(try_sleep(machine, ctx.key))
    await asyncio.wait_for(sent.wait(), 1)
    machine._codex_idle.observe_command(machine, Ping(n=1, sid=ctx.key))
    wake = asyncio.create_task(machine._ensure_codex_daemon_generation(ctx, reason="query preflight"))
    await asyncio.sleep(0)
    assert not wake.done() and not sdk.force_reconnect.called
    release.set()
    assert not await closing  # Do not report a quiet release after a new view.
    assert await wake and ctx.codex_sleep is None
    sdk.force_reconnect.assert_awaited_once()


async def test_status_after_daemon_replacement_does_not_resume(subscription):
    machine, ctx, sample = subscription
    await _observe_window(sample)
    assert await try_sleep(machine, ctx.key)
    sdk = ctx.sdk
    sdk.daemon_manager.current_process_identity = lambda: ProcessIdentity(42, 100)
    result = await machine._handle_get_status(GetStatus(sid=ctx.key, cmd_id="poll"))
    assert result.type == "error" and result.request_id == "poll"
    sdk.force_reconnect.assert_not_called()
    assert ctx.codex_sleep is not None


@pytest.mark.parametrize("clear", [False, True])
async def test_goal_mutation_cannot_use_a_detached_subscription(subscription, clear):
    machine, ctx, sample = subscription
    await _observe_window(sample)
    assert await try_sleep(machine, ctx.key)
    sdk = ctx.sdk
    sdk.force_reconnect.side_effect = TimeoutError()
    sdk.set_goal, sdk.clear_goal = AsyncMock(), AsyncMock()
    target = dict(sid=ctx.key, cmd_id="new-goal", client_id="client")
    if clear:
        result = await machine._handle_clear_goal(ClearGoal(**target))
    else:
        result = await machine._handle_set_goal(SetGoal(objective="test", **target))
    assert result.type == "error" and result.request_id == "new-goal" and result.to == "client"
    sdk.force_reconnect.assert_awaited_once()
    sdk.set_goal.assert_not_called()
    sdk.clear_goal.assert_not_called()
    assert ctx.codex_sleep is not None and not ctx.codex_goal_mutation


@pytest.mark.parametrize("change", [
    "removed", "context", "handle", "account", "unconfirmed", "error", "cancel", "cancel_bind",
    "newer_proxy",
])
async def test_failed_wake_closes_only_its_own_new_proxy(subscription, change):
    machine, ctx, sample = subscription
    await _observe_window(sample)
    assert await try_sleep(machine, ctx.key)
    sdk, marker = ctx.sdk, ctx.codex_sleep
    rebound = sdk.force_reconnect.side_effect
    opened = SimpleNamespace(returncode=None)
    other = SimpleNamespace(returncode=None)
    closed = []

    async def close():
        closed.append(sdk.proc)
        sdk.proc = None

    async def connect(*args, **kwargs):
        await rebound(*args, **kwargs)
        sdk.proc = opened
        if change == "removed":
            machine.sessions.pop(ctx.key)
        elif change == "context":
            machine.sessions[ctx.key] = _context(ctx.key, ctx.session_id, "stack")
        elif change == "handle":
            ctx.sdk = SimpleNamespace(disconnect=AsyncMock())
        elif change == "account":
            sdk.bound_codex_home = "/different-account"
        elif change == "unconfirmed":
            sdk._initial_idle = False
        elif change == "cancel_bind":
            raise asyncio.CancelledError()

    async def check(sid):
        if sdk.proc is opened:
            if change == "error":
                raise OSError()
            if change == "cancel":
                raise asyncio.CancelledError()
            if change == "newer_proxy":
                sdk.proc = other
                sdk._generation += 1
        return False

    sdk.disconnect = AsyncMock(side_effect=close)
    sdk.force_reconnect.side_effect = connect
    machine._prime_codex_ownership.side_effect = check
    attempt = machine._ensure_codex_daemon_generation(ctx, reason="query preflight")
    if change in {"cancel", "cancel_bind"}:
        with pytest.raises(asyncio.CancelledError):
            await attempt
    else:
        assert not await attempt
    if change == "newer_proxy":
        assert sdk.proc is other and not closed
    else:
        assert len(closed) == 1 and closed[0] is opened
    if change == "handle":
        ctx.sdk.disconnect.assert_not_called()
    assert ctx.codex_sleep is marker and not ctx.codex_daemon_generation_lock.locked()
    sdk.query.assert_not_called()


async def test_selected_scan_keeps_sibling_periodic_deadline(scanning):
    machine, sample = scanning
    a, b, c = [_resident(machine, sid) for sid in "abc"]
    await sample()
    await machine._refresh_codex_background_processes()
    started = b.idle_clock.since
    # Both selected checks fall three seconds before the regular account scan.
    for target in (a, c):
        await sample(12, refresh=False)
        await machine._refresh_codex_background_processes([target])
        assert target.codex_agents_checked == idle_observation.monotonic()
        assert b.codex_agents_checked == idle_observation.monotonic() - 12
        await sample(3, refresh=False)
        await machine._refresh_codex_background_processes(periodic=True)
        assert b.codex_agents_checked == idle_observation.monotonic()
    machine._watch[b.key]["idle_checked_at"] = idle_observation.monotonic()
    await sample(1.5, refresh=False)
    await machine._refresh_codex_background_processes(periodic=True)
    assert b.idle_clock.since == started and started is not None


@pytest.mark.parametrize("status", ["active", "paused", "complete", "queued", "missing"])
async def test_clear_goal_after_idle_explains_only_a_verified_pending_goal(subscription, status):
    machine, ctx, sample = subscription
    await _observe_window(sample)
    assert await try_sleep(machine, ctx.key)
    sdk = ctx.sdk
    sdk.clear_goal = AsyncMock()
    if status == "queued":
        _sql(Path(sdk.codex_home) / "queue_1.sqlite", "INSERT INTO queued_items VALUES (?)", ctx.session_id)
    elif status == "missing":
        (Path(sdk.codex_home) / "goals_1.sqlite").unlink()
    else:
        _sql(Path(sdk.codex_home) / "goals_1.sqlite",
             "INSERT INTO thread_goals VALUES (?,?)", ctx.session_id, status)
    result = await machine._handle_clear_goal(ClearGoal(sid=ctx.key, cmd_id="clear", client_id="web"))
    assert result.request_id == "clear"
    if status == "complete":
        assert result.type == "goal_state" and ctx.codex_sleep is None
        sdk.clear_goal.assert_awaited_once()
        return
    assert result.type == "error" and result.to == "web" and ctx.codex_sleep is not None
    assert ("原 Codex 客户端" in result.message) == (status in {"active", "paused"})
    sdk.force_reconnect.assert_not_called()
    sdk.clear_goal.assert_not_called()
