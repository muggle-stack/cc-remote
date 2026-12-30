from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from cc_remote.protocol import CloseBtw, GetContext, ListSessions, OpenBtw, Query, ReadDsh, SetDshControl, SyncBtw
from cc_remote.wrapper import machine as machine_module
from cc_remote.wrapper.dsh_client import TESTED_DSH_VERSION, DshError
from cc_remote.wrapper.dsh_sidechats import PLUGIN, DshSidechats
from cc_remote.wrapper.dsh_stream import model_id
from tests.test_dsh_runtime import setup_runtime


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit_sid", [True, False])
async def test_legacy_sidechat_open_never_forks(tmp_path, explicit_sid, monkeypatch):
    machine, transport, runtime, client = setup_runtime()
    runtime.sidechats.path = tmp_path / "sides.json"
    if not explicit_sid:
        await runtime.ctx("dsh@root")
        machine.focused_sid = "dsh@root"
    client.calls.clear()
    transport.sent.clear()
    log = Mock()
    monkeypatch.setattr(machine_module, "log", log)
    result = await machine._handle(OpenBtw(
        sid="dsh@root" if explicit_sid else None,
        client_id="browser", owner_id="owner", request_id="open"))
    assert result.type == "error" and result.code == "dsh_sidechat_unavailable"
    assert result.request_id == "open" and result.to == "browser"
    assert result.owner_id == "owner" and "官方侧聊插件" in result.message
    assert TESTED_DSH_VERSION in result.message
    # A missing explicit parent must fail before probing the Host.
    log.warning.assert_called_once_with("side chat open failed", engine="dsh", stage="preflight",
                                        reason="version" if explicit_sid else "missing_parent")
    assert not any(c[0].endswith("/fork") for c in client.calls)
    assert not runtime.sidechats.path.exists()
    assert not any(ctx.btw for ctx in machine.sessions.values())
    await runtime.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(("plugins", "reason"), [
    (None, "version"),
    ([], "plugin_missing"),
    ([{"moduleName": PLUGIN, "enabled": False}], "plugin_disabled"),
    ([{"moduleName": PLUGIN, "enabled": True, "fiberPhase": "failed"}], "plugin_inactive"),
])
async def test_unavailable_directory_reports_only_the_capability_reason(plugins, reason):
    machine, _, runtime, client = setup_runtime()
    if plugins is not None:
        client.host_version = AsyncMock(return_value=TESTED_DSH_VERSION)
    client.rpc = AsyncMock(return_value=plugins)
    reply = await machine._handle(ReadDsh(cmd_id="status", sid="dsh@root", kind="plugins",
                                          query="sidechats", client_id="web", owner_id="owner"))
    assert reply.to == "web" and len(reply.items) == 1
    item = reply.items[0]
    assert item.id == "sidechat" and item.state == "unavailable" and item.data == {"reason": reason}
    assert not item.sid
    if plugins is None:
        client.rpc.assert_not_awaited()
    else:
        client.rpc.assert_awaited_once_with("pluginManager/listPlugins")
    await runtime.close()


@pytest.mark.asyncio
async def test_sidechat_diagnostic_does_not_log_host_code_or_message(monkeypatch):
    machine, _, runtime, _ = setup_runtime()
    log = Mock()
    monkeypatch.setattr(machine_module, "log", log)
    await runtime.error(OpenBtw(sid="dsh@root", request_id="private-id", client_id="private-client"),
                        DshError("private-code", "private diagnostic"))
    log.warning.assert_called_once_with("side chat open failed", engine="dsh", stage="open", reason="host_error")
    await runtime.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("plugins", [[], [{"moduleName": PLUGIN, "enabled": False, "fiberPhase": "active"}],
                                     [{"moduleName": PLUGIN, "enabled": True, "fiberPhase": "failed"}]])
async def test_missing_or_inactive_plugin_does_not_fallback(plugins):
    machine, _, runtime, client = setup_runtime()
    client.host_version = AsyncMock(return_value=TESTED_DSH_VERSION)
    client.rpc = AsyncMock(return_value=plugins)
    event = await machine._handle(OpenBtw(sid="dsh@root", client_id="web", request_id="unsupported"))
    assert event.code == "dsh_sidechat_unavailable"
    client.rpc.assert_awaited_once_with("pluginManager/listPlugins")
    await runtime.close()


def with_plugin(tmp_path, *, archived=False, origin="side"):
    machine, transport, runtime, client = setup_runtime()
    client.host_version = AsyncMock(return_value=TESTED_DSH_VERSION)
    runtime.sidechats.path = tmp_path / "sides.json"
    original = client.history_snapshot
    async def snapshot(sid, **options):
        result = await original(sid, **options)
        client.summaries[sid[4:]]["updatedAt"] = 0
        result["cursor"] = 12 if sid == "dsh@root" else 15
        return result
    client.history_snapshot = snapshot
    rpc = client.rpc
    async def call(endpoint, args=None):
        if endpoint == "pluginManager/listPlugins":
            return [{"moduleName": PLUGIN, "enabled": True, "fiberPhase": "active"}]
        if endpoint == "sidechat/fork":
            client.calls.append((endpoint, args))
            client.summaries["branch"] = {"sessionId": "branch", "cwd": "/tmp", "updatedAt": 0,
                "origin": origin, "running": False, "parentSessionId": "root",
                "projections": {"values": {"title": "Private title"}}}
            return {"sessionId": "branch"}
        if endpoint == "sidechat/archiveUnused":
            client.calls.append((endpoint, args))
            return {"archived": archived}
        return await rpc(endpoint, args)
    client.rpc = call
    return machine, transport, runtime, client


@pytest.mark.asyncio
async def test_only_one_session_allowed_suggests_configuration_not_closing_a_sidechat(tmp_path):
    machine, _, runtime, client = with_plugin(tmp_path)
    machine.cfg.max_concurrent_sessions = 1
    event = await machine._handle(OpenBtw(sid="dsh@root", client_id="web", request_id="no-slot"))
    assert event.code == "dsh_sidechat_limit" and "MAX_CONCURRENT_SESSIONS" in event.message
    assert not any(endpoint == "sidechat/fork" for endpoint, _ in client.calls)
    await runtime.close()


@pytest.mark.asyncio
async def test_dsh_quota_counts_only_open_tabs_for_this_owner_and_parent(tmp_path):
    machine, _, runtime, _ = with_plugin(tmp_path)
    rows = runtime.sidechats.check()
    for i in range(16):
        rows[f"dsh@side{i}"] = dict(parent="dsh@root" if i < 8 else "dsh@else",
                                    owner="web", created=i, cut=0, native=True)
    cmd = OpenBtw(sid="dsh@root", client_id="web", request_id="limit")
    result = await machine._handle(cmd)
    assert result.code == "dsh_sidechat_limit" and "当前主会话" in result.message
    rows["dsh@side0"]["closed"] = True
    assert machine._btw_limit("web", "dsh@root") is None
    assert machine._btw_limit("web", "dsh@else")[0] == "parent_limit"
    opened = await machine._handle(cmd.model_copy(update={"request_id": "open"}))
    assert opened[0].btw_sid == "dsh@branch"
    assert len(machine._owned_btw_sessions("web")) == 16
    for i in range(48):
        rows[f"dsh@cold{i}"] = dict(parent=f"dsh@p{i}", owner="web", created=i, cut=0, native=True)
    assert machine._btw_limit("web", "another")[0] == "catalog_limit"
    assert machine._btw_limit("other", "another") is None
    await runtime.close()


@pytest.mark.asyncio
async def test_native_sidechat_exact_cut_private_catalog_and_release_without_stop(tmp_path):
    machine, transport, runtime, client = with_plugin(tmp_path)
    parent = await runtime.ctx("dsh@root")
    parent.sdk.model = model_id("deepseek-official", "deepseek-v4-pro")
    parent.sdk.effort = "max"
    transport.sent.clear()
    request = OpenBtw(sid=parent.key, client_id="browser", owner_id="owner", request_id="open")
    result = await machine._handle(request)
    assert isinstance(result, tuple), result
    event = result[0]
    assert event.engine == "dsh" and event.owner_id == "owner"
    child = machine.sessions[event.btw_sid]
    assert child.btw and child.parent_sid == parent.key and child.owner_client_id == "owner"
    assert ("sidechat/fork", {"request": {"sessionId": "root", "titlePrefix": "侧边对话"}}) in client.calls
    assert (await machine._handle(request))[0].btw_sid == child.key
    assert len([c for c in client.calls if c[0] == "sidechat/fork"]) == 1
    assert runtime.sidechats.rows[child.key]["cut"] == 15
    assert not any(c[0] in {"session/fork", "session/selectModel"} for c in client.calls)
    assert not any(c[0] in {"session/prompt", "session/cancel"} for c in client.calls)
    listed = await machine._handle(ListSessions(engine="dsh", client_id="browser"))
    assert child.key not in [s.session_id for s in listed.sessions]
    assert all(e.to == "browser" or e.owner_id == "owner" or e.type == "session_list_invalidated" for e in transport.sent if e.type != "session_list")
    denied = await machine._handle(Query(sid=child.key, prompt="bad", msg_id="bad", client_id="other", owner_id="other"))
    assert denied.type == "error"
    history = await runtime.handle_get_history(SimpleNamespace(session_id=child.key, before=None, limit=4, detail="summary", client_id=None))
    assert history.owner_id == "owner" and not history.turns
    # Reinstantiate with the persisted private directory, including cold guards.
    machine.cfg.state_dir = tmp_path
    runtime.sidechats.path.rename(tmp_path / "dsh-sidechats.json")
    restored = runtime.sidechats = DshSidechats(runtime)
    assert restored.catalog("owner")[0].btw_sid == child.key
    assert not restored.catalog("other")
    machine.sessions.pop(child.key)
    denied = await machine._handle(SyncBtw(sid=child.key, client_id="other", owner_id="other"))
    assert denied.type == "error" and child.key not in machine.sessions
    machine.sessions[child.key] = child
    report = await machine._handle(GetContext(sid=child.key, client_id="browser", owner_id="owner"))
    assert report.type == "context_report" and report.owner_id == "owner" and report.to == "browser"
    child.state = "running"
    released = await machine._handle(CloseBtw(sid=child.key, client_id="browser", owner_id="owner"))
    assert released.type == "btw_closed" and child.btw and child.state == "running"
    assert child.key in machine.sessions and restored.rows[child.key]["closed"]
    assert not machine._session_can_evict(child.key, child)
    assert not machine._owned_btw_sessions("owner")
    stop = ReadDsh(sid=child.key, client_id="browser", owner_id="owner", kind="diagnostics",
                   cmd_id="stop", query='{"lease":"gone","stop":true}')
    assert (await machine._handle(stop)).type == "dsh_read_result"
    for body in ('{"watch":"answers"}', '{"watch":"answers","lease":"gone","stop":true}'):
        assert (await machine._handle(stop.model_copy(update={"query": body}))).type == "error"
    for owner in ("owner", "other"):
        directory = await machine._handle(ReadDsh(cmd_id=owner, kind="plugins", query="sidechats",
            sid=parent.key, client_id=owner, owner_id=owner))
        assert directory.items[0].data == {"native": True}
        assert [r.title for r in directory.items[1:]] == (["Private title"] if owner == "owner" else [])
    assert not any(c[0] in {"session/cancel", "session/delete"} for c in client.calls)
    for item in client.summaries.values():
        item["updatedAt"] = 0
    listed = await machine._handle(ListSessions(engine="dsh", client_id="browser"))
    assert child.key not in [s.session_id for s in listed.sessions]
    child.state = "idle"
    assert machine._session_can_evict(child.key, child)
    await machine._detach_idle_session(child.key)
    denied = await machine._handle(OpenBtw(sid=child.key, client_id="other", owner_id="other", request_id="steal"))
    assert denied.type == "error" and child.key not in machine.sessions
    opened = await machine._handle(OpenBtw(sid=child.key, client_id="web", owner_id="owner", request_id="restore"))
    assert opened[0].btw_sid == child.key and opened[0].parent_sid == parent.key
    assert len([c for c in client.calls if c[0] == "sidechat/fork"]) == 1
    assert machine.sessions[child.key].btw_announced
    assert not machine._session_can_evict(child.key, machine.sessions[child.key])
    assert (await machine._handle(SetDshControl(sid=child.key, client_id="web", owner_id="owner",
        kind="manage", value='{"action":"workspace_archive"}'))).type == "error"
    await runtime.close()


@pytest.mark.asyncio
async def test_unused_sidechat_archive_and_untrusted_fork(tmp_path):
    machine, _, runtime, client = with_plugin(tmp_path, archived=True)
    parent = await runtime.ctx("dsh@root")
    opened = await machine._handle(OpenBtw(sid=parent.key, client_id="web", request_id="create"))
    sid = opened[0].btw_sid
    await machine._handle(CloseBtw(sid=sid, client_id="web"))
    assert ("sidechat/archiveUnused", {"request": {"sessionId": "branch"}}) in client.calls
    assert sid not in runtime.sidechats.rows and sid not in machine.sessions
    # The browser unmounts after BtwClosed. Cleanup must not look up or
    # recreate the archived native ID or authorize any other read.
    stopped = await machine._handle(ReadDsh(sid=sid, client_id="web", kind="diagnostics",
        cmd_id="stop", query='{"lease":"previous","stop":true}'))
    assert stopped.type == "dsh_read_result" and not stopped.items
    assert (await machine._handle(ReadDsh(sid=sid, client_id="web", kind="diagnostics",
        cmd_id="read", query='{"watch":"answers"}'))).type == "error"
    assert sid not in machine.sessions
    await runtime.close()

    machine, _, runtime, client = with_plugin(tmp_path, origin="user")
    parent = await runtime.ctx("dsh@root")
    refused = await machine._handle(OpenBtw(sid=parent.key, client_id="web", request_id="invalid"))
    assert refused.type == "error" and not runtime.sidechats.rows
    assert "dsh@branch" not in machine.sessions
    await runtime.close()


def test_sidechat_history_omits_inherited_parent_and_synthetic_closers(tmp_path):
    machine, _, runtime, _ = setup_runtime()
    runtime.sidechats.rows = {"dsh@branch": {"parent": "dsh@root", "owner": "owner", "created": 1, "cut": 15}}
    snapshot = {"records": [{"event": {"seq": seq}} for seq in (12, 15, 16, 17)], "hasMore": True}
    filtered = runtime.sidechats.filter_snapshot("dsh@branch", snapshot)
    assert [r["event"]["seq"] for r in filtered["records"]] == [16, 17]
    assert not filtered["hasMore"]


@pytest.mark.asyncio
async def test_failed_sidechat_release_preserves_private_binding(tmp_path, monkeypatch):
    machine, _, runtime, _ = setup_runtime()
    runtime.sidechats.rows = {"dsh@branch": {"parent": "dsh@root", "owner": "owner", "created": 1, "cut": 15}}
    def failed_save():
        raise OSError("disk full")
    monkeypatch.setattr(runtime.sidechats, "save", failed_save)
    result = await machine._handle(CloseBtw(sid="dsh@branch", client_id="browser", owner_id="owner"))
    assert result.type == "error"
    assert runtime.sidechats.rows["dsh@branch"]["owner"] == "owner"
    await runtime.close()
