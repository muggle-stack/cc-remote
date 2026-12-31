"""Explicit offline integration probe against pinned, isolated native DSH."""

from __future__ import annotations
import argparse
import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import subprocess
import tempfile
import textwrap
from cc_remote.wrapper.dsh_client import DSH_040_VERSION, DshClient, DshConnection, LEGACY_DSH_VERSION, SUPPORTED_DSH_VERSIONS, model_catalog

REPO = Path(__file__).resolve().parents[1]


async def goal_then_schedule(client, sid, native):
    """Direct Host diagnostic. A successful schedule/run can still leave the turn blocked."""
    agent = {"agentId": native}
    await client.rpc("goals/create", {**agent, "request": {"objective": "Offline one-round probe", "maxGoalRounds": 1}})
    for action in ("pause", "clear"):
        # Mirror a client refreshing the projection between completed commands.
        await client.history_snapshot(sid, max_messages=1)
        goal = await client.rpc("goals/get", agent)
        ref = {"id": goal["id"], "revision": goal["revision"]}
        await client.rpc("goals/" + action, {**agent, "ref": ref})
    await client.history_snapshot(sid, max_messages=1)
    assert not await client.rpc("goals/get", agent)
    await asyncio.sleep(1)
    task = await client.rpc("schedule/create", {"request": {
        "title": "Mixed probe", "prompt": "hi", "target": {"kind": "session", "sessionId": native},
        "timing": {"kind": "daily", "daily": {"time": "09:00:00", "time_zone": "Asia/Taipei"}}}})
    start = (await client.history_snapshot(sid))["cursor"]
    receipt = await client.rpc("schedule/run", {"request": {"id": task["id"]}})
    assert not receipt.get("code"), receipt.get("code")
    async with asyncio.timeout(15):
        while True:
            records = (await client.history_snapshot(sid))["records"]
            events = [r["event"] for r in records if r["event"]["seq"] > start]
            end = next((e for e in events if e["type"] == "turn/end"), None)
            if end:
                break
            await asyncio.sleep(.1)
    assert end["data"]["reason"]["kind"] == "completed", end["data"]["reason"]
    assert any(e["type"] == "user/message" and e["data"].get("source", {}).get("kind") == "schedule" for e in events)
    assert any(e["type"] == "assistant/message" for e in events)
    print("PASS direct Host schedule execution after immediate Goal pause/clear", flush=True)


@asynccontextmanager
async def isolated_host(installation, root, version):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    log_path = root / "server.log"
    node = shutil.which("node")
    node_version = subprocess.check_output([node, "--version"], text=True).strip().removeprefix("v")
    minimum = (24, 9, 0) if version == LEGACY_DSH_VERSION else (24, 22, 3)
    assert node_version.startswith("24.") and tuple(map(int, node_version.split("."))) >= minimum, node_version
    with log_path.open("wb") as log:
        os.chmod(log_path, 0o600)
        process = subprocess.Popen(
            [
                node,
                str(installation / "node_modules/.bin/dsh"),
                "--profile",
                "web",
                "--patch",
                str(root / "patch.yml"),
                "--port",
                str(port),
                "--no-open",
            ],
            cwd=root,
            env={
                "PATH": os.environ["PATH"],
                "HOME": str(root / "user"),
                "DSH_HOME": str(root / "home"),
                "LANG": "en_US.UTF-8",
            },
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            start_new_session=True,
        )
    client = None
    try:
        async with asyncio.timeout(45):
            while True:
                assert process.poll() is None, (
                    "Isolated DSH startup failed; inspect private probe log."
                )
                match = re.search(
                    r"http://[^\s]+\?token=[A-Za-z0-9_-]+",
                    log_path.read_text(errors="replace"),
                )
                if match:
                    break
                await asyncio.sleep(0.1)
        client = DshClient(DshConnection.from_launch_url(match.group()))
        from cc_remote.wrapper.dsh_pair import pair
        await pair(match.group(), root / "control.json")
        assert await client.host_version() == version
        yield client
    finally:
        if client:
            await client.close()
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGTERM)
        await asyncio.to_thread(process.wait, timeout=10)


async def exercise(installation, root, *, product_only=False, goal_schedule_only=False, recovery_only=False, controls_only=False, sidechat_only=False, shared_only=False, compatibility_only=False):
    manifest = installation / "node_modules/@deepseek-ai/dsh/package.json"
    version = json.loads(manifest.read_text())["version"]
    assert version in SUPPORTED_DSH_VERSIONS
    (root / "node_modules").symlink_to(
        installation / "node_modules", target_is_directory=True
    )
    shutil.copyfile(
        REPO / "tests/fixtures/dsh/scripted-adapter.mjs", root / "scripted-adapter.mjs"
    )
    (root / "toggle-fixture.mjs").write_text("export function apply() {}\n")
    # Explicitly opt the isolated preset into the upstream optional tool. The
    # installation and operator presets stay untouched.
    standard = (installation / "node_modules/@deepseek-ai/dsh-web-app/presets/standard.patch.yml").read_text()
    patch_preset = textwrap.dedent(standard.split("- insert:\n", 1)[1]).replace("applyPatch: false", "applyPatch: true")
    if controls_only:
        marker = "name: '@deepseek-ai/dsh-tool-ask-user'"
        line = next(row for row in patch_preset.splitlines() if marker in row)
        indent = " " * line.index("name:")
        patch_preset = patch_preset.replace(marker, marker + f"\n{indent}config:\n{indent}  mode: timed\n{indent}  timeout: 2")
    plugin = "desktop-shared.mjs" if shared_only else "cc-remote.mjs"
    plugin_config = (f"      config:\n        socket: {json.dumps(str(root / 'dsh.sock'))}\n"
                     if shared_only else "")
    (root / "patch.yml").write_text(
        "- id: tool-fs\n  config:\n    applyPatch: true\n"
        + ("" if version == DSH_040_VERSION else "- id: session-query-sqlite\n  config:\n    path: ':memory:'\n    openAt: first-search\n")
        + "- id: llm-deepseek\n  disabled: true\n- id: llm-pi-ai\n  disabled: true\n- insert:\n"
        + f"    - id: cc-remote-metadata\n      name: {json.dumps(str(REPO / 'integrations/dsh' / plugin))}\n"
        + plugin_config
        + f"    - id: offline-model\n      name: {json.dumps(str(root / 'scripted-adapter.mjs'))}\n    - id: cc-remote-toggle-fixture\n      name: {json.dumps(str(root / 'toggle-fixture.mjs'))}\n"
        + patch_preset
        + ("\n- insert:\n    - id: ui-sidechat\n      name: '@deepseek-ai/dsh-client-ui-sidechat'\n"
           if sidechat_only else "")
    )
    if shared_only:
        assert version != LEGACY_DSH_VERSION
        from tests.dsh_native_shared import exercise as exercise_shared
        return await exercise_shared(lambda: isolated_host(installation, root, version), root)
    if recovery_only:
        assert version != LEGACY_DSH_VERSION
        from tests.dsh_native_recovery import exercise as exercise_recovery
        return await exercise_recovery(lambda: isolated_host(installation, root, version), root)
    async with isolated_host(installation, root, version) as client:
        if compatibility_only:
            from tests.dsh_native_compat import exercise as exercise_compat
            return await exercise_compat(client, root)
        if controls_only:
            assert version != LEGACY_DSH_VERSION
            from tests.dsh_native_controls import exercise as exercise_controls
            return await exercise_controls(client, root)
        catalog = await model_catalog(client)
        print(
            "PASS native API Peer, model catalog",
            [(g["id"], len(g["models"])) for g in catalog["groups"]],
            flush=True,
        )
        print(
            "DEFAULT",
            catalog["default"],
            "ROUTABLE",
            catalog["routableProviders"],
            flush=True,
        )
        before = await (await client._connection()).http.get(
            "/api/cc-remote.test-state"
        )
        draft = await client.draft_catalog(str(root), "standard")
        after = await (await client._connection()).http.get("/api/cc-remote.test-state")
        assert (
            "commands" in draft and "skills" in draft and before.json() == after.json()
        )
        print("PASS draft catalogs without an Agent or model turn", flush=True)
        presets = await client.rpc("agentPresets/list")
        print("PRESETS", [p["id"] for p in presets["presets"]], flush=True)
        created = await client.rpc(
            "session/create", {"request": {"cwd": str(root), "agentPreset": "standard"}}
        )
        sid = "dsh@" + created["sessionId"]
        await client.rpc(
            "session/selectModel",
            {
                "request": {
                    "sessionId": created["sessionId"],
                    "provider": "deepseek-official",
                    "model": "deepseek-flash",
                }
            },
        )
        page = await client.history_snapshot(sid)
        print("PASS official projections/page", page["cursor"], flush=True)
        meta = await client.metadata(sid)
        print(
            "PASS metadata",
            meta["version"],
            [c["name"] for c in meta["commands"]],
            flush=True,
        )
        frames = []
        ready = asyncio.Event()
        done = asyncio.Event()

        async def watch():
            async for frame in client.stream(
                "session/follow",
                {
                    "request": {
                        "address": {
                            "kind": "session",
                            "sessionId": created["sessionId"],
                        },
                        "assistantStream": True,
                    }
                },
            ):
                frames.append(frame)
                if frame["type"] == "snapshot":
                    ready.set()
                if frame.get("event", {}).get("type") == "turn/end":
                    done.set()

        passive_before = (await (await client._connection()).http.get("/api/cc-remote.test-state")).json()
        task = asyncio.create_task(watch())
        await asyncio.wait_for(ready.wait(), 10)
        passive_after = (await (await client._connection()).http.get("/api/cc-remote.test-state")).json()
        assert passive_before == passive_after
        print("PASS passive follow does not activate an Agent or model turn", flush=True)
        await client.rpc(
            "session/prompt",
            {
                "request": {
                    "sessionId": created["sessionId"],
                    "requestId": "fixture-first",
                    "mode": "queue",
                    "content": [{"type": "text", "text": "compatibility:simple"}],
                }
            },
        )
        await asyncio.wait_for(done.wait(), 20)
        (root / "flow.json").write_text(
            json.dumps(frames, ensure_ascii=False, indent=2)
        )
        print("PASS native prompt+follow", len(frames), "frames", flush=True)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        if goal_schedule_only:
            return await goal_then_schedule(client, sid, created["sessionId"])
        from tests.test_multisession import _mk_machine
        from cc_remote.protocol import (
            NewSession,
            Query,
            AnswerQuestion,
            GetHistory,
            Interrupt,
            GetEngineCapabilities,
        )

        machine, transport = _mk_machine()
        runtime = machine._dsh
        runtime.client = client

        async def wait(predicate, timeout=20):
            async with asyncio.timeout(timeout):
                while not predicate():
                    await asyncio.sleep(0.02)

        try:
            catalog = await machine._handle(GetEngineCapabilities(
                engine="dsh", cwd=str(root), skills_only=True, dsh_agent_preset="standard",
                cmd_id="draft-catalog", client_id="native-test"))
            assert catalog.type == "engine_capabilities" and catalog.sid is None, catalog
            assert {"goal", "plan"} <= {command.name for command in catalog.dsh_commands}
            assert not machine.sessions
            print("PASS current new-chat native command catalog without session creation", flush=True)
            result = await machine._handle(
                NewSession(
                    engine="dsh",
                    cwd=str(root),
                    dsh_agent_preset="standard",
                    prompt="compatibility:simple",
                    msg_id="runtime-1",
                    request_id="runtime-create",
                    client_id="native-test",
                )
            )
            assert len(result) == 1 and result[0].type == "session_focus", result
            assert result[0].request_id == "runtime-create"
            ctx = machine._focused_ctx()
            assert ctx and ctx.engine == "dsh"

            def ends():
                return [
                    m
                    for m in transport.sent
                    if m.type == "turn_end"
                    and m.sid == ctx.key
                    and m.result.subtype != "steered"
                ]

            await wait(lambda: ends() and ctx.state == "idle")
            assert ends()[-1].result.subtype == "success", ends()[-1]
            print(
                "PASS Wrapper create, model selection, streaming, native terminal",
                flush=True,
            )
            if sidechat_only:
                from tests.dsh_native_surfaces import exercise_sidechat
                return await exercise_sidechat(machine, runtime, ctx.key, transport)
            if product_only:
                from tests.dsh_native_plugins import exercise as exercise_plugins
                from tests.dsh_native_product import exercise as exercise_product

                await exercise_plugins(machine, runtime, ctx.key)
                await exercise_product(machine, runtime, ctx.key)
                return
            for operation in ["ask", "approval", "multi"]:
                count = len(ends())
                await machine._handle(
                    Query(
                        sid=ctx.key,
                        prompt="compatibility:" + operation,
                        msg_id="runtime-" + operation,
                    )
                )
                await wait(lambda: ctx.pending_asks)
                ask = next(iter(ctx.pending_asks.values())).event
                answer = "允许一次" if operation == "approval" else "继续"
                if operation == "multi":
                    assert len(ask.questions) == 3
                    # A disconnect preserves the same UI question; only the
                    # official replay may reauthorize its answer delivery.
                    previous_client = runtime.event_client
                    await client._peer.socket.close()
                    await wait(lambda: runtime.event_client and runtime.event_client != previous_client and runtime.questions)
                    assert ask.ask_id in ctx.pending_asks
                await machine._handle(
                    AnswerQuestion(
                        sid=ctx.key,
                        ask_id=ask.ask_id,
                        answer=answer if not ask.questions else None,
                        answers=[answer] * len(ask.questions)
                        if ask.questions
                        else None,
                        client_id="native-test",
                    )
                )
                await wait(lambda: len(ends()) > count and ctx.state == "idle")
                assert ends()[-1].result.subtype == "success", ends()[-1]
                print("PASS Wrapper native", operation, flush=True)
            history = await machine._handle(
                GetHistory(
                    session_id=ctx.key, detail="summary", client_id="native-test"
                )
            )
            assert history.type == "history" and history.turns, history
            print("PASS Wrapper history", len(history.turns), flush=True)

            from cc_remote.protocol import (
                Steer,
                ReadDsh,
                SetDshControl,
                ArchiveSession,
                GetSessionArtifacts,
            )

            count = len(ends())
            await machine._handle(
                Query(sid=ctx.key, prompt="compatibility:slow", msg_id="slow-steer")
            )
            await wait(lambda: ctx.active_turn_binding is not None)
            await machine._handle(
                Steer(sid=ctx.key, prompt="compatibility:simple", msg_id="native-steer", cmd_id="steer-probe", client_id="native-test")
            )
            await wait(lambda: len(ends()) > count and ctx.state == "idle")
            assert any(
                m.type == "user_msg" and m.msg_id == "native-steer"
                for m in transport.sent
            )
            print("PASS native steer admission identity", flush=True)
            count = len(ends())
            await machine._handle(
                Query(sid=ctx.key, prompt="compatibility:slow", msg_id="slow-queue")
            )
            await machine._handle(
                Query(
                    sid=ctx.key,
                    prompt="compatibility:simple",
                    msg_id="queued",
                    delivery="queue", cmd_id="queue-probe", client_id="native-test",
                )
            )
            await wait(lambda: len(ends()) >= count + 2 and ctx.state == "idle")
            assert not ctx.queued_queries
            print("PASS wrapper-owned queue drains without a browser", flush=True)
            count = len(ends())
            await machine._handle(
                Query(sid=ctx.key, prompt="compatibility:slow", msg_id="slow-interrupt")
            )
            await wait(lambda: ctx.active_turn_binding is not None)
            await machine._handle(Interrupt(sid=ctx.key))
            await wait(lambda: len(ends()) > count and ctx.state == "idle")
            assert ends()[-1].result.subtype == "interrupted"
            print("PASS explicit interrupt drains native terminal", flush=True)
            await runtime.client.rpc(
                "commands/execute",
                {
                    "agentId": ctx.sdk.native_id,
                    "line": "/permission danger-full-access",
                    "submittedAttachments": [],
                },
            )
            (root / "diff-fixture.txt").write_text("original native file\n")
            count = len(ends())
            await machine._handle(
                Query(
                    sid=ctx.key, prompt="compatibility:diff-first", msg_id="native-edit"
                )
            )
            await wait(lambda: len(ends()) > count and ctx.state == "idle")
            assert (root / "diff-fixture.txt").read_text() == "first native edit\n"
            artifacts = await machine._handle(
                GetSessionArtifacts(
                    sid=ctx.key,
                    engine="dsh",
                    request_id="artifacts-native",
                    client_id="native-test",
                )
            )
            assert not artifacts.error and any(
                e.name == "diff-fixture.txt" for e in artifacts.entries
            ), artifacts
            print("PASS native file mutations enter current Artifacts", flush=True)
            count = len(ends())
            await machine._handle(Query(sid=ctx.key, prompt="compatibility:patch", msg_id="native-patch"))
            await wait(lambda: len(ends()) > count and ctx.state == "idle")
            assert (root / "patch-fixture.txt").read_text() == "native patch output\n"
            artifacts = await machine._handle(GetSessionArtifacts(sid=ctx.key, engine="dsh",
                request_id="patch-artifacts", client_id="native-test"))
            assert any(e.name == "patch-fixture.txt" for e in artifacts.entries), artifacts
            print("PASS native apply_patch acknowledged outputs enter Artifacts", flush=True)
            receipt = await (await client._connection()).http.post(
                "/api/cc-remote.test-job", json={"sessionId": ctx.sdk.native_id}
            )
            assert receipt.status_code == 200, receipt.status_code
            job = receipt.json()["id"]
            await wait(lambda: any(j.id == job for j in ctx.sdk.state.jobs))
            output = await machine._handle(
                ReadDsh(
                    sid=ctx.key,
                    kind="job_output",
                    job_id=job,
                    cmd_id="read-job",
                    client_id="native-test",
                )
            )
            assert not output.error and "native output" in output.items[0].detail, (
                output
            )
            killed = await machine._handle(
                SetDshControl(
                    sid=ctx.key,
                    kind="job_stop",
                    value=job,
                    cmd_id="kill-job",
                    client_id="native-test",
                )
            )
            assert killed.status == "success", killed
            await wait(
                lambda: any(
                    j.id == job and j.status == "killed" for j in ctx.sdk.state.jobs
                )
            )
            print("PASS native job list, output and kill", flush=True)
            await wait(lambda: ctx.state == "idle")
            count = len(ends())
            await machine._handle(
                Query(
                    sid=ctx.key, prompt="compatibility:subagent", msg_id="native-child"
                )
            )
            await wait(lambda: ctx.sdk.children)
            child = ctx.sdk.children[0]
            tree = await machine._handle(
                ReadDsh(
                    sid=ctx.key,
                    kind="subagents",
                    cmd_id="tree",
                    client_id="native-test",
                )
            )
            assert tree.items and tree.items[0].mode, tree
            await wait(
                lambda: (
                    ctx.state == "idle"
                    and not any(
                        c.get("activity") == "running" for c in ctx.sdk.children
                    )
                    and any(m.type == "turn_binding" and m.sid == ctx.key
                            and m.continuation == "subagent"
                            and any(end.turn_id == m.turn_id for end in ends())
                            for m in transport.sent)
                )
            )
            child_page = await client.history_snapshot("dsh@" + child["id"])
            assert child_page["records"]
            _, child_frames = runtime._project(child_page)
            prompts = [m.prompt for m in child_frames if m.type == "user_msg"]
            assert len(prompts) == 1 and prompts[0].startswith("compatibility:slow-child"), prompts
            from cc_remote.protocol import ActDshSubagent
            async def control_child(action, prompt=""):
                result = await machine._handle(ActDshSubagent(
                    sid=ctx.key, target_sid="dsh@" + child["id"], action=action, prompt=prompt,
                    cmd_id="probe-child-" + action, client_id="native-test"))
                assert result.status == "success", result
            await control_child("queue", "compatibility:slow-follow-up")
            async with asyncio.timeout(15):
                while not any(r["sessionId"] == child["id"] and r["running"] for r in await client.list_sessions()):
                    await asyncio.sleep(.05)
            await control_child("steer", "compatibility:slow-steer")
            await control_child("stop")
            async with asyncio.timeout(15):
                while any(r["sessionId"] == child["id"] and r["running"] for r in await client.list_sessions()):
                    await asyncio.sleep(.05)
            print("PASS native child task ownership, queue, steer and stop", flush=True)
            print("PASS native child catalog and parent-addressed history", flush=True)
            # File/image upload uses native admission and native attachment reads.
            import base64
            import io
            from PIL import Image
            image = io.BytesIO()
            Image.new("RGB", (2, 2), (30, 90, 180)).save(image, format="PNG")
            count = len(ends())
            admitted = await machine._handle(Query(sid=ctx.key, prompt="compatibility:attachments", msg_id="attachment-probe",
                files=[{"filename":"fixture.txt", "data":base64.b64encode(b"offline fixture").decode()}],
                images=[{"media_type":"image/png", "data":base64.b64encode(image.getvalue()).decode()}]))
            assert not admitted, admitted
            await wait(lambda: ctx.state == "idle" and any(
                m.type == "turn_binding" and m.sid == ctx.key and m.msg_id == "attachment-probe"
                and any(end.turn_id == m.turn_id for end in ends()) for m in transport.sent))
            history = await machine._handle(GetHistory(session_id=ctx.key, detail="summary", client_id="native-test"))
            assert any(t.imageRefs for t in history.turns), history
            from cc_remote.protocol import GetHistoryImage
            image_turn = next(t for t in history.turns if t.imageRefs)
            image_reply = await machine._handle(GetHistoryImage(session_id=ctx.key, turn_id=image_turn.id,
                image_id=image_turn.imageRefs[0]["image_id"], revision=history.revision,
                variant="full", request_id="native-image", client_id="native-test"))
            assert image_reply.data and not image_reply.error, image_reply
            print("PASS native file/image admission and deferred history", flush=True)
            plugins = await machine._handle(ReadDsh(sid=ctx.key, kind="plugins", cmd_id="plugins", client_id="native-test"))
            toggle = next(item for item in plugins.items if "toggle-fixture" in item.title)
            for action in ["plugin_disable", "plugin_enable"]:
                result = await machine._handle(SetDshControl(sid=ctx.key, kind=action, value=toggle.id,
                    cmd_id=action, client_id="native-test"))
                assert result.status == "success", result
            print("PASS native plugin inventory and enable/disable receipts", flush=True)
            for line in ["/plan", "/plan off"]:
                command = await machine._handle(Query(sid=ctx.key, prompt=line, msg_id="command-"+str(len(line)),
                    cmd_id="native-command-"+str(len(line)), client_id="native-test"))
                assert command.type == "dsh_command_result" and command.status == "success", command
                await wait(lambda: ctx.sdk.state.plan_active == (line == "/plan"))
            print("PASS native slash routing and Plan state", flush=True)
            for archived in [True, False]:
                result = await machine._handle(
                    ArchiveSession(session_id=ctx.key, engine="dsh", archived=archived)
                )
                assert result is None, result
                assert (ctx.sdk.native_id in runtime.archived) == archived
            print("PASS archive and unarchive", flush=True)
            first_result = await machine._handle(NewSession(
                engine="dsh", cwd=str(root), dsh_agent_preset="standard", prompt="/plan",
                msg_id="first-command", request_id="create-command", client_id="native-test"))
            assert len(first_result) == 2 and first_result[0].type == "session_focus", first_result
            assert first_result[0].request_id == "create-command"
            first_command = first_result[1]
            assert first_command.type == "dsh_command_result" and first_command.status == "success", first_command
            assert first_command.request_id == "create-command"
            command_ctx = machine._focused_ctx()
            await wait(lambda: command_ctx.sdk.state.plan_active)
            assert command_ctx.state == "idle"
            print("PASS native command as the first new-session input", flush=True)
            # Pausing a Goal before its first request can leave a stale native
            # reservation. Keep it off the schedule delivery test's inbox.
            from cc_remote.protocol import ActDshGoal
            goal = await machine._handle(ActDshGoal(sid=command_ctx.key, action="create", objective="Offline one-round probe",
                max_rounds=1, cmd_id="create-goal", client_id="native-test"))
            assert goal.status == "success", goal
            await wait(lambda: command_ctx.sdk.state.goal)
            ref = command_ctx.sdk.state.goal
            paused = await machine._handle(ActDshGoal(sid=command_ctx.key, action="pause", goal_id=ref.id, revision=ref.revision,
                cmd_id="pause-goal", client_id="native-test"))
            assert paused.status == "success", paused
            ref = command_ctx.sdk.state.goal
            cleared = await machine._handle(ActDshGoal(sid=command_ctx.key, action="clear", goal_id=ref.id, revision=ref.revision,
                cmd_id="clear-goal", client_id="native-test"))
            assert cleared.status == "success", cleared
            await wait(lambda: command_ctx.state == "idle")
            print("PASS exact-revision native Goal create, pause and clear", flush=True)
            from tests.dsh_native_plugins import exercise as exercise_plugins
            await exercise_plugins(machine, runtime, ctx.key)
            from tests.dsh_native_surfaces import exercise as exercise_surfaces
            await exercise_surfaces(machine, runtime, ctx.key, child)
            from tests.dsh_native_product import exercise as exercise_product
            await exercise_product(machine, runtime, ctx.key)
        finally:
            await runtime.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--installation", type=Path, required=True)
    parser.add_argument("--keep", action="store_true")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--product-only", action="store_true")
    mode.add_argument("--goal-schedule-only", action="store_true")
    mode.add_argument("--recovery-only", action="store_true")
    mode.add_argument("--compatibility-only", action="store_true")
    mode.add_argument("--controls-only", action="store_true")
    mode.add_argument("--sidechat-only", action="store_true")
    mode.add_argument("--shared-only", action="store_true")
    args = parser.parse_args()
    root = Path(tempfile.mkdtemp(prefix="cc-remote-dsh-v4-"))
    print("Offline probe directory:", root, flush=True)
    try:
        asyncio.run(exercise(args.installation.resolve(), root, product_only=args.product_only,
                             goal_schedule_only=args.goal_schedule_only, recovery_only=args.recovery_only,
                             controls_only=args.controls_only, sidechat_only=args.sidechat_only,
                             shared_only=args.shared_only, compatibility_only=args.compatibility_only))
    finally:
        if not args.keep:
            shutil.rmtree(root)


if __name__ == "__main__":
    main()
