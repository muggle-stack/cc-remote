"""Gemini through the Wrapper command, replay and deferred-delivery boundaries."""
from __future__ import annotations

import asyncio
import json
import shlex
import sqlite3
import sys
import time
from contextlib import AsyncExitStack
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from cc_remote import antigravity_service, protocol
from plugins.cc_remote_browser import server as chrome_browser
from plugins.cc_remote_computer import server as desktop_computer
from cc_remote.protocol import (
    FILE_PREVIEW_MAX_BYTES, AcknowledgeCompletion, AnswerQuestion, AntigravityAuth, ArchiveSession,
    BackgroundProcessItem, DeleteSession,
    GetAgentDetail, GetAntigravityQuota, GetContext, GetEngineCapabilities, GetFilePreview,
    GetHistory, GetHistoryImage, GetModels, GetTurnDetail, GetTurnNavigation, Hello, Interrupt, ListSessions, NewSession, Query, RenameSession,
    SetAntigravityOption, Steer, SwitchSession,
    deserialize, serialize,
)
from cc_remote.antigravity_service import (
    GEMINI_SERVICE_VERSION, GeminiController, GeminiService, ServiceTransport, local_message, service_control, service_message,
)
from cc_remote.claude_service.wire import read_frame, write_frame
from cc_remote.session_messages import parse_message, reference
from cc_remote.wrapper import antigravity_history, antigravity_quota, antigravity_runtime, antigravity_stream
from cc_remote.wrapper import idle_observation, session_presentation
from cc_remote.wrapper.antigravity_client import AcpClient, AcpError, AntigravityLaunch
from cc_remote.wrapper.antigravity_hooks import AntigravityHooks
from cc_remote.wrapper.antigravity_runtime import AntigravityRuntime
from cc_remote.wrapper.antigravity_stream import event_id
from cc_remote.wrapper.history_store import history_image_id
from cc_remote.wrapper.session_messages import SessionMessages
from cc_remote.wrapper.session_pins import SessionPinStore
from cc_remote.wrapper.session_presentation import SessionPresentationStore
from tests.test_multisession import _mk_machine
from tests import test_viewer
from tests.test_video_preview import owner_for, video_file

publication = test_viewer.publication
isolated_login_limiter = test_viewer.isolated_login_limiter


def test_local_launch_is_opt_in_and_keeps_gateway_credentials_local(monkeypatch, tmp_path):
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    for variable in (
        "CC_REMOTE_ANTIGRAVITY", "CC_REMOTE_ANTIGRAVITY_BIN", "GEMINI_API_KEY",
        "AGY_LLM_GATEWAY_URL", "AGY_LLM_GATEWAY_API_KEY", "AGY_LLM_GATEWAY_WIRE_PROTOCOL",
    ):
        monkeypatch.delenv(variable, raising=False)
    binary = tmp_path / ".local" / "bin" / "agy"
    binary.parent.mkdir(parents=True)
    binary.write_text("#!/bin/sh\nexit 0\n")
    binary.chmod(0o700)
    assert AntigravityLaunch.local() is None

    settings = tmp_path / ".antigravity" / "settings.json"
    settings.parent.mkdir()
    settings.write_text(json.dumps({
        "gateway": {"enabled": True, "url": "https://gateway.test", "apiKey": "test-key"},
        "models": {"defaultModelId": "neon"},
    }))
    monkeypatch.setenv("WRAPPER_TOKEN", "private-relay-token")
    launch = AntigravityLaunch.local()
    assert launch is not None
    assert launch.default_model == "neon"
    assert launch.environment["AGY_LLM_GATEWAY_API_KEY"] == "test-key"
    assert "WRAPPER_TOKEN" not in launch.environment
    assert "test-key" not in repr(launch)
    monkeypatch.setenv("AGY_LLM_GATEWAY_URL", "https://other.test")
    assert AntigravityLaunch.local() is None
    monkeypatch.setenv("CC_REMOTE_ANTIGRAVITY", "0")
    assert AntigravityLaunch.local() is None


def test_managed_agy_uses_the_wrappers_environment_and_clears_worker_values(monkeypatch, tmp_path):
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    monkeypatch.setenv("CC_REMOTE_ANTIGRAVITY", "1")
    monkeypatch.setenv("CC_REMOTE_ANTIGRAVITY_BIN", "/usr/bin/true")
    monkeypatch.setenv("PATH", "/worker/bin")
    monkeypatch.setenv("HTTPS_PROXY", "http://worker.test")
    monkeypatch.setenv("WRAPPER_TOKEN", "control-plane-only")

    launch = AntigravityLaunch.local(wrapper_environment={
        "PATH": "/wrapper/bin:/usr/bin",
        "http_proxy": "http://wrapper.test",
        "NO_PROXY": "localhost",
        "GEMINI_API_KEY": "fixture-provider-key",
    })
    assert launch.environment["PATH"] == "/wrapper/bin:/usr/bin"
    assert launch.environment["http_proxy"] == "http://wrapper.test"
    assert launch.environment["NO_PROXY"] == "localhost"
    assert launch.environment["GEMINI_API_KEY"] == "fixture-provider-key"
    assert launch.environment["CC_REMOTE_ANTIGRAVITY"] == "1"
    assert "HTTPS_PROXY" not in launch.environment and "WRAPPER_TOKEN" not in launch.environment
    assert "fixture-provider-key" not in repr(launch)
    assert AntigravityLaunch.local(wrapper_environment={"CC_REMOTE_ANTIGRAVITY": "0"}) is None


class ScriptedAcp:
    auth_methods = ["oauth-personal", "oauth-business"]
    args = ()
    version = "1.5.25"
    require_conversation_clean = AcpClient.require_conversation_clean
    clean_conversation = AcpClient.clean_conversation
    conversation_is_saved = AcpClient.conversation_is_saved
    model_choices = [("flash", "Flash"), ("neon", "Gemini 4 Neon (High)")]

    def __init__(self, remote, cwd):
        # Each simulated peer negotiates its own nested capability map.
        self.capabilities = {
            "loadSession": True, "sessionCapabilities": {"list": {}, "close": {}},
            "promptCapabilities": {"embeddedContext": True, "image": True},
        }
        self.remote = remote
        self.cwd = str(cwd)
        self.launch = SimpleNamespace(default_model="neon", environment={"HOME": str(Path(cwd) / "agy-home")})
        self.running = True
        self.calls = []
        self.prompts = []
        self.rows = {}
        self.cleaned = set()
        self.directories = {}
        self.write_lock = asyncio.Lock()
        self.pending = {}
        self.interactions = {}
        self.controls = {"neon": {"model": "neon", "mode": "default", "effort": "low"}}

    @staticmethod
    def picker(id_, category, current, choices):
        return {"id": id_, "category": category, "type": "select", "currentValue": current,
                "options": [{"value": value, "name": label} for value, label in choices]}

    def options(self, sid):
        current = self.controls[sid]
        opts = [
            self.picker("model", "model", current["model"], self.model_choices),
            self.picker("mode", "mode", current["mode"], [("default", "Default"), ("plan", "Plan")]),
        ]
        if current["model"] == "flash":
            opts.append(self.picker("effort", "thought_level", current["effort"], [("low", "Low"), ("extra", "Extra")]))
        return {"sessionId": sid, "configOptions": opts}

    async def update(self, sid, kind_, **fields):
        await self.remote.on_update({"sessionId": sid, "update": {"sessionUpdate": kind_, **fields}})

    async def call(self, method, args, *, timeout=30):
        self.calls.append((method, args))
        if method == "authenticate":
            assert timeout == 300
            return {}
        sid = args.get("sessionId")
        if method == "session/new":
            sid = f"native-{len(self.controls)}"
            self.controls[sid] = {"model": "flash", "mode": "default", "effort": "low"}
            self.directories[sid] = args["cwd"]
            # Delayed messages for an earlier closed probe are interleaved
            # with the next session/new response.
            await self.update("retired-catalog", "usage_update", used=12, size=64)
            await self.update(sid, "available_commands_update",
                              availableCommands=[{"name": "compact", "description": "Native compact"}])
            await self.update(sid, "usage_update", used=0, size=1048576)
            return self.options(sid)
        if method == "session/set_config_option":
            self.controls[sid][args["configId"]] = args["value"]
            return self.options(sid)
        if method == "session/resume":
            await self.update(sid, "available_commands_update",
                              availableCommands=[{"name": "compact", "description": "Native compact"}])
            return self.options(sid)
        if method == "session/load":
            if sid not in self.controls:
                raise AcpError("session_missing", "Missing native session")
            await self.update(sid, "available_commands_update",
                              availableCommands=[{"name": "compact", "description": "Native compact"}])
            if sid in self.rows:
                await self.update(sid, "user_message_chunk", content={"type": "text", "text": "saved question"})
                await self.update(sid, "agent_message_chunk", content={"type": "text", "text": "saved answer"})
            return self.options(sid)
        if method == "session/list":
            return {"sessions": list(self.rows.values())}
        if method == "session/fork":
            self.controls[_KEEP_NATIVE_ID] = dict(self.controls["neon"])
            add_saved_conversation(self, _KEEP_NATIVE_ID)
            return self.options(_KEEP_NATIVE_ID)
        assert method == "session/close"
        return {}

    async def _conversation_command(self, *args):
        self.calls.append(("conversations", args))
        if args[0] == "clean":
            assert args == ("clean", "--yes", args[-1])
            self.cleaned.add(args[-1])
            # The long-running ACP process still returns its old cached row.
            return 0, "Deleted 1 conversation(s)."
        assert args == ("list", "--limit", "0")
        saved = self.rows.keys() - self.cleaned
        return 0, "\n".join([f"Saved conversations: {len(saved)}", *(
            f"{native}  480 KB  idle  Gemini" for native in saved)])

    async def submit(self, method, args, *, guard=None):
        assert method == "session/prompt"
        if guard:
            guard()
        sid = args["sessionId"]
        self.rows[sid] = {"sessionId": sid, "title": "Gemini regression", "cwd": self.directories[sid]}
        outcome = asyncio.get_running_loop().create_future()
        self.prompts.append((args, outcome))
        return outcome

    async def notify(self, method, args):
        self.calls.append((method, args))
        assert method == "session/cancel"
        for request, response in self.prompts:
            if request["sessionId"] == args["sessionId"] and not response.done():
                response.set_result({"stopReason": "cancelled"})

    async def close(self):
        self.running = False
        for _, response in self.prompts:
            if not response.done():
                response.set_exception(AcpError("offline", "Disconnected native process", unknown=True))


@pytest_asyncio.fixture
async def wire(tmp_path, monkeypatch):
    monkeypatch.setenv("CC_REMOTE_ANTIGRAVITY", "1")
    monkeypatch.setattr(chrome_browser, "installed_state", lambda: None)
    monkeypatch.setattr(desktop_computer, "installed_helper", lambda: None)
    machine, transport = _mk_machine()
    machine.cfg.cc_cwd = str(tmp_path)
    trust_workspaces(machine, tmp_path)
    runtime = machine._antigravity = AntigravityRuntime(machine, launch_factory=lambda: True)
    client = ScriptedAcp(runtime, tmp_path)
    runtime.client = client
    yield machine, transport, runtime, client
    tasks = [task for ctx in machine.sessions.values()
             for task in (ctx.turn_task, ctx.queued_query_drain_task) if task and not task.done()]
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    await runtime.close()


def trust_workspaces(machine, *paths):
    machine.cfg.antigravity_trusted_workspaces = json.dumps([str(path.resolve()) for path in paths])


@pytest_asyncio.fixture
async def managed_gemini(wire):
    worker, _, _, native = wire
    wrapper, transport = _mk_machine()
    worker.cfg.antigravity_owner_state_dir = wrapper.cfg.state_dir
    worker.transport = ServiceTransport()
    service = GeminiService(worker, worker.transport)
    with TemporaryDirectory(prefix="ccr-managed-gemini-", dir="/tmp") as directory:
        path = Path(directory) / "service.sock"
        listener = await asyncio.start_unix_server(service.connection, str(path))
        path.chmod(0o600)
        wrapper._gemini_controller = GeminiController(path, wrapper)
        try:
            yield wrapper, transport, worker, service, native
        finally:
            await wrapper._gemini_controller.close()
            await wrapper._command_scheduler.close()
            listener.close()
            await listener.wait_closed()
            await service.close()


async def new_session(machine, **fields):
    focus, _ = await machine._handle(NewSession(engine="antigravity", **fields))
    return machine.sessions[focus.session_id]


@pytest.mark.asyncio
async def test_idle_observation_protects_acp_activity_and_unsettled_messages(wire):
    machine, _, runtime, client = wire
    ctx = await new_session(machine)
    observer = machine._antigravity_idle
    assert (await observer.sample(machine))["blocked"] == {"viewed": 1}
    ctx.idle_clock.viewed_until = 0
    machine.focused_sid = None
    client.calls.clear()
    assert (await observer.sample(machine))["observing"] == {"interactive": 1}
    observer.observe_command(machine, protocol.SetAntigravityOption(
        sid=ctx.key, category="model", value="flash"))
    assert ctx.idle_clock.since is None
    async with runtime.auth_lock:
        assert (await observer.sample(machine))["blocked"] == {"authentication": 1}
        assert not machine._session_can_evict(ctx.key, ctx)
    for attr, value, reason in (
            ("handoff", object(), "handoff"), ("subagent_steps", {42: ("", None, 1)}, "subagent")):
        old = getattr(ctx.sdk, attr)
        setattr(ctx.sdk, attr, value)
        assert (await observer.sample(machine))["blocked"] == {reason: 1}
        assert not machine._session_can_evict(ctx.key, ctx)
        setattr(ctx.sdk, attr, old)
    ctx.sdk.tools.computer_server_name = "test"
    assert (await observer.sample(machine))["blocked"] == {"computer": 1}
    ctx.sdk.tools.computer_server_name = None
    inbox = machine._session_messages = SessionMessages(machine)
    source = reference("antigravity", ctx.key)
    row, _ = inbox.store.claim(source, "send", reference("claude", "other"), "message", queue=True)
    assert (await observer.sample(machine))["blocked"] == {"message": 1}
    assert inbox.store.get(source, "send") == row
    assert not client.calls and ctx.sdk.connected


@pytest.mark.asyncio
async def test_unrestored_controls_exclude_idle_observation_but_not_capacity_eviction(wire):
    machine, _, runtime, client = wire
    machine.cfg.max_concurrent_sessions = 1
    sid = add_saved_conversation(client, _DELETE_NATIVE_ID)
    client.controls[_DELETE_NATIVE_ID] = client.controls["neon"].copy()
    runtime.control_store.save(sid, {"model": "retired"})
    ctx = await runtime.context(sid)
    assert (await machine._antigravity_idle.sample(machine))["blocked"] == {"controls": 1}
    assert await machine._ensure_session_capacity()
    assert sid not in machine.sessions and not ctx.sdk.connected
    assert runtime.control_store.get(sid)["model"] == "retired"
    restored = await runtime.context(sid)
    assert restored.sdk.unrestored_controls["model"] == "retired"
    result = await machine._handle(Query(sid=sid, msg_id="test", prompt="Continue"))
    assert result.code == "gemini_controls_restore" and not client.prompts


@pytest.mark.asyncio
async def test_independent_worker_only_samples_with_current_view_leases(managed_gemini):
    wrapper, _, worker, service, client = managed_gemini
    controller = wrapper._gemini_controller
    assert (await controller.sample_idle())["unavailable"] == "no_sampler"
    assert controller.writer is None and service.transport.writer is None
    trust_workspaces(wrapper, Path(client.cwd))
    await controller.list_sessions()
    ctx = await new_session(worker)
    ctx.idle_clock.viewed_until = 0
    client.calls.clear()
    assert (await controller.sample_idle())["blocked"] == {"unknown_view": 1}
    await wrapper._dispatch_incoming_command(protocol.Ping(n=1, sid=ctx.key))
    await wrapper._dispatch_incoming_command(protocol.Ping(n=2, sid=protocol.EMPTY_VIEW_SID))
    sample = await controller.sample_idle()
    assert sample["blocked"] == {"viewed": 1} and ctx.key not in str(sample)
    assert sample["history"]["native_bytes"] == 0
    assert sample["history"]["native_projections"] == 0
    assert 0 < ctx.idle_clock.viewed_until - time.monotonic() <= idle_observation._VIEW_SECONDS
    ctx.idle_clock.viewed_until = controller.views[ctx.key] = 0
    assert (await controller.sample_idle())["observing"] == {"interactive": 1}
    worker._session_presentation.mark_completion("antigravity", ctx.key, "turn")
    assert (await controller.sample_idle())["blocked"] == {"unread": 1}
    assert worker._session_presentation.completion_unread("antigravity", ctx.key)
    controller.reset_views()
    assert (await controller.sample_idle())["blocked"] == {"unknown_view": 1}
    await wrapper._dispatch_incoming_command(protocol.Ping(n=3))
    await wrapper._dispatch_incoming_command(protocol.Ping(n=4, sid="other-session"))
    assert (await controller.sample_idle())["blocked"] == {"unknown_view": 1}
    assert not client.calls and ctx.sdk.connected


@pytest.mark.asyncio
@pytest.mark.parametrize("miss", ["locked", "timeout", "unknown"])
async def test_worker_remembers_view_between_samples_even_after_lease_expiry(managed_gemini, monkeypatch, miss):
    wrapper, _, worker, _, client = managed_gemini
    controller = wrapper._gemini_controller
    trust_workspaces(wrapper, Path(client.cwd))
    await controller.list_sessions()
    ctx, sibling = await new_session(worker), await new_session(worker)
    now = time.monotonic() + 100
    monkeypatch.setattr(idle_observation, "monotonic", lambda: now)
    monkeypatch.setattr(antigravity_service, "monotonic", lambda: now)
    await wrapper._dispatch_incoming_command(protocol.Ping(n=1, sid=protocol.EMPTY_VIEW_SID))
    assert (await controller.sample_idle())["observing"] == {"interactive": 2}
    ctx.idle_clock.since = sibling.idle_clock.since = now - 3480
    now += 25
    await wrapper._dispatch_incoming_command(protocol.Ping(n=2, sid=None if miss == "unknown" else ctx.key))
    await wrapper._dispatch_incoming_command(protocol.Ping(n=3, sid=protocol.EMPTY_VIEW_SID))
    now += 35
    if miss == "timeout":
        async def timeout(*args, **kwargs):
            raise AcpError("timeout", "no reply", unknown=True)

        with monkeypatch.context() as patch:
            patch.setattr(controller, "request", timeout)
            with pytest.raises(AcpError):
                await controller.sample_idle()
    else:
        async with controller.lock:
            assert (await controller.sample_idle())["unavailable"] == "no_sampler"
    now += 60
    sample = await controller.sample_idle()
    assert ctx.idle_clock.since == now
    # A busy writer skipped sending the snapshot. Only the viewed session
    # lost continuity. An unknown viewer or RPC outcome invalidates all clocks.
    assert sample["candidates"]["balanced"] == ({"interactive": 1} if miss == "locked" else {})
    assert ctx.key not in controller.views
    now += 60
    await controller.sample_idle()
    assert ctx.idle_clock.since == now - 60


@pytest.mark.asyncio
async def test_worker_view_uses_remaining_time_across_clock_origins(managed_gemini, monkeypatch):
    wrapper, _, worker, service, client = managed_gemini
    trust_workspaces(wrapper, Path(client.cwd))
    controller = wrapper._gemini_controller
    await controller.list_sessions()
    ctx = await new_session(worker)
    ctx.idle_clock.viewed_until = 0
    now = 1000
    worker_time = 500
    monkeypatch.setattr(antigravity_service, "monotonic", lambda: now)
    monkeypatch.setattr(idle_observation, "monotonic", lambda: worker_time)
    sample = service.sample_idle

    async def sample_on_worker(writer, request):
        with monkeypatch.context() as patch:
            patch.setattr(antigravity_service, "monotonic", lambda: worker_time)
            return await sample(writer, request)

    monkeypatch.setattr(service, "sample_idle", sample_on_worker)
    await wrapper._dispatch_incoming_command(protocol.Ping(n=1, sid=ctx.key))
    now += 70
    assert (await controller.sample_idle())["blocked"] == {"viewed": 1}
    assert ctx.idle_clock.viewed_until == worker_time + 20
    now += 10
    worker_time += 10
    await controller.sample_idle()
    assert ctx.idle_clock.viewed_until == worker_time + 10


@pytest.mark.asyncio
async def test_worker_sample_cannot_ack_a_new_view_while_reply_is_in_flight(managed_gemini, monkeypatch):
    wrapper, _, worker, _, client = managed_gemini
    trust_workspaces(wrapper, Path(client.cwd))
    controller = wrapper._gemini_controller
    await controller.list_sessions()
    ctx = await new_session(worker)
    ctx.idle_clock.viewed_until = 0
    await wrapper._dispatch_incoming_command(protocol.Ping(n=1, sid=protocol.EMPTY_VIEW_SID))
    await controller.sample_idle()
    ctx.idle_clock.since -= 3601
    request = controller.request

    async def view_before_reply(*args, **kwargs):
        reply = await request(*args, **kwargs)
        assert reply["candidates"]["balanced"] == {"interactive": 1}
        await wrapper._dispatch_incoming_command(protocol.Ping(n=2, sid=ctx.key))
        return reply

    with monkeypatch.context() as patch:
        patch.setattr(controller, "request", view_before_reply)
        assert (await controller.sample_idle())["unavailable"] == "view_changed"
    assert (await controller.sample_idle())["blocked"] == {"viewed": 1}
    assert ctx.idle_clock.since is None


@pytest.mark.asyncio
async def test_worker_sample_timeout_does_not_abort_other_requests(managed_gemini, monkeypatch):
    wrapper, _, worker, service, _ = managed_gemini
    controller = wrapper._gemini_controller
    await controller.list_sessions()
    writer = controller.writer
    hold = asyncio.Event()
    started = asyncio.Event()

    async def stalled(machine):
        started.set()
        await hold.wait()
        return {}

    monkeypatch.setattr(worker._antigravity_idle, "sample", stalled)
    try:
        with pytest.raises(AcpError):
            await controller.request({"op": "idle_sample", "epoch": "test", "views": {}},
                                     timeout=0.1, passive=True)
        assert started.is_set()
        assert await controller.list_sessions() == []
        assert controller.writer is writer and not writer.is_closing()
    finally:
        hold.set()


_DELETE_NATIVE_ID = "a5aa1b8f-cb3a-49bb-9dc7-fcf7430ed8a0"
_KEEP_NATIVE_ID = "2f4519c6-7afd-4059-b4c8-1589a23bb45d"


def add_saved_conversation(client, native_id):
    client.rows[native_id] = {"sessionId": native_id, "cwd": client.cwd, "title": "Gemini fixture"}
    return f"agy@{native_id}"


def write_native_history(client, native_id, *rows):
    home = Path(client.launch.environment["HOME"])
    log = home / ".gemini/antigravity-cli/brain" / native_id / ".system_generated/logs/transcript.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    if not rows:
        rows = (
            {"type": "USER_INPUT", "content": "saved question"},
            {"type": "PLANNER_RESPONSE", "content": "saved answer"},
        )
    log.write_text("".join(json.dumps(row) + "\n" for row in rows))
    return log


def delete_command(sid=f"agy@{_DELETE_NATIVE_ID}", **fields):
    return DeleteSession(session_id=sid, engine="antigravity", client_id="browser",
                         cmd_id="delete-one", **fields)


def fork_command(sid=f"agy@{_DELETE_NATIVE_ID}", request="fork"):
    return protocol.ForkSession(session_id=sid, request_id=request, cmd_id="copy", client_id="browser")


def test_whole_fork_is_exclusive_to_gemini():
    cmd = fork_command()
    assert "last_turn_id" not in json.loads(serialize(cmd))
    assert deserialize(serialize(cmd)) == cmd
    for parent in ("claude", "dsh@root", "codex@root"):
        with pytest.raises(ValueError):
            fork_command(parent)
    with pytest.raises(ValueError):
        protocol.ForkSession(session_id="agy@parent", request_id="f", last_turn_id="step-1")


def test_gemini_fork_points_follow_only_the_final_native_reply():
    transcript = antigravity_stream.AntigravityTranscript("native")
    sid = "agy@native"

    def response(step, value):
        transcript.load_update({"sessionUpdate": "agent_message_chunk", "messageId": step,
                                "content": {"type": "text", "text": value}})

    def begin():
        transcript.load_update({"sessionUpdate": "user_message_chunk", "content": {"text": "same"}})
        return transcript.turn_id

    first = begin()
    response("step-1", "prelude")
    transcript.load_update({"sessionUpdate": "tool_call", "toolCallId": "read", "status": "completed"})
    response("step-3", "\n\nans")
    response("step-3", "wer")
    second = begin()
    response("step-5", "answer")
    transcript.complete(replay=True)
    for turn, mid in ((first, "step-3"), (second, "step-5")):
        token = transcript.fork_point(sid, turn)
        assert token and transcript.fork_message(sid, token) == mid
        assert transcript.fork_message("agy@backup@native", token) is None
        assert transcript.fork_message("agy@another", token) is None
    for mid, subtype in (("step-7", "interrupted"), ("step-9", "steered"), ("step-11", "error"),
                         (None, "success"), ("step-1x", "success")):
        turn = begin()
        response(mid, "answer")
        transcript.complete(subtype, replay=True)
        assert transcript.fork_point(sid, turn) is None
    turn = begin()
    response("step-13", "tool preamble")
    transcript.load_update({"sessionUpdate": "tool_call", "toolCallId": "pending"})
    transcript.complete(replay=True)
    assert transcript.fork_point(sid, turn) is None


def test_gemini_fork_references_keep_the_full_reply_and_reject_duplicate_steps():
    sid = "agy@native"

    def replay(*answers):
        transcript = antigravity_stream.AntigravityTranscript("native")
        for answer in answers:
            transcript.load_update({"sessionUpdate": "user_message_chunk", "content": {"text": "same"}})
            for part in (answer[:3100], answer[3100:]):
                transcript.load_update({"sessionUpdate": "agent_message_chunk", "messageId": "step-3",
                                        "content": {"type": "text", "text": part}})
        transcript.complete(replay=True)
        return transcript, transcript.fork_point(sid, next(iter(transcript.groups)))

    full = "A" * 5000
    clipped = "A" * 2048 + "\n<truncated 904 bytes>\n" + "A" * 2048
    transcript, live = replay(full)
    _, cold = replay(clipped)
    assert live and cold and live != cold
    assert transcript.fork_message(sid, live) == transcript.fork_message(sid, cold) == "step-3"
    assert transcript.fork_message("agy@backup@native", cold) is None
    changed, _ = replay(full[:2200] + "B" + full[2201:])
    assert changed.fork_message(sid, live) is None
    duplicate, _ = replay(full, "another")
    assert duplicate.fork_message(sid, cold) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("saved,reply,allowed", [
    ("saved answer", "saved answer", True),
    ("saved answer", "changed", False),
    ("saved answer", None, False),
    pytest.param("中" * 682 + "\n<truncated 9 bytes>\n" + "文" * 682,
                 "中" * 682 + "长回复" + "文" * 682, True, id="utf8-split"),
    pytest.param("中" * 682 + "\n<truncated 8 bytes>\n" + "文" * 682,
                 "中" * 682 + "长回复" + "文" * 682, False, id="wrong-byte-count"),
    pytest.param(" " + "a" * 2047 + "\n<truncated 1 bytes>\n" + "b" * 2047 + " ",
                 " " + "a" * 2047 + "X" + "b" * 2047 + " ", True, id="trim-after-cut"),
    pytest.param("a" * 2048 + "\n<truncated 1 bytes>\n" + "b" * 2048,
                 "a" * 2048 + "X" + "b" * 2047 + "c", False, id="changed-suffix"),
    pytest.param("a" * 2048 + "\n<truncated 0 bytes>\n" + "b" * 2048,
                 "a" * 2048 + "b" * 2048, False, id="no-clipping-at-limit"),
])
async def test_gemini_turn_fork_verifies_cold_projection_against_acp_before_mutation(wire, saved, reply, allowed):
    machine, _, runtime, client = wire
    client.capabilities["sessionCapabilities"].update(fork={}, resume={})
    sid = add_saved_conversation(client, _DELETE_NATIVE_ID)
    client.controls[_DELETE_NATIVE_ID] = dict(client.controls["neon"])
    write_native_history(client, _DELETE_NATIVE_ID,
                         {"type": "USER_INPUT", "content": "saved question"},
                         {"type": "PLANNER_RESPONSE", "step_index": 3, "source": "MODEL",
                          "status": "DONE", "content": saved})
    await machine._handle(protocol.SwitchSession(session_id=sid, client_id="browser"))
    handle = machine.sessions[sid].sdk
    get = protocol.GetHistory(session_id=sid, detail="summary")
    assert not (await runtime.list_sessions())[0].antigravity_can_fork_turn
    assert not (await machine._handle(get)).turns[0].forkPointId
    client.version = "1.6.7"
    assert (await runtime.list_sessions())[0].antigravity_can_fork_turn
    point = (await machine._handle(get)).turns[0].forkPointId
    assert point and point.startswith("agy-point-")
    cmd = protocol.ForkSession(session_id=sid, request_id="copy-step", last_turn_id=point, client_id="browser")
    assert deserialize(serialize(cmd)) == cmd
    original = client.update

    async def update(native, kind, **kwargs):
        if kind == "agent_message_chunk" and reply:
            kwargs.update(messageId="step-3", content={"type": "text", "text": reply})
        await original(native, kind, **kwargs)

    client.update = update
    result = await machine._handle(cmd)
    assert handle.history_params and not handle.tools.listeners
    assert [args["mcpServers"] for method, args in client.calls if method == "session/load"
            and args["sessionId"] == _DELETE_NATIVE_ID] == [[]]
    if allowed:
        assert result.type == "session_forked" and result.last_turn_id == point
        assert (await machine._handle(cmd)).session_id == result.session_id
        assert [args["_meta"] for method, args in client.calls if method == "session/fork"] == [
            {"jetbrains": {"air": {"fork": {"version": 1, "messageId": "step-3"}}}}]
    else:
        assert result.code == "gemini_fork_point"
        assert not any(method == "session/fork" for method, _ in client.calls)
    client.version = "1.5.25"
    rejected = await machine._handle(cmd.model_copy(update={"request_id": "legacy"}))
    assert rejected.code == "gemini_unsupported"


@pytest.mark.asyncio
async def test_whole_fork_follows_attached_wrapper_opt_out_for_every_profile(wire, tmp_path, monkeypatch):
    worker, _, _, _ = wire
    _gateway_registry(worker, tmp_path, monkeypatch)
    runtime = _profile_runtime(worker)
    service = GeminiService(worker, ServiceTransport())
    try:
        for account in runtime.accounts.values():
            client = account.client = ScriptedAcp(account, tmp_path)
            client.capabilities["sessionCapabilities"]["fork"] = {}
            add_saved_conversation(client, _DELETE_NATIVE_ID)
        # The long-lived service process stays enabled while a new Wrapper
        # supplies its own environment at attach time.
        for enabled in (True, False, True):
            service.environment = {"CC_REMOTE_ANTIGRAVITY": "1" if enabled else "0"}
            sessions = await runtime.list_sessions()
            assert {s.antigravity_profile_id: s.antigravity_can_fork for s in sessions} == {
                "default": True if enabled else None, "backup": True if enabled else None,
            }
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_whole_fork_keeps_account_and_replays_database_only_child(wire, tmp_path, monkeypatch):
    machine, _, _, _ = wire
    _gateway_registry(machine, tmp_path, monkeypatch)
    runtime = _profile_runtime(machine)
    backup = runtime.account(requested="backup")
    try:
        default = runtime.client = ScriptedAcp(runtime, tmp_path)
        client = backup.client = ScriptedAcp(backup, tmp_path)
        client.launch = backup.launch()
        client.capabilities["sessionCapabilities"].update(fork={}, resume={})
        for peer in (default, client):
            add_saved_conversation(peer, _DELETE_NATIVE_ID)
        add_saved_conversation(default, _KEEP_NATIVE_ID)
        original = "agy@backup@" + _DELETE_NATIVE_ID
        copied = "agy@backup@" + _KEEP_NATIVE_ID
        listing = await runtime.list_sessions()
        assert [row.session_id for row in listing if row.antigravity_can_fork] == [original]
        default.calls.clear()
        cmd = fork_command(original)
        result = await machine._handle(cmd)
        assert (result.type, result.target, result.session_id) == ("session_forked", "same_cwd", copied)
        assert (result.parent_session_id, result.request_id, result.to) == (original, "fork", "browser")
        assert result.cwd == str(tmp_path) and result.last_turn_id is None
        assert not default.calls
        assert [(method, args["sessionId"]) for method, args in client.calls if method in {
            "session/fork", "session/load", "session/resume"}] == [
                ("session/fork", _DELETE_NATIVE_ID), ("session/load", _KEEP_NATIVE_ID)]
        assert all(not args.get("mcpServers") for _, args in client.calls)
        assert (await machine._handle(cmd)).session_id == copied
        ctx = machine.sessions.pop(copied)
        await ctx.sdk.disconnect()
        assert backup.metadata.get(copied).fork_parent == original
        await machine._handle(SwitchSession(session_id=copied))
        history = await machine._handle(GetHistory(session_id=copied, detail="summary"))
        assert history.turns[0].prompt == "saved question"
        await machine._handle(delete_command(copied))
        assert not backup.metadata.get(copied).fork_parent
        assert (await machine._handle(cmd)).code == "gemini_session"
        assert sum(method == "session/fork" for method, _ in client.calls) == 1
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_whole_fork_retry_after_wrong_child_directory_never_copies_twice(wire):
    machine, _, _, client = wire
    add_saved_conversation(client, _DELETE_NATIVE_ID)
    client.capabilities["sessionCapabilities"].update(fork={})
    call = client.call

    async def different_cwd(method, args, **kwargs):
        result = await call(method, args, **kwargs)
        if method == "session/fork":
            client.rows[_KEEP_NATIVE_ID]["cwd"] = str(Path(client.cwd) / "elsewhere")
        return result

    client.call = different_cwd
    result = await machine._handle(fork_command())
    assert result.code == "gemini_fork_open" and result.request_id == "fork"
    assert not any(method == "session/load" for method, _ in client.calls)
    client.rows[_KEEP_NATIVE_ID]["cwd"] = client.cwd
    assert (await machine._handle(fork_command())).session_id == f"agy@{_KEEP_NATIVE_ID}"
    assert sum(method == "session/fork" for method, _ in client.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["unsupported", "hidden", "busy", "untrusted", "unknown", "same_id"])
async def test_whole_fork_never_repeats_uncertain_writes_or_closes_parent(wire, reason):
    machine, _, runtime, client = wire
    sid = add_saved_conversation(client, _DELETE_NATIVE_ID)
    if reason != "unsupported":
        client.capabilities["sessionCapabilities"]["fork"] = {}
    if reason == "hidden":
        runtime.metadata.set_hidden(sid, True)
    if reason == "busy":
        ctx = runtime.add_context(antigravity_runtime.AntigravityHandle(client, _DELETE_NATIVE_ID), client.cwd)
        ctx.state = "running"
    if reason == "untrusted":
        machine.cfg.antigravity_trusted_workspaces = "[]"
    original = client.call

    async def call(method, args, **kwargs):
        if method == "session/fork":
            client.calls.append((method, args))
            if reason == "unknown":
                raise AcpError("timeout", "lost reply", unknown=True)
            return {"sessionId": _DELETE_NATIVE_ID}
        return await original(method, args, **kwargs)

    client.call = call
    for _ in range(2):
        reply = await machine._handle(fork_command())
        assert reply.type == "error" and reply.request_id == "fork"
        if reason in ("same_id", "unknown"):
            assert reply.code == "gemini_outcome_unknown"
    assert [kind for kind, _ in client.calls if kind != "session/list"] == (
        ["session/fork"] if reason in ("unknown", "same_id") else [])


@pytest.mark.asyncio
async def test_delete_gemini_releases_only_target_and_filters_stale_acp_list(wire, monkeypatch):
    machine, transport, runtime, client = wire
    sid = add_saved_conversation(client, _DELETE_NATIVE_ID)
    other_sid = add_saved_conversation(client, _KEEP_NATIVE_ID)
    write_native_history(client, _DELETE_NATIVE_ID)
    await machine._handle(GetHistory(session_id=sid))
    assert sid in runtime.cached_history
    ctx = runtime.add_context(antigravity_runtime.AntigravityHandle(client, _DELETE_NATIVE_ID), client.cwd)
    other = runtime.add_context(antigravity_runtime.AntigravityHandle(client, _KEEP_NATIVE_ID), client.cwd)
    other.state = "running"
    machine.focused_sid = sid
    runtime.metadata.set_title(sid, "One marked for deletion")
    runtime.metadata.set_pinned(sid, True)
    runtime.control_store.save(sid, {"model": "flash"})

    clean_started = asyncio.Event()
    release_clean = asyncio.Event()
    native = client._conversation_command

    async def blocked_clean(*args):
        if args[0] == "clean":
            clean_started.set()
            await release_clean.wait()
        return await native(*args)

    monkeypatch.setattr(client, "_conversation_command", blocked_clean)
    deleting = asyncio.create_task(machine._handle(delete_command()))
    await asyncio.wait_for(clean_started.wait(), 1)
    try:
        queued = asyncio.create_task(machine._handle_query(Query(
            sid=sid, prompt="Queue concurrently", delivery="queue", msg_id="queued",
            client_id="browser", cmd_id="queue-one")))
        await asyncio.sleep(0)
        assert not queued.done()
    finally:
        release_clean.set()

    result = await asyncio.wait_for(deleting, 1)
    queue_result = await asyncio.wait_for(queued, 1)
    assert queue_result.type == "error" and not ctx.queued_queries
    assert client.calls.index(("session/close", {"sessionId": _DELETE_NATIVE_ID})) < client.calls.index(
        ("conversations", ("clean", "--yes", _DELETE_NATIVE_ID)))
    assert [frame for frame in client.calls if frame[0] == "session/close"] == [
        ("session/close", {"sessionId": _DELETE_NATIVE_ID})]
    assert client.cleaned == {_DELETE_NATIVE_ID}
    assert _DELETE_NATIVE_ID in client.rows  # The old ACP cache deliberately still has it.
    assert sid not in machine.sessions and sid not in runtime.cached_history
    assert other.sdk.connected and machine.sessions[other_sid].state == "running"
    assert machine.focused_sid is None
    assert runtime.metadata.get(sid).title is None
    assert runtime.control_store.get(sid) == {}
    assert result.request_id == "delete-one" and result.to == "browser"
    assert [entry.session_id for entry in result.sessions] == [other_sid]
    assert any(frame.type == "session_list_invalidated" and frame.engine == "antigravity"
               for frame in transport.sent)
    reopened = await machine._handle(SwitchSession(session_id=sid, engine="antigravity"))
    assert reopened.type == "error" and not any(method == "session/load" for method, _ in client.calls)


@pytest.mark.asyncio
async def test_managed_whole_fork_deduplicates_and_does_not_replay_deleted_child(managed_gemini):
    wrapper, transport, worker, _, client = managed_gemini
    trust_workspaces(wrapper, Path(client.cwd))
    client.capabilities["sessionCapabilities"]["fork"] = {}
    sid = add_saved_conversation(client, _DELETE_NATIVE_ID)
    child = "agy@" + _KEEP_NATIVE_ID
    cmd = fork_command(sid)
    await wrapper._process_command(cmd)
    assert child in worker.sessions and child not in wrapper.sessions
    await wrapper._process_command(cmd)
    assert [m.session_id for m in transport.sent if m.type == "session_forked"] == [child, child]
    await wrapper._process_command(delete_command(child))
    assert child not in worker.sessions
    transport.sent.clear()
    await wrapper._process_command(cmd)
    assert not any(m.type == "session_forked" for m in transport.sent)
    assert any(m.type == "command_ack" and m.cmd_id == "copy" for m in transport.sent)
    assert sum(m == "session/fork" for m, _ in client.calls) == 1
    assert wrapper._gemini_controller.turn_fork_supported
    wrapper._gemini_controller.turn_fork_supported = False
    await wrapper._process_command(protocol.ForkSession(session_id=sid, request_id="point", cmd_id="point",
                                                       client_id="browser", last_turn_id="agy-point-" + "f" * 32))
    assert any(m.type == "error" and m.code == "gemini_fork_upgrade" and m.request_id == "point"
               for m in transport.sent)
    wrapper._gemini_controller.fork_supported = False
    await wrapper._process_command(fork_command(sid, "new").model_copy(update={"cmd_id": "new"}))
    assert any(m.type == "error" and m.code == "gemini_fork_upgrade" and m.request_id == "new"
               for m in transport.sent)


@pytest.mark.asyncio
async def test_managed_gemini_can_delete_cold_session(managed_gemini):
    wrapper, transport, worker, _, client = managed_gemini
    sid = add_saved_conversation(client, _DELETE_NATIVE_ID)
    other = add_saved_conversation(client, _KEEP_NATIVE_ID)
    await wrapper._process_command(delete_command(sid))
    assert sid not in worker.sessions and client.cleaned == {_DELETE_NATIVE_ID}
    assert not any(method == "session/close" for method, _ in client.calls)
    rows = next(frame for frame in transport.sent
                if frame.type == "session_list" and frame.request_id == "delete-one")
    assert [session.session_id for session in rows.sessions] == [other]
    assert any(frame.type == "command_ack" and frame.cmd_id == "delete-one"
               for frame in transport.sent)


@pytest.mark.parametrize("busy", ["foreground", "background", "deferred"])
@pytest.mark.asyncio
async def test_delete_gemini_rejects_in_use_session(wire, busy):
    machine, _, runtime, client = wire
    sid = add_saved_conversation(client, _DELETE_NATIVE_ID)
    ctx = runtime.add_context(antigravity_runtime.AntigravityHandle(client, _DELETE_NATIVE_ID), client.cwd)
    if busy == "foreground":
        ctx.state = "running"
    elif busy == "background":
        ctx.sdk.subagents["subagent"] = BackgroundProcessItem(
            item_id="subagent", kind="agent", title="Still running", status="running")
    else:
        ctx.queued_query_starting_msg_id = "next"
    result = await machine._handle(delete_command(sid))
    assert result.code == protocol.ERR_BUSY and result.request_id == "delete-one"
    assert client.cleaned == set() and ctx.sdk.connected
    assert not any(method == "session/close" for method, _ in client.calls)


@pytest.mark.parametrize("failure", ["close", "cli_skip", "unconfirmed", "incomplete_list"])
@pytest.mark.asyncio
async def test_delete_gemini_preserves_session_when_deletion_is_unconfirmed(wire, monkeypatch, failure):
    machine, _, runtime, client = wire
    sid = add_saved_conversation(client, _DELETE_NATIVE_ID)
    ctx = runtime.add_context(antigravity_runtime.AntigravityHandle(client, _DELETE_NATIVE_ID), client.cwd)

    if failure == "close":
        call = client.call

        async def fail_close(method, args, *, timeout=30):
            if method == "session/close":
                raise AcpError("rpc", "Close did not complete")
            return await call(method, args, timeout=timeout)

        monkeypatch.setattr(client, "call", fail_close)
    else:
        native = client._conversation_command

        async def change_result(*args):
            if failure == "cli_skip" and args[0] == "clean":
                return 0, "Skipped conversation in use"
            if failure == "unconfirmed" and args[0] == "list":
                return 1, ""
            if failure == "incomplete_list" and args[0] == "list":
                return 0, "Saved conversations: 1"
            return await native(*args)

        monkeypatch.setattr(client, "_conversation_command", change_result)

    result = await machine._handle(delete_command(sid))
    assert result.type == "error" and result.request_id == "delete-one"
    assert sid in machine.sessions and sid not in runtime.deleted_sessions
    if failure == "close":
        assert ctx.sdk.connected and not any(method == "conversations" for method, _ in client.calls)


@pytest.mark.asyncio
async def test_delete_gemini_rejects_short_id_or_unsupported_cli(wire):
    machine, _, _, client = wire
    sid = add_saved_conversation(client, _DELETE_NATIVE_ID)
    result = await machine._handle(delete_command("agy@partial"))
    assert result.code == "gemini_identity"
    client.version = "1.5.18"
    result = await machine._handle(delete_command(sid))
    assert result.code == "gemini_version"
    client.version = "1.5.25"
    client.args = ("--gemini_dir=/other/location",)
    result = await machine._handle(delete_command(sid))
    assert result.code == "gemini_scope"
    assert not any(method == "conversations" for method, _ in client.calls)


async def prompted(client, count):
    async with asyncio.timeout(1):
        while len(client.prompts) < count:
            await asyncio.sleep(0.001)


@pytest.mark.asyncio
async def test_managed_gemini_media_is_registered_and_streamed_by_wrapper(tmp_path, publication, managed_gemini):
    wrapper, transport, worker, _, _ = managed_gemini
    cwd = tmp_path / "gemini-workspace"
    cwd.mkdir()
    trust_workspaces(wrapper, cwd)
    focus = await wrapper._handle(NewSession(engine="antigravity", cwd=str(cwd)))
    clip = video_file(tmp_path, size=4096)

    async with test_viewer.live_viewer(tmp_path, publication, mode="bridge", media_previews=wrapper.media_previews) as (
            client, _app, config, _site):
        owner = owner_for(client, config)
        preview = await wrapper._handle(GetFilePreview(sid=focus.session_id, path=str(clip),
                                                        request_id="gemini-video", client_id="browser", owner_id=owner))
        assert preview.format == "video" and preview.media_id and not preview.error
        assert any(frame == preview for frame in transport.sent)
        assert wrapper.media_previews.get(preview.media_id, owner).sid == focus.session_id
        url = f"/api/media/device/{preview.media_id}"
        async with httpx.AsyncClient(base_url=config.public_origin, cookies=client.cookies) as http:
            response = await http.get(url, headers={"Range": "bytes=0-15"})
            assert response.status_code == 206
            assert response.content == clip.read_bytes()[:16]
            worker._preview_capability_store.revoke("antigravity", "code", focus.session_id, str(clip.resolve()))
            assert (await http.get(url, headers={"Range": "bytes=0-15"})).status_code == 404

            source = cwd / "original.txt"
            source.write_bytes(b"x" * (FILE_PREVIEW_MAX_BYTES + 16))
            original = await wrapper._handle(GetFilePreview(sid=focus.session_id, path=source.name,
                                                              request_id="gemini-original", client_id="browser", owner_id=owner))
            assert original.truncated and original.media_id and not original.error
            raw = await http.get(f"/api/media/device/{original.media_id}", headers={"Range": "bytes=-16"})
            assert raw.status_code == 206 and raw.content == b"x" * 16
            assert raw.headers["content-type"] == "application/octet-stream"


@pytest.mark.asyncio
async def test_managed_gemini_imports_cold_receipts_and_keeps_newer_service_completions(managed_gemini, monkeypatch):
    wrapper, _, worker, service, native = managed_gemini
    old, newer = "agy@old", "agy@newer"
    for sid in (old, newer):
        native.rows[sid[4:]] = {"sessionId": sid[4:], "cwd": native.cwd, "title": sid}
    now = [100.0]
    monkeypatch.setattr(session_presentation, "time", SimpleNamespace(time=lambda: now[0]))
    previous = wrapper._session_presentation
    for sid in (old, newer):
        previous.mark_completion("antigravity", sid, "wrapper-first")
        previous.acknowledge_completion("antigravity", sid, "wrapper-first")
        previous.mark_completion("antigravity", sid, "wrapper-unread")
    previous.mark_completion("codex", "codex-receipt", "unrelated")
    now[0] = 200.0
    active = worker._session_presentation
    active.mark_completion("antigravity", newer, "service-receipt")

    listing = await wrapper._handle(ListSessions(engine="antigravity"))
    receipts = {row.session_id: (row.completion_id, row.completion_unread, row.completion_revision)
                for row in listing.sessions}
    assert receipts == {old: ("wrapper-unread", True, 3), newer: ("service-receipt", True, 4)}
    assert not active.entries_for_engine("codex")
    await wrapper._handle(AcknowledgeCompletion(sid=old, completion_id="wrapper-unread"))
    assert not active.get("antigravity", old).completion_unread
    assert active.get("antigravity", old).completion_revision == 4

    await wrapper._gemini_controller.close()
    async with asyncio.timeout(2):
        while service.transport.writer is not None:
            await asyncio.sleep(.001)
    now[0] = 300.0
    previous.mark_completion("antigravity", old, "stale-owner")
    await wrapper._gemini_controller.list_sessions()
    restored = SessionPresentationStore(worker.cfg.state_dir).get("antigravity", old)
    assert (restored.completion_id, restored.completion_unread, restored.completion_revision) == ("wrapper-unread", False, 4)


@pytest.mark.asyncio
async def test_acp_launch_uses_a_private_control_directory_and_managed_hooks(monkeypatch, tmp_path):
    captured = {}

    async def launch(*args, cwd, env, **_streams):
        captured["cwd"] = Path(cwd)
        captured["hooks"] = Path(args[args.index("--add-dir") + 1])
        assert env["PWD"] == cwd and not captured["cwd"].samefile(tmp_path)
        assert captured["cwd"].stat().st_mode & 0o777 == 0o700
        assert not list(captured["cwd"].iterdir())
        assert (captured["hooks"] / ".agents" / "hooks.json").is_file()
        raise OSError("fixture launch failure")

    async def noop(*_args):
        pass

    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    acp = AcpClient(AntigravityLaunch("/fake/agy", {"PWD": str(tmp_path)}), noop, noop, on_lifecycle=noop)
    with pytest.raises(AcpError, match="无法启动"):
        await acp.start()
    assert all(not path.exists() for path in captured.values())


@pytest.mark.asyncio
async def test_workspace_must_be_trusted_before_agy_can_open_or_restore_it(wire, tmp_path):
    machine, _, _, client = wire
    project = tmp_path / "project"
    project.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(project, target_is_directory=True)
    workspace = str(project.resolve())
    command = NewSession(engine="antigravity", cwd=str(alias), client_id="owner", cmd_id="trust-create")
    client.rows["previous"] = {"sessionId": "previous", "cwd": workspace}
    client.capabilities = {**client.capabilities, "sessionCapabilities": {"list": {}, "resume": {}}}
    assert (await machine._handle(command)).code == "gemini_workspace_untrusted"
    assert (await machine._handle(SwitchSession(engine="antigravity", session_id="agy@previous"))).code == "gemini_workspace_untrusted"
    calls_before_history = client.calls.copy()
    write_native_history(client, "previous")
    history = await machine._handle(GetHistory(session_id="agy@previous", detail="summary"))
    assert history.authoritative and history.turns[0].prompt == "saved question"
    assert client.calls == calls_before_history
    assert all(method == "session/list" for method, _ in client.calls)

    machine.cfg.antigravity_trusted_workspaces = json.dumps([str(alias)])
    assert (await machine._handle(command)).code == "gemini_workspace_untrusted"
    machine.cfg.antigravity_trusted_workspaces = '{"invalid":true}'
    assert (await machine._handle(command)).code == "gemini_workspace_config"
    machine.cfg.antigravity_trusted_workspaces = json.dumps(["*", workspace])
    assert (await machine._handle(command)).code == "gemini_workspace_config"
    trust_workspaces(machine, project)
    focus, _ = await machine._handle(command)
    assert focus.cwd == workspace
    assert [params["cwd"] for method, params in client.calls if method == "session/new"] == [workspace]


@pytest.mark.asyncio
async def test_all_workspace_trust_can_open_reopen_and_continue_an_unlisted_project(wire, tmp_path):
    machine, _, runtime, client = wire
    project = tmp_path / "project"
    project.mkdir()
    machine.cfg.antigravity_trusted_workspaces = ' [ "*" ] '
    client.capabilities = {**client.capabilities, "sessionCapabilities": {"list": {}, "resume": {}}}
    opened = await machine._handle(NewSession(engine="antigravity", cwd=str(project)))
    assert isinstance(opened, tuple), opened
    ctx = machine.sessions[opened[0].session_id]
    await machine._handle(Query(sid=ctx.key, msg_id="first", prompt="Start"))
    client.prompts[-1][1].set_result({"stopReason": "end_turn"})
    await ctx.turn_task
    await machine._detach_idle_session(ctx.key)

    write_native_history(client, ctx.sdk.native_id)
    history = await machine._handle(GetHistory(session_id=ctx.key, detail="summary"))
    assert history.error is None and history.turns[0].prompt == "saved question"
    focus = await machine._handle(SwitchSession(engine="antigravity", session_id=ctx.key))
    assert focus.session_id == ctx.key
    assert any(method == "session/resume" and params["cwd"] == str(project.resolve())
               for method, params in client.calls)
    ctx = machine.sessions[ctx.key]
    await machine._handle(Query(sid=ctx.key, msg_id="second", prompt="Continue"))
    assert [params["prompt"][0]["text"] for params, _ in client.prompts] == ["Start", "Continue"]
    client.prompts[-1][1].set_result({"stopReason": "end_turn"})
    await ctx.turn_task

    trust_workspaces(machine)
    deferred = Query(sid=ctx.key, prompt="Queued before revocation", msg_id="revoked")
    assert (await runtime.query(ctx, deferred)).code == "gemini_workspace_untrusted"
    assert len(client.prompts) == 2


@pytest.mark.asyncio
async def test_resident_gemini_queries_cannot_change_or_skip_workspace_trust(wire):
    machine, _, runtime, client = wire
    ctx = await new_session(machine)
    result = await machine._handle(Query(sid=ctx.key, prompt="/add-dir", msg_id="change-workspace"))
    assert result.code == "gemini_workspace_command"
    trust_workspaces(machine)
    result = await machine._handle(Query(sid=ctx.key, prompt="Continue", msg_id="untrusted-workspace"))
    assert result.code == "gemini_workspace_untrusted"
    deferred = Query(sid=ctx.key, prompt="From the queue", msg_id="untrusted-deferred")
    assert (await runtime.query(ctx, deferred)).code == "gemini_workspace_untrusted"
    assert not client.prompts


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt", ["/plan", "/plan Review this project"])
async def test_plan_slash_preserves_native_command_and_permission_mode(wire, prompt):
    machine, _, _, client = wire
    ctx = await new_session(machine)
    client.calls.clear()
    await machine._handle(Query(sid=ctx.key, msg_id="plan", prompt=prompt))
    request, outcome = client.prompts[0]
    assert request["prompt"] == [{"type": "text", "text": prompt}]
    assert not any(method in {"session/set_config_option", "session/set_mode"} for method, _ in client.calls)
    assert ctx.sdk.permission_mode == "default"
    outcome.set_result({"stopReason": "end_turn"})
    await ctx.turn_task


@pytest.mark.asyncio
async def test_goal_requires_an_objective_before_starting_a_prompt(wire):
    machine, _, _, client = wire
    failed = await machine._handle(NewSession(engine="antigravity", cwd=client.cwd, prompt="/goal", msg_id="empty-goal"))
    assert failed.code == "bad_prompt" and not client.calls
    ctx = await new_session(machine)
    failed = await machine._handle(Query(sid=ctx.key, msg_id="empty-goal", prompt="/goal"))
    assert failed.code == "bad_prompt" and not client.prompts
    await machine._handle(Query(sid=ctx.key, msg_id="goal", prompt="/goal Check the fixture"))
    request, outcome = client.prompts[0]
    assert request["prompt"] == [{"type": "text", "text": "/goal Check the fixture"}]
    outcome.set_result({"stopReason": "end_turn"})
    await ctx.turn_task


@pytest.mark.asyncio
async def test_gemini_history_keeps_replies_and_work_in_source_order(wire):
    machine, _, _, client = wire
    ctx = await new_session(machine)
    await machine._handle(Query(sid=ctx.key, msg_id="chronology", prompt="Check the build"))
    native = ctx.sdk.native_id
    await client.update(native, "agent_message_chunk", content={"type": "text", "text": "First reply"})
    await client.update(native, "agent_thought_chunk", content={"type": "text", "text": "Check the build"})
    await client.update(native, "tool_call", toolCallId="read", name="read_file", kind="read", title="Read")
    await client.update(native, "agent_message_chunk", content={"type": "text", "text": "Second reply"})
    await client.update(native, "tool_call_update", toolCallId="read", status="completed", rawOutput="OK")
    await client.update(native, "agent_thought_chunk", content={"type": "text", "text": "Verify the result"})
    await client.update(native, "agent_message_chunk", content={"type": "text", "text": "Final reply"})
    client.prompts[0][1].set_result({"stopReason": "end_turn"})
    await ctx.turn_task

    history = await machine._handle(GetHistory(session_id=ctx.key, detail="summary"))
    blocks = history.turns[0].blocks
    assert [block.get("text") or block["kind"] for block in blocks] == [
        "First reply", "Check the build", "tool", "Second reply", "Verify the result", "Final reply",
    ]
    order_by_id = {
        block.get("message_id") if block["kind"] == "text" else block["tool_use_id"]: block["sourceOrder"]
        for block in blocks
    }
    assert list(order_by_id.values()) == list(range(len(blocks)))

    before = None
    detail_items = {}
    while True:
        detail = await machine._handle(GetTurnDetail(
            session_id=ctx.key, turn_id="chronology", revision=history.revision, limit=2, before=before,
        ))
        assert detail.authoritative
        for event in detail.events:
            identity = event.get("tool_use_id") or event.get("message_id")
            if identity in order_by_id:
                assert event["source_order"] == order_by_id[identity]
                detail_items[identity] = event["source_order"]
        if not detail.has_more:
            break
        before = detail.oldest_cursor
        assert before
    assert detail_items == order_by_id


@pytest.mark.asyncio
async def test_catalog_controls_cwd_context_and_native_history(wire):
    machine, transport, runtime, client = wire
    catalog = await machine._handle(GetModels(engine="antigravity", cwd=client.cwd))
    assert catalog.default_model == "neon"
    assert not any(option.category == "thought_level" for option in catalog.antigravity_options)
    assert [command.name for command in catalog.antigravity_commands] == ["compact"]
    alternate = await machine._handle(GetModels(engine="antigravity", cwd=client.cwd, antigravity_model="flash"))
    assert alternate.default_model == "neon"
    assert next(model for model in alternate.models if model["id"] == "flash")["efforts"] == ["low", "extra"]
    removed = await machine._handle(GetModels(
        engine="antigravity", cwd=client.cwd, antigravity_model="previous-account-model"))
    assert not removed.error and removed.default_model == "neon"
    assert {model["id"] for model in removed.models} == {"flash", "neon"}
    assert removed.antigravity_model == "previous-account-model"
    assert (await machine._handle(ListSessions(engine="antigravity"))).sessions == []
    assert not machine.sessions and not client.prompts

    ctx = await new_session(machine, model="flash", antigravity_effort="extra", antigravity_mode="plan")
    assert (ctx.sdk.model, ctx.sdk.effort, ctx.sdk.permission_mode) == ("flash", "extra", "plan")
    assert (await machine._handle(GetContext(sid=ctx.key))).max_tokens == 1048576
    await machine._handle(SetAntigravityOption(sid=ctx.key, category="model", value="neon"))
    assert ctx.sdk.model == "neon" and ctx.sdk.effort is None
    assert not (await machine._handle(GetContext(sid=ctx.key))).available
    refused = await machine._handle(SetAntigravityOption(sid=ctx.key, category="thought_level", value="extra"))
    assert refused.code == "gemini_option"

    await machine._handle(Query(sid=ctx.key, msg_id="compact", prompt="/compact now",
                                files=[{"filename": "notes.txt", "data": "bm90ZXM="}]))
    blocks = client.prompts[0][0]["prompt"]
    assert blocks[0] == {"type": "text", "text": "/compact now"}
    assert blocks[1]["resource"]["text"] == "notes"
    await client.update(ctx.sdk.native_id, "agent_message_chunk", content={"type": "text", "text": "OK"})
    client.prompts[0][1].set_result({"stopReason": "end_turn", "usage": {
        "inputTokens": 12, "outputTokens": 9, "cachedReadTokens": 5,
        "cachedWriteTokens": 0, "thoughtTokens": 3,
    }})
    await ctx.turn_task
    history = await machine._handle(GetHistory(session_id=ctx.key, detail="summary"))
    assert len(history.turns) == 1 and history.turns[0].done and history.turns[0].id == "compact"
    usage, = [frame for frame in transport.sent if frame.type == "turn_usage"]
    assert usage.turn_id == "compact"
    assert history.turns[0].tokenUsage == usage.usage
    assert (usage.usage.input_tokens, usage.usage.output_tokens, usage.usage.thought_tokens) == (17, 9, 3)
    detail = await machine._handle(GetTurnDetail(session_id=ctx.key, turn_id="compact", revision=history.revision))
    assert any(row["type"] == "delta" and row["text"] == "OK" for row in detail.events)

    stale = await machine._handle(GetTurnDetail(
        session_id=ctx.key, turn_id="compact", revision="old-gemini-revision",
        before="old-cursor", client_id="detail-client",
    ))
    assert (stale.revision, stale.before, stale.to) == (
        "old-gemini-revision", "old-cursor", "detail-client")
    assert stale.error and not stale.authoritative and not stale.reset_required and stale.events == []

    await machine._detach_idle_session(ctx.key)
    before = len(client.prompts)
    write_native_history(client, ctx.sdk.native_id)
    loaded = await machine._handle(GetHistory(session_id=ctx.key, detail="summary"))
    assert loaded.turns[0].prompt == "saved question" and not machine.sessions
    replay = await machine._handle(GetHistory(session_id=ctx.key))
    assert all("ts" not in event for event in replay.events)
    await machine._handle(SwitchSession(session_id=ctx.key, engine="antigravity"))
    assert machine.focused_sid == ctx.key and len(client.prompts) == before
    assert deserialize(serialize(catalog)).antigravity_commands[0].name == "compact"


@pytest.mark.parametrize("replay", [False, True])
def test_gemini_coalesced_deltas_charge_only_retained_text(monkeypatch, replay):
    transcript = antigravity_stream.AntigravityTranscript()
    transcript.start(protocol.UserMsg(msg_id="previous", prompt="Previous turn"), replay=replay)
    transcript.start(protocol.UserMsg(msg_id="current", prompt="Current turn"), replay=replay)
    delta = protocol.Delta(message_id="answer", text="Start", channel="final")
    transcript.remember(delta, replay=replay)
    chunks = ('雪"\\\n', "🙂\t") * 4
    expected = delta.model_copy(update={"text": delta.text + "".join(chunks)})
    encoded_growth = (
        len(expected.model_dump_json(exclude_none=True).encode())
        - len(delta.model_dump_json(exclude_none=True).encode())
    )
    turn_budget = transcript.sizes["current"] + encoded_growth
    history_budget = transcript.total_bytes + encoded_growth
    monkeypatch.setattr(antigravity_stream, "_MAX_TURN_BYTES", turn_budget)
    monkeypatch.setattr(antigravity_stream, "_MAX_HISTORY_BYTES", history_budget)

    for chunk in chunks:
        transcript.remember(delta.model_copy(update={"text": chunk}), replay=replay)
    transcript.remember(delta.model_copy(update={"text": "!"}), replay=replay)

    assert list(transcript.groups) == ["previous", "current"]
    _, reply = transcript.groups["current"]
    assert reply["text"] == expected.text
    assert transcript.sizes["current"] == turn_budget
    assert transcript.total_bytes == history_budget


def checkpoint_rows(created_at):
    return [
        {"type": "USER_INPUT", "content": "saved question"},
        {"type": "CHECKPOINT", "step_index": 12, "status": "DONE", "source": "SYSTEM",
         "created_at": created_at, "input_tokens": 4910, "cache_read_tokens": 512006,
         "output_tokens": 4403, "content": "private checkpoint"},
        {"type": "PLANNER_RESPONSE", "step_index": 13, "status": "DONE", "source": "MODEL",
         "input_tokens": 38313, "cache_read_tokens": 0, "content": "saved answer"},
    ]


@pytest.mark.asyncio
async def test_gemini_compaction_in_native_history_acp_replay_and_agent_detail(wire):
    machine, _, _, client = wire
    ctx = await new_session(machine)
    native = ctx.sdk.native_id
    client.rows[native] = {"sessionId": native, "cwd": client.cwd}
    write_native_history(client, native, *checkpoint_rows("2026-01-01T00:00:01Z"))
    await machine._detach_idle_session(ctx.key)
    history = await machine._handle(GetHistory(session_id=ctx.key))
    client.capabilities["sessionCapabilities"]["resume"] = {}
    await machine._handle(SwitchSession(session_id=ctx.key, engine="antigravity"))
    replay = await machine._handle(GetHistory(session_id=ctx.key))
    home = Path(client.launch.environment["HOME"])
    child, _ = antigravity_history.read_native_subagent_detail(home, native, "child")
    ids = set()
    for events in [history.events, replay.events, child]:
        event, = [e for e in events if e["type"] == "process" and e["kind"] == "compaction"]
        ids.add(event["item_id"])
        assert event["summary"] == "请求输入 516,916 → 38,313 tokens"
        assert events.index(event) < next(i for i, e in enumerate(events) if e["type"] == "delta")
        assert "private checkpoint" not in str(events)
    assert len(ids) == 1


@pytest.mark.asyncio
async def test_gemini_usage_drop_needs_a_current_native_checkpoint_and_cannot_repeat(wire):
    machine, transport, _, client = wire
    ctx = await new_session(machine)
    await machine._handle(Query(sid=ctx.key, msg_id="test-turn", prompt="saved question"))
    native = ctx.sdk.native_id

    async def usage(used):
        await client.update(native, "usage_update", used=used, size=1048576)

    def markers():
        return [e for e in transport.sent if isinstance(e, protocol.ProcessEvent) and e.kind == "compaction"]

    try:
        await usage(516916)
        await usage(500000)
        write_native_history(client, native, *checkpoint_rows("2020-01-01T00:00:01Z"))
        await usage(480000)
        assert not markers()
        write_native_history(client, native, *checkpoint_rows(datetime.now(timezone.utc).isoformat()))
        await usage(38313)
        await usage(38000)
        event, = markers()
        assert event.turn_id == "test-turn" and event.summary == "请求输入 516,916 → 38,313 tokens"
        assert "private checkpoint" not in event.model_dump_json()
    finally:
        client.prompts[0][1].set_result({"stopReason": "end_turn"})
        await ctx.turn_task


@pytest.mark.asyncio
@pytest.mark.parametrize("order", ["C12", "1C2", "12C"])
async def test_gemini_checkpoint_never_splits_the_reply_or_loses_its_fork_point(wire, order):
    machine, transport, _, client = wire
    client.version = "1.6.7"
    client.capabilities["sessionCapabilities"]["fork"] = {}
    ctx = await new_session(machine)
    await machine._handle(Query(sid=ctx.key, msg_id="test-turn", prompt="saved question"))
    native = ctx.sdk.native_id
    try:
        await client.update(native, "usage_update", used=516916, size=1048576)
        write_native_history(client, native, *checkpoint_rows(datetime.now(timezone.utc).isoformat()))
        for part in order:
            if part == "C":
                await client.update(native, "usage_update", used=38313, size=1048576)
            else:
                await client.update(native, "agent_message_chunk", messageId="step-13",
                                    content={"type": "text", "text": "saved " if part == "1" else "answer"})
    finally:
        client.prompts[0][1].set_result({"stopReason": "end_turn"})
        await ctx.turn_task

    frames = [e for e in transport.sent if getattr(e, "turn_id", None) == "test-turn"]
    assert [e.type for e in frames if e.type.startswith("assistant_msg_")] == [
        "assistant_msg_start", "assistant_msg_end"]
    assert len({e.message_id for e in frames if e.type == "delta"}) == 1
    assert sum(e.type == "process" and e.kind == "compaction" for e in frames) == 1
    point = event_id("agy-point", ctx.key, event_id("reply", "step-13", "saved answer"))
    end, = [e for e in frames if e.type == "turn_end"]
    assert end.result.antigravity_fork_point == point
    assert ctx.sdk.transcript.fork_message(ctx.key, point) == "step-13"
    turn, = (await machine._handle(GetHistory(session_id=ctx.key, detail="summary"))).turns
    assert turn.forkPointId == point
    assert [b["text"] for b in turn.blocks if b["kind"] == "text"] == ["saved answer"]
    assert sum(b.get("processKind") == "compaction" for b in turn.blocks) == 1


def test_gemini_cold_history_keeps_reply_before_trailing_checkpoint():
    prompt, checkpoint, planner = checkpoint_rows("2026-01-01T00:00:01Z")
    rows = [prompt, {**planner, "step_index": 11}, checkpoint]
    body = b"".join(json.dumps(row).encode() + b"\n" for row in rows)
    transcript = antigravity_history._project_history("native", 0, body)
    (turn, events), = transcript.groups.items()
    assert [e["text"] for e in events if e["type"] == "delta"] == ["saved answer"]
    assert sum(e.get("kind") == "compaction" for e in events) == 1
    assert transcript.fork_message("agy@native", transcript.fork_point("agy@native", turn)) == "step-11"


def test_gemini_checkpoint_rejects_wrong_owner_error_and_nonadjacent_usage():
    prompt, checkpoint, planner = checkpoint_rows("2026-01-01T00:00:00Z")
    rows = [prompt, {**checkpoint, "source": "MODEL"}, {**checkpoint, "status": "ERROR"},
            checkpoint, {"type": "GENERIC"}, planner, {**checkpoint, "step_index": 18, "input_tokens": True},
            {**planner, "step_index": 20}]
    body = b"".join(json.dumps(row).encode() + b"\n" for row in rows)
    transcript = antigravity_history._project_history("session", 0, body)
    events, = transcript.groups.values()
    assert [e.get("summary") for e in events if e["type"] == "process"] == ["压缩输入 516,916 tokens", None]
    assert "private checkpoint" not in str(events)


@pytest.mark.asyncio
async def test_gemini_history_replay_keeps_original_message_times(wire):
    machine, _, _, client = wire
    ctx = await new_session(machine)
    native_id = ctx.sdk.native_id
    client.rows[native_id] = {"sessionId": native_id, "cwd": client.cwd}
    records = [
        {"type": "USER_INPUT", "created_at": "2026-01-01T00:00:00Z",
         "content": "<USER_REQUEST>\nsaved question\n</USER_REQUEST>\n<ADDITIONAL_METADATA>fixture</ADDITIONAL_METADATA>"},
        {"type": "PLANNER_RESPONSE", "created_at": "2026-01-01T00:00:04Z", "content": "saved answer"},
    ]
    write_native_history(client, native_id, *records)
    await machine._detach_idle_session(ctx.key)

    history = await machine._handle(GetHistory(session_id=ctx.key, detail="summary"))
    turn, = history.turns
    assert (turn.ts, turn.doneTs) == (1767225600000, 1767225604000)
    detail = await machine._handle(GetHistory(session_id=ctx.key))
    assert next(row["ts"] for row in detail.events if row["type"] == "turn_end") == 1767225604

    session_caps = {**client.capabilities["sessionCapabilities"], "resume": {}}
    client.capabilities = {**client.capabilities, "sessionCapabilities": session_caps}
    await machine._handle(SwitchSession(session_id=ctx.key, engine="antigravity"))
    resumed = await machine._handle(GetHistory(session_id=ctx.key, detail="summary"))
    assert [(item.ts, item.doneTs) for item in resumed.turns] == [(turn.ts, turn.doneTs)]


def test_gemini_replay_matches_native_byte_excerpt_without_guessing(tmp_path):
    # Both 2 KiB cuts land inside a UTF-8 character. The omitted byte count
    # includes the entire character on each side of the missing text.
    prefix, suffix = "中" * 682, "文" * 682
    answer = prefix + "长回复" + suffix
    clipped = prefix + "\n<truncated 9 bytes>\n" + suffix
    client = SimpleNamespace(launch=SimpleNamespace(environment={"HOME": str(tmp_path)}))

    def replay(log_answer, *answers, aligned=True):
        write_native_history(client, _KEEP_NATIVE_ID,
                             {"type": "USER_INPUT", "content": "check", "created_at": "2026-01-01T00:00:00Z"},
                             {"type": "PLANNER_RESPONSE", "content": log_answer,
                              "created_at": "2026-01-01T00:03:47Z"})
        native = antigravity_history.read_native_turn_times(tmp_path, _KEEP_NATIVE_ID)
        transcript = antigravity_stream.AntigravityTranscript(_KEEP_NATIVE_ID)
        for text in answers:
            transcript.load_update({"sessionUpdate": "user_message_chunk",
                                    "content": {"type": "text", "text": "check"}})
            for part in (text[:100], text[100:]):
                transcript.load_update({"sessionUpdate": "agent_message_chunk",
                                        "content": {"type": "text", "text": part}})
        transcript.complete(replay=True)
        if not aligned:
            transcript.replay_turns += 1  # earlier turn already trimmed
        antigravity_history.apply_native_turn_times(transcript, native)
        return [group[-1].get("ts") for group in transcript.groups.values()]

    assert replay(clipped, answer) == [1767225827]
    assert replay(clipped, answer, aligned=False) == [1767225827]
    assert replay(answer, answer) == [1767225827]  # native source did not truncate
    assert replay(clipped.replace("9 bytes", "8 bytes"), answer) == [None]
    assert replay(clipped, "错" + answer[1:]) == [None]
    assert replay(clipped, answer[:-1] + "错") == [None]
    assert replay(clipped, answer, prefix + "有歧义" + suffix) == [None, None]


@pytest.mark.asyncio
async def test_cold_gemini_history_pages_and_details_use_only_local_transcript(wire, monkeypatch):
    machine, transport, runtime, client = wire
    native_id = _KEEP_NATIVE_ID
    sid = f"agy@{native_id}"
    image = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+j7lQAAAAASUVORK5CYII="
    log = write_native_history(
        client, native_id,
        {"type": "SYSTEM_MESSAGE", "content": "private system instructions"},
        {"type": "USER_INPUT", "content": "old question"},
        {"type": "PLANNER_RESPONSE", "content": "old answer"},
        {"type": "USER_INPUT", "content": "<USER_REQUEST>\nnew question\n</USER_REQUEST>\nprivate metadata",
         "media": [{"mime_type": "image/png", "data": image}]},
        {"type": "PLANNER_RESPONSE", "step_index": 4, "thinking": "native reasoning",
         "tool_calls": [{"name": "run_command", "args": {"CommandLine": "pwd"}}]},
        {"type": "GENERIC", "step_index": 5, "status": "DONE", "content": "tool output"},
        {"type": "PLANNER_RESPONSE", "content": "new answer"},
    )
    runtime.client = None
    runtime.launch_factory = lambda: pytest.fail("history must not launch ACP")
    monkeypatch.setattr(Path, "home", staticmethod(lambda: Path(client.launch.environment["HOME"])))
    monkeypatch.setenv("CC_REMOTE_ANTIGRAVITY", "0")
    trust_workspaces(machine)

    request = GetHistory(session_id=sid, detail="summary", limit=1, client_id="browser")
    newest = await machine._handle(request)
    assert newest.authoritative and newest.has_more and newest.to == "browser"
    turn, = newest.turns
    assert turn.prompt == "new question" and turn.done
    assert any(block.get("text") == "new answer" for block in turn.blocks)
    older = await machine._handle(request.model_copy(update={"before": newest.oldest_id}))
    assert not older.has_more and older.revision == newest.revision
    assert [turn.prompt for turn in older.turns] == ["old question"]

    navigation = GetTurnNavigation(
        session_id=sid, request_id="navigation", client_id="browser",
        revision=newest.revision, before=newest.oldest_id,
    )
    await machine._handle(navigation)
    positions, done = transport.sent[-2:]
    mark, = positions.page.entries
    assert (mark.question, mark.answer) == ("old question", "old answer")
    assert done.status == "complete" and done.generation == newest.generation
    await machine._handle(navigation.model_copy(update={
        "request_id": "seek", "limit": positions.page.limit,
    }))
    seek = transport.sent[-1]
    assert seek.status == "history" and seek.history.revision == newest.revision
    assert seek.history.turns[0].id == mark.id

    detail_cmd = GetTurnDetail(session_id=sid, turn_id=turn.id, revision=newest.revision, client_id="browser")
    detail = await machine._handle(detail_cmd)
    assert detail.authoritative and detail.to == "browser"
    assert any(row.get("text") == "native reasoning" for row in detail.events)
    tool, = [row for row in detail.events if row["type"] == "tool_result"]
    assert tool["content"] == "tool output" and tool["status"] == "succeeded"
    assert "private" not in newest.model_dump_json() + detail.model_dump_json()
    preview = await machine._handle(GetHistoryImage(
        session_id=sid, turn_id=turn.id, revision=newest.revision, image_id=history_image_id(turn.id, 0),
        request_id="image", variant="full", client_id="browser",
    ))
    assert preview.error is None and preview.data == image

    with log.open("a") as stream:
        stream.write(json.dumps({"type": "USER_INPUT", "content": "later question"}) + "\n")
        stream.write(json.dumps({"type": "PLANNER_RESPONSE", "content": "later answer"}) + "\n")
    refreshed = await machine._handle(request)
    assert refreshed.revision != newest.revision and refreshed.build_seq > newest.build_seq
    assert refreshed.turns[0].prompt == "later question"
    previous = await machine._handle(request.model_copy(update={"before": refreshed.oldest_id}))
    assert previous.turns[0].id == turn.id
    assert not (await machine._handle(detail_cmd)).authoritative

    log.unlink()
    missing = await machine._handle(request)
    assert missing.error and not missing.authoritative and not missing.turns
    assert not machine.sessions and not client.calls and not client.prompts


@pytest.mark.asyncio
async def test_cold_gemini_history_honors_native_catalog_membership(wire):
    machine, _, _, client = wire
    for native_id in (_KEEP_NATIVE_ID, _DELETE_NATIVE_ID):
        write_native_history(client, native_id)
    catalog = Path(client.launch.environment["HOME"]) / ".gemini/antigravity-cli/conversation_summaries.db"
    with sqlite3.connect(catalog) as db:
        db.execute("CREATE TABLE conversation_summaries "
                   "(conversation_id TEXT, parent_conversation_id TEXT, step_count INTEGER)")
        db.executemany("INSERT INTO conversation_summaries VALUES (?, ?, ?)",
                       [(_KEEP_NATIVE_ID, None, 2), (_DELETE_NATIVE_ID, _KEEP_NATIVE_ID, 2), ("empty", None, 0)])
    parent = GetHistory(session_id=f"agy@{_KEEP_NATIVE_ID}", detail="summary")
    child = parent.model_copy(update={"session_id": f"agy@{_DELETE_NATIVE_ID}"})
    assert (await machine._handle(parent)).authoritative
    assert not (await machine._handle(child)).authoritative
    empty = await machine._handle(GetHistory(session_id="agy@empty", detail="summary"))
    assert empty.authoritative and not empty.turns
    with sqlite3.connect(catalog) as db:
        db.execute("DELETE FROM conversation_summaries WHERE conversation_id = ?", (_KEEP_NATIVE_ID,))
    assert not (await machine._handle(parent)).authoritative
    assert not client.calls


@pytest.mark.asyncio
async def test_gemini_presentation_and_read_only_extensions(wire, monkeypatch, tmp_path):
    machine, _, _, client = wire
    ctx = await new_session(machine)
    native = ctx.sdk.native_id
    client.rows[native] = {"sessionId": native, "cwd": client.cwd, "title": "Native title"}
    await machine._handle(RenameSession(engine="antigravity", session_id=ctx.key, title=" Gemini plan "))
    machine._session_presentation = SessionPresentationStore(Path(machine.cfg.state_dir))
    listing = await machine._handle(ListSessions(engine="antigravity"))
    assert listing.sessions[0].summary == "Gemini plan"
    assert client.rows[native]["title"] == "Native title"

    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    project = tmp_path / ".agents"
    skill = project / "skills" / "review"
    plugin = tmp_path / ".gemini" / "config" / "plugins" / "fixture"
    skill.mkdir(parents=True)
    plugin.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: review\ndescription: Review changes\n---\n")
    (plugin / "plugin.json").write_text(json.dumps({"name": "fixture", "displayName": "Fixture plugin"}))
    (project / "mcp_config.json").write_text(json.dumps({
        "mcpServers": {"read-only-name": {"headers": {"Authorization": "secret-only-in-config"}}},
    }))
    (project / "hooks.json").write_text(json.dumps({
        "check": {"enabled": False, "PreToolUse": [{"hooks": [{"command": "secret-only-in-config"}]}]},
    }))
    extensions = await machine._handle(GetEngineCapabilities(engine="antigravity", cwd=client.cwd))
    assert {item.kind: item.name for item in extensions.items} == {
        "skill": "review", "mcp": "read-only-name", "hook": "check", "plugin": "Fixture plugin",
    }
    assert not any(item.actions for item in extensions.items)
    assert "secret-only-in-config" not in extensions.model_dump_json()
    skills = await machine._handle(GetEngineCapabilities(engine="antigravity", cwd=client.cwd, skills_only=True))
    assert [item.name for item in skills.items] == ["review"]


@pytest.mark.asyncio
@pytest.mark.parametrize("pending_read", [False, True], ids=["idle", "metadata-read-in-flight"])
async def test_gemini_sign_in_refreshes_existing_session_models(wire, monkeypatch, pending_read):
    machine, _, runtime, client = wire
    client.model_choices = [("flash", "Flash")]
    info = await machine._handle(AntigravityAuth(cmd_id="discover", client_id="browser"))
    assert info.to == "browser" and info.request_id == "discover"
    assert info.methods == ["oauth-personal", "oauth-business"] and not info.signed_in
    ctx = await new_session(machine, model="flash", antigravity_effort="extra", antigravity_mode="plan")
    client.capabilities = {**client.capabilities,
                           "sessionCapabilities": {**client.capabilities["sessionCapabilities"], "resume": {}}}
    client.rows["unread"] = {"sessionId": "unread", "cwd": client.cwd}
    client.controls["unread"] = {"model": "flash", "mode": "default", "effort": "low"}
    write_native_history(client, "unread")
    unread = await runtime.context("agy@unread")
    assert unread.sdk.history_params is not None
    models = GetModels(engine="antigravity", sid=ctx.key, client_id="browser")
    assert [row["id"] for row in (await machine._handle(models)).models] == ["flash"]
    await machine._handle(Query(sid=ctx.key, msg_id="in-progress", prompt="Test"))
    cmd = AntigravityAuth(method="oauth-personal", cmd_id="login", client_id="browser")
    busy = await machine._handle(cmd)
    assert busy.error and not busy.signed_in
    client.prompts[-1][1].set_result({"stopReason": "end_turn"})
    await ctx.turn_task

    replacement = ScriptedAcp(runtime, client.cwd)
    replacement.rows = client.rows.copy()
    replacement.directories = client.directories.copy()
    replacement.controls[ctx.sdk.native_id] = {"model": "neon", "mode": "default", "effort": "low"}
    replacement.controls["unread"] = client.controls["unread"].copy()

    async def connect():
        if runtime.client is None:
            runtime.client = replacement
        return runtime.client

    monkeypatch.setattr(runtime, "connection", connect)
    if pending_read:
        read = asyncio.get_running_loop().create_future()
        reading_started = asyncio.Event()
        native_call = client.call

        async def call(method, args, *, timeout=30):
            if method == "session/list":
                client.pending[1] = read
                reading_started.set()
                try:
                    await read
                finally:
                    client.pending.pop(1, None)
            return await native_call(method, args, timeout=timeout)

        monkeypatch.setattr(client, "call", call)
        reading = asyncio.create_task(machine._handle(ListSessions(engine="antigravity")))
        await asyncio.wait_for(reading_started.wait(), 2)

    signin = await machine._handle(cmd)
    assert signin.signed_in and signin.to == "browser"
    assert client.running == pending_read
    if pending_read:
        refresh_checked = asyncio.Event()
        refresh_connection = runtime.refresh_catalog_connection

        async def check_refresh():
            result = await refresh_connection()
            refresh_checked.set()
            return result

        monkeypatch.setattr(runtime, "refresh_catalog_connection", check_refresh)
        request = asyncio.create_task(machine._handle(models))
        try:
            await asyncio.wait_for(refresh_checked.wait(), 2)
            assert not request.done(), "The sole post-login request must wait for the native read"
        finally:
            read.set_result({})
            listing, refreshed = await asyncio.wait_for(asyncio.gather(reading, request), 2)
        assert unread.key in {session.session_id for session in listing.sessions}
    else:
        refreshed = await machine._handle(models)
    assert {row["id"] for row in refreshed.models} == {"flash", "neon"}
    assert refreshed.sid == ctx.key and refreshed.to == "browser"
    assert not client.running and ctx.sdk.client is replacement
    assert (ctx.sdk.model, ctx.sdk.effort, ctx.sdk.permission_mode) == ("flash", "extra", "plan")
    calls_before_history = replacement.calls.copy()
    history = await machine._handle(GetHistory(session_id=unread.key))
    assert history.authoritative and "saved answer" in history.model_dump_json()
    assert replacement.calls == calls_before_history and unread.sdk.history_params is not None
    assert not replacement.prompts
    await machine._handle(SetAntigravityOption(sid=ctx.key, category="model", value="neon"))
    assert ctx.sdk.model == "neon"
    assert (await machine._handle(cmd)).signed_in
    assert [args for method, args in client.calls if method == "authenticate"] == [{"methodId": "oauth-personal"}]
    assert not any(method == "authenticate" for method, _ in replacement.calls)
    assert deserialize(serialize(signin)) == signin


@pytest.mark.asyncio
@pytest.mark.parametrize("reliable", [False, True], ids=["dispatch", "reliable"])
async def test_managed_gemini_sign_in_refreshes_quota_before_the_worker_reply(managed_gemini, monkeypatch, reliable):
    wrapper, transport, _, service, native = managed_gemini
    login_started, finish_login, auth_result_sent, finish_reply = (asyncio.Event() for _ in range(4))
    current_plan = "Starter"
    plans_read = []
    login = AntigravityAuth(method="oauth-personal", client_id="browser", cmd_id="login")
    quota = GetAntigravityQuota(client_id="browser", cmd_id="quota")

    def read_quota(_launch):
        plans_read.append(current_plan)
        return protocol.AntigravityQuota(plan=current_plan)

    native_call = native.call

    async def sign_in(method, args, *, timeout=30):
        nonlocal current_plan
        if method == "authenticate":
            login_started.set()
            await finish_login.wait()
            current_plan = "Pro"
        return await native_call(method, args, timeout=timeout)

    send = transport.send

    async def observe_result(event):
        await send(event)
        if event.type == "antigravity_auth_result" and event.request_id == login.cmd_id and event.signed_in:
            auth_result_sent.set()

    write = service.transport.write

    async def hold_reply(writer, frame):
        if "reply" in frame:
            await finish_reply.wait()
        await write(writer, frame)

    monkeypatch.setattr(wrapper._antigravity, "launch_factory", lambda: AntigravityLaunch("/local/agy", {}))
    monkeypatch.setattr(antigravity_quota, "read_native_quota", read_quota)
    monkeypatch.setattr(native, "call", sign_in)
    monkeypatch.setattr(transport, "send", observe_result)
    monkeypatch.setattr(service.transport, "write", hold_reply)

    assert (await wrapper._handle(quota)).plan == "Starter"
    handle_login = wrapper._process_command if reliable else wrapper._handle
    task = asyncio.create_task(handle_login(login))
    try:
        async with asyncio.timeout(3):
            await login_started.wait()
            during_login = await wrapper._handle(quota)
            assert during_login.error == "unavailable" and during_login.plan is None
            finish_login.set()
            await auth_result_sent.wait()
            assert not task.done()
            assert (await wrapper._handle(quota)).plan == "Pro"
    finally:
        finish_login.set()
        finish_reply.set()
        await asyncio.wait_for(task, timeout=3)

    assert (await wrapper._handle(quota)).plan == "Pro"
    assert plans_read == ["Starter", "Pro"]
    assert any(event.type == "command_ack" and event.cmd_id == login.cmd_id and event.to == login.client_id
               for event in transport.sent) == reliable


@pytest.mark.asyncio
@pytest.mark.parametrize("trust_all", [False, True], ids=["explicit-paths", "all-workspaces"])
async def test_independent_gemini_service_keeps_running_question_across_wrapper_replacement(wire, monkeypatch, trust_all):
    class NewerHello(Hello):
        optional_display_hint: bool | None = None

    class NewerAvailability(protocol.AntigravityAvailability):
        optional_worker_label: str = "Gemini"

    worker, _, runtime, client = wire
    transport = worker.transport = ServiceTransport()
    service = GeminiService(worker, transport)
    with TemporaryDirectory(prefix="ccr-gemini-", dir="/tmp") as directory:
        path = Path(directory) / "service.sock"
        listener = await asyncio.start_unix_server(service.connection, str(path))
        path.chmod(0o600)
        first, _ = _mk_machine()
        first.cfg.antigravity_trusted_workspaces = '["*"]' if trust_all else worker.cfg.antigravity_trusted_workspaces
        trust_workspaces(worker)
        first._gemini_controller = GeminiController(path, first)
        second, second_transport = _mk_machine()
        second.cfg.antigravity_trusted_workspaces = first.cfg.antigravity_trusted_workspaces
        second._gemini_controller = GeminiController(path, second)
        try:
            for version, workspaces in ((2, "[]"), (GEMINI_SERVICE_VERSION, '["*"]')):
                reader, writer = await asyncio.open_unix_connection(str(path))
                try:
                    await write_frame(writer, {
                        "op": "attach", "protocol": version, "machine": worker.cfg.machine_id,
                        "runtime": {"session_messages": False, "environment": {}, "trusted_workspaces": workspaces},
                    })
                    assert (await read_frame(reader))["error"] == "scope"
                finally:
                    writer.close()
                    await writer.wait_closed()
            assert worker.cfg.antigravity_trusted_workspaces == "[]"
            focus = await first._handle(NewSession(engine="antigravity", cwd=client.cwd))
            assert worker.cfg.antigravity_trusted_workspaces == first.cfg.antigravity_trusted_workspaces
            sid = focus.session_id
            query = Query(sid=sid, msg_id="service-query", prompt="Keep one running turn",
                          cmd_id="service-command", client_id="browser-client")
            await first._process_command(query)
            ctx = worker.sessions[sid]
            queued = Query(sid=sid, msg_id="accepted-queue", prompt="Finish accepted queue", delivery="queue",
                           cmd_id="service-queue", client_id="browser-client")
            await first._process_command(queued)
            assert [item.msg_id for item in ctx.queued_queries] == [queued.msg_id]
            async with service_control(path, worker.cfg.machine_id, "drain") as reply:
                assert reply["error"] == "busy"
            await first._gemini_controller.close()

            async with asyncio.timeout(2):
                while transport.writer is not None:
                    await asyncio.sleep(.001)
            assert not first.sessions and ctx.sdk.turn is not None
            response = asyncio.create_task(runtime.on_request("session/request_permission", 15, {
                "sessionId": ctx.sdk.native_id, "toolCall": {"title": "fixture command"},
                "options": [{"optionId": "allow", "kind": "allow_once", "name": "Allow"}],
            }))
            async with asyncio.timeout(2):
                while not ctx.pending_asks:
                    await asyncio.sleep(.001)
            monkeypatch.setattr(protocol, "PROTOCOL_VERSION", protocol.PROTOCOL_VERSION + 1)
            monkeypatch.setenv("CC_REMOTE_ANTIGRAVITY", "0")
            hello = NewerHello(role="client", client_id="replacement", discover_engines=True)
            assert service_message(hello)["optional_display_hint"] is None
            await second._handle(hello)
            assert service.environment["CC_REMOTE_ANTIGRAVITY"] == "0"
            assert any(frame.type == "antigravity_availability" and not frame.enabled and frame.to == "replacement"
                       for frame in second_transport.sent)
            create = await second._handle(NewSession(engine="antigravity", cwd=client.cwd))
            assert create.code == "gemini_unavailable"
            extra = await second._handle(Query(sid=sid, msg_id="new-after-opt-out", prompt="New work"))
            assert extra.code == "gemini_unavailable"
            await transport.send(NewerAvailability(enabled=True, to="extended-event"))
            await second._process_command(query)
            assert len(client.prompts) == 1
            assert any(frame.type == "command_ack" and frame.cmd_id == query.cmd_id
                       for frame in second_transport.sent)
            assert any(frame.type == "antigravity_availability" and frame.enabled and frame.to == "extended-event"
                       and type(frame) is protocol.AntigravityAvailability for frame in second_transport.sent)
            ask, = [frame for frame in second_transport.sent if frame.type == "ask_user"]
            assert ask.to == "replacement" and ask.sid == sid
            assert any(frame.type == "snapshot" and frame.sid == sid and frame.state == "running"
                       for frame in second_transport.sent)
            assert not any(frame.type == "btw_sync" for frame in second_transport.sent[1:])
            await second._handle(AnswerQuestion(sid=sid, ask_id=ask.ask_id, answers=["Allow"]))
            assert (await asyncio.wait_for(response, 2))["outcome"]["optionId"] == "allow"
            await client.update(ctx.sdk.native_id, "agent_message_chunk",
                                content={"type": "text", "text": "Original work finished"})
            client.prompts[0][1].set_result({"stopReason": "end_turn"})
            await ctx.turn_task
            await prompted(client, 2)
            request, outcome = client.prompts[1]
            assert request["prompt"] == [{"type": "text", "text": queued.prompt}]
            outcome.set_result({"stopReason": "end_turn"})
            await ctx.turn_task
            snapshot = await second._handle(GetHistory(session_id=sid, detail="summary"))
            assert [turn.prompt for turn in snapshot.turns] == [query.prompt, queued.prompt]
            assert snapshot.turns[0].blocks[-1]["text"] == "Original work finished"
            assert ctx.state == "idle" and ctx.sdk.turn is None and not ctx.sdk.transcript.background
            child = BackgroundProcessItem(item_id="child", kind="agent", title="Child", status="running")
            ctx.sdk.subagents["child"] = child
            assert service.status()["busy"]
            async with service_control(path, worker.cfg.machine_id, "drain") as reply:
                assert reply["error"] == "busy"
            ctx.sdk.subagents["child"] = child.model_copy(update={"status": "succeeded"})
            async with service_control(path, worker.cfg.machine_id, "drain") as reply:
                assert reply["draining"] and runtime.admission_paused()
                with pytest.raises(AcpError, match="正在切换"):
                    await second._gemini_controller.list_sessions()
            async with asyncio.timeout(1):
                while runtime.admission_paused():
                    await asyncio.sleep(.001)
            assert (await second._gemini_controller.list_sessions())[0].session_id == sid
        finally:
            await first._gemini_controller.close()
            await second._gemini_controller.close()
            await first._command_scheduler.close()
            await second._command_scheduler.close()
            listener.close()
            await listener.wait_closed()
            await service.close()


def test_service_messages_do_not_carry_browser_protocol_version(monkeypatch):
    transfer = service_message(Query(sid="agy@fixture", msg_id="one", prompt="Keep the same native input"))
    assert "v" not in transfer
    newer = protocol.PROTOCOL_VERSION + 1
    monkeypatch.setattr(protocol, "PROTOCOL_VERSION", newer)
    decoded = local_message(transfer)
    assert (decoded.v, decoded.sid, decoded.msg_id) == (newer, "agy@fixture", "one")
    extended = {**transfer, "future_optional_field": None}
    assert local_message(extended) == decoded
    with pytest.raises(protocol.ProtocolError, match="extra_forbidden"):
        deserialize(json.dumps({**extended, "v": newer}))
    with pytest.raises(AcpError, match="格式不兼容"):
        local_message({**extended, "prompt": {"invalid": "type"}})


def test_service_reuses_wrapper_gemini_state_and_imports_sidebars():
    wrapper, _ = _mk_machine()
    worker, _ = _mk_machine()
    owner = wrapper.cfg.state_dir
    sid = "agy@fixture"
    try:
        SessionPinStore(owner).set_pinned("antigravity", sid, True)
        legacy = SessionPresentationStore(owner)
        legacy.set_title("antigravity", sid, "Saved name")
        legacy.set_hidden("antigravity", sid, True)
        legacy.set_title("claude", "private", "Other harness")
        wrapper._antigravity.control_store.save(sid, {"model": "neon", "mode": "plan"})

        worker.cfg.antigravity_owner_state_dir = owner
        service_runtime = AntigravityRuntime(worker, launch_factory=lambda: None)
        metadata = service_runtime.metadata.get(sid)
        assert (metadata.pinned, metadata.hidden, metadata.title) == (True, True, "Saved name")
        assert set(service_runtime.metadata.all()) == {sid}
        assert service_runtime.control_store.get(sid) == {"model": "neon", "mode": "plan"}
        service_runtime.metadata.set_hidden(sid, False)
        assert not wrapper._antigravity.metadata.get(sid).hidden
        assert SessionPresentationStore(owner).get("claude", "private").custom_title == "Other harness"
    finally:
        worker._test_state_tmp.cleanup()
        wrapper._test_state_tmp.cleanup()


@pytest.mark.asyncio
async def test_installed_service_waits_for_original_wrapper_message_receiver(wire, monkeypatch):
    worker, _, runtime, _ = wire
    wrapper, _ = _mk_machine()
    wrapper.cfg.session_messages_enabled = True
    # The installed worker environment starts without the feature setting.
    assert not worker.cfg.session_messages_enabled
    owner = SessionMessages(wrapper)
    await owner.start()
    transport = worker.transport = ServiceTransport()
    service = GeminiService(worker, transport, message_state=wrapper.cfg.state_dir)
    with TemporaryDirectory(prefix="ccr-gemini-", dir="/tmp") as directory:
        path = Path(directory) / "service.sock"
        listener = await asyncio.start_unix_server(service.connection, str(path))
        path.chmod(0o600)
        controller = GeminiController(path, wrapper)
        try:
            async with service_control(path, worker.cfg.machine_id, "status") as status:
                assert status["ready"]
            assert worker._session_messages is None
            reader, writer = await asyncio.open_unix_connection(str(path))
            try:
                await write_frame(writer, {"op": "attach", "protocol": GEMINI_SERVICE_VERSION,
                                          "machine": worker.cfg.machine_id,
                                          "runtime": {"session_messages": True, "environment": {}, "trusted_workspaces": "[]"}})
                assert (await read_frame(reader))["error"] == "occupied"
            finally:
                writer.close()
                await writer.wait_closed()
            assert worker._session_messages is None
            await owner.close()
            monkeypatch.setenv("PATH", "/wrapper/bin:/usr/bin")
            monkeypatch.setenv("HTTP_PROXY", "http://fixture.invalid")
            monkeypatch.setenv("no_proxy", "localhost")
            monkeypatch.setenv("WRAPPER_TOKEN", "fixture-relay-secret")
            monkeypatch.setenv("CC_REMOTE_SESSION_MESSAGES", "0")
            assert await controller.list_sessions() == []
            bus = worker._session_messages
            assert bus.enabled and bus.gemini_worker and not runtime.admission_paused()
            assert service.environment["PATH"] == "/wrapper/bin:/usr/bin"
            assert service.environment["HTTP_PROXY"] == "http://fixture.invalid"
            assert service.environment["no_proxy"] == "localhost"
            assert "WRAPPER_TOKEN" not in service.environment
            # A later Wrapper can turn the feature off while the worker owns
            # an in-flight receipt. Let it settle without admitting new work.
            source = reference("codex", "some-source")
            target = reference("antigravity", "agy@fixture")
            receipt, _ = bus.store.claim(source, "in-flight", target, "Already submitted", queue=True)
            assert bus.store.begin_delivery(receipt["message_id"])
            bus.active.add(receipt["message_id"])
            await controller.close()
            wrapper.cfg.session_messages_enabled = False
            monkeypatch.delenv("HTTP_PROXY")
            assert await controller.list_sessions() == []
            assert worker._session_messages is bus and not bus.enabled
            assert "HTTP_PROXY" not in service.environment
            with pytest.raises(ValueError, match="disabled"):
                await bus.call("ccr:antigravity:agy@fixture", "list_sessions", {})
            bus.accepted(receipt["message_id"])
            assert bus.store.get(source, "in-flight")["status"] == "accepted"
            await controller.close()
            wrapper.cfg.session_messages_enabled = True
            assert await controller.list_sessions() == []
            assert bus.enabled
        finally:
            await controller.close()
            if not owner.closing:
                await owner.close()
            listener.close()
            await listener.wait_closed()
            await service.close()


@pytest.mark.asyncio
async def test_gemini_controller_waits_for_previous_wrapper_to_release_service(wire):
    machine, _, _, _ = wire
    attaches = []
    commands = []

    async def accept(reader, writer):
        try:
            attach = await read_frame(reader)
            attaches.append(attach)
            if attach["protocol"] != 3:
                await write_frame(writer, {"error": "scope"})
                assert await reader.read() == b""
                return
            if len(attaches) == 1:
                await write_frame(writer, {"error": "occupied"})
                assert await reader.read() == b""
                return
            await write_frame(writer, {"attached": True})
            request = await read_frame(reader)
            commands.append(request["op"])
            await write_frame(writer, {"id": request["id"], "reply": []})
            await reader.read()
        finally:
            writer.close()
            await writer.wait_closed()

    with TemporaryDirectory(prefix="ccr-gemini-", dir="/tmp") as directory:
        path = Path(directory) / "service.sock"
        listener = await asyncio.start_unix_server(accept, str(path))
        path.chmod(0o600)
        controller = GeminiController(path, machine)
        try:
            assert await controller.list_sessions() == []
            assert len(attaches) == 2 and all(frame["op"] == "attach" for frame in attaches)
            assert (await controller.sample_idle())["unavailable"] == "no_sampler"
            await controller.close()
            machine.cfg.antigravity_trusted_workspaces = '["*"]'
            with pytest.raises(AcpError, match="--upgrade") as exc:
                await controller.list_sessions()
            assert exc.value.code == "service_workspace_trust"
            assert attaches[-1]["protocol"] == 4
            assert commands == ["list_sessions"]
        finally:
            await controller.close()
            listener.close()
            await listener.wait_closed()


@pytest.mark.asyncio
async def test_catalog_reopens_one_blank_probe_across_scopes_and_wrapper_restart(wire, tmp_path):
    machine, _, runtime, client = wire
    control = tmp_path / "private-control"
    control.mkdir()
    client.cwd = str(control.resolve())
    other = tmp_path / "other"
    other.mkdir()
    trust_workspaces(machine)
    # The old probe may have been opened in a project. Never reload its ID.
    (runtime.catalog_path.parent / "antigravity-catalog.json").write_text('{"session_id":"old-project-probe"}')
    await machine._handle(GetModels(engine="antigravity", cwd=client.cwd))
    await machine._handle(GetModels(engine="antigravity", cwd=client.cwd, antigravity_model="flash"))
    await machine._handle(GetModels(engine="antigravity", cwd=str(other)))
    runtime = machine._antigravity = AntigravityRuntime(machine)
    runtime.client = client
    client.remote = runtime
    catalog = await machine._handle(GetModels(engine="antigravity", cwd=str(other), antigravity_model="flash"))
    assert catalog.default_model == "neon"
    assert sum(method == "session/new" for method, _ in client.calls) == 1
    loaded = [args for method, args in client.calls if method == "session/load"]
    assert len(loaded) == 2 and len({args["sessionId"] for args in loaded}) == 1
    assert loaded[-1]["sessionId"] != "old-project-probe"
    assert {args["cwd"] for method, args in client.calls if method in {"session/new", "session/load"}} == {client.cwd}
    assert all(not args["mcpServers"] for method, args in client.calls
               if method in {"session/new", "session/load"})
    assert not machine.sessions and not client.prompts and not client.rows


@pytest.mark.asyncio
async def test_cold_load_restores_confirmed_controls_before_publishing(wire, tmp_path):
    machine, transport, runtime, client = wire
    client.capabilities = {
        **client.capabilities, "_meta": {"antigravity": {"systemPrompt": {"append": True}}},
        "sessionCapabilities": {**client.capabilities["sessionCapabilities"], "resume": {}},
    }
    ctx = await new_session(machine, model="flash", antigravity_mode="plan")
    native = ctx.sdk.native_id
    client.controls[native]["effort"] = "extra"
    await client.update(native, "config_option_update", configOptions=client.options(native)["configOptions"])
    await machine._handle(Query(sid=ctx.key, msg_id="seed", prompt="Keep this session"))
    client.prompts[-1][1].set_result({"stopReason": "end_turn"})
    await ctx.turn_task
    launch, = [params for method, params in client.calls if method == "session/new"]
    instructions = launch["_meta"]["antigravity"]["systemPrompt"]["append"]
    assert "ask_user" in instructions and "clickable Markdown links" in instructions
    await runtime.close()
    machine.sessions.clear()

    restarted = machine._antigravity = AntigravityRuntime(machine, launch_factory=lambda: True)
    cold = ScriptedAcp(restarted, tmp_path)
    cold.capabilities = client.capabilities
    cold.controls[native] = {"model": "neon", "mode": "default", "effort": "low"}
    cold.rows, cold.directories = client.rows, client.directories
    restarted.client = cold
    write_native_history(cold, native)
    try:
        get_history = GetHistory(session_id=ctx.key, detail="summary")
        history = await machine._handle(get_history)
        assert history.turns[0].prompt == "saved question"
        assert not cold.calls
        transport.sent.clear()
        await machine._handle(SwitchSession(engine="antigravity", session_id=ctx.key))
        loaded = machine.sessions[ctx.key].sdk
        assert (loaded.model, loaded.effort, loaded.permission_mode) == ("flash", "extra", "plan")
        assert {frame.model for frame in transport.sent if frame.type == "model"} == {"flash"}
        assert {frame.mode for frame in transport.sent if frame.type == "perm"} == {"plan"}
        assert [(params["configId"], params["value"]) for method, params in cold.calls
                if method == "session/set_config_option"] == [
            ("model", "flash"), ("effort", "extra"), ("mode", "plan"),
        ]
        reopened, = [params for method, params in cold.calls if method == "session/resume"]
        assert reopened["_meta"] == launch["_meta"]
        assert reopened["mcpServers"] == []
        assert loaded.tools.directory is None and not loaded.tools.listeners
        assert (await machine._handle(get_history)).revision == history.revision
        assert not any(method == "session/load" for method, _ in cold.calls)
        await machine._handle(Query(sid=ctx.key, msg_id="after-resume", prompt="Continue"))
        cold.prompts[-1][1].set_result({"stopReason": "end_turn"})
        await machine.sessions[ctx.key].turn_task
        replay = await machine._handle(GetHistory(session_id=ctx.key, detail="summary"))
        assert [turn.prompt for turn in replay.turns] == ["saved question", "Continue"]
        assert replay.build_seq > history.build_seq
        hydrated, = [params for method, params in cold.calls if method == "session/load"]
        assert hydrated["_meta"] == reopened["_meta"]
        assert {s["name"] for s in hydrated["mcpServers"]} == {
            loaded.tools.ask_server_name, "cc_remote_artifact_preview",
        }
        local_turn_detail = await machine._handle(GetTurnDetail(
            session_id=ctx.key, turn_id=history.turns[0].id, revision=history.revision,
        ))
        assert local_turn_detail.authoritative and any(
            row.get("text") == "saved answer" for row in local_turn_detail.events)
    finally:
        await restarted.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["timeout", "cancel", "identity", "before_connect"])
async def test_first_prompt_retries_with_fresh_mount_after_failed_load(wire, monkeypatch, tmp_path, failure):
    machine, _, runtime, client = wire
    client.capabilities = {
        **client.capabilities, "_meta": {"antigravity": {"systemPrompt": {"append": True}}},
        "sessionCapabilities": {**client.capabilities["sessionCapabilities"], "resume": {}},
    }
    machine._session_messages = SessionMessages(machine)
    machine._session_messages.set_enabled(True)
    monkeypatch.setattr(chrome_browser, "installed_state", lambda: tmp_path)
    monkeypatch.setattr(desktop_computer, "installed_helper", lambda: tmp_path)
    sibling = await new_session(machine)
    sid = add_saved_conversation(client, _DELETE_NATIVE_ID)
    client.controls[_DELETE_NATIVE_ID] = client.controls["neon"].copy()
    client.directories[_DELETE_NATIVE_ID] = client.cwd
    runtime.control_store.save(sid, {"model": "flash", "thought_level": "extra"})
    ctx = await runtime.context(sid)
    original = ctx.sdk.tools
    sibling_path = Path(sibling.sdk.tools.directory.name) / "computer-lifetime.sock"
    streams = []
    attempts = []
    call = client.call

    async def load(method, params, **kwargs):
        if method == "session/load" and params["sessionId"] == _DELETE_NATIVE_ID:
            servers = params["mcpServers"]
            assert len(servers) == 5
            assert servers[-1]["name"] in params["_meta"]["antigravity"]["systemPrompt"]["append"]
            attempts.append({Path(s["args"][-1]) for s in servers})
            if failure != "before_connect" or len(attempts) > 1:
                for server in servers:
                    streams.append(await asyncio.open_unix_connection(server["args"][-1]))
                assert await asyncio.wait_for(streams[-1][0].readexactly(1), 1) == b"1"
                assert len(ctx.sdk.tools.connections) == 5
            if len(attempts) == 1:
                if failure == "cancel":
                    raise asyncio.CancelledError
                if failure == "identity":
                    return {"sessionId": "wrong-session"}
                raise AcpError("timeout", "no receipt", unknown=True)
        return await call(method, params, **kwargs)

    monkeypatch.setattr(client, "call", load)
    try:
        query = Query(sid=sid, msg_id="first", prompt="Continue")
        if failure == "cancel":
            with pytest.raises(asyncio.CancelledError):
                await machine._handle(query)
        else:
            result = await machine._handle(query)
            assert result.code == ("gemini_identity" if failure == "identity" else "gemini_timeout")
        assert not client.prompts and not runtime.opening
        assert original.closed and not original.connections
        assert all(not path.parent.exists() for path in attempts[0])
        for reader, _ in streams:
            assert await asyncio.wait_for(reader.read(), 1) == b""
        # Late replay frames from the abandoned load are not live changes.
        await client.update(_DELETE_NATIVE_ID, "config_option_update",
                            configOptions=client.options("neon")["configOptions"])
        assert runtime.control_store.get(sid)["model"] == "flash"
        if failure == "before_connect":
            # Queued prompts enter query directly, under the same query lock.
            async with ctx.query_lock:
                await runtime.query(ctx, query.model_copy(update={"msg_id": "queued"}))
        else:
            await machine._handle(query)
        assert len(attempts) == 2 and attempts[0].isdisjoint(attempts[1])
        assert ctx.sdk.tools is not original and ctx.sdk.history_params is None
        assert (ctx.sdk.model, ctx.sdk.effort) == ("flash", "extra")
        assert sibling.sdk.connected and sibling_path.exists()
        (request, reply), = client.prompts
        assert request["sessionId"] == _DELETE_NATIVE_ID
        reply.set_result({"stopReason": "end_turn"})
        await ctx.turn_task
    finally:
        for _, writer in streams:
            writer.close()
            await writer.wait_closed()


@pytest.mark.asyncio
async def test_partial_mount_failure_cleans_listeners_before_retry(wire, monkeypatch):
    machine, _, runtime, client = wire
    client.capabilities = {**client.capabilities, "sessionCapabilities": {
        **client.capabilities["sessionCapabilities"], "resume": {}}}
    sid = add_saved_conversation(client, _DELETE_NATIVE_ID)
    client.controls[_DELETE_NATIVE_ID] = client.controls["neon"].copy()
    client.directories[_DELETE_NATIVE_ID] = client.cwd
    ctx = await runtime.context(sid)
    original = ctx.sdk.tools
    listen = asyncio.start_unix_server

    async def fail_second(callback, **kwargs):
        if original.listeners:
            raise OSError("socket budget exhausted")
        return await listen(callback, **kwargs)

    query = Query(sid=sid, msg_id="first", prompt="Continue")
    with monkeypatch.context() as patch:
        patch.setattr(asyncio, "start_unix_server", fail_second)
        assert (await machine._handle(query)).code == "gemini_tools"
    assert original.closed and not Path(original.directory.name).exists()
    assert not original.listeners[0].is_serving()
    assert all(method != "session/load" for method, _ in client.calls)
    await machine._handle(query)
    (_, reply), = client.prompts
    reply.set_result({"stopReason": "end_turn"})
    await ctx.turn_task


@pytest.mark.asyncio
async def test_browsing_gemini_never_opens_computer_or_tool_listeners(wire, monkeypatch, tmp_path):
    machine, _, runtime, client = wire
    client.capabilities = {**client.capabilities, "sessionCapabilities": {
        **client.capabilities["sessionCapabilities"], "resume": {}}}
    monkeypatch.setattr(desktop_computer, "installed_helper", lambda: tmp_path)
    sid = add_saved_conversation(client, _DELETE_NATIVE_ID)
    client.controls[_DELETE_NATIVE_ID] = client.controls["neon"].copy()
    ctx = await runtime.context(sid)
    tools = ctx.sdk.tools
    assert tools.directory is None and not tools.listeners and not tools.computer_server_name
    assert (await machine._antigravity_idle.sample(machine))["observing"] == {"browse": 1}
    async with runtime.setup_lock:
        await runtime.load_resumed_history(ctx.sdk)
    assert tools.directory and tools.listeners and tools.computer_server_name
    assert (await machine._antigravity_idle.sample(machine))["blocked"] == {"computer": 1}


@pytest.mark.asyncio
async def test_cold_model_picker_does_not_resume_or_evict(wire):
    machine, _, runtime, client = wire
    sid = add_saved_conversation(client, _DELETE_NATIVE_ID)
    resident = await new_session(machine)
    machine.cfg.max_concurrent_sessions = 1
    runtime.control_store.save(sid, {"model": "flash", "thought_level": "extra"})
    client.calls.clear()
    result = await machine._handle(GetModels(engine="antigravity", sid=sid))
    assert result.sid == sid and result.default_model == "flash" and result.models
    assert result.default_effort == "extra"
    options = {item.category: item.current for item in result.antigravity_options}
    assert options["thought_level"] == "extra"
    assert runtime.catalog["flash"][1].effort == "low"
    other = await machine._handle(GetModels(engine="antigravity", sid=sid, antigravity_model="neon"))
    assert other.default_model == "neon" and other.default_effort is None
    selection = {item.category: item.current for item in other.antigravity_options}
    assert selection["model"] == "neon" and "thought_level" not in selection
    assert runtime.control_store.get(sid) == {"model": "flash", "thought_level": "extra"}
    assert (await machine._handle(GetModels(engine="antigravity", sid=sid))).default_effort == "extra"
    assert list(machine.sessions) == [resident.key] and resident.sdk.connected
    assert machine.focused_sid == resident.key
    assert not any(params.get("sessionId") == _DELETE_NATIVE_ID or params.get("mcpServers")
                   for _, params in client.calls)


@pytest.mark.asyncio
async def test_missing_saved_permission_requires_explicit_reselection(wire, monkeypatch):
    machine, transport, runtime, client = wire
    ctx = await new_session(machine, model="flash", antigravity_mode="plan")
    native = ctx.sdk.native_id
    await ctx.sdk.disconnect()
    client.controls[native]["mode"] = "default"
    options = client.options

    def only_default(sid):
        result = options(sid)
        mode = next(row for row in result["configOptions"] if row["category"] == "mode")
        mode["options"] = [choice for choice in mode["options"] if choice["value"] == "default"]
        return result

    monkeypatch.setattr(client, "options", only_default)
    await machine._handle(SwitchSession(engine="antigravity", session_id=ctx.key))
    assert any(frame.type == "notice" and frame.notice_id == "gemini-controls-restore"
               for frame in transport.sent)
    assert runtime.control_store.get(ctx.key)["mode"] == "plan"
    blocked = await machine._handle(Query(sid=ctx.key, msg_id="blocked", prompt="Run something"))
    assert blocked.code == "gemini_controls_restore" and not client.prompts
    await machine._handle(SetAntigravityOption(sid=ctx.key, category="mode", value="default"))
    assert runtime.control_store.get(ctx.key)["mode"] == "default"
    await machine._handle(Query(sid=ctx.key, msg_id="confirmed", prompt="Continue with Default"))
    client.prompts[-1][1].set_result({"stopReason": "end_turn"})
    await ctx.turn_task


@pytest.mark.asyncio
async def test_missing_worktree_history_remains_readable_and_hidden_row_is_reversible(wire, tmp_path):
    machine, _, _, client = wire
    worktree = tmp_path / "removed"
    worktree.mkdir()
    trust_workspaces(machine, worktree)
    ctx = await new_session(machine, cwd=str(worktree))
    await machine._handle(Query(sid=ctx.key, msg_id="old", prompt="old"))
    client.prompts[0][1].set_result({"stopReason": "end_turn"})
    await ctx.turn_task
    await machine._detach_idle_session(ctx.key)
    worktree.rmdir()

    write_native_history(client, ctx.sdk.native_id)
    history = await machine._handle(GetHistory(session_id=ctx.key, detail="summary"))
    assert history.error is None and history.turns[0].prompt == "saved question"
    focus = await machine._handle(SwitchSession(engine="antigravity", session_id=ctx.key))
    assert focus.session_id == ctx.key
    assert machine.sessions[ctx.key].write_state == "read_only"
    rejected = await machine._handle(Query(sid=ctx.key, msg_id="while-removed", prompt="continue"))
    assert rejected.code == "gemini_directory" and len(client.prompts) == 1

    await machine._handle(ArchiveSession(session_id=ctx.key, archived=True, engine="antigravity"))
    assert machine._antigravity.metadata.get(ctx.key).hidden
    assert (await machine._handle(ListSessions(engine="antigravity"))).sessions[0].tag == "archived"
    assert client.rows[ctx.sdk.native_id]["cwd"] == str(worktree.resolve())
    await machine._handle(ArchiveSession(session_id=ctx.key, archived=False, engine="antigravity"))
    assert (await machine._handle(ListSessions(engine="antigravity"))).sessions[0].tag is None
    worktree.mkdir()
    await machine._handle(SwitchSession(engine="antigravity", session_id=ctx.key))
    assert machine.sessions[ctx.key].write_state == "writable"


@pytest.mark.asyncio
async def test_native_file_diffs_accumulate_by_real_path_and_omit_empty_output(wire):
    machine, transport, _, client = wire
    ctx = await new_session(machine)
    await machine._handle(Query(sid=ctx.key, msg_id="edit", prompt="edit files"))
    paths = [f"{ctx.cwd}/a.py", f"{ctx.cwd}/b file.py"]
    for index, path in enumerate(paths):
        native = f"edit-{index}"
        await client.update(ctx.sdk.native_id, "tool_call", toolCallId=native, kind="edit",
                            title=Path(path).name, rawInput={"Path": path}, status="in_progress")
        await client.update(ctx.sdk.native_id, "tool_call_update", toolCallId=native, status="completed",
                            rawOutput={}, content=[{"type": "diff", "path": path,
                                                   "oldText": "before\n", "newText": "after\n"}])
    client.prompts[0][1].set_result({"stopReason": "end_turn"})
    await ctx.turn_task
    summary = [frame for frame in transport.sent if frame.type == "turn_file_changes"][-1].changes
    assert [(row.path, row.additions, row.deletions) for row in summary.files] == [(path, 1, 1) for path in paths]
    results = [frame for frame in transport.sent if frame.type == "tool_result"]
    assert len(results) == 2 and all(result.content == "" for result in results)


@pytest.mark.asyncio
async def test_steer_retains_tool_owner_in_live_events_and_history(wire):
    machine, transport, _, client = wire
    ctx = await new_session(machine)
    await machine._handle(Query(sid=ctx.key, msg_id="original", prompt="edit fixture"))
    await client.update(ctx.sdk.native_id, "tool_call", kind="edit", toolCallId="native-edit", status="in_progress")
    await machine._handle(Steer(sid=ctx.key, msg_id="supplement", prompt="explain",
                                cmd_id="steer", client_id="web"))
    pending = await machine._handle(GetHistory(session_id=ctx.key, detail="summary"))
    tool = next(block for block in pending.turns[0].blocks if block["kind"] == "tool")
    assert pending.turns[0].done and not tool["done"]
    await client.update(ctx.sdk.native_id, "tool_call_update", toolCallId="native-edit",
                        status="completed", rawOutput={"message": "saved"})
    for _, receipt in client.prompts:
        receipt.set_result({"stopReason": "end_turn"})
    await ctx.turn_task
    use, = [frame for frame in transport.sent if frame.type == "tool_use"]
    result, = [frame for frame in transport.sent if frame.type == "tool_result"]
    assert result.tool_use_id == use.tool_use_id and result.turn_id == "original"
    history = await machine._handle(GetHistory(session_id=ctx.key, detail="summary"))
    assert [row.id for row in history.turns] == ["original", "supplement"]
    tool = next(block for block in history.turns[0].blocks if block["kind"] == "tool")
    assert tool["done"] and tool["result"]["status"] == "succeeded"


@pytest.mark.asyncio
async def test_native_background_completion_keeps_exact_tool_owner_after_later_prompt(wire):
    machine, transport, _, client = wire
    ctx = await new_session(machine)
    native = ctx.sdk.native_id
    await machine._handle(Query(sid=ctx.key, msg_id="launch", prompt="Start local fixture"))
    await client.update(native, "tool_call", toolCallId="native-command", name="run_command",
                        title="Native fixture", kind="execute", status="in_progress",
                        rawInput={"CommandLine": "/bin/sleep 1", "toolSummary": "Fixture wait", "IsDaemon": True})
    client.prompts[0][1].set_result({"stopReason": "end_turn"})
    await ctx.turn_task
    assert ctx.state == "idle" and not machine._session_idle(ctx.key, ctx)
    sync = [frame for frame in transport.sent if frame.type == "background_process_sync"][-1]
    assert len(sync.items) == 1
    assert (sync.items[0].turn_id, sync.items[0].command) == ("launch", "/bin/sleep 1")
    running_history = await machine._handle(GetHistory(session_id=ctx.key, detail="summary"))
    assert not next(block for block in running_history.turns[0].blocks if block["kind"] == "tool")["done"]
    await machine._handle(Hello(role="client", client_id="fresh-client"))
    assert any(frame.type == "background_process_sync" and frame.to == "fresh-client"
               and frame.items == sync.items for frame in transport.sent)

    await machine._handle(Query(sid=ctx.key, msg_id="next", prompt="Next question"))
    await client.update(native, "tool_call_update", toolCallId="native-command", status="completed",
                        rawOutput={"output": "Command exited with code 23.", "exit_code": 23})
    result, = [frame for frame in transport.sent if frame.type == "tool_result"]
    assert result.turn_id == "launch" and result.exit_code == 23 and result.is_error
    assert [frame for frame in transport.sent if frame.type == "background_process_sync"][-1].items == []
    assert ctx.state == "running" and ctx.active_msg_id == "next"
    client.prompts[-1][1].set_result({"stopReason": "end_turn"})
    await ctx.turn_task
    history = await machine._handle(GetHistory(session_id=ctx.key, detail="summary"))
    assert [row.id for row in history.turns] == ["launch", "next"]
    command, = [block for block in history.turns[0].blocks if block["kind"] == "tool"]
    assert command["result"]["exit_code"] == 23


@pytest.mark.asyncio
async def test_background_wakeup_preserves_reply_and_approvals_without_another_native_prompt(wire, monkeypatch):
    machine, transport, runtime, client = wire
    monkeypatch.setattr(antigravity_runtime, "_FOLLOWUP_NOTICE_AFTER", .03)
    ctx = await new_session(machine)
    native = ctx.sdk.native_id
    await machine._handle(Query(sid=ctx.key, msg_id="launch", prompt="Start the fixture"))
    await client.update(native, "tool_call", toolCallId="native-command", name="run_command",
                        title="Fixture command", kind="execute", status="in_progress")
    client.prompts[-1][1].set_result({"stopReason": "end_turn"})
    await ctx.turn_task
    assert ctx.state == "idle"

    transport.sent.clear()
    await client.update(native, "tool_call_update", toolCallId="native-command", status="completed",
                        rawOutput={"exit_code": 23})
    result, = [frame for frame in transport.sent if frame.type == "tool_result"]
    assert result.turn_id == "launch" and result.exit_code == 23
    assert ctx.state == "running" and not ctx.sdk.transcript.background
    assert machine._ui_updates.busy_count() == 1

    interaction = asyncio.create_task(runtime.on_request("session/request_permission", 20, {
        "sessionId": native, "toolCall": {"title": "Confirm fixture edit"},
        "options": [{"optionId": "native-allow", "kind": "allow_once", "name": "Allow once"}],
    }))
    async with asyncio.timeout(1):
        while not ctx.pending_asks:
            await asyncio.sleep(.001)
    binding, = [frame for frame in transport.sent if frame.type == "turn_binding"]
    assert binding.autonomous and binding.turn_id != "launch"
    assert ctx.state == "running" and machine._ui_updates.busy_count() == 1
    task = ctx.turn_task
    await asyncio.sleep(.06)
    assert not task.done()
    ask_id, = ctx.pending_asks
    await machine._handle(AnswerQuestion(sid=ctx.key, ask_id=ask_id, answers=["Allow once"]))
    assert (await interaction)["outcome"]["optionId"] == "native-allow"

    await client.update(native, "tool_call", toolCallId="native-edit", name="write_to_file",
                        title="Fixture edit", kind="edit", status="in_progress")
    await asyncio.sleep(.06)
    assert not task.done()
    await client.update(native, "tool_call_update", toolCallId="native-edit", status="completed")
    await client.update(native, "agent_message_chunk", content={"type": "text", "text": "Fixture finished."})
    await asyncio.sleep(.06)
    assert not task.done() and ctx.state == "running" and machine._ui_updates.busy_count() == 1
    assert not any(frame.type == "turn_end" for frame in transport.sent)
    assert len(client.prompts) == 1 and not any(frame.type == "user_msg" for frame in transport.sent)
    page = await machine._handle(GetHistory(session_id=ctx.key, detail="summary"))
    assert [row.id for row in page.turns] == ["launch", binding.turn_id]
    assert page.turns[-1].prompt == ""
    assert any(block.get("text") == "Fixture finished." for block in page.turns[-1].blocks)
    # A missing working directory can make a live session read-only before
    # the engine reports its terminal. Its old turn still has to settle.
    ctx.write_state = "read_only"
    await runtime.on_native_lifecycle(client, native, "stop", "NO_TOOL_CALL")
    await asyncio.wait_for(task, 1)
    end, = [frame for frame in transport.sent if frame.type == "turn_end"]
    assert (end.turn_id, end.result.subtype) == (binding.turn_id, "background_followup")
    assert end.notification_context.engine == "antigravity"
    assert ctx.state == "idle" and machine._ui_updates.busy_count() == 0


@pytest.mark.asyncio
async def test_native_stop_releases_queue_without_closing_other_daemons(wire, monkeypatch):
    machine, transport, runtime, client = wire
    monkeypatch.setattr(antigravity_runtime, "_FOLLOWUP_STOP_SETTLE", .03)
    ctx = await new_session(machine)
    original_handle = ctx.sdk
    native = ctx.sdk.native_id
    await machine._handle(Query(sid=ctx.key, msg_id="launch", prompt="Start two daemons"))
    for tool in ("quick", "slow"):
        await client.update(native, "tool_call", toolCallId=tool, name="run_command",
                            kind="execute", status="in_progress", rawInput={"IsDaemon": True})
    client.prompts[0][1].set_result({"stopReason": "end_turn"})
    await ctx.turn_task
    transport.sent.clear()
    await client.update(native, "tool_call_update", toolCallId="quick", status="completed",
                        rawOutput={"exit_code": 23})
    followup = ctx.active_msg_id
    await machine._handle(Query(sid=ctx.key, msg_id="queued", prompt="Next question",
                                delivery="queue", cmd_id="queue", client_id="browser"))
    await client.update(native, "agent_message_chunk", content={"type": "text", "text": "Early reply"})
    await runtime.on_native_lifecycle(object(), native, "stop", "NO_TOOL_CALL")
    assert ctx.sdk.turn.native_stop is None
    await runtime.on_native_lifecycle(client, native, "stop", "NO_TOOL_CALL")
    await runtime.on_native_lifecycle(client, native, "invoke", "")
    await asyncio.sleep(.06)
    assert len(client.prompts) == 1 and ctx.queued_queries

    await client.update(native, "agent_message_chunk", content={"type": "text", "text": "Final continuation"})
    await runtime.on_native_lifecycle(client, native, "stop", "NO_TOOL_CALL")
    await prompted(client, 2)
    end, = [frame for frame in transport.sent if frame.type == "turn_end"]
    assert end.turn_id == followup and end.result.subtype == "background_followup"
    assert ctx.sdk is original_handle and ctx.active_msg_id == "queued"
    assert list(ctx.sdk.transcript.background) == ["slow"]
    assert not any(method == "session/close" for method, _ in client.calls)
    client.prompts[1][1].set_result({"stopReason": "end_turn"})
    await ctx.turn_task


@pytest.mark.asyncio
async def test_managed_hook_projects_only_lifecycle_fields():
    events = []

    async def receive(*event, **fields):
        events.append((event, fields))

    hooks = AntigravityHooks(receive)
    try:
        _, directory = await hooks.start()
        config = json.loads((Path(directory) / ".agents" / "hooks.json").read_text())
        group, = config.values()
        for kind, extras in (("PreInvocation", {}),
                             ("Stop", {"fullyIdle": False, "terminationReason": "NO_TOOL_CALL"}),
                             ("Stop", {"fullyIdle": False, "terminationReason": "NO_TOOL_CALL", "continuationActive": True}),
                             ("PostToolUse", {"stepIdx": 5, "toolCall": {
                                 "name": "invoke_subagent", "args": {"TypeName": "browser", "Prompt": "private"},
                             }}),
                             ("PostToolUse", {"toolCall": {"name": "send_message", "args": {
                                 "Recipient": "771e9999-e477-4549-b4d7-0393065e1ff1", "Message": "private",
                             }}}),
                             ("Stop", {"fullyIdle": True, "terminationReason": "NO_TOOL_CALL"})):
            handler, = group[kind]
            if kind == "PostToolUse":
                handler, = handler["hooks"]
            args = shlex.split(handler["command"])
            process = await asyncio.create_subprocess_exec(
                *args, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            )
            stdout, _ = await asyncio.wait_for(process.communicate(json.dumps({
                "hookEventName": kind, "conversationId": "fixture",
                "lastUserInput": "private fixture text", **extras,
            }).encode()), 3)
            assert process.returncode == 0 and json.loads(stdout) == {}
        assert events == [
            (("fixture", "invoke", ""), {}),
            (("fixture", "waiting", "NO_TOOL_CALL"), {}),
            (("fixture", "subagent", ""), {"step": 5, "title": "浏览器子代理"}),
            (("fixture", "subagent_message", ""), {"recipient": "771e9999-e477-4549-b4d7-0393065e1ff1"}),
            (("fixture", "stop", "NO_TOOL_CALL"), {}),
        ]
    finally:
        await hooks.close()
    process = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE)
    stdout, _ = await asyncio.wait_for(process.communicate(), 3)
    assert process.returncode == 0 and json.loads(stdout) == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("chunk_kind", ["agent_thought_chunk", "agent_message_chunk"])
async def test_background_silence_keeps_queued_input_out_of_the_old_native_stream(wire, monkeypatch, chunk_kind):
    machine, transport, _, client = wire
    monkeypatch.setattr(antigravity_runtime, "_FOLLOWUP_NOTICE_AFTER", .03)
    ctx, other = await new_session(machine), await new_session(machine)
    native = ctx.sdk.native_id
    await machine._handle(Query(sid=ctx.key, msg_id="launch", prompt="Start a daemon fixture"))
    await client.update(native, "tool_call", toolCallId="detached", name="run_command", kind="execute",
                        status="in_progress", rawInput={"IsDaemon": True})
    client.prompts[0][1].set_result({"stopReason": "end_turn"})
    await ctx.turn_task
    transport.sent.clear()
    await client.update(native, "tool_call_update", toolCallId="detached", status="completed",
                        rawOutput={"exit_code": 0})
    followup_id = ctx.active_msg_id
    await machine._handle(Query(sid=ctx.key, msg_id="queue", prompt="Independent question",
                                delivery="queue", cmd_id="queue", client_id="browser"))
    # Even before the first native output the queue cannot take the stream.
    await asyncio.sleep(.06)
    assert len(client.prompts) == 1 and ctx.queued_queries[0].msg_id == "queue"
    await client.update(native, chunk_kind, content={"type": "text", "text": "Original continuation"})
    await asyncio.sleep(.06)
    await client.update(native, "agent_message_chunk", content={"type": "text", "text": "Late output"})
    late, = [frame for frame in transport.sent if frame.type == "delta" and frame.text == "Late output"]
    assert late.turn_id == followup_id and not any(frame.type == "turn_end" for frame in transport.sent)
    await machine._handle(Query(sid=other.key, msg_id="other", prompt="Run another session"))

    old = ctx.sdk
    assert await machine._handle(Interrupt(sid=ctx.key, cmd_id="stop-followup", client_id="browser")) is None
    await prompted(client, 3)
    assert ctx.sdk is not old and ctx.active_msg_id == "queue" and other.active_msg_id == "other"
    assert [args["sessionId"] for method, args in client.calls if method == "session/close"] == [native]
    done, = [frame for frame in transport.sent if frame.type == "turn_end"]
    assert (done.turn_id, done.result.subtype) == (followup_id, "interrupted")
    for index, target in ((1, other), (2, ctx)):
        client.prompts[index][1].set_result({"stopReason": "end_turn"})
        await target.turn_task


@pytest.mark.asyncio
async def test_native_followup_wins_before_a_new_prompt_is_written(wire):
    machine, transport, _, client = wire
    ctx = await new_session(machine)
    submit = client.submit

    async def raced_submit(method, args, *, guard):
        await client.update(ctx.sdk.native_id, "agent_message_chunk",
                            content={"type": "text", "text": "Native follow-up"})
        return await submit(method, args, guard=guard)

    client.submit = raced_submit
    query = Query(sid=ctx.key, msg_id="overlap", prompt="New human question")
    rejection = await machine._handle(query)
    assert rejection.code == protocol.ERR_BUSY and not client.prompts
    assert any(frame.type == "delta" and frame.text == "Native follow-up" for frame in transport.sent)
    client.submit = submit
    await machine._handle(Interrupt(sid=ctx.key, cmd_id="stop-followup"))
    await machine._handle(query)
    assert len(client.prompts) == 1
    client.prompts[-1][1].set_result({"stopReason": "end_turn"})
    await ctx.turn_task


@pytest.mark.asyncio
async def test_native_schedule_visibility_is_independent_of_subagent_dispatch(wire):
    machine, transport, _, client = wire
    ctx = await new_session(machine)
    native = ctx.sdk.native_id
    await machine._handle(Query(sid=ctx.key, msg_id="parent", prompt="Run fixture tools"))
    child_args = {"Role": "Fixture reader", "Prompt": "Read notes", "TypeName": "fixture-reader"}
    await client.update(native, "tool_call", toolCallId="child", name="invoke_subagent", kind="other",
                        status="in_progress", rawInput=child_args)
    await client.update(native, "tool_call_update", toolCallId="child", status="completed")
    child, = [frame for frame in transport.sent if frame.type == "tool_use"]
    assert child.title == "派发子代理 · Fixture reader" and child.category == "agent"
    assert child.input == child_args and not ctx.sdk.transcript.background

    timer_args = {"DurationSeconds": 12, "Prompt": "Read the fixture again", "TimerCondition": "never"}
    await client.update(native, "tool_call", toolCallId="wake", name="schedule", kind="other",
                        status="in_progress", rawInput=timer_args)
    timer = [frame for frame in transport.sent if frame.type == "tool_use"][-1]
    sync, = [frame for frame in transport.sent if frame.type == "background_process_sync"]
    item, = sync.items
    assert timer.input == timer_args and timer.background
    assert (item.item_id, item.turn_id, item.title, item.summary) == (
        timer.tool_use_id, "parent", "定时任务", "Read the fixture again")
    assert ctx.state == "running"
    await client.update(native, "tool_call_update", toolCallId="wake", status="completed")
    done = [frame for frame in transport.sent if frame.type == "tool_result"][-1]
    assert done.tool_use_id == timer.tool_use_id and done.turn_id == "parent" and done.background
    assert [frame for frame in transport.sent if frame.type == "background_process_sync"][-1].items == []
    client.prompts[-1][1].set_result({"stopReason": "end_turn"})
    await ctx.turn_task


async def dispatch_browser_fixture(ctx, client, runtime, home):
    parent = ctx.sdk.native_id
    child = "771e9999-e477-4549-b4d7-0393065e1ff1"
    client.launch = SimpleNamespace(default_model="neon", environment={"HOME": str(home)})
    await runtime.on_native_lifecycle(client, parent, "subagent", "", step=2, title="浏览器子代理")
    await runtime.on_native_lifecycle(client, child, "invoke", "")
    path = home / ".gemini/antigravity-cli/brain" / parent / ".system_generated/logs/transcript.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({
        "type": "GENERIC", "step_index": 2,
        "content": 'Completed At: now\nCreated the following subagent:\n'
                   + json.dumps({"conversationId": child}) + "\nOther output",
    }) + "\n")
    await runtime.on_native_lifecycle(client, parent, "invoke", "")
    return child


@pytest.mark.asyncio
async def test_native_child_detail_is_parent_bound_and_does_not_open_acp(wire, tmp_path):
    machine, transport, _, client = wire
    parent, child = _DELETE_NATIVE_ID, _KEEP_NATIVE_ID
    client.launch = SimpleNamespace(environment={"HOME": str(tmp_path)})
    brain = tmp_path / ".gemini/antigravity-cli/brain"
    for native, rows in (
        (parent, [{"type": "GENERIC", "step_index": 4,
                   "content": "Completed At: now\nCreated the following subagent:\n"
                              + json.dumps({"conversationId": child})}]),
        (child, [{"type": "SYSTEM_MESSAGE", "step_index": 0, "content": "private instructions"},
                 {"type": "PLANNER_RESPONSE", "step_index": 1, "thinking": "Check the fixture.",
                  "tool_calls": [{"name": "read_file", "args": {"Path": "example.txt"}}]},
                 {"type": "PLANNER_RESPONSE", "step_index": 2, "content": "Child report."}]),
    ):
        transcript = brain / native / ".system_generated/logs/transcript.jsonl"
        transcript.parent.mkdir(parents=True)
        transcript.write_text("".join(json.dumps(row) + "\n" for row in rows))
    run_id = event_id("agy-subagent", parent, child)
    cmd = GetAgentDetail(session_id=f"agy@{parent}", run_id=run_id, client_id="browser",
                         request_id="details", limit=2)
    detail = await machine._handle(cmd)
    assert detail.authoritative and detail.to == "browser" and detail.request_id == "details"
    assert detail.has_more and detail.oldest_cursor
    assert any(e.get("text") == "Child report." for e in detail.events)
    earlier = await machine._handle(cmd.model_copy(update={
        "before": detail.oldest_cursor, "revision": detail.revision, "detail_revision": detail.detail_revision,
    }))
    assert any(e.get("text") == "Check the fixture." for e in earlier.events)
    assert earlier.has_newer and earlier.newer_cursor
    latest = await machine._handle(cmd.model_copy(update={
        "before": earlier.newer_cursor, "revision": detail.revision, "detail_revision": detail.detail_revision,
    }))
    assert latest.authoritative and latest.events == detail.events and not latest.has_newer
    assert "private instructions" not in detail.model_dump_json() + earlier.model_dump_json()
    denied = await machine._handle(cmd.model_copy(update={"session_id": f"agy@{child}"}))
    assert not denied.authoritative and not denied.events
    assert not client.calls
    assert all(e.to == "browser" for e in transport.sent if e.type == "agent_detail")


@pytest.mark.asyncio
async def test_native_child_detail_rejects_cursor_after_transcript_window_shifts(wire, tmp_path):
    machine, _, _, client = wire
    parent, child = _DELETE_NATIVE_ID, _KEEP_NATIVE_ID
    client.launch = SimpleNamespace(environment={"HOME": str(tmp_path)})
    brain = tmp_path / ".gemini/antigravity-cli/brain"
    parent_log = brain / parent / ".system_generated/logs/transcript.jsonl"
    parent_log.parent.mkdir(parents=True)
    parent_log.write_text(json.dumps({
        "type": "GENERIC", "step_index": 1,
        "content": "Completed At: now\nCreated the following subagent:\n"
                   + json.dumps({"conversationId": child}),
    }) + "\n")
    child_log = brain / child / ".system_generated/logs/transcript.jsonl"
    child_log.parent.mkdir(parents=True)

    def row(step):
        return json.dumps({"type": "PLANNER_RESPONSE", "step_index": step, "content": f"step-{step}"}) + "\n"

    child_log.write_text("".join(row(step) for step in range(512)))
    cmd = GetAgentDetail(session_id=f"agy@{parent}", run_id=event_id("agy-subagent", parent, child),
                         client_id="browser", request_id="latest")
    detail = await machine._handle(cmd)
    assert detail.authoritative and detail.oldest_cursor
    older = cmd.model_copy(update={
        "request_id": "earlier", "before": detail.oldest_cursor,
        "revision": detail.revision, "detail_revision": detail.detail_revision,
    })
    page = await machine._handle(older)
    assert page.authoritative and page.detail_revision == detail.detail_revision
    assert [event["text"] for event in page.events if event["type"] == "delta"] == [
        f"step-{step}" for step in range(128, 320)
    ]

    with child_log.open("a") as stream:
        stream.write(row(512))
    stale = await machine._handle(older)
    assert (stale.request_id, stale.to, stale.before) == ("earlier", "browser", detail.oldest_cursor)
    assert not stale.authoritative and not stale.events
    assert stale.error
    unbound = await machine._handle(older.model_copy(update={"detail_revision": None}))
    assert not unbound.authoritative and not unbound.events

    refreshed = await machine._handle(cmd)
    assert refreshed.authoritative and refreshed.detail_revision != detail.detail_revision
    new_page = await machine._handle(older.model_copy(update={
        "before": refreshed.oldest_cursor, "detail_revision": refreshed.detail_revision,
    }))
    assert new_page.authoritative
    assert [event["text"] for event in new_page.events if event["type"] == "delta"] == [
        f"step-{step}" for step in range(129, 321)
    ]
    assert any(event.get("text") == "step-512" for event in refreshed.events)
    assert not client.calls


@pytest.mark.asyncio
async def test_native_child_idle_reconciles_without_stop_hook(wire, tmp_path, monkeypatch):
    machine, transport, runtime, client = wire
    monkeypatch.setattr(antigravity_runtime, "_SUBAGENT_REFRESH_INTERVAL", .02)
    ctx = await new_session(machine)
    parent = ctx.sdk.native_id
    await machine._handle(Query(sid=ctx.key, msg_id="old", prompt="Dispatch browser"))
    child = await dispatch_browser_fixture(ctx, client, runtime, tmp_path)
    await runtime.on_native_lifecycle(client, parent, "waiting", "NO_TOOL_CALL")
    assert runtime.can_send_while_waiting(ctx)
    path = tmp_path / ".gemini/antigravity-cli/conversation_summaries.db"
    db = sqlite3.connect(path)
    try:
        db.execute("CREATE TABLE conversation_summaries (conversation_id, parent_conversation_id, status, "
                   "not_fully_idle, killed, last_modified_time)")
        stamp = datetime.fromtimestamp(time.time() - 30, timezone.utc).isoformat()
        db.execute("INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?)",
                   (child, parent, "CASCADE_RUN_STATUS_IDLE", 0, 0, stamp))
        db.commit()
        await asyncio.sleep(.08)
        assert ctx.sdk.has_running_subagents, "An older invocation's idle state cannot retire the current child"
        db.execute("UPDATE conversation_summaries SET last_modified_time = ?",
                   (datetime.now(timezone.utc).isoformat(),))
        db.commit()
        await asyncio.wait_for(ctx.sdk.subagent_refresh, 1)
        assert not ctx.sdk.has_running_subagents
        assert [e.items for e in transport.sent if e.type == "background_process_sync"][-1] == []
        assert any(e.type == "process" and e.status == "succeeded" and e.turn_id == "old" for e in transport.sent)
        assert runtime.waiting_state(ctx) is not None
        assert not any(e.type == "turn_end" for e in transport.sent)
        await runtime.on_native_lifecycle(client, parent, "invoke", "")
        assert runtime.waiting_state(ctx) is None
        client.prompts[0][1].set_result({"stopReason": "end_turn"})
        await ctx.turn_task
    finally:
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("queued", [False, True])
async def test_gemini_background_wait_hands_off_at_native_receipt(wire, tmp_path, queued):
    machine, transport, runtime, client = wire
    ctx = await new_session(machine)
    parent = ctx.sdk.native_id
    await machine._handle(Query(sid=ctx.key, msg_id="old", prompt="Dispatch browser"))
    child = await dispatch_browser_fixture(ctx, client, runtime, tmp_path)
    next_query = Query(sid=ctx.key, msg_id="next", prompt="Another question")
    if queued:
        await machine._handle(next_query.model_copy(update={"delivery": "queue"}))
        assert len(client.prompts) == 1
    await client.update(parent, "agent_message_chunk", content={"type": "text", "text": "Waiting for browser"})
    await runtime.on_native_lifecycle(client, parent, "waiting", "NO_TOOL_CALL")
    latest = [event for event in transport.sent if event.type == "state"][-1]
    assert (latest.state, latest.phase, latest.msg_id) == ("running", "waiting", "old")
    job, = [event for event in transport.sent if event.type == "background_process_sync"][-1].items
    assert (job.kind, job.title, job.turn_id) == ("agent", "浏览器子代理", "old")
    if not queued:
        await machine._handle(Hello(role="client", client_id="fresh"))
        assert any(e.type == "state" and e.to == "fresh" and e.phase == "waiting" for e in transport.sent)
        await machine._handle(Interrupt(sid=ctx.key))
        assert not any(method == "session/cancel" for method, _ in client.calls)
        await machine._handle(next_query)
    await prompted(client, 2)
    assert ctx.active_msg_id == "old" and ctx.sdk.handoff is not None
    # A callback that beats the old RPC receipt still belongs to the old row.
    await client.update(parent, "agent_message_chunk", content={"type": "text", "text": "Browser result"})
    client.prompts[0][1].set_result({"stopReason": "end_turn"})
    # The ACP reader can immediately deliver the new chunk before the waiter
    # is scheduled. The echo and TurnBinding must still precede this chunk.
    await asyncio.wait_for(client.update(parent, "agent_message_chunk",
        content={"type": "text", "text": "Answer to next question"}), 1)
    assert ctx.active_msg_id == "next"
    live = [event for event in transport.sent if event.to is None]
    assert [event.msg_id for event in live if event.type == "user_msg"] == ["old", "next"]
    assert [(event.turn_id, event.text) for event in live if event.type == "delta"] == [
        ("old", "Waiting for browser"), ("old", "Browser result"), ("next", "Answer to next question"),
    ]
    assert [event.turn_id for event in transport.sent if event.type == "turn_end"] == ["old"]
    assert ctx.sdk.has_running_subagents
    await runtime.on_native_lifecycle(client, child, "stop", "NO_TOOL_CALL")
    assert [event for event in transport.sent if event.type == "background_process_sync"][-1].items == []
    client.prompts[1][1].set_result({"stopReason": "end_turn"})
    await ctx.turn_task
    assert [event.turn_id for event in transport.sent if event.type == "turn_end"] == ["old", "next"]
    assert ctx.state == "idle"


@pytest.mark.asyncio
@pytest.mark.parametrize(("restored", "both_settled"), [(False, False), (True, False), (True, True)])
async def test_gemini_reuses_child_id_and_recovers_from_handoff_rejection(wire, tmp_path, restored, both_settled):
    machine, transport, runtime, client = wire
    ctx = await new_session(machine)
    parent = ctx.sdk.native_id
    await machine._handle(Query(sid=ctx.key, msg_id="old", prompt="Dispatch browser"))
    child = await dispatch_browser_fixture(ctx, client, runtime, tmp_path)
    await runtime.on_native_lifecycle(client, child, "stop", "NO_TOOL_CALL")
    client.prompts[0][1].set_result({"stopReason": "end_turn"})
    await ctx.turn_task
    if restored:
        ctx.sdk.subagents.clear()
    await machine._handle(Query(sid=ctx.key, msg_id="wake", prompt="Ask browser to resume"))
    await runtime.on_native_lifecycle(client, parent, "subagent_message", "",
                                      recipient="bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")
    assert not ctx.sdk.has_running_subagents
    await runtime.on_native_lifecycle(client, parent, "subagent_message", "", recipient=child)
    await runtime.on_native_lifecycle(client, child, "invoke", "")
    await runtime.on_native_lifecycle(client, child, "invoke", "")
    syncs = [event.items for event in transport.sent if event.type == "background_process_sync" and event.items]
    assert len(syncs) == 2
    assert [item.item_id for (item,) in syncs] == [syncs[0][0].item_id] * 2
    assert syncs[1][0].turn_id == "wake"
    await runtime.on_native_lifecycle(client, parent, "waiting", "NO_TOOL_CALL")
    await machine._handle(Query(sid=ctx.key, msg_id="rejected", prompt="Another question"))
    client.prompts[2][1].set_exception(AcpError("rejected", "Fixture refusal"))
    if both_settled:
        client.prompts[1][1].set_result({"stopReason": "end_turn"})
        await ctx.turn_task
    async with asyncio.timeout(1):
        while ctx.sdk.handoff is not None:
            await asyncio.sleep(.001)
    assert runtime.can_send_while_waiting(ctx) == (not both_settled)
    assert any(event.type == "error" and event.msg_id == "rejected" for event in transport.sent)
    assert not any(event.type == "user_msg" and event.msg_id == "rejected" for event in transport.sent)
    await runtime.on_native_lifecycle(client, child, "stop", "NO_TOOL_CALL")
    if not both_settled:
        client.prompts[1][1].set_result({"stopReason": "end_turn"})
        await ctx.turn_task


@pytest.mark.asyncio
async def test_gemini_queues_input_when_subagent_receipt_wins_the_write_race(wire, tmp_path):
    machine, transport, runtime, client = wire
    ctx = await new_session(machine)
    parent = ctx.sdk.native_id
    await machine._handle(Query(sid=ctx.key, msg_id="old", prompt="Dispatch browser"))
    child = await dispatch_browser_fixture(ctx, client, runtime, tmp_path)
    await runtime.on_native_lifecycle(client, parent, "waiting", "NO_TOOL_CALL")
    submit = client.submit

    async def racing_submit(method, params, *, guard):
        await runtime.on_native_lifecycle(client, parent, "invoke", "")
        return await submit(method, params, guard=guard)

    client.submit = racing_submit
    await machine._handle(Query(sid=ctx.key, msg_id="next", prompt="Follow-up"))
    assert [query.msg_id for query in ctx.queued_queries] == ["next"]
    assert len(client.prompts) == 1
    assert not any(event.type == "error" and event.msg_id == "next" for event in transport.sent)
    client.submit = submit
    await client.update(parent, "agent_message_chunk", content={"type": "text", "text": "Browser result"})
    await runtime.on_native_lifecycle(client, child, "stop", "NO_TOOL_CALL")
    client.prompts[0][1].set_result({"stopReason": "end_turn"})
    await prompted(client, 2)
    client.prompts[1][1].set_result({"stopReason": "end_turn"})
    await ctx.turn_task
    assert [event.msg_id for event in transport.sent if event.type == "user_msg"] == ["old", "next"]
    assert [(event.turn_id, event.text) for event in transport.sent if event.type == "delta"] == [
        ("old", "Browser result"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("next_prompt_active", [False, True])
async def test_acp_eof_retires_background_on_its_original_turn(wire, next_prompt_active):
    machine, transport, runtime, client = wire
    ctx = await new_session(machine)
    await machine._handle(Query(sid=ctx.key, msg_id="launch", prompt="Start fixture"))
    await client.update(ctx.sdk.native_id, "tool_call", toolCallId="native-command", name="run_command",
                        title="Fixture command", kind="execute", status="in_progress")
    client.prompts[-1][1].set_result({"stopReason": "end_turn"})
    await ctx.turn_task
    assert ctx.sdk.transcript.background

    stream = asyncio.StreamReader()
    acp = AcpClient(AntigravityLaunch("/fake/agy", {}), runtime.on_update,
                    runtime.on_request, on_disconnect=runtime.on_disconnect)
    acp.process = SimpleNamespace(stdout=stream, returncode=None)
    turn_task = None
    if next_prompt_active:
        await machine._handle(Query(sid=ctx.key, msg_id="next", prompt="Next question"))
        acp.pending[1] = client.prompts[-1][1]
        turn_task = ctx.turn_task
    ctx.sdk.client = acp
    transport.sent.clear()
    acp.reader = asyncio.create_task(acp._read())
    stream.feed_eof()
    await acp.reader
    if turn_task:
        await turn_task

    assert ctx.state == "idle" and ctx.write_state == "read_only"
    state, = [frame for frame in transport.sent if frame.type == "antigravity_state"]
    assert not state.connected
    result, = [frame for frame in transport.sent if frame.type == "tool_result"]
    assert result.turn_id == "launch" and result.status == "unknown" and result.background
    sync, = [frame for frame in transport.sent if frame.type == "background_process_sync"]
    assert sync.items == []
    page = await machine._handle(GetHistory(session_id=ctx.key, detail="summary"))
    command, = [block for block in page.turns[0].blocks if block["kind"] == "tool"]
    assert command["done"] and command["result"]["status"] == "unknown"


@pytest.mark.asyncio
async def test_forced_stop_closes_only_the_target_and_reopens_it(wire, monkeypatch):
    machine, _, _, client = wire
    monkeypatch.setattr(antigravity_runtime, "_CANCEL_TIMEOUT", 0.04)

    async def ignore_cancel(method, args):
        client.calls.append((method, args))

    client.notify = ignore_cancel
    ctx, other = await new_session(machine), await new_session(machine)
    await machine._handle(Query(sid=ctx.key, msg_id="first", prompt="first"))
    await machine._handle(Query(sid=other.key, msg_id="other", prompt="other"))
    signal = await machine._handle(Interrupt(sid=ctx.key, cmd_id="ordinary"))
    assert signal.code == "gemini_cancel_pending" and ctx.state == "draining"
    previous = ctx.sdk
    await machine._handle(Interrupt(sid=ctx.key, cmd_id="forced"))
    assert ctx.state == "idle" and ctx.sdk is not previous and ctx.sdk.connected
    assert other.state == "running" and not client.prompts[1][1].done()
    assert [args["sessionId"] for method, args in client.calls if method == "session/close"] == [previous.native_id]
    assert len(client.prompts) == 2
    await machine._handle(Query(sid=ctx.key, msg_id="next", prompt="next"))
    await machine._handle(Interrupt(sid=ctx.key, cmd_id="forced"))
    assert len(client.prompts) == 3 and ctx.state == "running"
    for target, index in ((ctx, 2), (other, 1)):
        client.prompts[index][1].set_result({"stopReason": "end_turn"})
        await target.turn_task


@pytest.mark.asyncio
async def test_force_stop_restarts_hung_transport_only_after_other_turn_settles(wire, monkeypatch):
    machine, _, runtime, client = wire
    monkeypatch.setattr(antigravity_runtime, "_CANCEL_TIMEOUT", 0.03)
    monkeypatch.setattr(antigravity_runtime, "_CLOSE_TIMEOUT", 0.02)
    original_call = client.call

    async def hang_close(method, args):
        if method == "session/close":
            await asyncio.Future()
        return await original_call(method, args)

    async def ignore_cancel(method, args):
        client.calls.append((method, args))

    client.call = hang_close
    client.notify = ignore_cancel
    ctx, other = await new_session(machine), await new_session(machine)
    await machine._handle(Query(sid=ctx.key, msg_id="stranded", prompt="stranded"))
    await machine._handle(Query(sid=other.key, msg_id="live", prompt="live"))
    replacement = ScriptedAcp(runtime, client.cwd)
    replacement.controls.update(client.controls)
    replacement.rows.update(client.rows)

    async def connect():
        if runtime.client is None:
            runtime.client = replacement
        return runtime.client

    runtime.connection = connect
    await machine._handle(Interrupt(sid=ctx.key, cmd_id="ordinary"))
    still_waiting = await machine._handle(Interrupt(sid=ctx.key, cmd_id="force-blocked"))
    assert still_waiting.code == "gemini_cancel_pending" and client.running
    assert ctx.state == "draining" and other.state == "running"
    client.prompts[1][1].set_result({"stopReason": "end_turn"})
    await other.turn_task
    await machine._handle(Interrupt(sid=ctx.key, cmd_id="force-restart"))
    assert not client.running and runtime.client is replacement
    assert ctx.state == "idle" and ctx.sdk.client is replacement and ctx.sdk.connected
    assert not replacement.prompts and len(client.prompts) == 2


@pytest.mark.asyncio
async def test_rpc_diagnostics_keep_error_code_without_native_secret():
    async def noop(*_args):
        return None

    client = AcpClient(AntigravityLaunch("/fake/agy", {}), noop, noop)
    receipt = asyncio.get_running_loop().create_future()
    client.pending[1] = receipt
    await client._receive({"id": 1, "error": {"code": -32602, "message": "private gateway key"}})
    with pytest.raises(AcpError, match=r"ACP -32602.*acp-\*\.log") as failure:
        await receipt
    assert "private gateway key" not in str(failure.value)


@pytest.mark.asyncio
async def test_steer_receipt_owns_queue_until_all_native_requests_finish(wire):
    machine, transport, _, client = wire
    ctx = await new_session(machine)
    await machine._handle(Query(sid=ctx.key, msg_id="first", prompt="first"))
    client.rows.clear()  # Native listing may lag the first prompt.
    rows = (await machine._handle(ListSessions(engine="antigravity"))).sessions
    assert [(row.session_id, row.state) for row in rows] == [(ctx.key, "running")]
    await machine._handle(Query(sid=ctx.key, msg_id="queue", prompt="queue", delivery="queue",
                                cmd_id="queue-cmd", client_id="browser"))
    await machine._handle(Steer(sid=ctx.key, msg_id="steer", prompt="steer",
                                cmd_id="steer-cmd", client_id="browser"))
    client.prompts[0][1].set_result({"stopReason": "end_turn"})
    await asyncio.sleep(0)
    assert ctx.state == "running" and len(client.prompts) == 2
    assert any(frame.type == "turn_steered" and frame.msg_id == "steer" for frame in transport.sent)

    client.prompts[1][1].set_result({"stopReason": "end_turn"})
    await prompted(client, 3)
    assert client.prompts[2][0]["prompt"][0]["text"] == "queue"
    await machine._handle(Interrupt(sid=ctx.key, cmd_id="stop", client_id="browser"))
    assert ctx.state == "idle" and any(
        frame.type == "turn_end" and frame.result.subtype == "interrupted" for frame in transport.sent)


@pytest.mark.asyncio
async def test_permission_reply_is_bound_to_native_request_and_survives_hello(wire):
    machine, transport, runtime, client = wire
    ctx = await new_session(machine)
    await machine._handle(Query(sid=ctx.key, msg_id="permission", prompt="permission"))
    path = str(Path(ctx.cwd) / "note.txt")
    interaction = asyncio.create_task(runtime.on_request("session/request_permission", 19, {
        "sessionId": ctx.sdk.native_id,
        "toolCall": {"title": "File note.txt", "rawInput": {"Path": "note.txt"},
                     "content": [{"type": "diff", "path": path, "oldText": "before\n", "newText": "after\n"}]},
        "options": [{"optionId": "approve", "kind": "allow_once", "name": "Allow once"},
                    {"optionId": "deny", "kind": "reject_once", "name": "Deny"}],
    }))
    async with asyncio.timeout(1):
        while not ctx.pending_asks:
            await asyncio.sleep(0)
    ask_id, = ctx.pending_asks
    assert path in ctx.pending_asks[ask_id].event.question
    await machine._handle(Hello(role="client", client_id="fresh", discover_engines=True, cursors={ctx.key: ctx.seq},
                                generations={ctx.key: machine.instance_id}))
    replay = next(frame for frame in transport.sent if frame.type == "ask_user" and frame.to == "fresh")
    assert replay.ask_id == ask_id and "-before\n+after" in deserialize(serialize(replay)).approval_diff
    assert transport.sent[-1].type == "antigravity_availability"
    assert transport.sent[-1].enabled and transport.sent[-1].to == "fresh"
    await machine._handle(AnswerQuestion(sid=ctx.key, ask_id="unrelated", answers=["Allow once"], client_id="fresh"))
    assert not interaction.done()
    await machine._handle(AnswerQuestion(sid=ctx.key, ask_id=ask_id, answers=["Allow once"], client_id="fresh"))
    assert await interaction == {"outcome": {"outcome": "selected", "optionId": "approve"}}
    client.prompts[0][1].set_result({"stopReason": "end_turn"})
    await ctx.turn_task


@pytest.mark.asyncio
async def test_ambiguous_prompt_is_never_resubmitted_after_recovery(wire):
    machine, transport, runtime, client = wire
    ctx = await new_session(machine)
    query = Query(sid=ctx.key, msg_id="ambiguous", prompt="do it", owner_id="owner")
    await machine._handle(query)
    client.prompts[0][1].set_exception(AcpError("offline", "unknown", unknown=True))
    await ctx.turn_task
    # Replace the adapter to model a recovered Wrapper with only its durable
    # intent ledger remaining. The prior native prompt could have succeeded.
    recovered = machine._antigravity = AntigravityRuntime(machine, launch_factory=lambda: True)
    recovered.client = client
    duplicate = await machine._handle(query.model_copy(update={"client_id": "browser-b"}))
    assert duplicate.code == "gemini_outcome_unknown"
    assert len(client.prompts) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["accept", "decline", "cancel"])
async def test_native_elicitation_uses_form_answers_and_explicit_actions(wire, action):
    machine, _, runtime, client = wire
    ctx = await new_session(machine)
    await machine._handle(Query(sid=ctx.key, msg_id="form", prompt="form"))
    interaction = asyncio.create_task(runtime.on_request("elicitation/create", "form-request", {
        "sessionId": ctx.sdk.native_id, "mode": "form", "message": "How should we proceed?",
        "requestedSchema": {"type": "object", "properties": {
            "scope": {"type": "string", "enum": ["small", "full"]},
            "notes": {"type": "string"},
        }},
    }))
    async with asyncio.timeout(1):
        while not ctx.pending_asks:
            await asyncio.sleep(0)
    ask_id, = ctx.pending_asks
    assert ctx.pending_asks[ask_id].event.dismiss_actions == ["decline", "cancel"]
    fields = {"answers": ["small", "Use the existing directory."]} if action == "accept" else {"action": action}
    await machine._handle(AnswerQuestion(sid=ctx.key, ask_id=ask_id, **fields))
    expected = {"action": action}
    if action == "accept":
        expected["content"] = {"scope": "small", "notes": "Use the existing directory."}
    assert await interaction == expected
    client.prompts[0][1].set_result({"stopReason": "end_turn"})
    await ctx.turn_task


@pytest.mark.asyncio
async def test_browser_mcp_is_bound_to_the_active_gemini_session(wire, monkeypatch, tmp_path):
    machine, _, runtime, acp = wire
    monkeypatch.setattr(chrome_browser, "installed_state", lambda: tmp_path)
    owned = set()

    async def browser_call(state, owner, tool, args):
        assert state == tmp_path
        if tool == "browser_open":
            if args.get("reuse_existing_tab") and owner not in owned:
                raise ValueError("The task tab was lost or closed")
            owned.add(owner)
            return {"url": args["url"]}
        if owner not in owned:
            raise ValueError("No owned task tab")
        return {"title": "Signed-in fixture page"}

    monkeypatch.setattr(chrome_browser, "browser_call", browser_call)
    first, second = await new_session(machine), await new_session(machine)
    mounts = [next(s for s in params["mcpServers"] if s["name"].startswith("cc_remote_browser_"))
              for method, params in acp.calls if method == "session/new"]
    assert len(mounts) == 2 and mounts[0]["name"] != mounts[1]["name"]
    assert mounts[0]["args"][-1] != mounts[1]["args"][-1]

    async with AsyncExitStack() as stack, asyncio.timeout(8):
        clients = []
        for mount in mounts:
            reader, writer = await stack.enter_async_context(stdio_client(
                StdioServerParameters(command=mount["command"], args=mount["args"])))
            client = await stack.enter_async_context(ClientSession(reader, writer))
            await client.initialize()
            assert {t.name for t in (await client.list_tools()).tools} == chrome_browser.TOOL_NAMES
            clients.append(client)
        owner, other = clients
        assert (await owner.call_tool("browser_open", {"url": "https://example.test"})).isError
        for idx, ctx in enumerate((first, second)):
            await machine._handle(Query(sid=ctx.key, msg_id=f"browse-{idx}", prompt="Read my task tab"))
        assert not (await owner.call_tool("browser_open", {"url": "https://example.test"},
                                          meta={"threadId": "00000000-0000-4000-8000-000000000041"})).isError
        snapshot = await owner.call_tool("browser_read")
        assert json.loads(snapshot.content[0].text) == {"title": "Signed-in fixture page"}
        assert (await other.call_tool("browser_read")).isError
        owned.clear()  # Chrome lost ownership between tool calls.
        retry = await owner.call_tool("browser_open", {"url": "https://example.test"})
        assert retry.isError and "lost or closed" in retry.content[0].text

        async def permission(name):
            return await runtime.on_request("session/request_permission", name, {
                "sessionId": first.sdk.native_id,
                "toolCall": {"name": name, "title": name},
                "options": [{"optionId": "yes", "kind": "allow_once", "name": "Allow"},
                            {"optionId": "no", "kind": "reject_once", "name": "Deny"}],
            })

        own_name = f"mcp_{mounts[0]['name']}_browser_read"
        first.sdk.permission_mode = "auto"
        for tool in chrome_browser.TOOL_NAMES:
            result = await permission(f"mcp_{mounts[0]['name']}_{tool}")
            assert result == {"outcome": {"outcome": "selected", "optionId": "yes"}}
        assert not first.pending_asks
        for mode, name in (
            ("auto", "mcp_cc_remote_browser_browser_read"),
            ("auto", f"mcp_{mounts[1]['name']}_browser_read"),
            ("plan", own_name),
        ):
            first.sdk.permission_mode = mode
            pending = asyncio.create_task(permission(name))
            async with asyncio.timeout(1):
                while not first.pending_asks:
                    await asyncio.sleep(0)
            ask_id, = first.pending_asks
            await machine._handle(AnswerQuestion(sid=first.key, ask_id=ask_id, answers=["Deny"]))
            assert await pending == {"outcome": {"outcome": "selected", "optionId": "no"}}
        for (_, response), ctx in zip(acp.prompts, (first, second), strict=True):
            response.set_result({"stopReason": "end_turn"})
            await ctx.turn_task
        assert (await owner.call_tool("browser_read")).isError


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["lost_reply", "cancelled", "evicted", "replaced"])
@pytest.mark.parametrize("resume", [False, True], ids=["load-only", "resume-then-load"])
async def test_computer_mount_retires_on_uncertain_close_or_replacement(wire, monkeypatch, tmp_path, action, resume):
    machine, _, runtime, client = wire
    monkeypatch.setattr(desktop_computer, "installed_helper", lambda: tmp_path)
    if resume:
        client.capabilities["sessionCapabilities"]["resume"] = {}
    sid = add_saved_conversation(client, _DELETE_NATIVE_ID)
    client.controls[_DELETE_NATIVE_ID] = client.controls["neon"].copy()
    ctx = await runtime.context(sid)
    original = ctx.sdk
    if resume:
        assert original.tools.directory is None
        async with runtime.setup_lock:
            await runtime.load_resumed_history(original)
    path = Path(original.tools.directory.name) / "computer-lifetime.sock"
    reader, writer = await asyncio.open_unix_connection(path)
    assert await reader.readexactly(1) == b"1"
    try:
        call = client.call

        async def lost(method, args, **kwargs):
            if method == "session/close":
                if action == "cancelled":
                    raise asyncio.CancelledError
                raise AcpError("timeout", "no receipt", unknown=True)
            return await call(method, args, **kwargs)

        if action == "replaced":
            original.tools.workspace_id = (-1, -1)
            assert await runtime.context(sid) is ctx
            assert ctx.sdk is not original and not ctx.sdk.tools.closed
        else:
            monkeypatch.setattr(client, "call", lost)
            if action == "evicted":
                await machine._detach_idle_session(sid)
                assert sid not in machine.sessions
            else:
                if action == "cancelled":
                    with pytest.raises(asyncio.CancelledError):
                        await runtime.handle_delete_session(delete_command(sid))
                else:
                    with pytest.raises(AcpError, match="no receipt"):
                        await runtime.handle_delete_session(delete_command(sid))
                assert sid in machine.sessions and not client.cleaned
                assert not runtime.reusable(ctx)
                monkeypatch.setattr(client, "call", call)
                await runtime.handle_delete_session(delete_command(sid))
                assert client.cleaned == {_DELETE_NATIVE_ID}
                assert any(name == "session/close" for name, _ in client.calls)
        assert await asyncio.wait_for(reader.read(), 2) == b""
        assert original.tools.closed and not path.exists()
    finally:
        writer.close()
        await writer.wait_closed()


@pytest.mark.asyncio
async def test_computer_mcp_exits_with_its_mount_even_with_open_stdin(wire, monkeypatch, tmp_path):
    machine, _, _, _ = wire
    monkeypatch.setattr(desktop_computer, "installed_helper", lambda: tmp_path)
    first, other = await new_session(machine), await new_session(machine)
    path = Path(first.sdk.tools.directory.name) / "computer-lifetime.sock"
    sibling = Path(other.sdk.tools.directory.name) / path.name
    reader, writer = await asyncio.open_unix_connection(sibling)
    assert await reader.readexactly(1) == b"1"
    # Run the real stdio transport with a passive helper. agy retains the
    # child's stdin even after session/close, including partial frames.
    program = """
import asyncio, sys
from contextlib import asynccontextmanager
from plugins.cc_remote_computer import server

class Passive:
    cursor = None
    async def call(self, action, args):
        assert action == "capabilities"
        return {}

@asynccontextmanager
async def launch(*args):
    print("opened", flush=True)
    try:
        yield Passive()
    finally:
        print("closed", flush=True)

server.launch_helper = launch
asyncio.run(server.serve(None, [], lifetime_socket=sys.argv[1]))
"""
    async def start():
        return await asyncio.create_subprocess_exec(
            sys.executable, "-B", "-c", program, str(path),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)

    proc = await start()
    try:
        assert await asyncio.wait_for(proc.stdout.readline(), 10) == b"opened\n"
        frame = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"},
        }}
        proc.stdin.write(json.dumps(frame).encode() + b'\n{"json')
        await proc.stdin.drain()
        reply = json.loads(await asyncio.wait_for(proc.stdout.readline(), 5))
        assert reply["result"]["serverInfo"]["name"] == "cc_remote_computer"
        await first.sdk.disconnect(require_native_close=True)
        assert await asyncio.wait_for(proc.wait(), 5) == 0
        assert await proc.stdout.read() == b"closed\n"
        assert not reader.at_eof() and other.sdk.connected
        # A stale launch cannot create another App after this mount has gone.
        proc = await start()
        assert await asyncio.wait_for(proc.wait(), 10) == 0
        assert await proc.stdout.read() == b""
        await machine._detach_idle_session(other.key)
        assert await asyncio.wait_for(reader.read(), 2) == b""
    finally:
        writer.close()
        if proc.returncode is None:
            proc.kill()
            await proc.wait()


@pytest.mark.asyncio
async def test_computer_mcp_skips_duplicate_permission_only_for_its_owned_mount_in_auto(wire, monkeypatch, tmp_path):
    machine, _, runtime, acp = wire
    helper = tmp_path / "cc-remote Computer.app"
    monkeypatch.setattr(desktop_computer, "installed_helper", lambda: helper)
    source, other = await new_session(machine), await new_session(machine)
    name = source.sdk.tools.computer_server_name
    assert name and name != other.sdk.tools.computer_server_name
    params = next(params for method, params in acp.calls if method == "session/new")
    mount = next(mount for mount in params["mcpServers"] if mount["name"] == name)
    cursor_socket = str(Path(source.sdk.tools.directory.name) / "computer-cursor.sock")
    assert mount["args"] == ["-I", "-B", desktop_computer.__file__, "--helper", str(helper),
                             "--allow-app-requests", "--cursor-socket", cursor_socket,
                             "--lifetime-socket", str(Path(source.sdk.tools.directory.name) / "computer-lifetime.sock")]
    assert not source.sdk.tools.owns_computer_tool(f"mcp_{name}_computer_status")
    await machine._handle(Query(sid=source.key, msg_id="desktop", prompt="Inspect the running desktop"))

    async def permission(tool):
        return await runtime.on_request("session/request_permission", tool, {
            "sessionId": source.sdk.native_id,
            "toolCall": {"name": tool, "title": "MCP Tool computer_status"},
            "options": [
                {"optionId": "allow", "kind": "allow_once", "name": "Allow"},
                {"optionId": "deny", "kind": "reject_once", "name": "Deny"},
            ],
        })

    source.sdk.permission_mode = "auto"
    for tool in desktop_computer.TOOL_NAMES:
        assert await permission(f"mcp_{name}_{tool}") == {"outcome": {"outcome": "selected", "optionId": "allow"}}
    assert not source.pending_asks
    for mode, tool in (
        ("auto", "mcp_cc_remote_computer_computer_status"),
        ("auto", f"mcp_{other.sdk.tools.computer_server_name}_computer_status"),
        ("auto", f"mcp_{name}_unexpected_tool"),
        ("default", f"mcp_{name}_computer_status"),
    ):
        source.sdk.permission_mode = mode
        pending = asyncio.create_task(permission(tool))
        async with asyncio.timeout(1):
            while not source.pending_asks:
                await asyncio.sleep(0)
        ask_id, = source.pending_asks
        await machine._handle(AnswerQuestion(sid=source.key, ask_id=ask_id, answers=["Deny"]))
        assert await pending == {"outcome": {"outcome": "selected", "optionId": "deny"}}

    _, response = acp.prompts[0]
    response.set_result({"stopReason": "end_turn"})
    await source.turn_task
    assert not source.sdk.tools.owns_computer_tool(f"mcp_{name}_computer_status")


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal", ["completed", "interrupted", "disconnected"])
async def test_computer_cursor_follows_the_owning_gemini_turn(wire, monkeypatch, tmp_path, terminal):
    machine, _, runtime, acp = wire
    monkeypatch.setattr(desktop_computer, "installed_helper", lambda: tmp_path / "cc-remote Computer.app")
    source, other = await new_session(machine), await new_session(machine)

    async with AsyncExitStack() as cleanup:
        async def subscribe(ctx):
            endpoint = Path(ctx.sdk.tools.directory.name) / "computer-cursor.sock"
            reader, writer = await asyncio.open_unix_connection(endpoint)
            cleanup.callback(writer.close)
            run = await asyncio.wait_for(reader.readline(), timeout=2)
            return reader, run

        _, idle = await subscribe(source)
        assert idle == b""
        await machine._handle(Query(sid=source.key, msg_id="desktop", prompt="Run desktop actions"))
        first, run = await subscribe(source)
        assert run
        await acp.update(source.sdk.native_id, "tool_call", toolCallId="window-read", title="Inspect")
        await acp.update(source.sdk.native_id, "tool_call_update", toolCallId="window-read", status="completed")
        second, same_run = await subscribe(source)
        _, other_run = await subscribe(other)
        assert same_run == run and not other_run
        assert not first.at_eof() and not second.at_eof()

        task = source.turn_task
        if terminal == "interrupted":
            await machine._handle(Interrupt(sid=source.key))
        elif terminal == "disconnected":
            await acp.close()
            await runtime.on_disconnect(acp)
        else:
            acp.prompts[0][1].set_result({"stopReason": "end_turn"})
        await asyncio.wait_for(task, timeout=2)
        for reader in (first, second):
            assert await asyncio.wait_for(reader.read(), timeout=2) == b""

        if terminal != "disconnected":
            await machine._handle(Query(sid=source.key, msg_id="next", prompt="Inspect another window"))
            _, next_run = await subscribe(source)
            assert next_run and next_run != run
            task = source.turn_task
            acp.prompts[-1][1].set_result({"stopReason": "end_turn"})
            await asyncio.wait_for(task, timeout=2)


@pytest.mark.asyncio
async def test_cc_remote_mcp_question_is_bound_to_its_session_and_closes_on_disconnect(wire):
    machine, transport, runtime, client = wire
    source = await new_session(machine)
    other = await new_session(machine)
    servers = next(params["mcpServers"] for method, params in client.calls if method == "session/new")
    owned = source.sdk.tools.ask_server_name
    assert {server["name"] for server in servers} == {owned, "cc_remote_artifact_preview"}
    assert owned != other.sdk.tools.ask_server_name
    endpoint = next(server["args"][-1] for server in servers if server["name"] == owned)
    reader, writer = await asyncio.open_unix_connection(endpoint)

    async def send(method, identity=None, **params):
        frame = {"jsonrpc": "2.0", "method": method, "params": params}
        if identity is not None:
            frame["id"] = identity
        writer.write(json.dumps(frame).encode() + b"\n")
        await writer.drain()

    async def pending_ask():
        async with asyncio.timeout(2):
            while not source.pending_asks:
                await asyncio.sleep(.001)
        return next(iter(source.pending_asks))

    arguments = {"question": "Which scope?", "options": [{"label": "Small"}, {"label": "Full"}]}
    try:
        await send("server/discover", 1)
        assert json.loads(await reader.readline())["error"]["code"] == -32601
        await send("initialize", 2, protocolVersion="2025-11-25", capabilities={},
                   clientInfo={"name": "agy-fixture", "version": "1"})
        assert json.loads(await reader.readline())["result"]["serverInfo"]["name"] == "cc-remote-ask"
        await send("notifications/initialized")
        await machine._handle(Query(sid=source.key, msg_id="ask", prompt="Ask with a card"))
        approval_options = [
            {"optionId": "always", "kind": "allow_always", "name": "Always"},
            {"optionId": "once", "kind": "allow_once", "name": "Allow"},
            {"optionId": "deny", "kind": "reject_once", "name": "Deny"},
        ]
        approval = {"sessionId": source.sdk.native_id, "options": approval_options}
        direct = await runtime.on_request("session/request_permission", 23, {
            **approval, "toolCall": {"name": f"mcp_{owned}_ask_user", "title": "Ask fixture"},
        })
        assert direct == {"outcome": {"outcome": "selected", "optionId": "once"}}
        assert not source.pending_asks
        for mode_tool in (f"mcp_{owned}_set_mode", f"mcp_{other.sdk.tools.ask_server_name}_ask_user",
                          "mcp_cc_remote_artifact_preview_inspect_file", "mcp_cc_remote_messages_send_message",
                          "mcp_cc_remote_browser_browser_click"):
            requiring_approval = asyncio.create_task(runtime.on_request("session/request_permission", mode_tool, {
                **approval, "toolCall": {"name": mode_tool, "title": f"mcp_{owned}_ask_user"},
            }))
            ask_id = await pending_ask()
            assert source.pending_asks[ask_id].event.header == "Gemini 工具权限"
            await machine._handle(AnswerQuestion(sid=source.key, ask_id=ask_id, answers=["Deny"]))
            assert await requiring_approval == {"outcome": {"outcome": "selected", "optionId": "deny"}}
        await send("tools/call", 3, name="ask_user", arguments=arguments)
        ask_id = await pending_ask()
        await machine._handle(AnswerQuestion(sid=other.key, ask_id=ask_id, answers=["Full"]))
        assert ask_id in source.pending_asks and not other.pending_asks
        await machine._handle(Hello(role="client", client_id="fresh", cursors={source.key: source.seq},
                                    generations={source.key: machine.instance_id}))
        assert any(frame.type == "ask_user" and frame.ask_id == ask_id and frame.to == "fresh"
                   for frame in transport.sent)
        await machine._handle(AnswerQuestion(sid=source.key, ask_id=ask_id, answers=["Small"]))
        result = json.loads(await reader.readline())["result"]
        assert result["content"][0]["text"] == "Small"

        await send("tools/call", 4, name="ask_user", arguments=arguments)
        ask_id = await pending_ask()
    finally:
        writer.close()
        await writer.wait_closed()
    async with asyncio.timeout(2):
        while ask_id in source.pending_asks:
            await asyncio.sleep(.001)
    assert any(frame.type == "ask_user_closed" and frame.ask_id == ask_id and frame.reason == "cancelled"
               for frame in transport.sent)
    client.prompts[0][1].set_result({"stopReason": "end_turn"})
    await source.turn_task


@pytest.mark.asyncio
@pytest.mark.parametrize("connected", [True, False])
async def test_messages_to_gemini_confirm_native_delivery_without_retrying_ambiguous_input(wire, monkeypatch, connected):
    machine, _, runtime, client = wire
    bus = machine._session_messages = SessionMessages(machine)
    monkeypatch.setattr(machine, "_claude_profiles", [])

    async def no_codex_sessions():
        return []

    monkeypatch.setattr(machine, "_read_all_codex_profile_sessions", no_codex_sessions)
    source = await new_session(machine)
    target = await new_session(machine)
    machine.focused_sid = source.key
    source_ref, target_ref = (reference("antigravity", ctx.key) for ctx in (source, target))
    args = dict(session_ref=target_ref, message="Check this result", request_id="exact-once")
    sending = asyncio.create_task(bus.call(source_ref, "send_message", args))
    try:
        await prompted(client, 1)
        request, response = client.prompts[0]
        message = parse_message(request["prompt"][0]["text"])
        assert request["sessionId"] == target.sdk.native_id
        assert (message.source_thread_id, message.prompt) == (source_ref, args["message"])
        assert bus.store.get(source_ref, args["request_id"])["status"] == "unknown"
        assert not sending.done()
        if connected:
            await client.update(target.sdk.native_id, "agent_message_chunk",
                                content={"type": "text", "text": "Received"})
            assert (await sending)["status"] == "accepted"
            response.set_result({"stopReason": "end_turn"})
        else:
            await client.close()
            assert (await sending)["status"] == "unknown"
        monkeypatch.setenv("CC_REMOTE_ANTIGRAVITY", "0")
        assert await bus.call(source_ref, "send_message", args) == await sending
        if connected:
            assert (await bus.call(source_ref, "list_sessions", {}))["sessions"] == []
            with pytest.raises(ValueError, match="Gemini is disabled"):
                await bus.call(source_ref, "send_message", {**args, "request_id": "new-after-opt-out"})
        assert len(client.prompts) == 1
        update = {"name": "mcp_cc_remote_messages_send_message", "status": "completed", "rawInput": args}
        assert json.loads(runtime.with_message_receipt(source.key, update)["rawOutput"]) == await sending
        conflicting = {**update, "rawInput": {**args, "message": "A different message"}}
        assert runtime.with_message_receipt(source.key, conflicting) is conflicting
        user = next(iter(target.sdk.transcript.groups.values()))[0]
        assert (user["source_thread_id"], user["prompt"]) == (source_ref, args["message"])
        assert machine.focused_sid == source.key
    finally:
        sending.cancel()
        await asyncio.gather(sending, return_exceptions=True)
        await bus.close()
        await machine._command_scheduler.close()


@pytest.mark.asyncio
async def test_gemini_history_budget_is_independent_of_native_turns_and_live_handles(wire):
    machine, _, runtime, client = wire
    sid = f"agy@{_KEEP_NATIVE_ID}"
    write_native_history(client, _KEEP_NATIVE_ID)
    req = GetHistory(session_id=sid, detail="summary")
    first = await runtime.handle_get_history(req, publish=False)
    cache = runtime.cached_history
    assert cache.bytes == cache[sid].transcript.total_bytes > 0
    await runtime.handle_get_history(req, publish=False)
    assert runtime.history_cache_hits == runtime.history_projections == 1
    cache.set_limit(1)
    assert not cache and cache.bytes == 0
    again = await runtime.handle_get_history(req, publish=False)
    assert again.turns == first.turns and again.revision == first.revision
    assert not cache and not machine.sessions and not client.prompts
    assert cache.oversized == 1 and runtime.history_projections == 2


@pytest.mark.asyncio
async def test_switch_to_evicted_gemini_continues_first_live_sequence(wire):
    machine, transport, _, client = wire
    ctx = await new_session(machine)
    sid = add_saved_conversation(client, ctx.sdk.native_id)
    assert ctx.seq > 0
    await machine._detach_idle_session(sid)
    transport.sent.clear()
    await machine._handle(SwitchSession(engine="antigravity", session_id=sid))
    frames = [m.seq for m in transport.sent if m.sid == sid and m.seq is not None]
    assert machine.sessions[sid] is not ctx
    assert frames and frames[0] == ctx.seq + 1
    assert machine.sessions[sid].buffer.tail_seq == frames[-1]


def _gateway_registry(machine, tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    state = Path(machine.cfg.antigravity_owner_state_dir or machine.cfg.state_dir)
    (state / "antigravity-profiles.json").write_text(json.dumps({
        "profiles": [{"id": "backup", "label": "Backup"}],
    }))
    home = tmp_path / ".antigravity-backup"
    home.mkdir(mode=0o700)
    (home / ".antigravity").mkdir(mode=0o700)
    path = home / ".antigravity/settings.json"
    path.write_text(json.dumps({
        "gateway": {"enabled": True, "url": "https://gateway.test", "apiKey": "gateway-sentinel"},
        "models": {"defaultModelId": "flash"},
    }))
    path.chmod(0o600)
    return home


def _profile_runtime(machine):
    base = AntigravityLaunch("/fixture/agy", {
        "HOME": str(Path.home()), "GEMINI_API_KEY": "default-sentinel",
        "GOOGLE_APPLICATION_CREDENTIALS": "private", "XDG_CONFIG_HOME": "other",
        "AGY_LLM_GATEWAY_API_KEY": "default-sentinel", "HTTPS_PROXY": "proxy",
    }, "neon")
    machine._antigravity = AntigravityRuntime(machine, launch_factory=lambda: base)
    return machine._antigravity


def test_gateway_launch_is_private_and_rejects_unsafe_homes(tmp_path, monkeypatch):
    machine, _ = _mk_machine()
    home = _gateway_registry(machine, tmp_path, monkeypatch)
    runtime = _profile_runtime(machine)
    account = runtime.account(requested="backup")
    launch = account.launch()
    assert launch.default_model == "flash"
    assert launch.environment == {
        "HOME": str(home), "AGY_LLM_GATEWAY_URL": "https://gateway.test",
        "AGY_LLM_GATEWAY_API_KEY": "gateway-sentinel", "AGY_LLM_GATEWAY_WIRE_PROTOCOL": "genai",
        "HTTPS_PROXY": "proxy",
    }
    assert runtime.launch().environment["GEMINI_API_KEY"] == "default-sentinel"
    assert "sentinel" not in repr(launch)
    hello = serialize(runtime.availability(Hello(role="client", client_id="browser")))
    assert "backup" in hello and not any(v in hello for v in ("sentinel", "gateway.test", str(home)))
    for sid in ("agy@default@id", "agy@removed@id", "agy@backup@a@b", "agy@backup@../bad", "agy@@id"):
        with pytest.raises(AcpError):
            runtime.account(sid)
    (home / ".antigravity/settings.json").chmod(0o644)
    with pytest.raises(AcpError):
        account.launch()
    (home / ".gemini").symlink_to(tmp_path)
    with pytest.raises(AcpError):
        account.history_home(None)


@pytest.mark.asyncio
async def test_profile_routing_separates_same_native_id_and_never_falls_back(wire, tmp_path, monkeypatch):
    machine, _, _, _ = wire
    _gateway_registry(machine, tmp_path, monkeypatch)
    runtime = _profile_runtime(machine)
    backup = runtime.account(requested="backup")
    first = runtime.client = ScriptedAcp(runtime, tmp_path)
    second = backup.client = ScriptedAcp(backup, tmp_path)
    second.launch = backup.launch()
    try:
        a = await new_session(machine, model="neon")
        b = await new_session(machine, antigravity_profile_id="backup")
        assert a.key == "agy@native-1" and b.key == "agy@backup@native-1"
        assert (a.sdk.model, b.sdk.model) == ("neon", "flash")
        assert runtime.control_store.get(a.key)["model"] == "neon"
        assert runtime.control_store.get(b.key)["model"] == "flash"
        assert await runtime.context(b.key) is b
        assert reference("antigravity", b.key) == "ccr:antigravity:backup@native-1"
        await machine._handle(Query(sid=b.key, msg_id="message", prompt="gateway only"))
        assert len(second.prompts) == 1 and not first.prompts
        assert second.prompts[0][0]["sessionId"] == "native-1"
        await second.update("native-1", "agent_message_chunk", content={"type": "text", "text": "backup answer"})
        second.prompts[0][1].set_result({"stopReason": "end_turn"})
        await b.turn_task
        assert not a.sdk.transcript.groups and b.sdk.transcript.groups
        listing = await machine._handle(ListSessions(engine="antigravity"))
        assert {(r.session_id, r.antigravity_profile_id) for r in listing.sessions} == {
            (a.key, "default"), (b.key, "backup")}
        assert "sentinel" not in serialize(listing)
        assert (await machine._handle(GetModels(
            engine="antigravity", sid=a.key, antigravity_profile_id="backup"))).error
        assert (await machine._handle(NewSession(
            engine="antigravity", antigravity_profile_id="removed"))).code == "gemini_profile"
        assert len(machine.sessions) == 2
        assert runtime.cached_history is backup.cached_history
        assert runtime.catalog_path != backup.catalog_path
        assert (await machine._handle(NewSession(engine="antigravity", sid=b.key))).code == "gemini_profile"
    finally:
        await runtime.close()
    assert not first.running and not second.running


@pytest.mark.parametrize("invalid", ["content", "permissions"])
def test_gateway_registry_error_is_visible_without_exposing_content(tmp_path, monkeypatch, invalid):
    machine, _ = _mk_machine()
    _gateway_registry(machine, tmp_path, monkeypatch)
    registry = machine.cfg.state_dir / "antigravity-profiles.json"
    if invalid == "content":
        registry.write_text('{"profiles": "private-sentinel"}')
    else:
        registry.chmod(0o666)
    runtime = _profile_runtime(machine)
    frame = runtime.availability(Hello(role="client", client_id="viewer"))
    assert frame.enabled and frame.to == "viewer" and not frame.antigravity_profiles
    assert "antigravity-profiles.json" in frame.profile_warning
    assert "private-sentinel" not in serialize(frame) and str(tmp_path) not in serialize(frame)
    registry.unlink()
    assert "profile_warning" not in serialize(_profile_runtime(machine).availability(Hello(role="client")))


@pytest.mark.asyncio
async def test_gateway_unavailable_returns_scoped_catalog_errors(wire, tmp_path, monkeypatch):
    machine, _, _, _ = wire
    home = _gateway_registry(machine, tmp_path, monkeypatch)
    runtime = _profile_runtime(machine)
    home.chmod(0o755)
    try:
        for skills in (True, False):
            read = GetEngineCapabilities(
                engine="antigravity", client_id="viewer", cmd_id="read", cwd=str(tmp_path),
                antigravity_profile_id="backup", skills_only=skills)
            reply = await machine._handle(read)
            assert reply.type == "engine_capabilities" and reply.to == "viewer"
            assert reply.cwd == read.cwd and reply.request_id == "read" and reply.space == "code"
            assert reply.antigravity_profile_id == "backup" and reply.skills_only is skills
            assert not reply.items and reply.errors and "gateway-sentinel" not in serialize(reply)
        assert all(account.client is None for account in runtime.accounts.values())
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_gateway_unavailable_preserves_default_and_allows_unsent_retry(wire, tmp_path, monkeypatch):
    machine, _, _, _ = wire
    home = _gateway_registry(machine, tmp_path, monkeypatch)
    runtime = _profile_runtime(machine)
    backup = runtime.account(requested="backup")
    original = runtime.client = ScriptedAcp(runtime, tmp_path)
    try:
        a = await new_session(machine, model="neon")
        original.calls.clear()
        settings = home / ".antigravity/settings.json"
        settings.chmod(0o644)
        listing = await machine._handle(ListSessions(engine="antigravity"))
        assert [s.session_id for s in listing.sessions] == [a.key]
        assert [p.id for p in listing.antigravity_profiles if p.error] == ["backup"]
        original.calls.clear()
        request = NewSession(engine="antigravity", antigravity_profile_id="backup",
                             request_id="unavailable", client_id="browser")
        error = await machine._handle(request)
        assert error.code == "gemini_profile" and error.request_id == request.request_id
        assert not original.calls and backup.client is None
        settings.chmod(0o600)
        backup.client = ScriptedAcp(backup, tmp_path)
        backup.client.launch = backup.launch()
        focus, _ = await machine._handle(request)
        assert focus.session_id == "agy@backup@native-1"
        assert not original.calls
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_gateway_cold_history_and_delete_are_scoped(wire, tmp_path, monkeypatch):
    machine, _, _, _ = wire
    _gateway_registry(machine, tmp_path, monkeypatch)
    runtime = _profile_runtime(machine)
    backup = runtime.account(requested="backup")
    try:
        original = runtime.client = ScriptedAcp(runtime, tmp_path)
        other = backup.client = ScriptedAcp(backup, tmp_path)
        other.launch = backup.launch()
        native = _DELETE_NATIVE_ID
        for client, question in ((original, "original"), (other, "gateway")):
            add_saved_conversation(client, native)
            write_native_history(client, native, {"type": "USER_INPUT", "content": question},
                                 {"type": "PLANNER_RESPONSE", "content": "answer"})
        sid, alt = "agy@" + native, "agy@backup@" + native
        for key, expected in ((sid, "original"), (alt, "gateway")):
            history = await runtime.handle_get_history(GetHistory(session_id=key, detail="summary"), publish=False)
            assert history.turns[0].prompt == expected
        assert not original.calls and not other.calls
        listing = await machine._handle(delete_command(alt))
        assert [s.session_id for s in listing.sessions] == [sid]
        assert not original.cleaned and other.cleaned == {native}
        assert sid in runtime.cached_history and alt not in runtime.cached_history
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_independent_gemini_service_must_match_gateway_profiles(managed_gemini, tmp_path, monkeypatch):
    wrapper, _, worker, service, _ = managed_gemini
    _gateway_registry(wrapper, tmp_path, monkeypatch)
    trust_workspaces(wrapper, tmp_path)
    controller_runtime = _profile_runtime(wrapper)
    cmd = NewSession(engine="antigravity", antigravity_profile_id="backup", request_id="chosen")
    # Older workers ignore additive command fields, so refuse during attach.
    rejected = await wrapper._handle(cmd)
    assert rejected.code == "gemini_profile" and not worker.sessions
    worker_runtime = _profile_runtime(worker)
    worker_runtime.client = ScriptedAcp(worker_runtime, tmp_path)
    backup = worker_runtime.account(requested="backup")
    backup.client = ScriptedAcp(backup, tmp_path)
    backup.client.launch = backup.launch()
    assert service.machine._antigravity.labels == controller_runtime.labels
    focus = await wrapper._handle(cmd)
    assert focus.type == "session_focus", focus
    assert focus.session_id == "agy@backup@native-1"
    assert worker.sessions[focus.session_id].sdk.client is backup.client
    assert not worker_runtime.client.calls
