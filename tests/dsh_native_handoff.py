"""Isolated, offline two-Host exercise. Never uses the installed Desktop profile."""
import argparse
import asyncio
import json
import os
from pathlib import Path
import shutil
import tempfile
from unittest.mock import patch

from cc_remote.protocol import AnswerQuestion, NewSession, Query, SwitchSession
from cc_remote.wrapper.dsh_client import DSH_040_VERSION, DshDesktop, MODERN_DSH_VERSIONS
from cc_remote.wrapper.dsh_pair import verify_handoff
from cc_remote.wrapper.dsh_handoff import DshHandoff
from deploy.install_dsh_handoff import SetupError, idle, profiles
from tests.dsh_native import isolated_host, REPO
from tests.dsh_native_shared import wait
from tests.test_multisession import _mk_machine


def prepare(base, installation, plugin, version):
    root = base / plugin
    root.mkdir(mode=0o700)
    (root / "user").mkdir()
    (root / "home").mkdir()
    (root / "home/sessions").symlink_to(base / "sessions", target_is_directory=True)
    (root / "node_modules").symlink_to(installation / "node_modules", target_is_directory=True)
    shutil.copyfile(REPO / "tests/fixtures/dsh/scripted-adapter.mjs", root / "scripted-adapter.mjs")
    original = f"""- id: session-query-sqlite
  config:
    path: ':memory:'
    openAt: first-search
- id: llm-deepseek
  disabled: true
- id: llm-pi-ai
  disabled: true
- insert:
    - id: cc-remote-metadata
      name: {REPO}/integrations/dsh/cc-remote.mjs
    - id: offline-model
      name: {root}/scripted-adapter.mjs
"""
    if version == DSH_040_VERSION:
        original = original[original.index("- id: llm-deepseek"):]
    # Exercise the same generated layers as an upgrade from standalone Web.
    sockets = {"socket": str(base / "desktop-shared/dsh.sock"),
               "handoff_socket": str(base / "web-handoff/dsh.sock")}
    native = [shutil.which("node"), installation / "node_modules/.bin/dsh"]
    result = profiles(native, original, [original], "", REPO / "integrations/dsh", sockets, version)
    again = profiles(native, result["desktop"], [original], "", REPO / "integrations/dsh", sockets, version)
    assert result == again
    text = result["desktop"] if plugin == "desktop-shared" else original + result["web"]
    (root / "patch.yml").write_text(text)
    return root


async def messages(client, key):
    records = (await client.history_snapshot(key, max_messages=100))["records"]
    return [row["event"]["data"]["source"]["rpcId"] for row in records
            if row["event"]["type"] == "user/message" and row["event"]["data"]["source"]["kind"] == "user"]


async def completed(client, key, request, expected="completed"):
    async with asyncio.timeout(10):
        while True:
            seen = False
            for row in (await client.history_snapshot(key, max_messages=100))["records"]:
                event = row["event"]
                if event["type"] == "user/message" and event["data"]["source"].get("rpcId") == request:
                    seen = True
                if seen and event["type"] == "turn/end":
                    assert event["data"]["reason"]["kind"] == expected
                    return
            await asyncio.sleep(.05)


async def desktop_prompt(client, native, request):
    await client.rpc("session/prompt", {"request": {
        "requestId": request, "sessionId": native, "mode": "queue",
        "content": [{"type": "text", "text": "compatibility:simple"}]}})
    await completed(client, "dsh@" + native, request)


async def exercise(installation, base):
    (base / "sessions").mkdir()
    version = json.loads((installation / "node_modules/@deepseek-ai/dsh/package.json").read_bytes())["version"]
    assert version in MODERN_DSH_VERSIONS
    desktop = prepare(base, installation, "desktop-shared", version)
    standalone = prepare(base, installation, "web-handoff", version)

    def machine():
        with patch.dict(os.environ, {
            "CC_REMOTE_DSH_DESKTOP_SOCKET": str(desktop / "dsh.sock"),
            "CC_REMOTE_DSH_HANDOFF_SOCKET": str(standalone / "dsh.sock"),
        }):
            wrapper, _ = _mk_machine()
        assert isinstance(wrapper._dsh, DshHandoff)
        return wrapper

    async def new_session(request, kind):
        await wrapper._handle(NewSession(engine="dsh", cwd=str(base), dsh_agent_preset="standard",
            prompt="compatibility:" + kind, msg_id=request, request_id="new-" + request, client_id="phone"))
        return wrapper._focused_ctx()

    def desk():
        return isolated_host(installation, desktop, version)

    async with isolated_host(installation, standalone, version) as web:
        await verify_handoff(DshDesktop(standalone / "dsh.sock"))
        wrapper = machine()
        rt = wrapper._dsh
        try:
            async with desk() as client:
                native = (await client.rpc("session/create", {"request": {
                    "cwd": str(base), "agentPreset": "standard"}}))["sessionId"]
                key = "dsh@" + native
                await client.rpc("session/selectModel", {"request": {
                    "sessionId": native, "provider": "deepseek-official", "model": "deepseek-flash"}})
                await desktop_prompt(client, native, "desktop")
                await idle(client.connection)
                await wrapper._handle(SwitchSession(session_id=key, engine="dsh", client_id="phone"))
                ctx = wrapper.sessions[key]
                await wait(lambda: ctx.sdk.connected)
                assert rt.owner(key) is rt.desktop
                assert not await rt.web.client.ownership()
            await wait(lambda: rt.owner(key) is rt.web and ctx.sdk.connected)
            await wrapper._handle(Query(sid=key, prompt="compatibility:simple", msg_id="phone"))
            await completed(web, key, "phone")
            assert await rt.web.client.ownership() == {key}
            assert await messages(web, key) == ["desktop", "phone"]
            print("PASS Desktop quit, same session resumed once from Web", flush=True)

            # The plugin retains the disposer across a Wrapper restart.
            await rt.close()
            wrapper = machine()
            rt = wrapper._dsh
            rt.start()
            await wait(lambda: key in rt.claimed)
            await wrapper._handle(SwitchSession(session_id=key, engine="dsh", client_id="phone"))
            ctx = wrapper.sessions[key]
            await wait(lambda: ctx.sdk.connected)
            assert key in rt.claimed
            await web.rpc("workspace/create", {"request": {"path": str(base)}})
            held = await new_session("question", "ask")
            assert Path(held.cwd).resolve() == base
            await wait(lambda: held.pending_asks)
            job = await new_session("job", "simple")
            await completed(web, job.key, "job")
            peer = await web._connection()
            jid = (await peer.http.post("/api/cc-remote.test-job",
                                        json={"sessionId": job.sdk.native_id})).json()["id"]
            await wait(lambda: any(j.id == jid for j in job.sdk.state.jobs))
            async with desk() as client:
                await wait(lambda: rt.owner(key) is rt.desktop and ctx.sdk.connected)
                assert rt.owner(held.key) is rt.web and rt.owner(job.key) is rt.web
                assert await rt.web.client.ownership() == {held.key, job.key}
                assert (await rt.web.client.control("release", sid=job.sdk.native_id))["status"] == "busy"
                await desktop_prompt(client, native, "back")
                assert await messages(client, key) == ["desktop", "phone", "back"]
                print("PASS recovered ownership, returned only idle session, Desktop writes again", flush=True)
                ask = next(iter(held.pending_asks.values())).event
                await wrapper._handle(AnswerQuestion(sid=held.key, ask_id=ask.ask_id, client_id="phone",
                    answer=None if ask.questions else "继续", answers=["继续"] if ask.questions else None))
                await completed(web, held.key, "question")
                await wait(lambda: rt.owner(held.key) is rt.desktop and held.sdk.connected)
                assert rt.owner(job.key) is rt.web
                try:
                    await idle(web.connection)
                except SetupError:
                    print("PASS installer refused to restart Web with a live job", flush=True)
                else:
                    raise AssertionError("running Web job did not block the installer")
                await web.rpc("job/kill", {"request": {"sessionId": job.sdk.native_id, "jobId": jid}})
                await wait(lambda: rt.owner(job.key) is rt.desktop and job.sdk.connected)
                assert not await rt.web.client.ownership()
                assert await messages(client, held.key) == ["question"]
                assert await messages(client, job.key) == ["job"]
                print("PASS question and job finish on Web before independent handback", flush=True)
                await client.rpc("session/prompt", {"request": {
                    "requestId": "quitting", "sessionId": native, "mode": "queue",
                    "content": [{"type": "text", "text": "compatibility:ask"}]}})
                await wait(lambda: ctx.pending_asks)
            await wait(lambda: rt.owner(key) is rt.web and ctx.sdk.connected)
            await completed(web, key, "quitting", expected="aborted")
            assert not ctx.pending_asks and ctx.state == "idle"
            await wrapper._handle(Query(sid=key, prompt="compatibility:simple", msg_id="continue"))
            await completed(web, key, "continue")
            assert await messages(web, key) == ["desktop", "phone", "back", "quitting", "continue"]
            print("PASS quit during question, stale ask cleared, explicit continuation only", flush=True)
        finally:
            await rt.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--installation", required=True, type=Path)
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="dsh-pair-") as tmp:
        asyncio.run(exercise(parser.parse_args().installation.resolve(), Path(tmp).resolve()))
