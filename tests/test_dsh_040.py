"""DSH 0.4 capability routing, scope checks and search failure handling."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from cc_remote.protocol import NewSession, ReadDsh
from cc_remote.wrapper import dsh_management, dsh_schedules, dsh_search, dsh_workspace
from cc_remote.wrapper.dsh_client import DSH_030_VERSION, DSH_040_VERSION, DshError
from tests.test_dsh_controls import SID, modern


def test_workspace_and_match_are_optional_and_scoped():
    assert "dsh_workspace_id" not in NewSession(engine="dsh").model_dump()
    with pytest.raises(ValueError):
        NewSession(engine="claude", dsh_workspace_id="ws")
    params = dict(sid=SID, cmd_id="q", client_id="browser", kind="conversation", query="hi")
    assert "search_match" not in ReadDsh(**params).model_dump()
    with pytest.raises(ValueError):
        ReadDsh(**params, search_match="title:" + "a" * 64)


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [
    "invalid_cwd", "workspace_directory", "ambiguous_workspace", "workspace_stale", "disconnected",
])
async def test_create_errors_release_the_matching_draft_before_any_write(tmp_path, error):
    machine, output, runtime, client = modern()
    original = client.rpc

    async def rpc(name, *args, **kwargs):
        if name == "models/catalog":
            return client.catalog
        if name == "workspace/checkResources":
            assert error == "workspace_directory"
            return {"unavailable": [{"kind": "dir", "path": str(tmp_path)}]}
        return await original(name, *args, **kwargs)

    async def stream(name, args):
        assert name == "workspace/follow"
        yield {"type": "baseline", "value": {"archivedSessionIds": [], "items": [
            {"workspaceId": k, "path": str(tmp_path), "sessionIds": []} for k in ("a", "b")]}}

    async def lose_peer():
        client.generation = None

    client.rpc, client.stream = rpc, stream
    if error == "disconnected":
        runtime.ensure_capacity = lose_peer
    workspace = {"workspace_stale": "gone", "workspace_directory": "a", "invalid_cwd": "a"}.get(error)
    cmd = NewSession(engine="dsh", cwd=str(tmp_path / "missing" if error == "invalid_cwd" else tmp_path),
                     dsh_workspace_id=workspace, prompt="keep me",
                     client_id="browser", cmd_id="transport", msg_id="draft", request_id="draft")
    try:
        await machine._process_command(cmd)
        reply, = [event for event in output.sent if event.type == "error"]
        assert (reply.code, reply.request_id, reply.msg_id) == ("dsh_" + error, "draft", "draft")
        assert not any(name == "session/create" for name, *_ in client.calls)
    finally:
        await runtime.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", ["side", "subagent", "other-owner"])
async def test_hidden_workspaces_cannot_capture_a_new_session(tmp_path, origin):
    _, _, runtime, client = modern()
    client.summaries = {"hidden": {"sessionId": "hidden", "origin": origin}}
    if origin == "other-owner":
        runtime.sidechats.rows["dsh@hidden"] = {"owner": "other"}
    rows = [{"workspaceId": "hidden", "path": str(tmp_path), "title": "private", "sessionIds": ["hidden"]}]

    async def stream(name, args):
        yield {"type": "baseline", "value": {"items": rows, "archivedSessionIds": []}}

    client.stream = stream
    try:
        assert not await dsh_workspace.choices(runtime)
        assert await dsh_workspace.destination(runtime, str(tmp_path)) == {"cwd": str(tmp_path)}
        with pytest.raises(DshError, match="请重新选择"):
            await dsh_workspace.destination(runtime, str(tmp_path), "hidden")
        rows.append({"workspaceId": "public", "path": str(tmp_path), "title": "public", "sessionIds": []})
        assert [w.id for w in await dsh_workspace.choices(runtime)] == ["public"]
        assert await dsh_workspace.destination(runtime, str(tmp_path)) == {"workspaceId": "public"}
    finally:
        await runtime.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [DSH_030_VERSION, DSH_040_VERSION])
@pytest.mark.parametrize("count", [0, 1, 20, 21])
async def test_only_visible_hits_count_toward_the_page_limit(version, count):
    _, _, runtime, client = modern()
    client.host_version.return_value = version
    keys = [f"private{i}" for i in range(21)] + [f"public{i}" for i in range(count)]
    client.summaries = {key: {"sessionId": key} for key in keys}
    runtime.sidechats.rows = {"dsh@" + key: {"owner": "other"} for key in keys[:21]}
    hits = [{"sessionId": k, "field": "title", "snippet": "ok", "highlights": []} for k in keys]

    async def stream(name, args):
        assert args["request"]["expanded"]
        yield {"type": "matches", "items": hits[:20]}
        yield {"type": "matches", "items": hits[20:]}
        yield {"type": "done", "available": True, "complete": False, "hasMore": True}

    client.stream = stream
    client.rpc = AsyncMock(return_value={"items": hits, "hasMore": True})
    try:
        reply = await runtime.features.read(ReadDsh(sid=SID, kind="search", query="ok", cmd_id="search"))
        assert [item.id for item in reply.items] == keys[21:41]
        assert reply.has_more == (count > 20)
        assert bool(reply.error) == (version == DSH_040_VERSION)
    finally:
        await runtime.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", [False, True])
async def test_search_match_read_rechecks_the_exact_excerpt(changed):
    _, _, runtime, client = modern()
    hit = {"field": "tool-call", "snippet": "tool: lookup", "highlights": [{"start": 6, "end": 12}]}
    match = dsh_search.excerpt(hit)["match"]
    client.summaries = {"root": {"sessionId": "root"}}
    client.history_snapshot = AsyncMock(return_value={
        "matchSeq": 15, "excerpt": {**hit, "snippet": "tool: update"} if changed else hit,
        "records": [{"event": {"seq": 15, "type": "tool/call"}}]})
    try:
        reply = await runtime.features.read(ReadDsh(sid=SID, kind="conversation", query="lookup",
                                                     search_match=match, cmd_id="hit"))
        assert client.history_snapshot.await_args.kwargs["search_match"] == match
        if changed:
            assert not reply.available and not reply.items
        else:
            assert reply.available and reply.items[0].data["match"] == match
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_schedule_run_never_writes_to_an_unverified_generation():
    _, _, runtime, client = modern()
    client.rpc = AsyncMock(side_effect=[[{"id": "task"}], {"id": "task"}])
    try:
        body = {"action": "schedule_run", "id": "task"}
        await dsh_schedules.manage(runtime, body)
        assert client.rpc.await_args.kwargs == {"generation": "peer"}
        client.generation = None
        with pytest.raises(DshError, match="连接已变化"):
            await dsh_schedules.manage(runtime, body)
        assert client.rpc.await_count == 2
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_resource_preflight_is_scoped_batched_and_rechecked_on_write(tmp_path):
    _, _, runtime, client = modern()
    rows = [{"workspaceId": key, "path": str(tmp_path), "title": key, "sessionIds": []} for key in ("a", "b")]
    rows.append({"workspaceId": "private", "path": "/private", "title": "private", "sessionIds": ["private"]})

    async def stream(name, args):
        yield {"type": "baseline", "value": {"items": rows, "archivedSessionIds": []}}

    client.stream = stream
    resources = [{"kind": "dir", "path": str(tmp_path)}]
    client.rpc = AsyncMock(return_value={"unavailable": resources + [{"kind": "dir", "path": "/other"}]})
    try:
        choices = await dsh_workspace.choices(runtime)
        assert [row.id for row in choices if row.data["unavailable"]] == ["a", "b"]
        client.rpc.assert_awaited_once_with("workspace/checkResources", {"request": {"resources": resources}},
                                            generation="peer")
        assert all(w.data["unavailable"] for w in await dsh_workspace.read(runtime, SID))
        with pytest.raises(DshError, match="无法访问"):
            await dsh_workspace.destination(runtime, tmp_path, "a")
        with pytest.raises(DshError, match="工作区"):
            await dsh_schedules.target(runtime, {"kind": "new", "create": {"workspaceId": "a"}})
        client.rpc.return_value = {"unavailable": []}
        assert await dsh_workspace.destination(runtime, tmp_path, "a") == {"workspaceId": "a"}
        client.rpc.side_effect = DshError("unsupported", "unavailable")
        assert not any(w.data["unavailable"] for w in await dsh_workspace.choices(runtime))
        client.rpc.reset_mock()
        client.host_version.return_value = DSH_030_VERSION
        assert await dsh_workspace.read(runtime, SID)
        client.rpc.assert_not_awaited()
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_preset_label_is_display_only_and_never_resolves_a_cold_agent():
    machine, _, runtime, client = modern()
    client.history_baseline = AsyncMock(return_value={"values": {"agentPreset": "old"}})
    cmd = ReadDsh(sid=SID, cmd_id="preset", kind="presets", query="session")
    roster = {"presets": [{"id": "old"}, {"id": "new"}]}
    label = {"id": "old", "name": "当前预设", "private": "not for display"}
    client.rpc = AsyncMock(side_effect=[roster, roster, label, roster, {**label, "id": "new"},
                                        {"presets": []}, None, roster])
    try:
        assert (await dsh_management.read(runtime, cmd, None))[0].title == "old"
        assert client.rpc.await_count == 1
        machine.sessions[SID] = SimpleNamespace(state="running")
        rows = await dsh_management.read(runtime, cmd, None)
        assert rows[0].title == "当前预设" and not rows[0].data["selectable"]
        assert "not for display" not in str(rows)
        assert client.rpc.await_args.args == ("agentPresets/label", {"agentId": "root"})
        assert (await dsh_management.read(runtime, cmd, None))[0].title == "old"
        missing, = await dsh_management.read(runtime, cmd, None)
        assert missing.state == "missing" and missing.id == "old"
        client.host_version.return_value = DSH_030_VERSION
        assert (await dsh_management.read(runtime, cmd, None))[0].title == "old"
        assert client.rpc.await_count == 8
    finally:
        machine.sessions.pop(SID, None)
        await runtime.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("limit,expected", [(180, 180), (75, 75), (0, None), (True, None), (None, None)])
async def test_delivery_limits_apply_even_to_empty_lists_and_stay_optional(limit, expected):
    machine, _, runtime, client = modern()
    client.rpc = AsyncMock(side_effect=[[], {"newSessionIntervalSeconds": limit}, [], TimeoutError(), []])
    try:
        cmd = ReadDsh(sid=SID, cmd_id="schedule", kind="schedules")
        reply = await machine._handle(cmd)
        assert not reply.error and not reply.items
        assert reply.new_session_interval_seconds == expected
        assert ("new_session_interval_seconds" in reply.model_dump()) == (expected is not None)
        assert client.rpc.await_args.args == ("schedule/deliveryLimits",)
        reply = await machine._handle(cmd)
        assert reply.available and not reply.error and reply.new_session_interval_seconds is None
        client.host_version.return_value = DSH_030_VERSION
        assert (await machine._handle(cmd)).available
        assert client.rpc.await_count == 5
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_conflicting_workspace_roots_require_explicit_current_selection(tmp_path):
    _, _, runtime, client = modern()
    rows = [{"workspaceId": key, "path": str(tmp_path), "title": key, "sessionIds": []} for key in ("a", "b")]

    async def stream(name, args):
        assert name == "workspace/follow"
        yield {"type": "baseline", "value": {"items": rows, "archivedSessionIds": []}}

    client.stream = stream
    target = {"kind": "new", "create": {"workspaceId": "b"}}
    try:
        with pytest.raises(DshError, match="多个"):
            await dsh_workspace.destination(runtime, tmp_path)
        assert await dsh_workspace.destination(runtime, tmp_path, "b") == target["create"]
        assert await dsh_schedules.target(runtime, target) == target
        with pytest.raises(DshError, match="不能与项目目录"):
            await dsh_schedules.target(runtime, {"kind": "new", "create": {**target["create"], "cwd": str(tmp_path)}})
        rows.pop()
        with pytest.raises(DshError, match="工作区"):
            await dsh_schedules.target(runtime, target)
        with pytest.raises(DshError, match="主目录"):
            await dsh_workspace.destination(runtime, tmp_path, "b")
        client.host_version.return_value = DSH_030_VERSION
        assert await dsh_workspace.choices(runtime) == []
        with pytest.raises(DshError, match="不支持"):
            await dsh_workspace.destination(runtime, tmp_path, "a")
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_search_and_watch_only_use_the_native_root(tmp_path):
    _, _, runtime, client = modern()
    project = tmp_path / "project"
    project.mkdir()
    sample = project / "file.txt"
    sample.touch()
    (project / "escape").symlink_to(tmp_path)
    client.history_baseline = AsyncMock(return_value={"values": {"workingDirectory": str(project)}})
    client.rpc = AsyncMock(side_effect=[{"matches": [{"path": "../file", "type": "file"}]},
                                        {"absolutePath": str(sample)}])
    try:
        assert not await dsh_workspace.search(client, SID, {"text": "file", "location": {"path": "/"}})
        call = client.rpc.await_args
        assert call.args[1]["location"] == {"path": str(project)} and call.kwargs["generation"] == "peer"
        args = await dsh_workspace.watch_path(client, SID, {"path": sample.name})
        assert args == {"workspaceFileScopeId": "root", "location": {"path": str(sample)}}
        (tmp_path / "private").touch()
        for name in ("../private", "escape/private", "/private"):
            with pytest.raises(ValueError):
                await dsh_workspace.watch_path(client, SID, {"path": name})
        assert client.rpc.await_count == 2
    finally:
        await runtime.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["complete", "partial", "disabled", "interrupted", "reload"])
async def test_search_stream_visibility_and_continuity(case):
    _, _, runtime, client = modern()
    client.summaries = {k: {"sessionId": k, "origin": k} for k in ("side", "subagent", "root")}
    closed = []
    row = {"field": "thinking", "snippet": "✋😀确认", "highlights": [{"start": 3, "end": 5}]}

    async def stream(name, args):
        assert name == "session/searchStream" and args["request"]["query"] == "确认"
        try:
            yield {"type": "matches", "items": [dict(row, sessionId=k) for k in client.summaries]}
            if case == "reload":
                client.generation = "new"
            if case != "interrupted":
                yield {"type": "done", "available": case != "disabled", "complete": case != "partial", "hasMore": False}
        finally:
            closed.append(True)

    client.stream = stream
    response = SimpleNamespace(error=None)
    try:
        if case in ("disabled", "interrupted", "reload"):
            with pytest.raises(DshError):
                await dsh_search.search(runtime, "确认", response)
        else:
            items = await dsh_search.search(runtime, "确认", response)
            assert [i.sid for i in items] == [SID]
            assert bool(response.error) == (case == "partial")
            assert items[0].data["highlights"] == [[3, 5]]
            for changed in ({"field": "prompt"}, {"snippet": "✋😀确认!"}, {"highlights": [{"start": 3, "end": 4}]}):
                assert items[0].data["match"] != dsh_search.excerpt({**row, **changed})["match"]
        assert closed == [True]
    finally:
        await runtime.close()
