"""Offline controls acceptance. All changes belong to the disposable DSH home."""
import asyncio
from contextlib import aclosing
import json
import sys
from uuid import uuid4

from cc_remote.protocol import NewSession, ReadDsh, SetDshControl
from cc_remote.wrapper.dsh_watch import first
from cc_remote.wrapper.dsh_workspace import destination
from tests.test_multisession import _mk_machine

MCP_FIXTURE = """
import json, sys
for line in sys.stdin:
    request = json.loads(line)
    if 'id' not in request:
        continue
    result = {'tools': []}
    if request['method'] == 'initialize':
        result = {'protocolVersion': request['params']['protocolVersion'],
                  'capabilities': {'tools': {}}, 'serverInfo': {'name': 'test', 'version': '1.0.0'}}
    print(json.dumps({'jsonrpc': '2.0', 'id': request['id'], 'result': result}), flush=True)
"""


async def exercise(client, root):
    machine, transport = _mk_machine()
    runtime = machine._dsh
    runtime.client = client
    session = await client.rpc("session/create", {"request": {"cwd": str(root), "agentPreset": "standard"}})
    sid = "dsh@" + session["sessionId"]

    def request(kind, query):
        return ReadDsh(sid=sid, kind=kind, query=query, cmd_id=uuid4().hex, client_id="controls-test")

    async def read(panel, **args):
        cmd = request("presets", "session") if panel == "presets" else request(
            "settings", json.dumps({"panel": panel, **args}))
        result = await machine._handle(cmd)
        assert not result.error, result
        return result.items

    async def manage(action, **args):
        cmd = SetDshControl(sid=sid, kind="manage", value=json.dumps({"action": action, **args}),
                            cmd_id=uuid4().hex, client_id="controls-test")
        result = await machine._handle(cmd)
        assert result.status == "success", (action, result)
        return result

    try:
        await runtime.connection()
        await runtime.ctx(sid)
        presets = await read("presets")
        state = presets[0].data
        assert state["selectable"], state
        target = next(row.id for row in presets if row.id != state["current"] and row.state != "failed")
        await manage("preset_select", id=target, current=state["current"], generation=state["generation"])
        assert (await read("presets"))[0].data["current"] == target
        assert await first(client, "terminal/watch", {"sessionId": session["sessionId"]}) == []
        assert not await read("exemptions")
        print("PASS native idle preset selection, terminal watch and plugin exemptions", flush=True)

        project = root / "another"
        project.mkdir()
        await client.rpc("workspace/create", {"request": {"path": str(project)}})
        await manage("workspace_add")
        dest = await destination(runtime, str(root))
        assert "workspaceId" in dest, dest
        member = await client.rpc("session/create", {"request": {**dest, "agentPreset": "standard"}})
        rows = await read("workspaces")
        assert len(rows) == 2, rows
        await manage("workspace_move", id=rows[0].id, step=1, generation=rows[0].data["generation"],
                     order=rows[0].data["order"])
        moved = await read("workspaces")
        assert [r.id for r in moved] == [rows[1].id, rows[0].id]
        row = next(r for r in moved if r.id == dest["workspaceId"])
        assert row.data["eligible"] == 1, row
        await manage("workspace_archive", id=row.id, confirm=True, generation=row.data["generation"],
                     revision=row.data["revision"], order=row.data["order"])
        assert member["sessionId"] in runtime.archived and session["sessionId"] not in runtime.archived
        print("PASS native workspace order, new membership, confirmed idle archive", flush=True)

        test_file = root / "watch-fixture.txt"
        test_file.write_text("one")
        files = await read("files", text="watch-fixture")
        assert any(r.path == test_file.name for r in files), files
        watch = runtime.features.watch
        async with asyncio.timeout(10), aclosing(watch.observe(request("diagnostics", ""),
                {"watch": "files", "path": test_file.name}, client)) as stream:
            assert (await anext(stream))[0].state == "ready"
            test_file.write_text("two")
            assert (await anext(stream))[0].state == "change"
        print("PASS native scoped search and file update", flush=True)

        async with asyncio.timeout(12), aclosing(watch.observe(request("diagnostics", ""),
                {"watch": "plugins"}, client)) as stream:
            assert (await anext(stream))[0].state == "baseline"
            await manage("bundle_enable", name="@deepseek-ai/dsh-client-ui-connectors")
            assert (await anext(stream))[0].state in {"graph", "rebuilt"}
        print("PASS native plugin invalidation without exposing configuration", flush=True)
        script = root / "mcp-fixture.py"
        script.write_text(MCP_FIXTURE)
        before = await first(client, "connectors/watchServers")
        await manage("mcp_add", name="offline", transport="stdio", command=sys.executable,
                     args=[str(script)], revision=before["revision"])
        added = await first(client, "connectors/watchServers")
        server = next(r for r in added["servers"] if r["name"] == "offline")
        await manage("mcp_probe", name="offline")
        await manage("mcp_restart", name="offline")
        await manage("mcp_toggle", id=server["id"], enabled=False, revision=added["revision"])
        assert next(r for r in (await first(client, "connectors/watchServers"))["servers"]
                    if r["id"] == server["id"])["state"] == "off"
        (root / "user").mkdir(exist_ok=True)
        (root / "user" / ".claude.json").write_text(json.dumps({"mcpServers": {
            "localimport": {"command": sys.executable, "args": [str(script)]}}}))
        source = next(r for r in await read("mcp-import") if r.title == "localimport")
        assert source.controllable and str(script) not in source.model_dump_json()
        await manage("mcp_import", picks=[{"id": source.id, "digest": source.data["digest"]}],
                     generation=source.data["generation"])
        print("PASS isolated stdio connector creation, probe, restart, disable and import", flush=True)

        from tests.dsh_native_plugins import exercise as exercise_plugins
        await exercise_plugins(machine, runtime, sid, controls=True)
        await manage("bundle_enable", name="@deepseek-ai/dsh-experimental-terminal-bundle")
        await machine._handle(NewSession(engine="dsh", cwd=str(root), dsh_agent_preset="standard",
            prompt="compatibility:agent-terminal", msg_id="pty-ask", request_id="pty-create", client_id="controls-test"))
        ctx = machine._focused_ctx()
        assert ctx and ctx.engine == "dsh"
        sid = ctx.key
        async with asyncio.timeout(12):
            while ctx.state != "idle":
                await asyncio.sleep(.02)
        sessions = await first(client, "terminal/watch", {"sessionId": sid[4:]})
        assert sessions and sessions[0]["control"] == "agent", sessions
        terminal = sessions[0]["id"]
        lease = uuid4().hex

        async def control(action, **args):
            result = await machine._handle(SetDshControl(sid=sid, kind="terminal", value=json.dumps({
                "action": action, "id": terminal, "lease": lease, **args}), cmd_id=uuid4().hex,
                client_id="controls-test"))
            assert result.status == "success", result
            return result.text

        try:
            await control("attach")
            await control("input", value={"type": "resize", "cols": 90, "rows": 24})
            assert (await first(client, "terminal/watch", {"sessionId": sid[4:]}))[0]["control"] == "agent"
            await control("input", value={"type": "write", "data": " ", "typed": True})
            assert (await first(client, "terminal/watch", {"sessionId": sid[4:]}))[0]["control"] == "user"
            if await control("hand_back", confirmed=False) == "needs-confirmation":
                await control("hand_back", confirmed=True)
            assert (await first(client, "terminal/watch", {"sessionId": sid[4:]}))[0]["control"] == "agent"
        finally:
            await control("close")
        print("PASS native Agent terminal passive resize, typed takeover and handback", flush=True)

        await machine._handle(NewSession(engine="dsh", cwd=str(root), dsh_agent_preset="standard",
            prompt="compatibility:ask", msg_id="timed-ask", request_id="timed-create", client_id="controls-test"))
        ctx = machine._focused_ctx()
        assert ctx and ctx.engine == "dsh"
        sid = ctx.key
        async with asyncio.timeout(12):
            while not ctx.pending_asks:
                await asyncio.sleep(.02)
            ask = next(iter(ctx.pending_asks))
            async with aclosing(watch.observe(request("diagnostics", ""),
                    {"watch": "question", "ask": ask}, client)) as stream:
                clock = (await anext(stream))[0]
                assert clock.state == "continue" and 0 < clock.data["ms"] <= 2000, clock
                assert await anext(stream, None) is None
            async with aclosing(watch.observe(request("diagnostics", ""),
                    {"watch": "answers"}, client)) as stream:
                async for cards in stream:
                    if cards:
                        break
            assert not ctx.pending_asks and cards[0].id == "fixture-interaction"
            await manage("question_answer", id=cards[0].id, generation=cards[0].data["generation"], answers=["继续"])
        print("PASS native timed ask, automatic continuation and later answer", flush=True)
    finally:
        await runtime.close()
