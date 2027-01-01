"""Private Claude forks must not block catalogs before their first prompt."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from cc_remote.protocol import CloseBtw, ListSessions, OpenBtw, RenameSession, SessionList
from cc_remote.wrapper import machine as machine_module
from cc_remote.wrapper.sdk import SdkHandle
from tests.test_multisession import _mk_ctx, _mk_machine


@pytest.fixture
def setup(monkeypatch):
    machine, transport = _mk_machine()
    handles = []
    catalog = []
    deleted = []

    class Handle(SdkHandle):
        @staticmethod
        def preflight(_path):
            pass

        async def connect(self, resume_id=None, cwd=None, fork=False,
                          model_override=None):
            self.launch = self._options(
                resume_id, cwd, fork=fork, model_override=model_override)
            handles.append(self)
            # Model a native transcript visible as soon as connect starts,
            # before _spawn_btw has inserted the context into the pool.
            catalog.append(SimpleNamespace(
                session_id=self.launch.session_id, summary="private", cwd=cwd,
                first_prompt="private prompt", last_modified=1,
                git_branch=None, tag=None,
            ))
            assert self.launch.session_id in machine._load_private_btw_sessions()
            listed = await machine._handle_list_sessions(ListSessions(
                client_id="other-client", cmd_id="during-connect"))
            assert isinstance(listed, SessionList)
            assert listed.sessions == []

        async def disconnect(self):
            pass

    monkeypatch.setattr(machine_module, "SdkHandle", Handle)
    monkeypatch.setattr(machine, "_claude_catalog_list_sessions",
                        lambda *_args, **_kwargs: list(catalog))
    monkeypatch.setattr(machine, "_bg_blocked_session_ids", lambda *_args: set())
    monkeypatch.setattr(machine, "_claude_catalog_delete_session",
                        lambda _profile, sid, **_kwargs: deleted.append(sid))
    parent = _mk_ctx("parent", "parent")
    parent.sdk = SimpleNamespace(permission_mode="plan")
    machine.sessions[parent.key] = parent
    machine.focused_sid = parent.key
    return machine, transport, parent, handles, deleted


def _resident_dsh_sidechat(machine, *, closed=False):
    ctx = _mk_ctx("dsh@side", "dsh@side")
    ctx.engine = "dsh"
    sidechats = machine._dsh.sidechats
    sidechats.rows[ctx.key] = dict(parent="dsh@main", owner="owner", created=1, cut=1, native=True, closed=closed)
    sidechats.bind(ctx)
    machine.sessions[ctx.key] = ctx
    assert ctx.btw and ctx.btw_announced is not closed


@pytest.mark.asyncio
@pytest.mark.parametrize("closed", [False, True])
async def test_claude_rename_refreshes_catalog_with_resident_dsh_sidechat(setup, monkeypatch, closed):
    machine, transport, parent, _, _ = setup
    _resident_dsh_sidechat(machine, closed=closed)
    info = SimpleNamespace(session_id=parent.key, summary="old", cwd=parent.cwd, first_prompt="old",
                           last_modified=1, git_branch=None, tag=None)

    def rename(_profile, sid, title, **kwargs):
        assert sid == info.session_id
        info.custom_title = title

    monkeypatch.setattr(machine, "_claude_catalog_rename_session", rename)
    monkeypatch.setattr(machine, "_claude_catalog_list_sessions", lambda *_a, **_kw: [info])
    listed = await machine._handle_rename_session(RenameSession(
        session_id=parent.key, title="renamed", engine="claude", client_id="owner", cmd_id="rename"))
    assert info.custom_title == "renamed"
    assert isinstance(listed, SessionList)
    assert [(row.session_id, row.summary) for row in listed.sessions] == [(parent.key, "renamed")]
    assert not any(event.type == "error" for event in transport.sent)


@pytest.mark.asyncio
async def test_only_unidentified_claude_forks_block_catalog_and_consume_private_slots(setup, monkeypatch):
    machine, _, parent, _, _ = setup
    monkeypatch.setattr(machine, "PRIVATE_BTW_CAP", 1)
    _resident_dsh_sidechat(machine)
    legacy = _mk_ctx("btw-legacy")
    legacy.btw = True
    machine.sessions[legacy.key] = legacy
    error = await machine._handle_list_sessions(ListSessions(client_id="owner", cmd_id="list"))
    assert error.code == "busy"
    with pytest.raises(machine_module._BtwSpawnFailure) as rejected:
        await machine._spawn_btw(parent, owner_client_id="owner")
    assert rejected.value.reason == "private_limit"
    del machine.sessions[legacy.key]
    fork = await machine._spawn_btw(parent, owner_client_id="owner")
    assert fork.btw_reserved_id


def test_empty_btw_is_private_without_blocking_owner_or_other_client(setup):
    async def run():
        machine, transport, parent, handles, _deleted = setup
        fork = await machine._spawn_btw(parent, owner_client_id="owner")
        reserved = fork.btw_reserved_id
        assert str(UUID(reserved)) == reserved
        assert handles[0].launch.session_id == reserved
        assert fork.btw_real_id is None
        assert fork.session_id is None
        assert machine.focused_sid == parent.key
        for client in ("owner", "other-client"):
            listed = await machine._handle_list_sessions(ListSessions(
                client_id=client, cmd_id=client))
            assert isinstance(listed, SessionList)
            assert listed.sessions == []
        assert all(event.type != "error" for event in transport.sent)
        # Reserved is not yet resumable. The pre-close lookup selects the
        # parent; the private reconnect callback rotates the id after shutdown.
        assert machine._claude_reconnect_identity(fork) == (parent.session_id, True)
        assert fork.sdk._options(parent.session_id, fork=True).session_id == reserved
        await machine._capture_session_id(fork, reserved)
        assert machine._claude_reconnect_identity(fork) == (reserved, False)
        assert fork.sdk._options(reserved).session_id is None
        assert fork.key.startswith("btw-")
        assert parent.session_id == "parent"

    asyncio.run(run())


@pytest.mark.parametrize("from_announcement", [False, True])
@pytest.mark.parametrize(("parent_model", "model"), [
    ("claude-opus-5", "claude-opus-5[1m]"),
    ("claude-opus-4-6[1m]", "claude-opus-4-6[1m]"),
    ("provider-model", "provider-model"),
])
def test_btw_launches_with_parent_model_and_reports_it_before_first_query(
        setup, from_announcement, parent_model, model):
    async def run():
        machine, transport, parent, handles, _deleted = setup
        if from_announcement:
            parent.announced_model = parent_model
        else:
            parent.sdk.model = parent_model
        await machine._handle_open_btw(OpenBtw(
            sid=parent.key, client_id="owner", request_id="open"))
        # Exercise real SDK option construction, not a UI-only fallback label.
        # No model turn or extra control RPC is needed to report this selection.
        assert handles[0].launch.model == model
        assert handles[0].model == model
        events = [event for event in transport.sent if event.type == "model"]
        assert len(events) == 1
        assert events[0].model == model
        assert events[0].owner_id == "owner"
        assert events[0].sid.startswith("btw-")
        assert machine.focused_sid == parent.key

    asyncio.run(run())


@pytest.mark.parametrize("captured", [False, True])
def test_close_cleans_reserved_identity_even_without_a_first_turn(setup, captured):
    async def run():
        machine, _transport, parent, _handles, deleted = setup
        fork = await machine._spawn_btw(parent, owner_client_id="owner")
        reserved = fork.btw_reserved_id
        if captured:
            await machine._capture_session_id(fork, reserved)
        await machine._handle_close_btw(CloseBtw(sid=fork.key, client_id="owner"))
        assert deleted == [reserved]
        assert machine._load_private_btw_sessions()[reserved]["retired"] is True
        assert parent.key in machine.sessions

    asyncio.run(run())


@pytest.mark.parametrize("cancelled", [False, True])
@pytest.mark.parametrize("disconnect_failed", [False, True])
def test_failed_fork_retains_privacy_until_native_writer_is_stopped(
    setup, monkeypatch, cancelled, disconnect_failed,
):
    async def run():
        machine, _transport, parent, handles, deleted = setup
        handle_type = machine_module.SdkHandle
        connect = handle_type.connect

        async def fail_connect(self, **kwargs):
            await connect(self, **kwargs)
            if cancelled:
                raise asyncio.CancelledError()
            raise RuntimeError("fixture connect failure")

        async def fail_disconnect(self):
            raise RuntimeError("fixture disconnect failure")

        monkeypatch.setattr(handle_type, "connect", fail_connect)
        if disconnect_failed:
            monkeypatch.setattr(handle_type, "disconnect", fail_disconnect)
        error = asyncio.CancelledError if cancelled else machine_module._BtwSpawnFailure
        with pytest.raises(error):
            await machine._spawn_btw(parent, owner_client_id="owner")
        reserved = handles[0].launch.session_id
        assert deleted == [reserved]
        guard = machine._load_private_btw_sessions()[reserved]
        assert guard.get("retired", False) is not disconnect_failed
        assert list(machine.sessions) == [parent.key]

    asyncio.run(run())


def test_failed_private_registration_never_starts_a_native_fork(setup, monkeypatch):
    async def run():
        machine, _transport, parent, handles, deleted = setup

        def fail(*_args):
            raise RuntimeError("fixture storage failure")

        monkeypatch.setattr(machine, "_remember_private_btw", fail)
        with pytest.raises(machine_module._BtwSpawnFailure):
            await machine._spawn_btw(parent, owner_client_id="owner")
        assert handles == []
        assert deleted == []
        assert list(machine.sessions) == [parent.key]

    asyncio.run(run())


def test_reservation_is_not_counted_twice_against_private_fork_cap(setup, monkeypatch):
    async def run():
        machine, _transport, parent, _handles, _deleted = setup
        monkeypatch.setattr(machine, "PRIVATE_BTW_CAP", 2)
        first = await machine._spawn_btw(parent, owner_client_id="owner")
        second = await machine._spawn_btw(parent, owner_client_id="owner")
        assert first.btw_reserved_id != second.btw_reserved_id
        with pytest.raises(machine_module._BtwSpawnFailure):
            await machine._spawn_btw(parent, owner_client_id="owner")

    asyncio.run(run())


def test_closed_forks_do_not_exhaust_pending_or_resident_capacity(setup):
    async def run():
        machine, transport, parent, _handles, _deleted = setup
        for _ in range(machine.PRIVATE_BTW_CAP + 1):
            sid = str(uuid4())
            machine._remember_private_btw(sid, parent.cwd)
            assert await machine._delete_private_btw(sid, parent.cwd)
        restarted = machine.__class__(machine.cfg, transport)
        assert len(restarted._private_btw_sessions) == machine.PRIVATE_BTW_CAP + 1
        assert not restarted.sessions
        fork = await machine._spawn_btw(parent, owner_client_id="owner")
        assert fork.key in machine.sessions
        assert machine.focused_sid == parent.key

    asyncio.run(run())
