"""Exercise real device policies without launching a native model."""
import asyncio
import json
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from cc_remote.antigravity_service import GeminiService
from cc_remote.protocol import (
    Delta, GetResourceProfile, NewSession, ProtocolError, Query, ResourceProfile,
    SetResourceProfile, SwitchSession, deserialize, is_client_message, is_downstream, serialize,
)
from cc_remote.wrapper.resource_profiles import RESOURCE_PROFILES, read_budget, save_budget
from cc_remote.wrapper.ringbuffer import RingBuffer
from tests.test_multisession import _mk_ctx, _mk_machine

MIB = 1024 * 1024


def test_only_profile_commands_can_come_from_the_browser():
    query = GetResourceProfile(request_id="request")
    assert is_client_message(deserialize(serialize(query)))
    response = ResourceProfile(request_id="request", mode="performance")
    assert not is_client_message(response)
    assert not is_downstream(response)
    cmd = SetResourceProfile(request_id="set", mode="balanced")
    assert "claude_idle_reclaim" not in json.loads(serialize(cmd))
    for change in ({"mode": "fast"}, {"replay_bytes": 1}, {"prefetch": True},
                   {"claude_idle_reclaim": "false"}, {"claude_idle_reclaim": 1}):
        with pytest.raises(ProtocolError):
            deserialize(json.dumps({**cmd.model_dump(), **change}))


@pytest.mark.asyncio
async def test_reclaim_requires_explicit_opt_in_and_survives_legacy_mode_changes():
    machine, transport = _mk_machine()
    path = machine._resource_path
    save_budget(path, RESOURCE_PROFILES["low_memory"])
    for extra in ({}, {"claude_idle_reclaim": "true"}, {"claude_idle_reclaim": 1}):
        path.write_text(json.dumps({"schema": 1, "mode": "low_memory", **extra}))
        assert not read_budget(path).claude_idle_reclaim
    machine._apply_resource_budget(read_budget(path))
    ctx = _mk_ctx("s")
    machine._register_resident(ctx.key, ctx)
    ctx.idle_clock.since = 10
    enable = SetResourceProfile(client_id="web", request_id="on", mode="low_memory", claude_idle_reclaim=True)
    enabled = await machine._handle(enable)
    assert enabled.claude_idle_seconds == 900 and enabled.claude_idle_reclaim
    assert enabled.claude_sleeping == enabled.claude_unconfirmed == 0
    assert transport.sent[-1].request_id is None and transport.sent[-1].claude_idle_reclaim
    assert ctx.idle_clock.since is None and read_budget(path).claude_idle_reclaim
    ctx.idle_clock.since = 100
    performance = await machine._handle(SetResourceProfile(client_id="web", request_id="mode", mode="performance"))
    assert performance.claude_idle_reclaim and performance.claude_idle_seconds is None
    assert ctx.idle_clock.since is None and read_budget(path).claude_idle_reclaim
    disabled = await machine._handle(SetResourceProfile(
        client_id="web", request_id="off", mode="balanced", claude_idle_reclaim=False))
    assert disabled.claude_idle_seconds == 3600 and not disabled.claude_idle_reclaim
    assert not read_budget(path).claude_idle_reclaim


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["claude", "codex", "dsh", "antigravity"])
async def test_device_settings_never_dispatch_to_focused_engine(monkeypatch, engine):
    machine, transport = _mk_machine()
    ctx = _mk_ctx(f"{engine}@session")
    ctx.engine = engine
    machine._register_resident(ctx.key, ctx)
    machine.focused_sid = ctx.key
    connect = AsyncMock()
    monkeypatch.setattr(machine._dsh, "connection", connect)
    await machine._dispatch_incoming_command(GetResourceProfile(request_id="get", client_id="web"))
    await machine._dispatch_incoming_command(SetResourceProfile(
        request_id="save", client_id="web", mode="balanced"))
    await machine._command_scheduler.drain()
    connect.assert_not_awaited()
    assert [(f.request_id, f.mode) for f in transport.sent] == [
        ("get", "performance"), ("save", "balanced"), (None, "balanced")]
    assert machine.focused_sid == ctx.key and ctx.seq == 0


@pytest.mark.asyncio
async def test_profile_read_can_pass_session_creation_and_focus_barriers(monkeypatch):
    machine, transport = _mk_machine()
    release, read = asyncio.Event(), asyncio.Event()
    original = machine._process_command

    async def process(cmd):
        if cmd.type == "get_resource_profile":
            await original(cmd)
            read.set()
        else:
            await release.wait()

    monkeypatch.setattr(machine, "_process_command", process)
    try:
        await machine._dispatch_incoming_command(NewSession(client_id="web"))
        await machine._dispatch_incoming_command(Query(prompt="legacy", msg_id="no-sid"))
        await machine._dispatch_incoming_command(GetResourceProfile(request_id="read", client_id="web"))
        await asyncio.wait_for(read.wait(), 1)
        assert transport.sent[0].request_id == "read"
    finally:
        release.set()
        await machine._command_scheduler.drain()


@pytest.mark.asyncio
async def test_profile_write_orders_other_profiles_only_and_blocks_update_admission(monkeypatch):
    machine, transport = _mk_machine()
    release, started = threading.Event(), asyncio.Event()
    loop = asyncio.get_running_loop()
    original = machine._process_command
    sessions = {kind: asyncio.Event() for kind in ("query", "switch_session")}

    def slow_save(path, budget):
        loop.call_soon_threadsafe(started.set)
        assert release.wait(5)
        save_budget(path, budget)

    async def process(cmd):
        if cmd.type in sessions:
            sessions[cmd.type].set()
        else:
            await original(cmd)

    monkeypatch.setattr("cc_remote.wrapper.machine.save_budget", slow_save)
    monkeypatch.setattr(machine, "_process_command", process)
    try:
        await machine._dispatch_incoming_command(SetResourceProfile(
            client_id="a", request_id="save", mode="low_memory"))
        await asyncio.wait_for(started.wait(), 2)
        assert machine._ui_updates.busy_count() == 1
        await machine._dispatch_incoming_command(GetResourceProfile(client_id="b", request_id="read"))
        await machine._dispatch_incoming_command(Query(sid="a", msg_id="send", prompt="hello"))
        await machine._dispatch_incoming_command(SwitchSession(session_id="b"))
        await asyncio.wait_for(asyncio.gather(*(event.wait() for event in sessions.values())), 1)
        assert not transport.sent
    finally:
        release.set()
        await machine._command_scheduler.drain()
    assert machine._ui_updates.busy_count() == 0
    assert [(f.request_id, f.mode) for f in transport.sent] == [
        ("save", "low_memory"), (None, "low_memory"), ("read", "low_memory")]


@pytest.mark.asyncio
async def test_maintenance_rejection_keeps_profile_request_and_device_route(monkeypatch):
    machine, transport = _mk_machine()
    machine.focused_sid = "unrelated"
    monkeypatch.setattr(machine._ui_updates, "guarded", lambda: True)
    route = dict(client_id="web", owner_id="account", route_id="socket")
    await machine._dispatch_incoming_command(GetResourceProfile(request_id="read", **route))
    await machine._dispatch_incoming_command(SetResourceProfile(request_id="save", mode="balanced", **route))
    await machine._command_scheduler.drain()
    initial, error = transport.sent
    assert initial.mode == "performance" and initial.request_id == "read"
    assert (error.code, error.request_id, error.sid) == ("update_in_progress", "save", None)
    assert (error.to, error.owner_id, error.route_id) == ("web", "account", "socket")
    assert not machine._resource_path.exists() and machine._resource_budget.mode == "performance"


@pytest.mark.asyncio
async def test_profile_is_scoped_to_device_and_resizes_all_rings_without_releasing_sessions():
    machine, transport = _mk_machine()
    other, _ = _mk_machine()
    for engine in ("claude", "codex", "dsh", "antigravity"):
        ctx = _mk_ctx(engine)
        ctx.engine = engine
        ctx.state = "running"
        ctx.buffer = RingBuffer(100, 32 * MIB)
        machine._register_resident(engine, ctx)
    machine.cfg.ring_max_bytes = 32 * MIB
    identities = dict(machine.sessions)
    query = GetResourceProfile(request_id="read", client_id="a", owner_id="owner", route_id="socket")
    initial = await machine._handle(query)
    assert initial.mode == "performance" and initial.replay_bytes == 32 * MIB
    assert transport.sent == [initial] and not machine._resource_path.exists()
    reader = next(iter(machine._codex_history._readers.values()))
    for mode, replay, detail in (("balanced", 12, 32), ("low_memory", 8, 16), ("performance", 32, 64)):
        transport.sent.clear()
        request = SetResourceProfile(request_id="apply", mode=mode, client_id="a", owner_id="owner", route_id="socket")
        reply = await machine._handle(request)
        assert (reply.to, reply.route_id, reply.owner_id, reply.request_id) == ("a", "socket", "owner", "apply")
        assert reply.mode == mode and reply.replay_bytes == replay * MIB
        assert reply.detail_bytes == reader._detail_limit == detail * MIB
        assert reply.prefetch == (mode != "low_memory")
        assert machine._resource_snapshot()["resource_mode"] == mode
        assert read_budget(machine._resource_path).mode == mode
        assert machine._resource_path.stat().st_mode & 0o777 == 0o600
        assert other._resource_budget.mode == "performance" and not other._resource_path.exists()
        assert machine.sessions == identities and machine.cfg.max_concurrent_sessions == 20
        assert all(c.buffer.target_bytes == replay * MIB for c in machine.sessions.values())
        direct, broadcast = transport.sent
        assert direct == reply and broadcast.mode == mode
        assert not any((broadcast.to, broadcast.request_id, broadcast.seq, broadcast.sid, broadcast.owner_id))
    assert machine.cfg.ring_max_bytes == 32 * MIB


@pytest.mark.asyncio
async def test_write_failure_keeps_last_confirmed_budget_and_does_not_broadcast(monkeypatch):
    machine, transport = _mk_machine()
    req = SetResourceProfile(request_id="1", mode="balanced", client_id="browser")
    await machine._handle(req)
    transport.sent.clear()

    def fail(*args):
        raise OSError("disk full")

    monkeypatch.setattr("cc_remote.wrapper.machine.save_budget", fail)
    response = await machine._handle(req.model_copy(update={"mode": "low_memory"}))
    assert transport.sent == [response] and response.error
    assert response.mode == machine._resource_budget.mode == read_budget(machine._resource_path).mode == "balanced"


@pytest.mark.asyncio
async def test_retained_gemini_reads_owner_setting_on_start_and_change():
    from cc_remote.wrapper.machine import WrapperMachine
    import copy

    owner, transport = _mk_machine()
    await owner._handle(SetResourceProfile(request_id="1", mode="balanced", client_id="browser"))
    cfg = copy.copy(owner.cfg)
    cfg.antigravity_owner_state_dir = cfg.state_dir
    cfg.state_dir = cfg.state_dir / "gemini"
    worker = WrapperMachine(cfg, transport)
    ctx = _mk_ctx("gemini")
    ctx.buffer = RingBuffer(100, 24 * MIB)
    worker._register_resident("gemini", ctx)
    assert ctx.buffer.target_bytes == 12 * MIB
    assert worker._antigravity.cached_history.limit == 32 * MIB
    await owner._handle(SetResourceProfile(request_id="2", mode="low_memory", client_id="browser"))
    stop = asyncio.Event()
    follow = asyncio.create_task(GeminiService.follow_resource_profile(SimpleNamespace(machine=worker), stop, .005))
    try:
        async with asyncio.timeout(2):
            while ctx.buffer.target_bytes != 8 * MIB:
                await asyncio.sleep(.005)
        assert worker.sessions["gemini"] is ctx
        assert worker._antigravity.cached_history.limit == 24 * MIB
    finally:
        stop.set()
        await follow


def test_larger_frame_survives_soft_budget_and_replay_reports_gap():
    ring = RingBuffer(20, 4096)
    for seq in range(1, 4):
        ring.append(Delta(seq=seq, message_id="test", text="x" * 800))
    ring.set_target_bytes(100)
    assert ring.head_seq == ring.tail_seq == 3
    assert ring.retained_bytes == RingBuffer._size(ring._buf[0][1])
    assert ring.replay_from(0, cc_session_id="s", state="idle")[0].truncated
    assert not ring.replay_from(2, cc_session_id="s", state="idle")[0].truncated
    ring.set_target_bytes(8192)
    assert ring.target_bytes == ring.max_bytes == 4096
    ring.append(Delta(seq=4, message_id="test", text="x" * 5000))
    assert ring.head_seq == 3 and ring.tail_seq == 4
    assert ring.replay_from(3, cc_session_id="s", state="idle")[0].truncated


@pytest.mark.asyncio
async def test_lower_codex_budget_trims_lru_without_forgetting_locators_or_warming_navigation():
    machine, _ = _mk_machine()
    reader = next(iter(machine._codex_history._readers.values()))
    for i in range(3):
        reader._remember_detail(("s", str(i)), ({"text": "x" * 100},), "file")
    before = reader._detail_cache_bytes
    reader.set_detail_limit(before * 2 // 3)
    assert list(reader._detail_events) == [("s", "1"), ("s", "2")]
    assert reader._detail_cache_bytes == sum(reader._detail_event_bytes.values()) == before * 2 // 3
    assert reader._detail_events.keys() == reader._detail_sources.keys()
    reader._remember_detail(("s", "3"), ({"text": "x" * 500},), "file")
    assert ("s", "3") not in reader._detail_events
    machine._apply_resource_budget(RESOURCE_PROFILES["low_memory"])
    machine._history_navigation = object()
    machine._warm_codex_navigation("s")


def test_unrecognized_preference_never_opens_up_new_limits(tmp_path):
    path = tmp_path / "profile.json"
    for data in ("broken", '{"schema":1,"mode":"unbounded"}', '{"schema":2,"mode":"balanced"}'):
        path.write_text(data)
        assert read_budget(path).mode == "performance"
    assert RESOURCE_PROFILES["balanced"].replay_bytes(1000) == 1000


def test_payload_cache_measures_only_new_snapshots_and_never_drops_unrelated_pages():
    from cc_remote.wrapper.history_payload_cache import HistoryPayloadCache

    measure = Mock(side_effect=lambda row: len(row.encode()))
    cache = HistoryPayloadCache(3, 10, measure)
    cache["a"] = "缓存"
    cache["b"] = "xy"
    assert cache.bytes == 8
    cache["a"] = cache["a"]
    assert measure.call_count == 2 and cache.bytes == 8
    cache["b"] = "xyz"
    assert cache.bytes == 9 and cache.lookup("a") == "缓存"
    cache.set_limit(6)
    assert list(cache) == ["a"] and cache.bytes == 6 and measure.call_count == 3
    cache["b"] = "1234567"
    assert list(cache) == ["a"] and cache.oversized == 1
    cache["a"] = "1234567"
    assert not cache and not cache.bytes
    for i in range(5):
        cache[i] = str(i)
    assert list(cache) == [2, 3, 4] and cache.bytes == 3
    assert cache.pop(4) == "4" and cache.bytes == 2
    cache.clear()
    assert cache.bytes == 0


@pytest.mark.parametrize("mode,dsh,gemini", [
    ("performance", 32, 48), ("balanced", 16, 32), ("low_memory", 8, 24),
])
def test_device_profile_trims_history_pools_independently(mode, dsh, gemini):
    machine, _ = _mk_machine()
    host = getattr(machine._dsh, "primary", machine._dsh)
    cache = machine._antigravity.cached_history
    for idx in range(2):
        cache[idx] = SimpleNamespace(transcript=SimpleNamespace(total_bytes=13 * MIB))
    machine._apply_resource_budget(RESOURCE_PROFILES[mode])
    assert host.history_pages.limit == host.agent_pages.limit == dsh * MIB
    assert cache.limit == gemini * MIB
    assert list(cache) == ([1] if mode == "low_memory" else [0, 1])
    assert machine._resource_snapshot()["cache"]["gemini_native_bytes"] == len(cache) * 13 * MIB
