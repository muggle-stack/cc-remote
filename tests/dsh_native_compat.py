"""Exercise both native history/search contracts against the isolated scripted profile."""
import asyncio
import base64
from io import BytesIO
from unittest.mock import patch
from uuid import uuid4

from PIL import Image

from cc_remote.protocol import NewSession, ReadDsh
from cc_remote.wrapper import dsh_client, dsh_schedules, dsh_workspace
from cc_remote.wrapper.dsh_client import DSH_040_VERSION, DshError
from tests.test_multisession import _mk_machine


async def exercise(client, root):
    async def rpc(name, **fields):
        return await client.rpc(name, {"request": fields})

    machine, _ = _mk_machine()
    runtime = machine._dsh
    runtime.client = client
    version = await client.host_version()
    project = root / "primary"
    project.mkdir()
    (project / "diff-fixture.txt").write_text("Offline fixture")
    first = await rpc("workspace/create", path=str(project))
    again = await rpc("workspace/create", path=str(project))
    wid = first["workspace"]["workspaceId"]
    assert first["created"] and not again["created"] and wid == again["workspace"]["workspaceId"]
    native = (await rpc("session/create", workspaceId=wid, agentPreset="standard"))["sessionId"]
    sid = "dsh@" + native
    await rpc("session/selectModel", sessionId=native, provider="deepseek-official", model="deepseek-flash")

    async def read(kind, term, **options):
        cmd = ReadDsh(sid=sid, kind=kind, cmd_id=uuid4().hex, client_id="probe", query=term, **options)
        reply = await machine._handle(cmd)
        assert not reply.error, reply.error
        return reply.items

    try:
        buf = BytesIO()
        Image.new("RGB", (2, 2), (20, 39, 17)).save(buf, format="PNG")
        png = base64.b64encode(buf.getvalue()).decode()
        for index, name in enumerate(("attachments", "diff-first")):
            content = [{"type": "text", "text": "compatibility:" + name}]
            if not index:
                content.append({"type": "image", "mediaType": "image/png", "data": png})
            await rpc("session/prompt", sessionId=native, requestId=f"probe-{index}", mode="queue", content=content)
            async with asyncio.timeout(10):
                while True:
                    records = (await client.history_snapshot(sid))["records"]
                    ends = [r["event"] for r in records if r["event"]["type"] == "turn/end"]
                    if len(ends) > index:
                        assert ends[-1]["data"]["reason"]["kind"] == "completed"
                        break
                    await asyncio.sleep(.05)
        att = next(b["attachment"] for r in records if r["event"]["type"] == "user/message"
                   for b in r["event"]["data"]["content"] if b["type"] == "image")
        assert (await rpc("session/attachment", sessionId=native, attachment=att))["data"] == png
        print("PASS", version, "workspace reuse, PNG byte equality", flush=True)
        await rpc("session/rename", sessionId=native, title="ZebraTest987")
        cases = {"attachments": "prompt"}
        if version == DSH_040_VERSION:
            cases.update({"reasoning": "thinking", "fixture.txt": "tool-call", "response": "response",
                          "ZebraTest987": "title"})
        for word, field in cases.items():
            hits = await read("search", word)
            hit = next((row for row in hits if row.sid == sid), None)
            assert hit, (word, hits)
            if version == DSH_040_VERSION:
                assert hit.data["field"] == field and hit.data["highlights"], hit
                if field == "title":
                    assert "match" not in hit.data
                    continue
                items = await read("conversation", word, target_sid=sid, search_match=hit.data["match"])
                assert any(row.state == "match" and row.detail == hit.detail for row in items), items
            else:
                assert any(word in row.detail for row in await read("conversation", word, target_sid=sid))
        print("PASS", version, "search and read", list(cases.values()), flush=True)
        child = await rpc("session/fork", sessionId=native, atSeq=ends[0]["seq"])
        fork = await client.history_snapshot("dsh@" + child["sessionId"])
        assert [r["event"]["seq"] for r in fork["records"] if r["event"]["type"] == "turn/end"] == [ends[0]["seq"]]
        print("PASS", version, "fork at first turn/end", flush=True)
        if version == DSH_040_VERSION:
            assert await dsh_workspace.destination(runtime, str(project), wid) == {"workspaceId": wid}
            label = await client.rpc("agentPresets/label", {"agentId": native})
            assert label["id"] == "standard"
            limits = await client.rpc("schedule/deliveryLimits")
            reply = await machine._handle(ReadDsh(sid=sid, cmd_id="delivery", kind="schedules"))
            assert reply.new_session_interval_seconds == limits["newSessionIntervalSeconds"] > 0
            moved = project.rename(root / "moved")
            try:
                row = next(w for w in await dsh_workspace.choices(runtime) if w.id == wid)
                assert row.data["unavailable"]
                try:
                    await dsh_workspace.destination(runtime, str(project), wid)
                    raise AssertionError("Missing workspace directory accepted")
                except DshError as exc:
                    assert exc.code == "workspace_directory"
            finally:
                moved.rename(project)
            print("PASS 0.4 preset, unavailable root, delivery interval", label["id"],
                  reply.new_session_interval_seconds, flush=True)
            target = {"kind": "new", "create": {"workspaceId": wid, "agentPreset": "standard"}}
            await dsh_schedules.manage(runtime, {"action": "schedule_create", "request": {
                "title": "Scoped", "prompt": "fixture", "target": target,
                "timing": {"kind": "daily", "daily": {"time": "23:59:59", "time_zone": "UTC"}}}})
            task = (await dsh_schedules.catalog(runtime))[0]
            assert dsh_schedules.item(task).data["target"] == target
            await dsh_schedules.manage(runtime, {"action": "schedule_update", "id": task["id"],
                "expectedUpdatedAt": task["updatedAt"], "patch": {"title": "Updated"}})
            task = (await dsh_schedules.catalog(runtime))[0]
            assert task["title"] == "Updated" and dsh_schedules.item(task).data["target"] == target
            print("PASS 0.4 workspaceId retained after schedule edit", flush=True)

            # Only the Host fixture can edit resources. The Wrapper has no such write endpoint.
            extra = root / "secondary"
            extra.mkdir()
            (extra / "secondary-only.txt").write_text("private")
            other = (await rpc("workspace/create", path=str(extra)))["workspace"]
            with patch.object(dsh_client, "WRITE_ENDPOINTS", dsh_client.WRITE_ENDPOINTS | {"workspace/updateEnvironment"}):
                await rpc("workspace/updateEnvironment", environmentId=other["defaultEnvironmentId"],
                          resources=[{"kind": "dir", "path": str(p)} for p in (project, extra)])
            try:
                await dsh_workspace.destination(runtime, str(project))
            except DshError as exc:
                assert exc.code == "ambiguous_workspace"
            else:
                raise AssertionError("selected an ambiguous workspace")
            await machine._handle(NewSession(engine="dsh", cwd=str(project), dsh_agent_preset="standard",
                dsh_workspace_id=other["workspaceId"], request_id="same-root", client_id="probe"))
            ctx = machine._focused_ctx()
            assert ctx and ctx.cwd == str(project.resolve())
            rows = (await dsh_workspace.first(client, "workspace/follow"))["value"]["items"]
            assert [w["workspaceId"] for w in rows if ctx.key[4:] in w["sessionIds"]] == [other["workspaceId"]]
            results = await dsh_workspace.search(client, ctx.key, {"text": "secondary-only"})
            assert not any(row.state == "file" for row in results)
            print("PASS 0.4 ambiguous roots, explicit workspace routing and scoped search", flush=True)
    finally:
        await runtime.close()
