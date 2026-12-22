"""Run the shared Desktop plugin against two independent native API peers."""
import asyncio
from contextlib import aclosing
import socket

from cc_remote.protocol import AnswerQuestion, Interrupt, Query, Steer, SwitchSession
from cc_remote.wrapper.dsh_client import DshError
from cc_remote.wrapper.dsh_pair import verify
from tests.test_multisession import _mk_machine


async def wait(predicate):
    async with asyncio.timeout(15):
        while not predicate():
            await asyncio.sleep(.02)


async def exercise(host, root):
    machine, transport = _mk_machine()
    machine.cfg.dsh_desktop_socket = str(root / "dsh.sock")
    machine.cfg.dsh_connection_file = str(root / "control.json")
    runtime = machine._dsh

    def echoed(message):
        return any(f.type == "user_msg" and f.msg_id == message for f in transport.sent)

    def count_ends():
        return sum(f.type == "turn_end" and f.result.subtype != "steered" for f in transport.sent)

    async def desktop_prompt(client, message, prompt):
        return await client.rpc("session/prompt", {"request": {
            "requestId": message, "sessionId": native, "mode": "queue",
            "content": [{"type": "text", "text": "compatibility:" + prompt}]}})

    async def messages(client):
        records = (await client.history_snapshot(sid, max_messages=100))["records"]
        return [r["event"]["data"]["source"]["rpcId"] for r in records
                if r["event"]["type"] == "user/message" and r["event"]["data"]["source"]["kind"] == "user"]

    # A killed native process can leave an unbound socket on disk.
    with socket.socket(socket.AF_UNIX) as stale:
        stale.bind(machine.cfg.dsh_desktop_socket)
    try:
        async with host() as desktop:
            remote = await runtime.connection()
            await verify(remote.connection)
            assert await remote.host_version() == await desktop.host_version()
            assert remote.generation != desktop.generation
            session = await desktop.rpc("session/create", {"request": {"cwd": str(root), "agentPreset": "standard"}})
            native = session["sessionId"]
            sid = "dsh@" + native
            await desktop.rpc("session/selectModel", {"request": {
                "sessionId": native, "provider": "deepseek-official", "model": "deepseek-flash"}})
            await machine._handle(SwitchSession(session_id=sid, engine="dsh", client_id="browser"))
            ctx = machine.sessions[sid]
            await wait(lambda: ctx.sdk.connected and runtime.events_ready.is_set())
            await desktop_prompt(desktop, "native", "slow")
            await wait(lambda: echoed("native") and ctx.state == "running")
            await machine._handle(Steer(sid=sid, prompt="compatibility:simple", msg_id="steer",
                                        cmd_id="steer-probe", client_id="browser"))
            await wait(lambda: echoed("steer") and count_ends() and ctx.state == "idle")
            assert await messages(desktop) == ["native", "steer"]
            print("PASS desktop prompt, Wrapper live echo and remote steering", flush=True)

            count = count_ends()
            view = desktop.stream("session/follow", {"request": {
                "address": {"kind": "session", "sessionId": native}, "assistantStream": True}})
            async with aclosing(view), asyncio.timeout(10):
                assert (await anext(view))["type"] == "snapshot"
                await machine._handle(Query(sid=sid, prompt="compatibility:simple", msg_id="remote"))
                seen_message = seen_stream = False
                async for frame in view:
                    event = frame.get("event", {})
                    if event.get("type") == "user/message" and event["data"]["source"].get("rpcId") == "remote":
                        seen_message = True
                    if frame["type"] == "assistant-stream":
                        seen_stream = True
                    if event.get("type") == "turn/end":
                        break
                assert seen_message and seen_stream
            await wait(lambda: count_ends() > count and ctx.state == "idle")
            assert (await messages(desktop))[-1] == "remote"
            count = count_ends()
            await desktop_prompt(desktop, "cancel", "slow")
            await wait(lambda: echoed("cancel") and ctx.state == "running")
            await machine._handle(Interrupt(sid=sid))
            await wait(lambda: count_ends() > count and ctx.state == "idle")
            assert [f.result.subtype for f in transport.sent if f.type == "turn_end"][-1] == "interrupted"
            print("PASS remote prompt visible on original peer and remote stop of desktop task", flush=True)

            count = count_ends()
            await desktop_prompt(desktop, "question", "ask")
            await wait(lambda: ctx.pending_asks)
            ask = next(iter(ctx.pending_asks.values())).event
            old = remote.generation
            old_events = runtime.event_client
            await remote._peer.socket.close()
            await wait(lambda: remote.generation and remote.generation != old and ctx.sdk.connected
                       and runtime.event_client and runtime.event_client != old_events and runtime.question_clients)
            await machine._handle(AnswerQuestion(sid=sid, ask_id=ask.ask_id, client_id="browser",
                answer=None if ask.questions else "继续", answers=["继续"] * len(ask.questions) if ask.questions else None))
            await wait(lambda: count_ends() > count and ctx.state == "idle")
            delivered = await messages(desktop)
            assert delivered == ["native", "steer", "remote", "cancel", "question"]
            print("PASS reconnect to running Host with pending question, no duplicate prompt", flush=True)
            old = remote.generation
            origin = desktop.connection.origin

        await wait(lambda: not ctx.sdk.connected)
        assert ctx.write_state == "read_only"
        try:
            await remote.list_sessions()
        except DshError as exc:
            assert exc.code == "desktop_offline", exc.code
        else:
            raise AssertionError("Desktop offline must not fall back to the Web pairing")
        async with host() as restarted:
            assert restarted.connection.origin != origin
            await wait(lambda: remote.generation and remote.generation != old and ctx.sdk.connected
                       and runtime.events_ready.is_set() and ctx.state == "idle")
            assert ctx.write_state == "writable"
            assert await messages(restarted) == delivered
            await machine._handle(Query(sid=sid, prompt="compatibility:simple", msg_id="after-restart"))
            await wait(lambda: echoed("after-restart") and ctx.state == "idle")
            await desktop_prompt(restarted, "from-restart", "simple")
            await wait(lambda: echoed("from-restart") and ctx.state == "idle")
            assert await messages(restarted) == delivered + ["after-restart", "from-restart"]
            print("PASS same Wrapper and session after Host port/token rotation, both send again", flush=True)
    finally:
        await runtime.close()
