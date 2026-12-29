"""Isolate service-session recovery failures without weakening identity checks."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from claude_agent_sdk import PermissionResultAllow, ToolPermissionContext

from cc_remote.claude_service.client import RemoteClient
from cc_remote.wrapper import claude_service
from tests.test_claude_service import environment, released
from tests.test_multisession import _mk_ctx, _mk_machine


@pytest.mark.parametrize("native_id", [None, "11111111-1111-4111-8111-111111111111"])
def test_startup_reuses_recovered_default_claude_resident(native_id, tmp_path, monkeypatch):
    from tests.test_codex_controls import _FiniteTransport

    async def go():
        machine, _ = _mk_machine()
        machine.cfg.cc_cwd = str(tmp_path.resolve())
        machine.cfg.resume_session_id = ""
        machine.transport = _FiniteTransport()
        ctx = _mk_ctx(native_id or "tmp-prewarm", native_id)
        ctx.cwd = machine.cfg.cc_cwd
        ctx.claude_profile_id = machine._claude_profile().id
        ctx.sdk = SimpleNamespace(detach_for_shutdown=AsyncMock())

        async def restore(target):
            target.sessions[ctx.key] = ctx

        monkeypatch.setattr(claude_service, "restore", restore)
        spawn = AsyncMock(return_value=None)
        monkeypatch.setattr(machine, "_spawn", spawn)
        await machine.run()
        spawn.assert_not_awaited()
        assert machine.focused_sid == ctx.key
        assert list(machine.sessions) == [ctx.key]
        ctx.sdk.detach_for_shutdown.assert_awaited_once()

    asyncio.run(go())


@pytest.mark.parametrize("cancel_first", [False, True])
def test_live_prewarm_recovery_does_not_require_a_materialized_transcript(monkeypatch, cancel_first):
    from cc_remote.wrapper.sdk import SdkHandle

    async def go():
        async with environment() as (service, attach):
            monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(service.directory / "profile"))
            machine, _ = _mk_machine()
            profile = machine._claude_profile()
            original = await attach(profile=str(profile.config_dir), session_id="11111111-1111-4111-8111-111111111111")
            machine.cfg.claude_service_socket = original.connection.socket_path
            await original.call("metadata", {"value": {
                "profile_id": profile.id, "cwd": str(service.directory.resolve()),
                "btw": False, "work_id": None,
            }})
            worker = service.sessions[original.id]
            await original.detach()
            await released(worker)
            catalog = Mock(return_value=None)
            monkeypatch.setattr(machine, "_claude_catalog_session_info", catalog)
            monkeypatch.setattr(machine, "_load_history", AsyncMock())
            monkeypatch.setattr(machine, "_prime_claude_ownership", AsyncMock())
            monkeypatch.setattr(SdkHandle, "preflight", staticmethod(lambda _: None))

            # A cold resume still requires a real catalog entry.
            assert await machine._spawn(resume_id="11111111-1111-4111-8111-111111111111") is None
            catalog.assert_called_once()
            catalog.reset_mock()
            try:
                if cancel_first:
                    # Cancelling a new controller must leave the existing worker attachable.
                    with monkeypatch.context() as probe:
                        probe.setattr(machine, "_persist_claude_session_controls",
                                      AsyncMock(side_effect=asyncio.CancelledError()))
                        with pytest.raises(asyncio.CancelledError):
                            await claude_service.restore(machine)
                    await released(worker)
                    assert not machine.sessions and not worker.client.closed
                    assert list(service.sessions) == [worker.id]
                await claude_service.restore(machine)
                assert len(machine.sessions) == 1
                ctx = next(iter(machine.sessions.values()))
                assert ctx.sdk.client.id == worker.id
                assert ctx.session_id == "11111111-1111-4111-8111-111111111111"
                assert ctx.cwd == str(service.directory.resolve())
                assert list(service.sessions) == [worker.id]
                assert worker.client.prompts == []
                assert not worker.client.closed
                catalog.assert_not_called()
            finally:
                for ctx in machine.sessions.values():
                    await ctx.sdk.detach_for_shutdown()

    asyncio.run(go())


def recovery_machine(profile, spawn, *, socket="current", drain_socket=""):
    return SimpleNamespace(
        cfg=SimpleNamespace(claude_service_socket=socket,
                            claude_service_drain_socket=drain_socket),
        _claude_profile=lambda profile_id: profile,
        _spawn=spawn,
    )


def session_item(profile, session_id):
    return {"id": "worker-" + session_id, "metadata": {
        "profile_id": profile.id, "profile_root": str(profile.config_dir),
        "session_id": session_id, "cwd": str(profile.config_dir), "space": "code",
    }}


@pytest.mark.asyncio
async def test_service_recovery_restores_the_pre_capture_route(tmp_path):
    machine, _ = _mk_machine()
    profile = machine._claude_profile()
    item = session_item(profile, "native-question")
    item["metadata"]["key"] = "tmp-unanswered"
    ctx = SimpleNamespace(key="native-question", cwd=str(tmp_path))
    machine._spawn = AsyncMock(return_value=ctx)
    await claude_service._restore_session(machine, "existing-service", item)
    assert machine._resolve_session_alias("tmp-unanswered") == ctx.key
    assert machine._spawn.await_args.kwargs["_service_worker_id"] == item["id"]
    assert machine.focused_sid is None


@pytest.mark.parametrize("failure", ["none", "exception"])
def test_one_failed_session_does_not_strand_other_accepted_turns(failure, monkeypatch):
    async def go():
        warnings = []
        monkeypatch.setattr(claude_service, "log", SimpleNamespace(
            warning=lambda message, **fields: warnings.append((message, fields))), raising=False)

        async def allow(*args):
            return PermissionResultAllow()

        async with environment() as (service, attach):
            profile = SimpleNamespace(id="primary", config_dir=service.directory / "profile")
            originals = {}
            workers = {}
            for name in ("healthy-before", "broken", "healthy-after"):
                client = await attach(session_id=name, permission=allow)
                await client.call("metadata", {"value": {
                    "profile_id": profile.id, "profile_root": str(profile.config_dir),
                    "cwd": str(service.directory),
                }})
                client.next_turn = {"id": "original-" + name}
                await client.query("accepted once: " + name)
                originals[name] = client
                workers[name] = service.sessions[client.id]
                await client.detach()
                await released(workers[name])

            attempted = []
            recovered = []
            permissions = [asyncio.create_task(workers[name].client.options.can_use_tool(
                "Bash", {"command": "true"}, ToolPermissionContext(tool_use_id=name)))
                for name in ("healthy-before", "healthy-after")]

            async def spawn(**kwargs):
                name = kwargs["resume_id"]
                attempted.append(name)
                assert kwargs["_service_recovering"] is True
                assert kwargs["_service_worker_id"] == workers[name].id
                if name == "broken":
                    if failure == "exception":
                        raise OSError("private provider details")
                    return None
                client = RemoteClient(kwargs["_service_socket"],
                                      options=originals[name].options,
                                      metadata=workers[name].metadata.copy())
                recovered.append(client)
                await client.connect()
                client.ready.set()
                return SimpleNamespace(sdk=SimpleNamespace(client=client))

            machine = recovery_machine(profile, spawn,
                                       socket=originals["broken"].connection.socket_path)
            try:
                await claude_service.restore(machine)
                assert attempted == ["healthy-before", "broken", "healthy-after"]
                answers = await asyncio.wait_for(asyncio.gather(*permissions), 2)
                assert all(isinstance(answer, PermissionResultAllow) for answer in answers)
                assert workers["healthy-before"].controller is not None
                assert workers["healthy-after"].controller is not None
                assert workers["broken"].controller is None
                for name, worker in workers.items():
                    assert worker.client.prompts == ["accepted once: " + name]
                    assert worker.turn["id"] == "original-" + name
                    assert not worker.client.closed
                assert len(warnings) == 1
                assert warnings[0][1]["service_id"] == workers["broken"].id
                assert warnings[0][1]["error_type"] == (
                    "OSError" if failure == "exception" else "RuntimeError")
                assert "private provider details" not in repr(warnings)
            finally:
                for client in recovered:
                    await client.detach()
                for task in permissions:
                    task.cancel()
                await asyncio.gather(*permissions, return_exceptions=True)

    asyncio.run(go())


def test_duplicate_scan_finishes_before_attaching_any_session(tmp_path, monkeypatch):
    async def go():
        profile = SimpleNamespace(id="primary", config_dir=tmp_path)
        duplicate = session_item(profile, "duplicate")
        listings = {
            "drain": [session_item(profile, "healthy"), duplicate],
            "current": [{**duplicate, "id": "other-worker"}],
        }
        listed = []

        async def list_sessions(socket):
            listed.append(socket)
            return listings[socket]

        monkeypatch.setattr(claude_service, "_list_sessions", list_sessions)
        spawn = AsyncMock()
        machine = recovery_machine(profile, spawn, drain_socket="drain")
        with pytest.raises(RuntimeError, match="exists in both SDK services"):
            await claude_service.restore(machine)
        assert listed == ["drain", "current"]
        spawn.assert_not_awaited()

    asyncio.run(go())


@pytest.mark.parametrize("unavailable", ["primary", "drain"])
def test_unavailable_service_does_not_strand_other_services_turns(unavailable, monkeypatch):
    async def go():
        warnings = []
        monkeypatch.setattr(claude_service, "log", SimpleNamespace(
            warning=lambda message, **fields: warnings.append((message, fields))))

        async def allow(*args):
            return PermissionResultAllow()

        async with environment() as (service, attach):
            profile = SimpleNamespace(id="primary", config_dir=service.directory / "profile")
            original = await attach(permission=allow)
            await original.call("metadata", {"value": {
                "profile_id": profile.id, "profile_root": str(profile.config_dir),
                "cwd": str(service.directory),
            }})
            original.next_turn = {"id": "original-turn"}
            await original.query("accepted once")
            worker = service.sessions[original.id]
            await original.detach()
            await released(worker)
            permission = asyncio.create_task(worker.client.options.can_use_tool(
                "Bash", {"command": "true"}, ToolPermissionContext(tool_use_id="tool")))
            recovered = []

            async def spawn(**kwargs):
                assert kwargs["_service_recovering"] is True
                assert kwargs["_service_worker_id"] == worker.id
                assert kwargs["_service_socket"] == original.connection.socket_path
                client = RemoteClient(kwargs["_service_socket"], options=original.options,
                                      metadata=worker.metadata.copy())
                recovered.append(client)
                await client.connect()
                client.ready.set()
                return SimpleNamespace(sdk=SimpleNamespace(client=client))

            sockets = {"primary": original.connection.socket_path,
                       "drain": original.connection.socket_path}
            sockets[unavailable] = str(service.directory / "missing.sock")
            machine = recovery_machine(profile, spawn, socket=sockets["primary"],
                                       drain_socket=sockets["drain"])
            try:
                await claude_service.restore(machine)
                assert isinstance(await asyncio.wait_for(permission, 2), PermissionResultAllow)
                assert len(recovered) == 1 and worker.controller is not None
                assert worker.client.prompts == ["accepted once"]
                assert worker.turn["id"] == "original-turn" and not worker.client.closed
                assert len(warnings) == 1
                assert warnings[0][1] == {
                    "service_role": unavailable, "error_type": "FileNotFoundError"}
            finally:
                for client in recovered:
                    await client.detach()
                permission.cancel()
                await asyncio.gather(permission, return_exceptions=True)

    asyncio.run(go())


def test_all_unavailable_services_do_not_spawn_a_replacement(tmp_path, monkeypatch):
    async def go():
        profile = SimpleNamespace(id="primary", config_dir=tmp_path)
        listing = AsyncMock(side_effect=ConnectionError("private socket details"))
        monkeypatch.setattr(claude_service, "_list_sessions", listing)
        spawn = AsyncMock()
        await claude_service.restore(recovery_machine(profile, spawn, drain_socket="drain"))
        assert [call.args[0] for call in listing.await_args_list] == ["drain", "current"]
        spawn.assert_not_awaited()

    asyncio.run(go())


def test_service_listing_cancellation_stops_recovery(tmp_path, monkeypatch):
    async def go():
        profile = SimpleNamespace(id="primary", config_dir=tmp_path)
        listing = AsyncMock(side_effect=asyncio.CancelledError())
        monkeypatch.setattr(claude_service, "_list_sessions", listing)
        spawn = AsyncMock()
        with pytest.raises(asyncio.CancelledError):
            await claude_service.restore(recovery_machine(profile, spawn, drain_socket="drain"))
        assert listing.await_count == 1
        spawn.assert_not_awaited()

    asyncio.run(go())


def test_session_recovery_cancellation_stops_the_restore_loop(tmp_path, monkeypatch):
    async def go():
        profile = SimpleNamespace(id="primary", config_dir=tmp_path)
        monkeypatch.setattr(claude_service, "_list_sessions", AsyncMock(return_value=[
            session_item(profile, "first"), session_item(profile, "second"),
        ]))
        spawn = AsyncMock(side_effect=asyncio.CancelledError())
        with pytest.raises(asyncio.CancelledError):
            await claude_service.restore(recovery_machine(profile, spawn))
        assert spawn.await_count == 1

    asyncio.run(go())


@pytest.mark.asyncio
@pytest.mark.parametrize("size,explicit,resumed", [
    (None, False, True), (64, False, True), (2**20, False, True),
    (2**20 + 1, False, False), (2**20 + 1, True, True),
])
async def test_startup_leaves_a_huge_session_for_its_viewer(
    size, explicit, resumed, tmp_path, monkeypatch,
):
    from cc_remote.protocol import Ping
    from cc_remote.wrapper.session import load_session_state, save_session_id
    from tests.test_codex_controls import _FiniteTransport

    native = "11111111-1111-4111-8111-111111111111"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    if size is not None:
        transcript = tmp_path / "projects" / "-test" / f"{native}.jsonl"
        transcript.parent.mkdir(parents=True)
        with transcript.open("wb") as stream:
            stream.truncate(size)
    machine, _ = _mk_machine()
    machine.cfg.cc_cwd = str(tmp_path)
    machine.cfg.resume_session_id = native if explicit else ""
    machine.cfg.history_source_max_bytes = 2**20
    save_session_id(machine.cfg.state_dir, machine.cfg.cc_cwd, native)
    machine.transport = _FiniteTransport([Ping(n=1)])
    monkeypatch.setattr(claude_service, "restore", AsyncMock())
    spawn = AsyncMock(return_value=None)
    monkeypatch.setattr(machine, "_spawn", spawn)
    await machine.run()
    assert any(m.type == "pong" for m in machine.transport.sent)
    assert load_session_state(machine.cfg.state_dir, machine.cfg.cc_cwd).session_id == native
    if resumed:
        assert spawn.await_args.kwargs["resume_id"] == native
    else:
        spawn.assert_not_awaited()
        assert machine.focused_sid is None and not machine.sessions


@pytest.mark.asyncio
async def test_deferred_resume_keeps_focus_off_unrelated_recovered_session(tmp_path, monkeypatch):
    from cc_remote.wrapper.session import save_session_id
    from tests.test_codex_controls import _FiniteTransport

    machine, _ = _mk_machine()
    machine.cfg.cc_cwd = str(tmp_path)
    machine.cfg.resume_session_id = ""
    machine.cfg.max_concurrent_sessions = 2
    machine.transport = _FiniteTransport()
    save_session_id(machine.cfg.state_dir, machine.cfg.cc_cwd, "11111111-1111-4111-8111-111111111111")
    other = _mk_ctx("other", "other")
    other.cwd = str(tmp_path / "other")
    other.claude_profile_id = machine._claude_profile().id
    other.sdk = SimpleNamespace(detach_for_shutdown=AsyncMock())

    async def restore(target):
        target._register_resident(other.key, other)

    monkeypatch.setattr(claude_service, "restore", restore)
    monkeypatch.setattr(machine, "_claude_transcript_is_huge", lambda *a, **kw: True)
    monkeypatch.setattr(machine, "_spawn", AsyncMock())
    await machine.run()
    machine._spawn.assert_not_awaited()
    assert machine.focused_sid is None
    assert list(machine.sessions) == [other.key]


@pytest.mark.asyncio
@pytest.mark.parametrize("profile", ["personal", "company"])
async def test_bootstrap_limit_uses_only_the_saved_account(profile, tmp_path, monkeypatch):
    from cc_remote.wrapper.session import save_session_id
    from tests.test_claude_profiles import NATIVE_ID, _profiles, _write_transcript
    from tests.test_codex_controls import _FiniteTransport

    personal, company = tmp_path / "personal", tmp_path / "company"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(personal))
    monkeypatch.setenv("CC_REMOTE_CLAUDE_PROFILES_JSON", _profiles(personal, company))
    _write_transcript(personal, "small")
    _write_transcript(company, "large")
    with (company / "projects" / "-repo" / f"{NATIVE_ID}.jsonl").open("ab") as stream:
        stream.truncate(2**20 + 1)
    machine, _ = _mk_machine()
    machine.cfg.cc_cwd = "/repo"
    machine.cfg.resume_session_id = ""
    machine.cfg.history_source_max_bytes = 2**20
    save_session_id(
        machine.cfg.state_dir, machine.cfg.cc_cwd, machine._claude_wire_sid(profile, NATIVE_ID),
        claude_profile_id=profile, claude_profile_revision=machine._claude_profile_revision,
    )
    machine.transport = _FiniteTransport()
    monkeypatch.setattr(claude_service, "restore", AsyncMock())
    spawn = AsyncMock(return_value=None)
    monkeypatch.setattr(machine, "_spawn", spawn)
    await machine.run()
    if profile == "personal":
        assert spawn.await_args.kwargs["resume_id"] == NATIVE_ID
        assert spawn.await_args.kwargs["claude_profile_id"] == profile
    else:
        spawn.assert_not_awaited()
