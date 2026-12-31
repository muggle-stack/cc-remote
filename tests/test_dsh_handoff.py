"""Writer ownership is transferred only after both local peers agree."""
import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from cc_remote.wrapper.dsh_client import DSH_030_VERSION, DshDesktop, DshError, TESTED_DSH_VERSION
from cc_remote.wrapper.dsh_handoff import DshHandoff
from cc_remote.wrapper.dsh_runtime import DshHandle
from tests.test_multisession import _mk_ctx, _mk_machine


SID = "dsh@sample"
IDLE = {"active": True, "running": False, "queue": [], "pendingInput": None, "cursor": 22}


@pytest.fixture
def router(monkeypatch, tmp_path):
    monkeypatch.setenv("CC_REMOTE_DSH_DESKTOP_SOCKET", str(tmp_path / "desktop"))
    monkeypatch.setenv("CC_REMOTE_DSH_HANDOFF_SOCKET", str(tmp_path / "web"))
    machine, _ = _mk_machine()
    rt = machine._dsh
    assert isinstance(rt, DshHandoff)
    rt.desktop.connection = AsyncMock(return_value=rt.desktop.client)
    rt.web.connection = AsyncMock(return_value=rt.web.client)
    rt.web.client.host_version = AsyncMock(return_value=TESTED_DSH_VERSION)
    rt.desktop.client.host_version = AsyncMock(return_value=TESTED_DSH_VERSION)
    rt.web.client.ownership = AsyncMock(return_value=set())
    return rt


def prepare_return(rt):
    web, desktop = rt.web.client, rt.desktop.client
    rt.bind(SID, rt.web)
    rt.claimed.add(SID)
    web.ownership.return_value = {SID}
    web.rpc = AsyncMock(return_value=IDLE)
    web.control = AsyncMock(return_value={"status": "released"})
    web.list_subagents = AsyncMock(return_value={"entries": []})
    desktop.check_session = AsyncMock()
    desktop.rpc = AsyncMock(return_value=IDLE)

    async def frames(endpoint, args):
        assert endpoint == "session/follow" and args["request"]["activate"]
        yield {"type": "snapshot"}

    desktop.stream = Mock(side_effect=frames)
    return web, desktop


@pytest.mark.asyncio
async def test_observe_only_confirmed_web_owner_on_same_generation(router):
    machine = router.machine
    ctx = machine.sessions[SID] = _mk_ctx(SID, SID)
    ctx.engine = "dsh"
    ctx.sdk = DshHandle("sample", connected=True, watch=asyncio.current_task())
    ctx.sdk.ready.set()
    router.initialized = True
    router.web.client._peer = SimpleNamespace(generation="current")
    router.web_generation = "current"
    sample = machine._dsh_idle.sample
    assert (await sample(machine))["blocked"] == {"desktop": 1}
    router.bind(SID, router.web)
    assert (await sample(machine))["blocked"] == {"other_owner": 1}
    router.claimed.add(SID)
    ctx.sdk.desktop_generation = "previous"
    assert (await sample(machine))["blocked"] == {"other_owner": 1}
    ctx.sdk.desktop_generation = "current"
    assert (await sample(machine))["observing"] == {"subscription": 1}
    router.web.client._peer.generation = "next"
    assert (await sample(machine))["blocked"] == {"other_owner": 1}
    router.moving.add(SID)
    assert (await sample(machine))["blocked"] == {"handoff": 1}
    router.web.client.ownership.assert_not_awaited()
    router.web.connection.assert_not_awaited()
    router.web.client._peer = None
    machine.sessions.clear()


@pytest.mark.asyncio
@pytest.mark.parametrize("code", ["invalid_connection", "auth_required", "metadata_required", "disconnected"])
async def test_transient_or_invalid_desktop_is_not_a_quit(router, code):
    router.desktop.client.host_version.side_effect = DshError(code, "unavailable")
    with pytest.raises(DshError):
        await router.reconcile()
    assert router.primary is router.desktop
    router.web.client.ownership.assert_not_awaited()


@pytest.mark.asyncio
async def test_explicit_private_socket_pair_required(router):
    router.web.client.connection = router.desktop.client.connection
    with pytest.raises(DshError, match="两个不同"):
        await router.connection()
    assert router.monitor is None
    router.desktop.client.host_version.assert_not_awaited()


@pytest.mark.asyncio
async def test_no_control_on_mismatched_web_peer(router, monkeypatch):
    web = router.web.client
    writer = Mock()
    web._peer = SimpleNamespace(local_login="previous")
    web._connection = AsyncMock(return_value=web._peer)

    @asynccontextmanager
    async def changed(*args, **kwargs):
        yield "new", None, writer

    monkeypatch.setattr(DshDesktop, "channel", changed)
    with pytest.raises(DshError) as exc:
        await web.control("release", sid="sample")
    assert exc.value.code == "handoff"
    writer.write.assert_not_called()


@pytest.mark.asyncio
async def test_new_peer_cannot_receive_release_intended_for_the_old_one(router):
    web = router.web.client
    web._connection = AsyncMock(return_value=SimpleNamespace(generation="new"))
    with pytest.raises(DshError) as exc:
        await web.control("release", sid="sample", generation="old")
    assert exc.value.code == "handoff" and not exc.value.outcome_unknown


@pytest.mark.asyncio
async def test_receipt_scope_and_interrupted_input_do_not_cross_hosts(router):
    cmd = SimpleNamespace(cmd_id="stop", client_id="phone")
    identity, fresh, _ = await router.desktop.mutation_intent(cmd, "interrupt", {"sid": SID})
    assert fresh
    router.desktop.client.host_version.side_effect = DshError("desktop_offline", "quit")
    with router._using(None):
        await router.reconcile()
        assert router.primary is router.desktop
    await router.reconcile()
    assert router.primary is router.web
    again, fresh, _ = await router.web.mutation_intent(cmd, "interrupt", {"sid": SID})
    assert again == identity and not fresh
    with pytest.raises(DshError, match="会话已切换"):
        router.desktop.desktop_write(SimpleNamespace(key=SID))


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [
    {"running": True}, {"queue": ["prompt"]}, {"pendingInput": {"id": "ask"}},
    {"active": False}, {"queue": None}, {"cursor": None},
])
async def test_busy_or_incomplete_web_state_never_disposes(router, status):
    web, desktop = prepare_return(router)
    web.rpc.return_value = {**IDLE, **status}
    assert not await router._return(SID, None)
    web.control.assert_not_awaited()
    desktop.stream.assert_not_called()


@pytest.mark.asyncio
async def test_no_release_during_child_work_or_stale_desktop_snapshot(router):
    web, desktop = prepare_return(router)
    web.list_subagents.return_value = {"entries": [{"activity": "running"}]}
    assert not await router._return(SID, None)
    web.list_subagents.return_value = {"entries": []}
    desktop.rpc.return_value = {**IDLE, "cursor": 21}
    assert not await router._return(SID, None)
    web.control.assert_not_awaited()
    desktop.stream.assert_not_called()


@pytest.mark.asyncio
async def test_release_ack_lost_does_not_steal_a_live_writer(router):
    web, desktop = prepare_return(router)
    web.control.side_effect = DshError("handoff_unavailable", "timeout", outcome_unknown=True)
    web.ownership.return_value = {SID}
    assert not await router._return(SID, None)
    desktop.stream.assert_not_called()
    assert SID in router.claimed and not router.blocked(SID)
    assert router.owner(SID) is router.web


@pytest.mark.asyncio
async def test_activation_failure_never_releases_twice_or_routes_a_prompt(router):
    web, desktop = prepare_return(router)
    desktop.rpc.side_effect = [IDLE, DshError("disconnected", "restarting"), IDLE]
    with pytest.raises(DshError, match="restarting"):
        await router._return(SID, None)
    assert router.blocked(SID)
    # Web confirmed release, only the downstream activation failed.
    web.ownership.return_value = set()
    with pytest.raises(DshError, match="交接"), router._using(SID):
        pytest.fail("a write reached a moving session")
    await router.reconcile()
    assert not router.blocked(SID) and router.owner(SID) is router.desktop
    web.control.assert_awaited_once_with("release", sid="sample", generation=web.generation)
    assert desktop.stream.call_count == 2
    assert all(call.args[0] == "session/state" for call in desktop.rpc.await_args_list)


@pytest.mark.asyncio
async def test_pending_desktop_ask_is_dropped_only_on_confirmed_exit(router):
    blocked = asyncio.Event()
    task = asyncio.create_task(blocked.wait())
    router.desktop.questions["event"] = task
    router.desktop.client.host_version.side_effect = DshError("disconnected", "retry")
    with pytest.raises(DshError):
        await router.reconcile()
    assert not task.done()
    router.desktop.client.host_version.side_effect = DshError("desktop_offline", "quit")
    await router.reconcile()
    assert task.cancelled() and not router.desktop.questions


@pytest.mark.asyncio
async def test_foreign_and_private_web_handles_are_not_released(router):
    router.primary = router.web
    web = router.web.client
    web.control = AsyncMock(return_value={"status": "foreign"})
    router.sidechats.rows["dsh@private"] = {"owner": "other"}
    assert await web.claim("private") == "private"
    web.control.assert_not_called()
    assert await web.claim("sample") == "sample"
    assert SID in router.foreign and SID not in router.claimed
    web.control.assert_awaited_once_with("resume", sid="sample", generation=None)


@pytest.mark.asyncio
@pytest.mark.parametrize("sidechat", [False, True])
async def test_foreign_web_subscription_can_leave_full_pool_without_releasing_agent(router, sidechat):
    machine = router.machine
    machine.cfg.max_concurrent_sessions = 1
    router.primary = router.web
    web = router.web.client
    web.control = AsyncMock(return_value={"status": "foreign"})
    if sidechat:
        router.sidechats.rows[SID] = {"native": True, "closed": True}
    await web.claim("sample")
    assert SID in router.foreign
    web.control.reset_mock()
    ctx = machine.sessions[SID] = _mk_ctx(SID, SID)
    ctx.engine = "dsh"
    ctx.sdk = DshHandle("sample", connected=True)
    ctx.btw = sidechat
    if sidechat:
        ctx.btw_announced = True
        assert not await machine._ensure_session_capacity()
        ctx.btw_announced = False
    with router._using(SID):
        assert not await machine._ensure_session_capacity()
    assert (await machine._dsh_idle.sample(machine))["blocked"] == {"other_owner": 1}
    assert await machine._ensure_session_capacity()
    assert SID not in machine.sessions and not ctx.sdk.connected
    web.control.assert_not_awaited()


@pytest.mark.asyncio
async def test_active_command_pins_its_route_and_does_not_block_other_sessions(router):
    web, desktop = prepare_return(router)
    web.ownership.return_value = {SID}
    with router._using(SID) as current:
        await router.reconcile()
        assert current is router.web and router.owner(SID) is current
        assert router.owner("dsh@other") is router.desktop
        desktop.stream.assert_not_called()
    await router.reconcile()
    assert router.owner(SID) is router.desktop
    web.control.assert_awaited_once_with("release", sid="sample", generation=web.generation)


def test_history_limits_apply_once_across_web_and_desktop(router):
    from cc_remote.wrapper.resource_profiles import RESOURCE_PROFILES

    desktop, web = router.desktop, router.web
    assert desktop.history_pages is web.history_pages and desktop.agent_pages is web.agent_pages
    group = [{"type": "user_msg", "msg_id": "one", "prompt": "问候"}]
    web.history_pages[SID, "one"] = group, 1
    desktop.agent_pages[SID, "child", "turn"] = group, None
    router.primary = web
    router.machine._apply_resource_budget(RESOURCE_PROFILES["low_memory"])
    sample = router.machine._resource_snapshot()["cache"]
    assert sample["dsh_page_bytes"] == sample["dsh_agent_page_bytes"] == desktop.history_pages.bytes > 0
    assert desktop.history_pages.limit == web.agent_pages.limit == 8 * 1024 * 1024


@pytest.mark.asyncio
async def test_version_mismatch_does_not_adopt_web_sessions(router):
    router.web.client._peer = SimpleNamespace(generation="another")
    router.web.client.host_version.return_value = DSH_030_VERSION
    router.web.client.ownership.return_value = {SID}
    with pytest.raises(DshError, match="版本不同"):
        await router.reconcile()
    assert SID not in router.routes and not router.claimed and not router.web_generation
    router.desktop.client.host_version.side_effect = DshError("desktop_offline", "quit")
    with pytest.raises(DshError, match="版本"):
        await router.reconcile()


@pytest.mark.asyncio
@pytest.mark.parametrize("desktop_first", [True, False])
async def test_losing_primary_does_not_allow_cross_version_handoff(router, desktop_first):
    desktop, web = router.desktop.client, router.web.client
    desktop.host_version.return_value = web.host_version.return_value = DSH_030_VERSION
    web._peer = SimpleNamespace(generation="web1", version=DSH_030_VERSION)
    if not desktop_first:
        desktop.host_version.side_effect = DshError("desktop_offline", "quit")
    await router.reconcile()
    previous = router.primary
    if desktop_first:
        web._peer = SimpleNamespace(generation="web2", version=TESTED_DSH_VERSION)
        web.host_version.return_value = TESTED_DSH_VERSION
    else:
        desktop.host_version.side_effect = None
        desktop.host_version.return_value = TESTED_DSH_VERSION
    with pytest.raises(DshError) as failure:
        await router.reconcile()
    assert failure.value.code == "version_mismatch"
    if desktop_first:
        desktop.host_version.side_effect = DshError("desktop_offline", "quit")
    else:
        web.ownership.side_effect = DshError("desktop_offline", "quit")
        web._peer = None
    with pytest.raises(DshError) as failure:
        await router.reconcile()
    assert failure.value.code == "version_mismatch" and router.primary is previous
    (web if desktop_first else desktop).host_version.return_value = DSH_030_VERSION
    await router.reconcile()
    assert router.primary is not previous


@pytest.mark.asyncio
async def test_reconnected_primary_must_still_match_when_router_is_initialized(router):
    await router.reconcile()
    router.initialized = True
    router.desktop.client.host_version.return_value = DSH_030_VERSION
    with pytest.raises(DshError, match="版本不同"):
        await router.connection()


@pytest.mark.asyncio
@pytest.mark.parametrize("code", ["disconnected", "handoff_unavailable"])
async def test_unowned_web_failure_does_not_block_healthy_desktop(router, code):
    web = router.web.client
    router.web_generation = "previous"
    web.ownership.side_effect = DshError(code, "lost")
    web.host_version.side_effect = DshError("disconnected", "lost")
    await router.reconcile()
    assert router.primary is router.desktop and not router.web_generation
    web.host_version.assert_not_awaited()
    router.claimed.add(SID)
    with pytest.raises(DshError, match="lost"):
        await router.reconcile()
