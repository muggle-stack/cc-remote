"""Desktop pairing is per-Host, local, opt-in and separate from Web pairing."""
import asyncio
from contextlib import asynccontextmanager
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace

import httpx
import pytest

from cc_remote.wrapper import dsh_client
from cc_remote.wrapper.dsh_client import DshClient, DshDesktop, DshError, TESTED_DSH_VERSION
from tests.test_dsh_client import Host, ORIGIN, TOKEN
from tests.test_multisession import _mk_machine


@pytest.fixture
def path():
    # pytest's default private temp path often exceeds Darwin's socket limit.
    with tempfile.TemporaryDirectory(dir="/tmp") as root:
        yield Path(root) / "desktop.sock"


@asynccontextmanager
async def pairing(path, record):
    def accept(_reader, writer):
        writer.write(json.dumps(record).encode() + b"\n")
        writer.close()

    async with await asyncio.start_unix_server(accept, path=path):
        path.chmod(0o600)
        yield DshDesktop(path)


@pytest.mark.asyncio
@pytest.mark.parametrize("mod", [
    {"origin": "http://192.0.2.1:1234"}, {"origin": "http://127.0.0.1:8000/path"},
    {"origin": "http://localhost:1234"}, {"token": "short"}, {"schema": True},
    {"config": {}}, {"token": "x" * 2048},
])
async def test_invalid_desktop_records_never_exchange_or_log_secrets(path, mod, caplog):
    async with pairing(path, {"schema": 1, "origin": ORIGIN, "token": TOKEN, **mod}) as desktop:
        with pytest.raises(DshError) as error:
            await desktop.resolve()
        assert error.value.code == "invalid_connection"
        assert TOKEN not in str(error.value) + caplog.text


@pytest.mark.asyncio
async def test_desktop_socket_is_private_and_same_user(path, monkeypatch):
    async with pairing(path, {"schema": 1, "origin": ORIGIN, "token": TOKEN}) as desktop:
        assert (await desktop.resolve()).origin == ORIGIN
        link = path.with_name("link")
        link.symlink_to(path)
        with pytest.raises(DshError):
            await DshDesktop(link).resolve()
        path.chmod(0o660)
        with pytest.raises(DshError):
            await desktop.resolve()
        path.chmod(0o600)
        path.parent.chmod(0o750)
        with pytest.raises(DshError):
            await desktop.resolve()
        path.parent.chmod(0o700)
        monkeypatch.setattr(dsh_client, "same_user", lambda _: False)
        with pytest.raises(DshError):
            await desktop.resolve()


@pytest.mark.asyncio
async def test_desktop_is_explicit_and_never_falls_through_to_web(path):
    machine, _ = _mk_machine()
    machine.cfg.dsh_connection_file = str(path.with_name("missing-web-file"))
    machine.cfg.dsh_desktop_socket = str(path)
    runtime = machine._dsh
    try:
        client = await runtime.connection()
        assert client.connection == DshDesktop(path)
        with pytest.raises(DshError) as exc:
            await client.list_sessions()
        assert exc.value.code == "desktop_offline"
        machine.cfg.dsh_desktop_socket = str(path.with_name("other-profile"))
        with pytest.raises(DshError) as exc:
            await runtime.connection()
        assert exc.value.code == "connection_changed"
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_desktop_revalidates_before_each_peer_and_rejects_stale_writes(path, caplog):
    host = Host()
    version = TESTED_DSH_VERSION

    def request(req):
        if req.url.path == "/api/cc-remote.catalog":
            return httpx.Response(200, json={"contract": 3, "version": version})
        return host.request(req)

    async with pairing(path, {"schema": 1, "origin": ORIGIN, "token": TOKEN}) as desktop:
        client = DshClient(desktop, http_transport=httpx.MockTransport(request), socket_connect=host.connect)
        try:
            await asyncio.gather(client.list_sessions(), client.host_version())
            assert host.exchange_count == 1
            first = await client._connection()
            await first.socket.close()
            await first.reader
            version = "unknown"
            with pytest.raises(DshError) as exc:
                await client.rpc("session/prompt")
            assert exc.value.code == "metadata_required"
            assert host.sockets[-1].closed and client.generation is None
            version = TESTED_DSH_VERSION
            with pytest.raises(DshError) as exc:
                await client.rpc("session/cancel", generation=first.generation)
            assert exc.value.code == "disconnected"
            assert host.exchange_count == 3 and len(host.calls) == 1
            assert TOKEN not in repr(desktop) + caplog.text
        finally:
            await client.close()


@pytest.mark.asyncio
async def test_restart_preserves_stop_receipts_and_rejects_unsynchronized_input(path):
    machine, _ = _mk_machine()
    runtime = machine._dsh
    runtime.client = SimpleNamespace(connection=DshDesktop(path), generation="new")
    ctx = SimpleNamespace(sdk=SimpleNamespace(desktop_generation="old"))
    with pytest.raises(DshError):
        runtime.desktop_write(ctx)
    ctx.sdk.desktop_generation = "new"
    assert runtime.desktop_write(ctx) == {"generation": "new"}
    cmd = SimpleNamespace(cmd_id="stop", client_id="browser")
    identity, fresh, _ = await runtime.mutation_intent(cmd, "interrupt", {"sid": "dsh@x"})
    assert fresh
    runtime.client = SimpleNamespace(connection=DshDesktop(path), generation="restart")
    again, fresh, _ = await runtime.mutation_intent(cmd, "interrupt", {"sid": "dsh@x"})
    assert again == identity and not fresh
