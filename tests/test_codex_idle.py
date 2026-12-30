"""Codex idle observation must be a passive subscriber, including across accounts."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from cc_remote.protocol import (
    Delta, EMPTY_VIEW_SID, ForkSession, ForkSessionWorktree, GetHistory, Ping,
    ReorderQueuedQueries, SetCodexContext, StartReview, StopBackgroundAgent,
)
from cc_remote.session_messages import reference
from cc_remote.wrapper import idle_observation
from cc_remote.wrapper.codex_handle import CodexHandle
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
