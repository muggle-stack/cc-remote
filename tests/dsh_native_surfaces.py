"""Explicit offline acceptance for management, child history and native PTY."""
import asyncio
import json
from uuid import uuid4

from cc_remote.protocol import CloseBtw, GetAgentDetail, OpenBtw, Query, ReadDsh, SetDshControl, SyncBtw


async def exercise(machine, runtime, sid, child):
    browser = "native-surfaces"
    async def read(kind, **fields):
        result = await machine._handle(ReadDsh(sid=sid, kind=kind, client_id=browser, cmd_id=uuid4().hex, **fields))
        assert not result.error, result
        return result
    async def control(body):
        result = await machine._handle(SetDshControl(sid=sid, kind="terminal", value=json.dumps(body), client_id=browser, cmd_id=uuid4().hex))
        assert result.status == "success", result
        return result
    for kind in ("settings", "presets", "bundles", "schedules", "workflows", "trajectory", "terminals"):
        result = await read(kind)
        print("PASS native surface", kind, len(result.items), flush=True)
    settings = await read("settings")
    row = next(item for item in settings.items if item.id == "subagent")
    result = await machine._handle(SetDshControl(sid=sid, kind="manage", client_id=browser, cmd_id=uuid4().hex,
        value=json.dumps({"action": "settings", "ns": "subagent", "revision": row.data["revision"], "patch": {"maxDepth": 2}})))
    assert result.status == "success", result
    actual = next(item for item in (await read("settings")).items if item.id == "subagent")
    assert actual.data["values"]["maxDepth"] == 2 and actual.data["applies"] == "live"
    print("PASS native settings effective-value receipt and readback", flush=True)
    detail = await machine._handle(GetAgentDetail(session_id=sid, run_id="dsh@" + child["id"],
        request_id=uuid4().hex, client_id=browser))
    assert detail.authoritative and not detail.error and detail.events, detail
    print("PASS native completed child process history", flush=True)
    async def manage(body, *, success=True):
        result = await machine._handle(SetDshControl(sid=sid, kind="manage", value=json.dumps(body),
            client_id=browser, cmd_id=uuid4().hex))
        assert (result.status == "success") == success, result
        return result
    from cc_remote.wrapper.dsh_client import MODERN_DSH_VERSIONS
    if await runtime.client.host_version() in MODERN_DSH_VERSIONS:
        activity = (await read("diagnostics", query="session-activity")).items
        header = activity[0].data
        assert header["reading"]
        generation = header["generation"]
        record = next(item for item in activity if item.sid == sid and item.state == "reading")
        through = record.data["completedTurn"]
        assert through > 0
        for mark, manual in (("unread", True), ("acknowledge", True), ("read", False)):
            await manage({"action": "session_read", "generation": generation, "mark": mark, "throughTurn": through})
            async with asyncio.timeout(3):
                while True:
                    items = (await read("diagnostics", query="session-activity")).items
                    row = next(item.data for item in items if item.sid == sid and item.state == "reading")
                    if row["manualUnread"] == manual and (mark == "unread" or row["readTurn"] >= through):
                        break
                    await asyncio.sleep(.05)
        print("PASS native session read, manual reminder and acknowledgement", flush=True)
        team = (await read("subagents", query="team")).items
        assert team[0].state == "team" and team[0].controllable and not team[0].data["enabled"], team
        for enabled in (True, False):
            await manage({"action": "team_enabled", "generation": generation, "enabled": enabled})
            assert (await read("subagents", query="team")).items[0].data["enabled"] == enabled
        print("PASS native Agent Team enable and disable with projection readback", flush=True)
        agent = next(item for item in team if item.id == child["id"])
        assert agent.controllable and agent.data["generation"] == generation
        await manage({"action": "child_model", "child": agent.sid, "generation": generation,
                      "model": "dsh:deepseek-official:deepseek-flash", "effort": "off"})
        selected = next(item for item in (await read("subagents", query="team")).items if item.id == agent.id)
        assert selected.data.get("effort") == "off", selected
        print("PASS native child-specific model selection with projection readback", flush=True)
    timing = {"kind": "daily", "daily": {"time": "09:00:00", "time_zone": "Asia/Taipei"}}
    for destination in ({"kind": "session", "sid": sid}, {"kind": "new_once"}, {"kind": "new"}):
        title = "Offline " + destination["kind"]
        await manage({"action": "schedule_create", "request": {
            "title": title, "prompt": "hi", "timing": timing, "target": destination}})
        task = next(row for row in (await read("schedules")).items if row.title == title)
        assert task.data["timeZone"] == "Asia/Taipei" and task.data["target"]["kind"] == destination["kind"]
        if destination["kind"] != "session":
            assert not task.sid  # reserved new_once identity is not a real Session
        stale = task.data["updatedAt"]
        await manage({"action": "schedule_pause", "id": task.id, "expectedUpdatedAt": stale})
        task = next(row for row in (await read("schedules")).items if row.id == task.id)
        assert task.state == "paused"
        await manage({"action": "schedule_resume", "id": task.id, "expectedUpdatedAt": stale}, success=False)
        await manage({"action": "schedule_resume", "id": task.id, "expectedUpdatedAt": task.data["updatedAt"]})
        await manage({"action": "schedule_run", "id": task.id})
        history = await read("schedule_history", query=task.id)
        assert len(history.items) == 1 and history.items[0].sid
        first_target = history.items[0].sid
        # Admission is a delivery receipt, not a model completion receipt.
        async with asyncio.timeout(90):
            # The Host omits the floor only once its own admission clock allows a new run.
            while any(row.get("executionActive") or row.get("deliveryFloorEndsAt")
                      for row in await runtime.client.rpc("schedule/catalog")):
                await asyncio.sleep(.05)
            while any(row.get("running") for row in await runtime.client.list_sessions()):
                await asyncio.sleep(.05)
        await manage({"action": "schedule_run", "id": task.id})
        history = await read("schedule_history", query=task.id)
        assert len(history.items) == 2
        targets = {row.sid for row in history.items}
        assert (len(targets) == 2) == (destination["kind"] == "new"), targets
        if destination["kind"] != "new":
            assert targets == {first_target}
        task = next(row for row in (await read("schedules")).items if row.id == task.id)
        await manage({"action": "schedule_update", "id": task.id, "expectedUpdatedAt": task.data["updatedAt"],
            "patch": {"timing": {"kind": "weekly", "weekly": {
                "time": "10:30:00", "time_zone": "Asia/Taipei", "weekdays": [1, 5]}}}})
        task = next(row for row in (await read("schedules")).items if row.id == task.id)
        assert task.data["kind"] == "weekly" and task.data["weekdays"] == [1, 5]
        await manage({"action": "schedule_delete", "id": task.id, "expectedUpdatedAt": task.data["updatedAt"]})
        assert not any(row.id == task.id for row in (await read("schedules")).items)
    print("PASS native schedules: three destinations, run/reuse, pause/resume, CAS, timing and deletion", flush=True)
    if not await runtime.sidechats.available():
        refused = await machine._handle(OpenBtw(sid=sid, client_id=browser, owner_id=browser, request_id=uuid4().hex))
        assert refused.type == "error" and refused.code == "dsh_sidechat_unavailable"
    terminal = uuid4().hex
    await control({"action": "create", "id": terminal})
    try:
        assert any(item.id == terminal for item in (await read("terminals")).items)
        lease = uuid4().hex
        await control({"action": "attach", "id": terminal, "lease": lease, "stream": True})
        await control({"action": "input", "lease": lease, "value": {"type": "resize", "cols": 82, "rows": 25}})
        # A shell-only harmless output marker; no model/network access.
        await control({"action": "input", "lease": lease, "value": {"type": "write", "data": "printf 'cc_remote_pty_ok\\n'\r"}})
        output, cursor = "", 0
        async with asyncio.timeout(10):
            while "cc_remote_pty_ok" not in output:
                pages = [m for m in machine.transport.sent if m.type == "dsh_read_result" and m.request_id == lease and (m.next_seq or 0) > cursor]
                for page in pages:
                    assert page.to == browser and not page.error
                    cursor = page.next_seq
                    output += "".join(str(item.data.get("screen", item.data.get("data", ""))) for item in page.items)
                    await control({"action": "ack", "lease": lease, "cursor": cursor})
                await asyncio.sleep(0.05)
        await control({"action": "detach", "lease": lease})
        assert any(item.id == terminal for item in (await read("terminals")).items)
        print("PASS native PTY create, resize, input, output and detach retention", flush=True)
    finally:
        attachment = await control({"action": "attach", "id": terminal})
        await control({"action": "close", "id": terminal})
        page = await read("terminal_output", query=attachment.request_id)
        assert any(item.data.get("info", {}).get("state") == "exited" for item in page.items), page
        print("PASS native terminal final state survives explicit close", flush=True)
    assert not any(item.id == terminal for item in (await read("terminals")).items)
    print("PASS explicit native PTY process close", flush=True)


async def exercise_sidechat(machine, runtime, sid, transport):
    from cc_remote.wrapper.dsh_sidechats import DshSidechats

    owner = {"client_id": "native-sides", "owner_id": "private"}
    async def directory():
        response = await machine._handle(ReadDsh(sid=sid, kind="plugins", query="sidechats",
                                                 cmd_id=uuid4().hex, **owner))
        assert response.items[0].data == {"native": True}, response
        return [r.sid for r in response.items[1:]]

    async def open_tab(target):
        opened = await machine._handle(OpenBtw(sid=target, request_id=uuid4().hex, **owner))
        assert isinstance(opened, tuple), opened
        assert opened[0].parent_sid == sid
        return opened[0].btw_sid

    assert not await directory()
    empty = await open_tab(sid)
    result = await machine._handle(CloseBtw(sid=empty, **owner))
    assert result.type == "btw_closed", result
    assert empty not in runtime.sidechats.rows and not await directory()
    print("PASS native sidechat plugin discovery, fork and unused archival", flush=True)
    parent = machine.sessions[sid]
    # A side chat may branch during streamed output without stealing focus or
    # replaying the partial parent turn as one of its own messages.
    result = await machine._handle(Query(sid=sid, prompt="compatibility:slow", msg_id=uuid4().hex, **owner))
    assert getattr(result, "type", None) != "error", result
    async with asyncio.timeout(10):
        while parent.state != "running":
            await asyncio.sleep(.01)
    child = await open_tab(sid)
    branch = machine.sessions[child]
    assert branch.btw and branch.parent_sid == sid and branch.owner_client_id == "private"
    assert branch.sdk.model == parent.sdk.model and branch.sdk.effort == parent.sdk.effort
    assert branch.sdk.permission_mode == parent.sdk.permission_mode
    await machine._handle(SyncBtw(sid=child, **owner))
    assert not machine._btw_history(branch).turns
    assert branch.state == "idle" and machine.focused_sid == sid
    print("PASS fork from a running parent, no inherited live turn", flush=True)
    denied = await machine._handle(SyncBtw(sid=child, client_id="other", owner_id="other"))
    assert denied.type == "error"
    result = await machine._handle(Query(sid=child, prompt="compatibility:simple", msg_id=uuid4().hex, **owner))
    assert getattr(result, "type", None) != "error", result
    async with asyncio.timeout(12):
        while not any(m.type == "turn_end" and m.sid == child for m in transport.sent):
            await asyncio.sleep(.02)
    assert machine.focused_sid == sid
    assert all(m.owner_id == "private" or m.to == "native-sides" or m.to == "other"
               for m in transport.sent if m.sid == child), "unscoped private frame"
    result = await machine._handle(CloseBtw(sid=child, **owner))
    assert result.type == "btw_closed" and await directory() == [child]
    assert not runtime.sidechats.catalog("private")
    await branch.sdk.disconnect()
    machine.sessions.pop(child)
    runtime.sidechats = DshSidechats(runtime)
    assert await open_tab(child) == child
    await machine._handle(SyncBtw(sid=child, **owner))
    branch = machine.sessions[child]
    assert branch.btw and branch.sdk.model == parent.sdk.model
    assert len(machine._btw_history(branch).turns) == 1
    assert not await directory()
    print("PASS native private prompt, owner isolation, retained close and cold reopen", flush=True)
