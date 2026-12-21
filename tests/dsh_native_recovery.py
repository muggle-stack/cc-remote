"""Restart a disposable offline Host and verify a single native continuation."""
import asyncio
import json
from uuid import uuid4

from cc_remote.protocol import ReadDsh, SetDshControl
from tests.test_multisession import _mk_machine


async def exercise(host, root):
    with (root / "patch.yml").open("a") as patch:
        patch.write("\n- insert:\n    - id: session-auto-resume\n      name: '@deepseek-ai/dsh-session-auto-resume'\n"
                    "      config:\n        policy: ask\n        unsettledPolicy: ask\n")
    async with host() as client:
        created = await client.rpc("session/create", {"request": {"cwd": str(root), "agentPreset": "standard"}})
        native = created["sessionId"]
        sid = "dsh@" + native
        await client.rpc("session/selectModel", {"request": {
            "sessionId": native, "provider": "deepseek-official", "model": "deepseek-flash"}})
        await client.rpc("session/prompt", {"request": {
            "sessionId": native, "requestId": "interrupt-me", "mode": "queue",
            "content": [{"type": "text", "text": "compatibility:slow"}]}})
        async with asyncio.timeout(5):
            while not any(r["event"]["type"] == "step/start" for r in (await client.history_snapshot(sid))["records"]):
                await asyncio.sleep(.02)
        old = client.generation

    async with host() as client:
        machine, _ = _mk_machine()
        runtime = machine._dsh
        runtime.client = client
        try:
            async def read():
                result = await machine._handle(ReadDsh(sid=sid, kind="diagnostics", query="session-activity",
                                                       cmd_id=uuid4().hex, client_id="restart-test"))
                assert result.available and result.items[0].data["recovery"], result
                return [(r.sid, r.state) for r in result.items]

            async def decide(generation):
                return await machine._handle(SetDshControl(sid=sid, kind="manage", client_id="restart-test",
                    cmd_id=uuid4().hex, value=json.dumps({"action": "recovery_decide", "choice": "resume",
                        "generation": generation, "status": "awaiting-decision"})))

            async with asyncio.timeout(10):
                while (sid, "awaiting-decision") not in await read():
                    await asyncio.sleep(.05)
            assert (await decide(old)).status == "error"
            result = await decide(client.generation)
            assert result.status == "success", result
            async with asyncio.timeout(10):
                while (sid, "resumed") not in await read():
                    await asyncio.sleep(.05)
                while any(row["running"] for row in await client.list_sessions() if row["sessionId"] == native):
                    await asyncio.sleep(.05)
            assert (await decide(client.generation)).status == "error"
            snapshot = await client.history_snapshot(sid)
            kinds = [r["event"]["data"]["source"]["kind"] for r in snapshot["records"]
                     if r["event"]["type"] == "user/message"]
            assert kinds.count("session-auto-resume") == kinds.count("user") == 1, kinds
            _, frames = runtime._project(snapshot)
            assert sum(m.type == "user_msg" for m in frames) == 1
            assert sum(getattr(m, "tool", None) == "session_resume" for m in frames) == 1
            print("PASS restart with one decision, one native continuation and no duplicate user input", flush=True)
        finally:
            await runtime.close()
