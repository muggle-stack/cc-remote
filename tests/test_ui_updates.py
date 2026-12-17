"""UI updates use isolated filesystem receipts and stub OS launchers, no models."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import asyncio
import json
import os
from pathlib import Path
import plistlib
import pwd
import shlex
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient
import pytest
from starlette.websockets import WebSocketDisconnect

from cc_remote import update as updater
from cc_remote import update_relay
from cc_remote.protocol import BackgroundProcessItem
from cc_remote.update_jobs import JOBS, POLICY, UpdateJobs, public_job
from cc_remote.wrapper.updates import UIUpdates
from cc_remote.wrapper import updates as device_updates
from cc_remote.relay import server
from cc_remote.relay.updates import UpdateRelay, Peer, UpdateChannelError
from deploy import ui_update_job as launcher
from tests.test_devices import _cfg
from tests.test_multisession import _mk_machine, _mk_ctx
from tests.test_update import _manifest, _installation, _bundle

IDENTITY = "a" * 32


@pytest.fixture(autouse=True)
def isolated_login_limiter():
    server._login_limiter.reset()
    yield
    server._login_limiter.reset()


@pytest.fixture
def managed(tmp_path, monkeypatch):
    monkeypatch.setenv("CC_REMOTE_UI_UPDATE_ID", "")
    root = tmp_path.resolve() / "managed"
    release = root / "releases/current-build"
    release.mkdir(parents=True)
    (root / "current").symlink_to(release)
    (release / "release-manifest.json").write_text(json.dumps(_manifest(version="4.0.0")))
    (release / "requirements-wrapper.lock").write_text("claude-agent-sdk==0.2.174\n")
    service = release / "cc_remote/claude_service"
    service.mkdir(parents=True)
    (service / "wire.py").write_text("VERSION = 1\n")
    user = pwd.getpwuid(os.geteuid())
    (root / "installation.json").write_text(json.dumps({"schema": 1, "role": "wrapper", "user": user.pw_name}))
    monkeypatch.setattr(launcher, "host_platform", lambda: ("darwin", "arm64"))
    monkeypatch.setattr(device_updates, "host_platform", lambda: ("darwin", "arm64"))
    monkeypatch.setenv("CC_REMOTE_GITHUB_REPOSITORY", "fixture/releases")
    launcher.configure(root, enabled=True, control_socket=Path("/tmp/fixture-ui-update.sock"))
    return root, release, UpdateJobs(root)


@pytest.fixture
def installer_lock(managed):
    from deploy.install_lock import acquire_install_lock
    descriptor = acquire_install_lock(managed[0])
    yield descriptor
    os.close(descriptor)


def test_os_job_launch_is_durable_and_replays_never_resubmit(managed, monkeypatch):
    root, release, store = managed
    calls = []
    def submit(argv, **kwargs):
        # Intent is on disk before launchctl receives the request.
        assert store.state(IDENTITY)["phase"] == "submitting"
        calls.append(argv)
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(launcher.subprocess, "run", submit)
    first = launcher.launch(root, IDENTITY, "4.0.1")
    second = launcher.launch(root, IDENTITY, "4.0.1")
    assert first == second and len(calls) == 1
    plist = plistlib.loads((root / JOBS / f"{IDENTITY}.plist").read_bytes())
    assert plist["ProgramArguments"][0] == str(release / ".venv/bin/python")
    assert plist["ProgramArguments"][1:3] == ["-I", "-B"]
    assert plist["ProgramArguments"][-2:] == ["run", IDENTITY]
    assert "PYTHONPATH" not in plist["EnvironmentVariables"]
    assert calls[0][:2] == ["/bin/launchctl", "bootstrap"]
    with pytest.raises(ValueError, match="reused"):
        launcher.launch(root, IDENTITY, "4.0.2")
    with pytest.raises(ValueError, match="pending"):
        launcher.launch(root, "b" * 32, "4.0.1")


@pytest.mark.parametrize("failure", ["timeout", "nonzero"])
def test_unknown_os_acknowledgement_is_not_retried(managed, monkeypatch, failure):
    root, _, store = managed
    calls = []
    def submit(argv, **kwargs):
        calls.append(argv)
        if failure == "timeout":
            raise subprocess.TimeoutExpired(argv, 20)
        return SimpleNamespace(returncode=1)
    monkeypatch.setattr(launcher.subprocess, "run", submit)
    assert launcher.launch(root, IDENTITY, "4.0.1")["phase"] == "unknown"
    assert launcher.launch(root, IDENTITY, "4.0.1")["phase"] == "unknown"
    assert len(calls) == 1
    assert store.active()["id"] == IDENTITY


@pytest.mark.asyncio
async def test_missing_receipt_lookup_does_not_launch_and_late_retry_deduplicates(managed, monkeypatch):
    root, _, store = managed
    updates = UIUpdates(SimpleNamespace(), root)
    calls = []
    monkeypatch.setattr(launcher.subprocess, "run", lambda argv, **kw: calls.append(argv) or SimpleNamespace(returncode=0))
    before = set(store.folder.iterdir())
    assert await updates.handle({"op": "lookup", "job_id": IDENTITY}) == {
        "ok": True, "job_id": IDENTITY, "receipt": "missing", "job": None,
    }
    assert set(store.folder.iterdir()) == before and not calls
    # The first start may arrive AFTER the missing observation. A retry keeps
    # its id, so it cannot create a second OS task even in this ordering.
    first = launcher.launch(root, IDENTITY, "4.0.1")
    assert launcher.launch(root, IDENTITY, "4.0.1") == first
    found = await updates.handle({"op": "lookup", "job_id": IDENTITY})
    assert found["receipt"] == "found" and found["job"]["id"] == IDENTITY
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_receipt_lookup_reads_original_terminal_job_without_changing_active(managed):
    root, _, store = managed
    original, _ = store.create(IDENTITY, "4.0.1", "4.0.0")
    store.save({**original, "phase": "cancelled", "private_path": "/private/secret"})
    latest, _ = store.create("b" * 32, "4.0.1", "4.0.0")
    updates = UIUpdates(SimpleNamespace(), root)
    result = await updates.handle({"op": "lookup", "job_id": IDENTITY})
    assert result["receipt"] == "found" and result["job"]["phase"] == "cancelled"
    assert "secret" not in json.dumps(result)
    assert store.active()["id"] == latest["id"]


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["malformed", "unsafe", "missing-folder"])
async def test_receipt_read_failures_are_not_reported_as_absence(managed, fault):
    root, _, store = managed
    path = store.folder / f"{IDENTITY}.json"
    if fault == "missing-folder":
        store.folder.rename(root / "unavailable-jobs")
    else:
        path.write_text("{}" if fault == "unsafe" else "{")
        if fault == "unsafe":
            path.chmod(0o666)
    result = await UIUpdates(SimpleNamespace(), root).handle({"op": "lookup", "job_id": IDENTITY})
    assert result["ok"] is False and "receipt" not in result


@pytest.mark.parametrize("identity,version", [
    ("../../escape", "4.0.1"), (IDENTITY, "4.0.1; touch /tmp/oops"),
    (IDENTITY, "4.0.1-beta"), (IDENTITY, "4.0.0"),
])
def test_launcher_rejects_unapproved_versions_and_paths(managed, monkeypatch, identity, version):
    root, _, store = managed
    monkeypatch.setattr(launcher.subprocess, "run", lambda *a, **k: pytest.fail("must not launch"))
    with pytest.raises(ValueError):
        launcher.launch(root, identity, version)
    assert store.active() is None


@pytest.mark.parametrize("fault", ["symlink", "writable", "disabled"])
def test_invalid_or_disabled_policy_never_launches(managed, monkeypatch, fault):
    root, _, _ = managed
    path = root / POLICY
    if fault == "symlink":
        path.rename(root / "other.json")
        path.symlink_to(root / "other.json")
    elif fault == "writable":
        path.chmod(0o666)
    else:
        launcher.configure(root, enabled=False)
    monkeypatch.setattr(launcher.subprocess, "run", lambda *a, **k: pytest.fail("must not launch"))
    with pytest.raises((OSError, ValueError)):
        launcher.launch(root, IDENTITY, "4.0.1")


def prepare_worker(store, monkeypatch):
    monkeypatch.setenv("CC_REMOTE_UI_ALLOW_RELAY_UPDATE", "1")
    monkeypatch.setattr(launcher, "retire", lambda *args: None)
    with store.lock():
        store.create(IDENTITY, "4.0.1", "4.0.0")
    from cc_remote.wrapper import process_scan
    monkeypatch.setattr(process_scan, "process_identity", lambda pid: SimpleNamespace(start_ticks=123))


def test_worker_leaves_admission_to_installer_and_keeps_terminal_receipt(managed, monkeypatch):
    root, _, store = managed
    prepare_worker(store, monkeypatch)
    order = []
    monkeypatch.setenv("CC_REMOTE_RELEASE_BASE_URL", "file:///untrusted")
    def update(**kwargs):
        assert kwargs["allow_relay_update"] is False
        assert os.environ["CC_REMOTE_GITHUB_REPOSITORY"] == "fixture/releases"
        assert "CC_REMOTE_RELEASE_BASE_URL" not in os.environ
        for phase in ["downloading", "validating", "updating_relay", "ready", "installing", "verifying"]:
            kwargs["progress"](phase)
            order.append(phase)
        return 0
    monkeypatch.setattr(launcher, "update", update)
    launcher.run(root, IDENTITY)
    assert order.index("updating_relay") < order.index("installing")
    assert store.state(IDENTITY)["phase"] == "succeeded"
    assert store.state(IDENTITY)["cleanup_pending"] is True
    before = list(order)
    launcher.run(root, IDENTITY)
    assert order == before, "a completed worker invocation must not rerun the installer"
    assert "worker_pid" not in public_job(store.state(IDENTITY))


@pytest.mark.parametrize("message,phase,reason", [
    ("wire protocol changes", "blocked", "protocol_change"),
    ("Claude SDK/service compatibility changes", "blocked", "service_migration"),
    ("upstream upgrade is not authorized", "blocked", "relay_permission"),
    ("installer did not complete", "failed", "update_failed"),
])
def test_worker_failure_does_not_claim_success_or_expose_private_output(managed, monkeypatch, message, phase, reason):
    root, _, store = managed
    prepare_worker(store, monkeypatch)
    def fail(**kwargs):
        raise updater.UpdateError(message + " secret-value")
    monkeypatch.setattr(launcher, "update", fail)
    launcher.run(root, IDENTITY)
    state = store.state(IDENTITY)
    assert (state["phase"], state["reason"]) == (phase, reason)
    assert "secret-value" not in json.dumps(public_job(state))


def test_cancel_before_install_is_cooperative_and_never_kills_services(managed, monkeypatch):
    root, _, store = managed
    prepare_worker(store, monkeypatch)
    launcher.cancel(root, IDENTITY)
    def update(**kwargs):
        kwargs["progress"]("downloading")
        pytest.fail("a cancelled update must not reach activation")
    monkeypatch.setattr(launcher, "update", update)
    launcher.run(root, IDENTITY)
    assert store.state(IDENTITY)["phase"] == "cancelled"
    store.save({**store.state(IDENTITY), "phase": "installing", "cancel_requested": False})
    launcher.cancel(root, IDENTITY)
    assert store.state(IDENTITY)["cancel_requested"] is False


@pytest.mark.asyncio
async def test_status_of_unregistered_release_has_no_failed_update(tmp_path):
    machine, _ = _mk_machine()
    state = await UIUpdates(machine, tmp_path).status(check=True)
    assert not state["managed"] and not state["enabled"]
    assert state["reason"] == "unsupported" and state["job"] is None


@pytest.mark.asyncio
async def test_corrupt_installation_is_not_misclassified_as_unregistered(managed):
    machine, _ = _mk_machine()
    (managed[0] / "installation.json").write_text("invalid")
    state = await UIUpdates(machine, managed[0]).status()
    assert not state["enabled"] and state["reason"] == "installation_invalid"


@pytest.mark.asyncio
@pytest.mark.parametrize("side_chat", [True, False])
async def test_status_reports_receipt_blocker_without_private_chat_metadata(side_chat):
    machine, _ = _mk_machine()
    updates = UIUpdates(machine, None)
    sid = "primary@aa011111-1111-4111-8111-111111111111"
    task_id = "bb022222-2222-4222-8222-222222222222"
    ctx = _mk_ctx("btw-private" if side_chat else sid, sid)
    ctx.engine = "codex"
    ctx.btw = side_chat
    ctx.parent_sid = sid if side_chat else None
    machine.sessions[ctx.key] = ctx
    item = BackgroundProcessItem(item_id="async-task:" + task_id, kind="task",
                                 title="private command", status="pending", turn_id="native-turn")
    ctx.codex_background_processes = {item.item_id: item}

    status = await updates.status()
    expected = {"kind": "background_receipt", "engine": "codex",
                "side_chat": side_chat, "session_id": sid}
    if not side_chat:
        expected["task_id"] = task_id
    assert status["busy_count"] == updates.busy_count() == 1
    assert status["blockers"] == [expected]

    ctx.codex_background_processes[item.item_id] = item.model_copy(update={"status": "failed"})
    status = await updates.status()
    assert status["busy_count"] == updates.busy_count() == 0
    assert status["blockers"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("busy", ["idle", "turn", "queue", "background", "query-lock", "scheduler", "work-scan", "dsh-job",
                                  "question", "queue-start", "queue-drain", "native-turn", "dsh-child", "dsh-question",
                                  "gemini-subagent"])
async def test_reservation_checks_activity_before_blocking_new_work(managed, monkeypatch, busy, installer_lock):
    root, _, store = managed
    machine, transport = _mk_machine()
    updates = UIUpdates(machine, root)
    machine._ui_updates = updates
    ctx = _mk_ctx("session", "session")
    machine.sessions[ctx.key] = ctx
    machine.focused_sid = ctx.key
    with store.lock():
        state, _ = store.create(IDENTITY, "4.0.1", "4.0.0")
        store.save({**state, "phase": "waiting"})
    if busy == "turn":
        ctx.state = "running"
    if busy == "queue":
        ctx.queued_queries.append(object())
    if busy == "background":
        ctx.claude_active_tasks.add("agent")
    if busy == "query-lock":
        await ctx.query_lock.acquire()
    if busy == "scheduler":
        machine._command_scheduler._pending["fixture"] = SimpleNamespace(task=SimpleNamespace(done=lambda: False))
    if busy == "work-scan":
        machine._ui_schedule_scanning = True
    if busy == "dsh-job":
        from cc_remote.protocol import DshJob
        machine._dsh.jobs["session"] = [DshJob(id="job", label="Job", status="running")]
    if busy == "dsh-child":
        ctx.engine = "dsh"
        ctx.sdk = SimpleNamespace(children=[{"id": "child", "activity": "running"}])
    if busy == "dsh-question":
        machine._dsh.questions["ask"] = SimpleNamespace(done=lambda: False)
    if busy == "question":
        ctx.pending_asks["question"] = object()
    if busy == "queue-start":
        ctx.queued_query_starting_msg_id = "queued"
    if busy == "queue-drain":
        ctx.queued_query_drain_task = SimpleNamespace(done=lambda: False)
    if busy == "native-turn":
        ctx.sdk = SimpleNamespace(turn_active=True)
    if busy == "gemini-subagent":
        from cc_remote.wrapper.antigravity_runtime import AntigravityHandle

        ctx.engine = "antigravity"
        ctx.sdk = AntigravityHandle(SimpleNamespace(running=True), "session")
        ctx.sdk.subagents["agent"] = BackgroundProcessItem(
            item_id="agent", kind="agent", title="Still running", status="running")
    try:
        assert updates.reserve(IDENTITY)["status"] == ("ready" if busy == "idle" else "busy")
        if busy == "idle":
            from cc_remote.protocol import Query, GetHistory
            assert (await updates.reject(Query(prompt="test", msg_id="q", sid=ctx.key))).code == "update_in_progress"
            assert await updates.reject(GetHistory(session_id=ctx.key)) is None
            store.save({**store.state(IDENTITY), "phase": "succeeded"})
            assert updates.guarded() is False
    finally:
        machine._command_scheduler._pending.clear()
        await machine._command_scheduler.close()


def independent_session(machine, engine):
    """Real adapters with only their native transport/liveness stubbed."""
    ctx = _mk_ctx("session", "session")
    ctx.engine, ctx.state, ctx.active_msg_id = engine, "running", "message"
    if engine == "claude":
        from claude_agent_sdk import ClaudeAgentOptions
        from cc_remote.claude_service.client import RemoteClient
        from cc_remote.wrapper.sdk import SdkHandle

        ctx.sdk = SdkHandle(machine.cfg)
        client = ctx.sdk.client = RemoteClient("/tmp/fixture-service.sock", options=ClaudeAgentOptions(), metadata={})
        client.id = "worker"
        client.connection.task = asyncio.Future()
        ctx.sdk.service_metadata = {"service_id": client.id}
        ctx.sdk.service_turn_metadata = {"id": "message"}
        ctx.sdk._turn_active, ctx.sdk._turn_root_id = True, "message"
        ctx.turn_task = asyncio.Future()
    elif engine == "codex":
        from cc_remote.wrapper.codex_handle import CodexHandle

        manager = SimpleNamespace(current_process_identity=lambda: "daemon-generation")
        ctx.sdk = CodexHandle(machine.cfg, daemon_manager=manager)
        ctx.sdk.proc = SimpleNamespace(returncode=None)
        ctx.sdk._using_daemon_proxy, ctx.sdk._dead = True, False
        ctx.sdk._daemon_process_identity = "daemon-generation"
        ctx.sdk.thread_id, ctx.sdk.turn_id, ctx.sdk.turn_active = "session", "turn", True
        machine._codex_turn_leases.claim("session", "turn", "message")
        ctx.codex_owned_turn_id, ctx.codex_owned_msg_id = "turn", "message"
        ctx.turn_task = asyncio.Future()
    else:
        from cc_remote.wrapper.dsh_client import DshClient, DshConnection
        from cc_remote.wrapper.dsh_runtime import DshHandle

        ctx.key, ctx.session_id = "dsh@session", "session"
        ctx.sdk = DshHandle("session", connected=True)
        machine._dsh.client = DshClient(DshConnection("http://127.0.0.1:8000", "a" * 43))
        machine._dsh.client._peer = SimpleNamespace(reader=asyncio.Future())
        machine._dsh.events_ready.set()
    machine.sessions[ctx.key] = ctx
    return ctx


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["claude", "codex", "dsh"])
async def test_update_admits_independent_running_turn_and_still_blocks_new_commands(managed, engine, installer_lock):
    from cc_remote.protocol import Query, GetHistory, AnswerQuestion

    root, _, store = managed
    machine, _ = _mk_machine()
    ctx = independent_session(machine, engine)
    updates = machine._ui_updates = UIUpdates(machine, root)
    state, _ = store.create(IDENTITY, "4.0.1", "4.0.0")
    store.save({**state, "phase": "waiting"})
    assert updates.busy_count() == 0
    assert updates.reserve(IDENTITY) == {"status": "ready"}
    assert ctx.state == "running" and ctx.active_msg_id == "message"
    assert (await machine._handle(Query(sid=ctx.key, prompt="next", msg_id="new"))).code == "update_in_progress"
    assert await updates.reject(GetHistory(session_id=ctx.key)) is None
    assert await updates.reject(AnswerQuestion(ask_id="ask", answer="yes", sid=ctx.key)) is None
    await machine._command_scheduler.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["claude", "codex", "dsh"])
@pytest.mark.parametrize("blocker", ["queue", "launch", "steer", "attachments", "compact", "btw"])
async def test_independent_owner_never_bypasses_wrapper_local_work(engine, blocker):
    machine, _ = _mk_machine()
    ctx = independent_session(machine, engine)
    if blocker == "queue":
        ctx.queued_queries.append(object())
    elif blocker in {"launch", "steer"}:
        await getattr(ctx, blocker + "_lock").acquire()
    elif blocker == "attachments":
        ctx.transient_turn_attachment_dir = "/tmp/still-needed"
    elif blocker == "compact":
        ctx.auto_compact_apply_task = asyncio.Future()
    else:
        ctx.btw = True
    assert machine._ui_updates.busy_count() == 1
    await machine._command_scheduler.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["private", "dead", "generation", "missing-lease", "lease-turn", "lease-message",
                                  "preflight", "reconcile", "steer-files", "question", "tool-callback", "work"])
async def test_codex_update_requires_live_shared_owner_and_exact_recovery_lease(fault):
    machine, _ = _mk_machine()
    ctx = independent_session(machine, "codex")
    if fault == "private":
        ctx.sdk._using_daemon_proxy = False
    elif fault == "dead":
        ctx.sdk.proc.returncode = 0
    elif fault == "generation":
        ctx.sdk._daemon_process_identity = "old-generation"
    elif fault == "missing-lease":
        machine._codex_turn_leases.path.unlink()
    elif fault == "lease-turn":
        ctx.sdk.turn_id = "different-turn"
    elif fault == "lease-message":
        ctx.active_msg_id = "unpersisted-steer"
    elif fault == "preflight":
        ctx.sdk.turn_start_pending = True
    elif fault == "reconcile":
        ctx.codex_turn_start_reconciling = True
    elif fault == "steer-files":
        ctx.codex_steer_attachment_dirs.append("/tmp/still-needed")
    elif fault == "question":
        ctx.pending_asks["ask"] = object()
    elif fault == "tool-callback":
        ctx.sdk._server_request_tasks.add(asyncio.Future())
    elif fault == "work":
        ctx.space = "work"
    assert machine._ui_updates.busy_count() == 1
    await machine._command_scheduler.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["local-sdk", "unbound-worker", "lost-connection", "preflight", "control"])
async def test_claude_update_requires_attached_service_and_submitted_prompt(fault):
    machine, _ = _mk_machine()
    ctx = independent_session(machine, "claude")
    if fault == "local-sdk":
        ctx.sdk.client = object()
    elif fault == "unbound-worker":
        ctx.sdk.service_metadata = {"service_id": "old-worker"}
    elif fault == "lost-connection":
        ctx.sdk.client.connection.task.cancel()
    elif fault == "preflight":
        ctx.sdk.service_turn_metadata = {"id": "not-submitted-yet"}
    elif fault == "control":
        await ctx.sdk._control_request_lock.acquire()
    assert machine._ui_updates.busy_count() == 1
    await machine._command_scheduler.close()


@pytest.mark.asyncio
async def test_independent_background_jobs_do_not_hold_updates_but_local_jobs_do():
    from cc_remote.protocol import BackgroundProcessItem, DshJob

    machine, _ = _mk_machine()
    ctx = independent_session(machine, "claude")
    ctx.state, ctx.turn_task = "idle", None
    ctx.claude_active_tasks.add("native-agent")
    ctx.pending_asks["recoverable-service-question"] = object()
    assert machine._ui_updates.busy_count() == 0
    machine.sessions.clear()
    ctx = independent_session(machine, "codex")
    ctx.state, ctx.turn_task, ctx.sdk.turn_active = "idle", None, False
    ctx.codex_background_processes = {"native-agent": BackgroundProcessItem(
        item_id="native-agent", kind="agent", title="Agent", status="running")}
    assert machine._ui_updates.busy_count() == 0
    machine.sessions.clear()
    ctx = independent_session(machine, "dsh")
    ctx.state = "idle"
    ctx.sdk.children = [{"id": "child", "activity": "running"}]
    machine._dsh.jobs["session"] = [DshJob(id="job", label="Job", status="running")]
    assert machine._ui_updates.busy_count() == 0
    machine._dsh.questions["ask"] = asyncio.Future()
    assert machine._ui_updates.busy_count() == 1
    machine._dsh.questions.clear()
    machine._dsh.events_ready.clear()
    assert machine._ui_updates.busy_count() == 2
    await machine._command_scheduler.close()


@pytest.mark.asyncio
async def test_admitted_update_keeps_service_question_and_offline_result_without_resubmission(managed):
    from claude_agent_sdk import PermissionResultAllow, ToolPermissionContext
    from cc_remote.wrapper.sdk import SdkHandle
    from tests.test_claude_service import environment, released

    root, _, store = managed
    machine, _ = _mk_machine()
    updates = machine._ui_updates = UIUpdates(machine, root)
    state, _ = store.create(IDENTITY, "4.0.1", "4.0.0")
    store.save({**state, "phase": "waiting"})
    asked = asyncio.Event()

    async def pending_permission(*args):
        asked.set()
        await asyncio.Future()

    async def allow(*args):
        return PermissionResultAllow()

    async with environment() as (service, attach):
        first = await attach(permission=pending_permission)
        first.next_turn = {"id": "message", "prompt": "hello"}
        await first.query("hello")
        ctx = _mk_ctx("session", "native-session")
        machine.sessions[ctx.key] = ctx
        ctx.state, ctx.active_msg_id = "running", "message"
        ctx.sdk = SdkHandle(machine.cfg)
        ctx.sdk.client = first
        ctx.sdk.service_metadata = {"service_id": first.id}
        ctx.pending_asks["question"] = object()
        worker = service.sessions[first.id]
        permission = asyncio.create_task(worker.client.options.can_use_tool(
            "Bash", {"command": "true"}, ToolPermissionContext(tool_use_id="tool")))
        await asyncio.wait_for(asked.wait(), 2)
        assert updates.reserve(IDENTITY) == {"status": "ready"}
        await ctx.sdk.detach_for_shutdown()
        await released(worker)
        assert not worker.client.closed and worker.client.interrupts == 0
        assert not permission.done()
        await worker.client.queue.put({"type": "assistant", "message": {"content": "completed offline"}})
        await worker.client.queue.put({"type": "result", "subtype": "success"})
        restored = await attach(permission=allow)
        assert isinstance(await asyncio.wait_for(permission, 2), PermissionResultAllow)
        assert restored.id == first.id and restored.recovery["id"] == "message"
        replay = restored.receive_messages()
        assert (await anext(replay))["message"]["content"] == "completed offline"
        assert (await anext(replay))["subtype"] == "success"
        assert worker.client.prompts == ["hello"]
    await machine._command_scheduler.close()


@pytest.mark.asyncio
async def test_native_completion_cannot_start_wrapper_compaction_after_update_reserved(managed, monkeypatch, installer_lock):
    root, _, store = managed
    machine, _ = _mk_machine()
    ctx = independent_session(machine, "claude")
    updates = machine._ui_updates = UIUpdates(machine, root)
    state, _ = store.create(IDENTITY, "4.0.1", "4.0.0")
    store.save({**state, "phase": "waiting"})
    assert updates.reserve(IDENTITY) == {"status": "ready"}
    ctx.state, ctx.turn_task = "idle", None
    monkeypatch.setattr(machine, "_claude_auto_compact_event", lambda _: SimpleNamespace(pending=True))
    machine._schedule_pending_claude_auto_compact(ctx)
    assert ctx.auto_compact_apply_task is None
    await machine._command_scheduler.close()


@pytest.mark.asyncio
async def test_source_checkout_does_not_discover_real_user_installation():
    machine, _ = _mk_machine()
    assert machine._ui_updates.root is None
    await machine._ui_updates.start()
    assert machine._ui_updates.task is None
    assert (await machine._ui_updates.status())["managed"] is False
    await machine._command_scheduler.close()


def test_existing_installer_progress_waits_before_mutation(tmp_path, monkeypatch):
    installation = _installation(tmp_path, monkeypatch)
    mirror, marker, _ = _bundle(tmp_path, installation)
    monkeypatch.setenv("CC_REMOTE_RELEASE_BASE_URL", mirror.as_uri())
    phases = []
    def progress(phase):
        phases.append(phase)
        if phase == "ready":
            assert not marker.exists()
    updater.update(role="wrapper", target_version="4.0.1", check=False, progress=progress)
    assert phases == ["downloading", "validating", "updating_relay", "ready", "installing", "verifying"]
    assert marker.exists()


def test_browser_update_api_enforces_auth_origin_scope_and_strict_commands(tmp_path):
    cfg = _cfg(tmp_path, login_users_json=json.dumps({"owner": {"password": "password-for-owner", "machines": ["device-a"]}}))
    app = server.create_app(cfg)
    app.state.updates.request = AsyncMock(return_value={"schema": 1, "enabled": False})
    with TestClient(app, base_url=cfg.public_origin) as client:
        assert client.get("/api/updates/device-a").status_code == 401
        assert client.post("/api/login", json={"username": "owner", "password": "password-for-owner"}).status_code == 200
        assert client.get("/api/updates/device-b").status_code == 403
        assert client.post("/api/updates/device-a", json={"op": "check"}).status_code == 403
        headers = {"Origin": cfg.public_origin}
        for request in [{"op": "shell", "argv": ["rm"]}, {"op": "prune_cache", "job_id": IDENTITY},
                        {"op": "start", "job_id": IDENTITY, "version": "4.0.1", "argv": []},
                        {"op": "start", "job_id": "../escape", "version": "4.0.1"},
                        {"op": "lookup", "job_id": "../escape"}, {"op": "lookup", "job_id": IDENTITY, "version": "4.0.1"}]:
            assert client.post("/api/updates/device-a", json=request, headers=headers).status_code == 400
        assert app.state.updates.request.await_count == 0
        response = client.post("/api/updates/device-a", json={"op": "check"}, headers=headers)
        assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
        app.state.updates.request.assert_awaited_once_with("device-a", {"op": "check"})
        lookup = {"op": "lookup", "job_id": IDENTITY}
        assert client.post("/api/updates/device-a", json=lookup).status_code == 403
        assert client.post("/api/updates/device-b", json=lookup, headers=headers).status_code == 403
        assert client.post("/api/updates/device-a", json=lookup, headers=headers).status_code == 200
        app.state.updates.request.assert_awaited_with("device-a", lookup)


def test_maintenance_roundtrip_is_independent_of_chat_protocol(tmp_path):
    cfg = _cfg(tmp_path)
    app = server.create_app(cfg)
    with TestClient(app, base_url=cfg.public_origin) as client:
        assert client.post("/api/login", json={"password": cfg.login_password}).status_code == 200
        with client.websocket_connect("/ws/updates", headers={"Authorization": f"Bearer {cfg.wrapper_token}"}) as ws:
            ws.send_json({"schema": 1, "machine_id": "device-a"})
            assert ws.receive_json() == {"schema": 1, "ready": True}
            # Execute an HTTP call while the independent device channel answers.
            with ThreadPoolExecutor(1) as pool:
                future = pool.submit(client.get, "/api/updates/device-a")
                request = ws.receive_json()
                assert request["schema"] == 1 and "v" not in request
                ws.send_json({"schema": 1, "id": request["id"], "result": {"schema": 1, "managed": True}})
                assert future.result(timeout=3).json()["managed"] is True


@pytest.mark.parametrize("headers,hello", [
    ({}, {"schema": 1, "machine_id": "device-a"}),
    ({"Authorization": "Bearer " + "a" * 48, "Origin": "https://remote.example"}, {"schema": 1, "machine_id": "device-a"}),
    ({"Authorization": "Bearer " + "a" * 48}, {"schema": 1, "machine_id": "device-b"}),
])
def test_maintenance_socket_rejects_browser_or_wrong_device(tmp_path, headers, hello):
    cfg = _cfg(tmp_path, wrapper_tokens_json=json.dumps({"device-a": "a" * 48}))
    app = server.create_app(cfg)
    with TestClient(app, base_url=cfg.public_origin) as client, pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/ws/updates", headers=headers) as ws:
            ws.send_json(hello)
            ws.receive_json()


@pytest.mark.asyncio
async def test_revoked_idle_maintenance_peer_cannot_receive_a_command():
    hub = UpdateRelay()
    ws = SimpleNamespace(send_text=AsyncMock())
    hub.peers["device"] = Peer(ws, AsyncMock(return_value=False))
    with pytest.raises(UpdateChannelError, match="unavailable"):
        await hub.request("device", {"op": "start"})
    ws.send_text.assert_not_awaited()


def test_linux_setup_writes_only_fixed_root_validated_helper(managed, monkeypatch, tmp_path):
    root, _, store = managed
    value, account = launcher.installation(root)
    value.manifest['os'] = 'linux'
    monkeypatch.setattr(launcher, 'installation', lambda _root: (value, account))
    monkeypatch.setattr(launcher, 'require_job_manager', lambda system: None)
    from deploy import linux_service
    monkeypatch.setattr(linux_service, 'trusted', lambda path: None)
    helper = tmp_path / 'libexec' / 'cc-remote-ui-update-fixture'
    monkeypatch.setattr(launcher, 'helper_path', lambda _root: helper)
    monkeypatch.setattr(launcher, 'SUDOERS_DIRECTORY', tmp_path / 'sudoers')
    from deploy import ui_update_broker
    units = tmp_path / 'units'
    units.mkdir()
    monkeypatch.setattr(ui_update_broker, 'UNIT_DIRECTORY', units)
    monkeypatch.setattr(ui_update_broker, 'helper_path', lambda _root: helper)
    calls = []
    monkeypatch.setattr(launcher.subprocess, 'run', lambda args, **kw: calls.append(args) or SimpleNamespace(returncode=0))
    launcher.configure(root, enabled=True, allow_relay=True)
    assert calls[0][:2] == ['/usr/sbin/visudo', '-cf']
    content = helper.read_text()
    assert 'start:3|cancel:2' in content
    assert str(root / 'current/.venv/bin/python') in content
    assert f'--root {root}' in content
    assert '--root "$' not in content
    assert (tmp_path / 'sudoers' / helper.name).stat().st_mode & 0o777 == 0o440
    assert store.policy()['allow_relay_update'] is True
    assert 'NoNewPrivileges=yes' in (units / (helper.name + '@.service')).read_text()
    assert 'SocketMode=0660' in (units / (helper.name + '.socket')).read_text()
    launcher.configure(root, enabled=False)
    assert store.policy()['enabled'] is False


def test_no_systemd_cannot_enable_or_launch_linux_job(monkeypatch):
    monkeypatch.setattr(launcher.os, 'access', lambda *args: False)
    with pytest.raises(ValueError, match='OS job manager'):
        launcher.require_job_manager('linux')


@pytest.mark.asyncio
async def test_guard_preserves_target_and_prevents_cold_resume(managed, installer_lock):
    from cc_remote.protocol import Query, SwitchSession
    root, _, store = managed
    machine, transport = _mk_machine()
    updates = UIUpdates(machine, root)
    with store.lock():
        state, _ = store.create(IDENTITY, '4.0.1', '4.0.0')
        store.save({**state, 'phase': 'installing'})
    updates.reserved = IDENTITY
    machine.focused_sid = 'foreground'
    error = await updates.reject(Query(prompt='new', msg_id='q', sid='background'))
    assert error.sid == 'background'
    switch = await updates.reject(SwitchSession(session_id='cold-session'))
    assert switch.code == 'update_in_progress'
    assert switch.sid == 'cold-session'
    await machine._command_scheduler.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("reserve_during_check", [False, True])
async def test_catalog_network_error_does_not_release_maintenance(managed, monkeypatch, reserve_during_check, installer_lock):
    root, _, store = managed
    machine, _ = _mk_machine()
    updates = UIUpdates(machine, root)
    with store.lock():
        state, _ = store.create(IDENTITY, '4.0.1', '4.0.0')
        store.save({**state, 'phase': 'installing'})
    updates.reserved = None if reserve_during_check else IDENTITY
    def fail_catalog(*args):
        # The admission barrier can activate while the network check is in flight.
        updates.reserved = IDENTITY
        raise OSError('network failed')
    monkeypatch.setattr(device_updates, 'release_catalog', fail_catalog)
    assert (await updates.status(check=True))['maintenance'] is True
    with store.lock():
        store.save({**store.active(), 'phase': 'succeeded'})
    assert (await updates.status())['maintenance'] is False
    await machine._command_scheduler.close()


@pytest.mark.asyncio
async def test_catalog_failure_survives_status_poll_until_successful_recheck(managed, monkeypatch):
    root, _, store = managed
    machine, _ = _mk_machine()
    machine._local_control = SimpleNamespace(socket=Path(store.policy()['control_socket']), server=object())
    updates = UIUpdates(machine, root)
    updates.catalog = {'version': '4.0.0', 'notes': ''}
    monkeypatch.setattr(device_updates, 'release_catalog', lambda *_: (_ for _ in ()).throw(ConnectionError()))
    first = await updates.status(check=True)
    assert first['reason'] == 'network'
    assert (await updates.status())['reason'] == 'network'
    updates.checked_at = 0
    monkeypatch.setattr(device_updates, 'release_catalog', lambda *_: {'version': '4.0.1', 'notes': ''})
    assert (await updates.status(check=True))['reason'] is None
    assert (await updates.status())['latest']['version'] == '4.0.1'
    await machine._command_scheduler.close()


@pytest.mark.asyncio
async def test_legacy_device_authorization_uses_only_fixed_installation_command(managed, monkeypatch):
    root, release, _ = managed
    updates = UIUpdates(SimpleNamespace(), root)
    calls = []
    monkeypatch.setattr(device_updates.subprocess, 'run', lambda argv, **kwargs:
                        calls.append((argv, kwargs)) or SimpleNamespace(stdout=b'{"ok":true}', returncode=0))
    assert await updates.handle({'op': 'authorize'}) == {'ok': True}
    assert calls[0][0] == [str(release / '.venv/bin/python'), '-I', '-B',
                            str(release / 'deploy/ui_update_job.py'), '--root', str(root), 'authorize']
    assert calls[0][1]['stdin'] == subprocess.DEVNULL
    assert await updates.handle({'op': 'authorize', 'command': 'anything'}) == {'ok': False, 'reason': 'invalid_request'}
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_legacy_linux_authorization_uses_verified_user_manager(managed, monkeypatch):
    from cc_remote.wrapper import codex_service
    from deploy import linux_service
    root, release, _ = managed
    current = SimpleNamespace(release=release)
    monkeypatch.setattr(device_updates, 'host_platform', lambda: ('linux', 'x86_64'))
    monkeypatch.setattr(device_updates, 'read_installation', lambda *_: current)
    monkeypatch.setattr(linux_service, 'trusted', lambda *_: None)
    monkeypatch.setattr(os, 'geteuid', lambda: 1000)
    environment = {'PATH': os.defpath, 'XDG_RUNTIME_DIR': '/run/user/1000',
                   'DBUS_SESSION_BUS_ADDRESS': 'unix:path=/run/user/1000/bus'}
    monkeypatch.setattr(codex_service, 'user_manager_environment', lambda: environment)
    calls = []
    monkeypatch.setattr(device_updates.subprocess, 'run', lambda argv, **kwargs:
                        calls.append((argv, kwargs)) or SimpleNamespace(stdout=b'{"ok":true}', returncode=0))
    assert await UIUpdates(SimpleNamespace(), root).handle({'op': 'authorize'}) == {'ok': True}
    assert calls[0][0][:6] == ['/usr/bin/systemd-run', '--user', '--collect', '--wait', '--pipe', '/usr/bin/pkexec']
    assert calls[0][1]['env'] == environment


@pytest.mark.asyncio
async def test_worker_pid_reuse_is_unknown_and_never_unblocks_installation(managed, monkeypatch, installer_lock):
    root, _, store = managed
    machine, _ = _mk_machine()
    machine._local_control.socket = Path(store.policy()['control_socket'])
    machine._local_control.server = object()
    updates = UIUpdates(machine, root)
    prepare_worker(store, monkeypatch)
    store.save({**store.active(), 'phase': 'installing', 'worker_pid': 123, 'worker_start': 999})
    updates.reserved = IDENTITY
    state = await updates.status()
    assert state['job']['phase'] == 'unknown'
    assert state['job']['reason'] == 'job_unknown'
    assert updates.guarded()
    assert 'worker_pid' not in state['job']
    exact = await updates.handle({'op': 'lookup', 'job_id': IDENTITY})
    assert exact['receipt'] == 'found' and exact['job']['phase'] == 'unknown'
    assert exact['job']['reason'] == 'job_unknown' and 'worker_pid' not in exact['job']
    await machine._command_scheduler.close()


@pytest.mark.asyncio
async def test_missing_control_barrier_cannot_launch(managed, monkeypatch):
    root, _, _ = managed
    machine, _ = _mk_machine()
    updates = UIUpdates(machine, root)
    monkeypatch.setattr(updates, 'invoke', lambda *args: pytest.fail('must not launch'))
    result = await updates.handle({'op': 'start', 'job_id': IDENTITY, 'version': '4.0.1'})
    assert result == {'ok': False, 'reason': 'control_unavailable'}
    await machine._command_scheduler.close()


def test_installer_failure_starts_recovery_before_new_job(managed, monkeypatch):
    root, _, store = managed
    prepare_worker(store, monkeypatch)
    def fail(**kwargs):
        kwargs['progress']('installing')
        raise updater.UpdateError('installer did not complete successfully')
    monkeypatch.setattr(launcher, 'update', fail)
    launcher.run(root, IDENTITY)
    assert store.active()['phase'] == 'verifying'
    assert store.active()['reason'] == 'recovering'
    with pytest.raises(ValueError, match='pending'):
        store.create('b' * 32, '4.0.1', '4.0.0')


@pytest.mark.parametrize("failure", [
    "submit-timeout", "submit-disconnect", "invalid-ack", "status-timeout",
    "status-disconnect", "health-unavailable", "failed-unit", "preflight-denied",
])
def test_relay_uncertainty_preserves_transaction_without_locking_chat(managed, monkeypatch, failure):
    root, _, store = managed
    launcher.configure(root, enabled=True, allow_relay=True)
    prepare_worker(store, monkeypatch)
    value, _ = launcher.installation(root)
    monkeypatch.setattr(update_relay, "relay_origin", lambda _: "https://relay.example.test")
    relay = update_relay.RelayUpdate(value, "fixture-relay")
    updates = UIUpdates(SimpleNamespace(sessions={}), root)
    requests = []
    calls = []
    monkeypatch.setattr(update_relay.time, "sleep", lambda _: None)
    def inspect(_origin):
        if requests and failure == "health-unavailable":
            raise updater.UpdateError("Relay health check failed")
        return {"version": "4.0.1" if requests else "4.0.0", "protocol": 72}
    monkeypatch.setattr(update_relay, "relay_release", inspect)

    def ssh(argv, **kwargs):
        assert argv[0] == "/usr/bin/ssh", "only the SSH boundary is stubbed"
        command = shlex.split(argv[-1])
        calls.append(command)
        stage = "status" if "systemctl" in command else "submit" if len(command) == 7 else "preflight"
        if stage == "submit":
            requests.append(json.loads(command[-1]))
        if stage == "status" and failure.startswith("submit-"):
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        if stage == "status" and failure == "invalid-ack":
            return SimpleNamespace(returncode=0, stdout="LoadState=not-found\nActiveState=inactive\nSubState=dead\n", stderr="")
        if failure == f"{stage}-timeout":
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        if failure == f"{stage}-disconnect" or failure == "preflight-denied" and stage == "preflight":
            return SimpleNamespace(returncode=255, stdout="", stderr="Permission denied" if stage == "preflight"
                                   else "Connection reset by peer")
        if stage == "preflight":
            output = '{"domain":"relay.example.test","version":"4.0.0"}'
        elif stage == "submit":
            output = "invalid acknowledgement" if failure == "invalid-ack" else '{"status":"submitted"}'
        else:
            output = ("LoadState=loaded\nActiveState=failed\n" if failure == "failed-unit" else
                      "LoadState=loaded\nActiveState=active\nSubState=exited\nResult=success\nExecMainStatus=0\n")
        return SimpleNamespace(returncode=0, stdout=output, stderr="")

    monkeypatch.setattr(update_relay.subprocess, "run", ssh)
    def update(**kwargs):
        kwargs["progress"]("updating_relay")
        assert not updates.guarded()
        relay.ensure("4.0.1", 72, allow_protocol_change=False)
        pytest.fail("an uncertain Relay cannot activate the device")
    monkeypatch.setattr(launcher, "update", update)
    launcher.run(root, IDENTITY)
    if failure == "preflight-denied":
        assert store.active()["phase"] == "blocked"
        assert store.active()["reason"] == "ssh_auth"
        assert not relay.journal.exists() and not requests
        assert not updates.guarded()
        return

    assert store.active()["phase"] == "failed"
    assert store.active()["reason"] == "relay_unconfirmed"
    assert not updates.guarded()
    assert not UIUpdates(SimpleNamespace(), root).guarded()
    transaction = json.loads(relay.journal.read_text())
    assert transaction["complete"] is False
    assert all(request["unit"] == transaction["unit"] for request in requests)
    before = list(calls)
    assert launcher.launch(root, IDENTITY, "4.0.1")["phase"] == "failed"
    launcher.run(root, IDENTITY)
    assert calls == before, "the original worker must not execute again"
    with store.lock():
        _, created = store.create("b" * 32, "4.0.1", "4.0.0")
    assert created, "the user can retry while retaining the upstream transaction"
    assert json.loads(relay.journal.read_text()) == transaction



def test_linux_os_job_has_system_path_and_collects_after_exit(managed, monkeypatch):
    root, _, store = managed
    value, account = launcher.installation(root)
    value.manifest['os'] = 'linux'
    monkeypatch.setattr(launcher, 'installation', lambda _root: (value, account))
    monkeypatch.setattr(launcher, 'require_job_manager', lambda system: None)
    calls = []
    def submit(args, **kwargs):
        calls.append(args)
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(launcher.subprocess, 'run', submit)
    launcher.launch(root, IDENTITY, '4.0.1')
    assert calls[0][0] == '/usr/bin/systemd-run'
    assert '--collect' in calls[0] and '--no-block' in calls[0]
    assert '--setenv=PATH=/usr/sbin:/usr/bin:/sbin:/bin' in calls[0]
    assert '--setenv=HOME=' + pwd.getpwuid(0).pw_dir in calls[0]
    assert '--setenv=USER=' + pwd.getpwuid(0).pw_name in calls[0]
    assert calls[0][-2:] == ['run', IDENTITY]
    assert store.active()['phase'] == 'submitting'


def test_mac_completed_os_job_is_retired_only_after_terminal_receipt(managed, monkeypatch):
    root, _, store = managed
    state, _ = store.create(IDENTITY, '4.0.1', '4.0.0')
    calls = []
    monkeypatch.setattr(launcher.subprocess, 'run', lambda args, **kw: calls.append(args))
    launcher.retire(root, IDENTITY)
    assert not calls
    store.save({**state, 'phase': 'succeeded'})
    launcher.retire(root, IDENTITY)
    assert calls == [['/bin/launchctl', 'bootout', f'gui/{os.geteuid()}/cc-remote-ui-update-{IDENTITY}']]


def test_ui_receipt_alone_never_restores_an_activation_reservation(managed):
    root, _, store = managed
    state, _ = store.create(IDENTITY, '4.0.1', '4.0.0')
    machine = SimpleNamespace()
    store.save({**state, 'phase': 'unknown', 'reason': 'launch_unknown'})
    assert UIUpdates(machine, root).reserved is None
    store.save({**state, 'phase': 'updating_relay', 'worker_pid': 123})
    assert UIUpdates(machine, root).reserved is None
    store.save({**state, 'phase': 'installing', 'worker_pid': 123})
    assert UIUpdates(machine, root).reserved is None
    store.save({**state, 'phase': 'unknown', 'worker_pid': 123})
    assert UIUpdates(machine, root).reserved is None


def test_disabling_permission_during_download_stops_before_activation(managed, monkeypatch):
    root, _, store = managed
    prepare_worker(store, monkeypatch)
    def update(**kwargs):
        kwargs['progress']('downloading')
        launcher.configure(root, enabled=False)
        kwargs['progress']('validating')
        pytest.fail('disabled update must never activate')
    monkeypatch.setattr(launcher, 'update', update)
    launcher.run(root, IDENTITY)
    assert store.active()['phase'] == 'cancelled'


def test_interrupted_download_waits_and_recovers_without_a_browser(managed, monkeypatch):
    from cc_remote.update_errors import DownloadError
    root, _, store = managed
    prepare_worker(store, monkeypatch)
    calls = []
    waiting = []
    def update(**kwargs):
        calls.append(kwargs)
        assert kwargs['allow_protocol_change'] is True
        if len(calls) == 1:
            kwargs['progress']('downloading')
            raise DownloadError('network interrupted', transient=True)
        assert store.active()['phase'] == 'waiting_network'
        kwargs['progress']('downloading')
        kwargs['progress']('verifying')
    monkeypatch.setattr(launcher, 'update', update)
    monkeypatch.setattr(launcher.time, 'sleep', lambda _: waiting.append(store.active()['phase']))
    launcher.run(root, IDENTITY)
    assert len(calls) == 2 and set(waiting) == {'waiting_network'}
    assert store.active()['phase'] == 'succeeded'


def test_network_wait_can_be_cancelled_before_another_attempt(managed, monkeypatch):
    from cc_remote.update_errors import DownloadError
    root, _, store = managed
    prepare_worker(store, monkeypatch)
    calls = []
    def update(**kwargs):
        calls.append(True)
        kwargs['progress']('downloading')
        raise DownloadError('offline', transient=True)
    monkeypatch.setattr(launcher, 'update', update)
    monkeypatch.setattr(launcher.time, 'sleep', lambda _: launcher.cancel(root, IDENTITY))
    launcher.run(root, IDENTITY)
    assert len(calls) == 1
    assert store.active()['phase'] == 'cancelled'


def test_os_restarted_download_worker_resumes_only_before_activation(managed, monkeypatch):
    root, _, store = managed
    prepare_worker(store, monkeypatch)
    store.save({**store.active(), 'phase': 'waiting_network', 'attempt_started': True,
                'worker_pid': 12345, 'worker_start': 99})
    calls = []
    monkeypatch.setattr(launcher, 'update', lambda **kwargs: calls.append(kwargs))
    monkeypatch.setattr(launcher, 'resume_original', lambda *_: pytest.fail('download has no installer to recover'))
    launcher.run(root, IDENTITY)
    assert len(calls) == 1
    assert calls[0]['target_version'] == '4.0.1'
    assert store.active()['phase'] == 'succeeded'


@pytest.mark.parametrize('phase', ['preparing', 'downloading', 'waiting_network', 'validating'])
def test_observation_before_os_restart_keeps_the_original_download_pending(managed, monkeypatch, phase):
    root, release, store = managed
    state, _ = store.create(IDENTITY, '4.0.1', '4.0.0')
    store.save({**state, 'phase': phase, 'attempt_started': True, 'original_release': str(release),
                'worker_pid': 12345, 'worker_start': 99})
    monkeypatch.setattr(launcher, 'worker_alive', lambda _: False)
    monkeypatch.setattr(launcher, 'spawn_worker', lambda *_: pytest.fail('the original OS job owns this download'))
    monkeypatch.setattr(launcher.subprocess, 'run', lambda *args, **kwargs:
                        SimpleNamespace(returncode=0, stdout='state = waiting\n'))
    assert launcher.reconcile(root, IDENTITY)['phase'] == phase
    assert store.active()['worker_pid'] == 12345


@pytest.mark.parametrize('explicit', [False, True])
@pytest.mark.parametrize('phase', ['preparing', 'downloading', 'waiting_network', 'validating'])
def test_os_download_job_removed_after_reboot_is_settled(managed, monkeypatch, phase, explicit):
    from cc_remote.update_download import DownloadCache

    root, release, store = managed
    value, account = launcher.installation(root)
    value.manifest['os'] = 'linux'
    monkeypatch.setattr(launcher, 'installation', lambda _: (value, account))
    monkeypatch.setattr(launcher, 'require_job_manager', lambda _: None)
    monkeypatch.setattr(launcher, 'worker_alive', lambda _: False)
    state, _ = store.create(IDENTITY, '4.0.1', '4.0.0')
    store.save({**state, 'phase': phase, 'attempt_started': True, 'original_release': str(release),
                'worker_pid': 12345, 'worker_start': 99})
    cache = DownloadCache(root)
    key, binding = cache.identity('https://example.test/cc-remote-wrapper-v4.0.1-linux-arm64.tar.gz',
                                  'cc-remote-wrapper-v4.0.1-linux-arm64.tar.gz', 'a' * 64)
    with cache.lock():
        cache._write(key, binding)
        partial = cache.folder / f'{key}.part'
        partial.write_bytes(b'previous download')
    calls = []

    def inspect_job(args, **kwargs):
        calls.append(args)
        return SimpleNamespace(returncode=4, stdout='LoadState=not-found\nActiveState=inactive\nSubState=dead\nJob=0\n')

    monkeypatch.setattr(launcher.subprocess, 'run', inspect_job)
    monkeypatch.setattr(launcher, 'spawn_worker', lambda *args: calls.append(args))
    result = launcher.reconcile(root, IDENTITY, explicit=explicit)
    assert result['phase'] == 'failed' and result['reason'] == 'worker_exited'
    assert calls[0][0] == '/usr/bin/systemctl'
    assert f'cc-remote-ui-update-{IDENTITY}.service' in calls[0]
    assert launcher.launch(root, 'b' * 32, '4.0.1')['phase'] == 'submitting'
    assert partial.read_bytes() == b'previous download'


@pytest.mark.parametrize('response,pending', [
    ('LoadState=loaded\nActiveState=activating\nSubState=auto-restart\nJob=0\n', True),
    ('LoadState=loaded\nActiveState=inactive\nSubState=dead\nJob=42\n', None),
    ('LoadState=loaded\nActiveState=failed\nSubState=failed\nJob=0\n', False),
    ('LoadState=loaded\nActiveState=inactive\nSubState=dead\nJob=0\n', False),
    ('LoadState=loaded\nActiveState=inactive\nSubState=dead\n', None),
    ('', None),
])
def test_os_download_job_inspection_preserves_restarts_and_unknown_states(managed, monkeypatch, response, pending):
    root, _, _ = managed
    value, account = launcher.installation(root)
    value.manifest['os'] = 'linux'
    calls = []
    monkeypatch.setattr(launcher.subprocess, 'run', lambda args, **kwargs:
                        calls.append(args) or SimpleNamespace(returncode=0, stdout=response))
    assert launcher.os_job_pending(value, account, {'id': IDENTITY, 'recovery_generation': 2}) is pending
    assert f'cc-remote-ui-update-{IDENTITY}-recovery-2.service' in calls[0]


@pytest.mark.parametrize('system', ['darwin', 'linux'])
@pytest.mark.parametrize('failure', ['unreachable', 'timeout'])
def test_unavailable_os_job_manager_keeps_a_download_receipt_pending(managed, monkeypatch, system, failure):
    root, release, store = managed
    value, account = launcher.installation(root)
    value.manifest['os'] = system
    monkeypatch.setattr(launcher, 'installation', lambda _: (value, account))
    state, _ = store.create(IDENTITY, '4.0.1', '4.0.0')
    store.save({**state, 'phase': 'waiting_network', 'attempt_started': True, 'original_release': str(release),
                'worker_pid': 12345, 'worker_start': 99})
    monkeypatch.setattr(launcher, 'worker_alive', lambda _: False)

    def unavailable(*args, **kwargs):
        if failure == 'timeout':
            raise subprocess.TimeoutExpired(args[0], 10)
        return SimpleNamespace(returncode=1, stdout='', stderr='manager unavailable')

    monkeypatch.setattr(launcher.subprocess, 'run', unavailable)
    assert launcher.reconcile(root, IDENTITY, explicit=True)['phase'] == 'waiting_network'


@pytest.mark.parametrize('missing', [False, True])
def test_macos_download_job_inspection_uses_the_owned_launchd_service(managed, monkeypatch, missing):
    root, _, _ = managed
    value, account = launcher.installation(root)
    calls = []

    def inspect_job(args, **kwargs):
        calls.append(args)
        return SimpleNamespace(returncode=113 if missing else 0, stdout='',
                               stderr=f'Could not find service "cc-remote-ui-update-{IDENTITY}"' if missing else '')

    monkeypatch.setattr(launcher.subprocess, 'run', inspect_job)
    assert launcher.os_job_pending(value, account, {'id': IDENTITY}) is (not missing)
    assert calls == [['/bin/launchctl', 'print', f'gui/{account.pw_uid}/cc-remote-ui-update-{IDENTITY}']]


@pytest.mark.parametrize('cancellation', ['requested', 'disabled'])
def test_lost_os_job_applies_prior_cancellation_and_reclaims_download(managed, monkeypatch, cancellation):
    from cc_remote.update_download import DownloadCache

    root, _, store = managed
    value, account = launcher.installation(root)
    value.manifest['os'] = 'linux'
    monkeypatch.setattr(launcher, 'installation', lambda _: (value, account))
    monkeypatch.setattr(launcher, 'worker_alive', lambda _: False)
    monkeypatch.setattr(launcher.subprocess, 'run', lambda *args, **kwargs:
                        SimpleNamespace(returncode=0, stdout='LoadState=not-found\nActiveState=inactive\nSubState=dead\nJob=0\n'))
    state, _ = store.create(IDENTITY, '4.0.1', '4.0.0')
    store.save({**state, 'phase': 'waiting_network', 'attempt_started': True,
                'worker_pid': 12345, 'worker_start': 99, 'cancel_requested': cancellation == 'requested'})
    if cancellation == 'disabled':
        launcher.configure(root, enabled=False)
    cache = DownloadCache(root)
    key, binding = cache.identity('https://example.test/cc-remote-wrapper-v4.0.1-linux-arm64.tar.gz',
                                  'cc-remote-wrapper-v4.0.1-linux-arm64.tar.gz', 'a' * 64)
    with cache.lock():
        cache._write(key, binding)
        partial = cache.folder / f'{key}.part'
        partial.write_bytes(b'previous download')
    assert launcher.reconcile(root, IDENTITY)['phase'] == 'cancelled'
    assert not partial.exists()


@pytest.mark.parametrize('phase', ['downloading', 'waiting_network'])
def test_cancel_departed_download_worker_does_not_wait_for_a_lost_os_job(managed, monkeypatch, phase):
    from cc_remote.update_download import DownloadCache

    root, _, store = managed
    state, _ = store.create(IDENTITY, '4.0.1', '4.0.0')
    store.save({**state, 'phase': phase, 'attempt_started': True, 'worker_pid': 12345, 'worker_start': 99})
    monkeypatch.setattr(launcher, 'worker_alive', lambda _: False)
    monkeypatch.setattr(launcher, 'retire', lambda *_: None)
    monkeypatch.setattr(launcher, 'update', lambda **_: pytest.fail('cancelled worker must not restart installation'))
    cache = DownloadCache(root)
    key, binding = cache.identity('https://example.test/cc-remote-wrapper-v4.0.1-darwin-arm64.tar.gz',
                                  'cc-remote-wrapper-v4.0.1-darwin-arm64.tar.gz', 'a' * 64)
    with cache.lock():
        cache._write(key, binding)
        partial = cache.folder / f'{key}.part'
        partial.write_bytes(b'previous download')
    assert launcher.cancel(root, IDENTITY)['phase'] == 'cancelled'
    assert not partial.exists()
    launcher.run(root, IDENTITY)
    assert store.state(IDENTITY)['phase'] == 'cancelled'


@pytest.mark.parametrize('boundary', ['lock', 'receipt'])
def test_departed_download_cancellation_defers_to_an_accepted_installer(managed, monkeypatch, boundary):
    from cc_remote import activation
    from contextlib import nullcontext

    root, _, store = managed
    state, _ = store.create(IDENTITY, '4.0.1', '4.0.0')
    store.save({**state, 'phase': 'validating', 'attempt_started': True, 'worker_pid': 12345, 'worker_start': 99})
    monkeypatch.setattr(launcher, 'worker_alive', lambda _: False)
    if boundary == 'receipt':
        monkeypatch.setattr(activation, 'receipt', lambda *args: {'phase': 'stopping'})
    with updater.update_lock(root) if boundary == 'lock' else nullcontext():
        result = launcher.cancel(root, IDENTITY)
    assert result['phase'] == 'validating' and result['cancel_requested']


def test_confirmed_update_can_launch_while_catalog_network_is_unavailable(managed, monkeypatch):
    root, _, _ = managed
    monkeypatch.setattr(updater, 'latest_version', lambda _: pytest.fail('launch must not depend on catalog connectivity'))
    calls = []
    monkeypatch.setattr(launcher.subprocess, 'run', lambda argv, **kw: calls.append(argv) or SimpleNamespace(returncode=0))
    assert launcher.launch(root, IDENTITY, '4.0.1')['version'] == '4.0.1'
    assert len(calls) == 1


def test_periodic_download_cleanup_defers_to_an_active_installer(managed, monkeypatch):
    from cc_remote.update_download import DownloadCache
    root, _, _ = managed
    cache = DownloadCache(root)
    key, binding = cache.identity('https://example.test/cc-remote-wrapper-v4.0.1-darwin-arm64.tar.gz',
                                  'cc-remote-wrapper-v4.0.1-darwin-arm64.tar.gz', 'a' * 64)
    with cache.lock():
        cache._write(key, binding)
    receipt = cache.folder / f'{key}.json'
    value = json.loads(receipt.read_text())
    receipt.write_text(json.dumps({**value, 'accessed_at': 1}))
    with updater.update_lock(root):
        assert launcher.prune_download_cache(root) == {'deferred': True}
        assert receipt.exists()
    assert launcher.prune_download_cache(root) == {'deferred': False}
    assert not receipt.exists()


@pytest.mark.parametrize('version', [None, '4.0.1'])
def test_download_cleanup_does_not_hold_the_installation_lock_waiting_for_curl(managed, version):
    from cc_remote.update_download import DownloadCache

    root, _, _ = managed
    with DownloadCache(root).lock():
        assert launcher.prune_download_cache(root, version=version) == {'deferred': True}
        with updater.update_lock(root):
            pass


def test_cancellation_before_a_delayed_start_is_durable_and_never_launches(managed, monkeypatch):
    root, _, store = managed
    monkeypatch.setattr(launcher.subprocess, 'run', lambda *a, **kw: pytest.fail('cancelled start must not submit an OS job'))
    assert launcher.cancel(root, IDENTITY) is None
    assert store.cancellation(IDENTITY)['id'] == IDENTITY
    # A different active update keeps its own receipt and focus.
    other, _ = store.create('b' * 32, '4.0.1', '4.0.0')
    assert launcher.launch(root, IDENTITY, '4.0.1')['phase'] == 'cancelled'
    assert launcher.launch(root, IDENTITY, '4.0.1')['phase'] == 'cancelled'
    assert store.active()['id'] == other['id']
