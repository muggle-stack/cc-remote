"""Real stdio pipes with fake ACP peers. No live model or browser."""
import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
import os
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from cc_remote.wrapper import antigravity_tools as tools


@pytest.fixture(scope="module", params=["python", "native"])
def relay(request, tmp_path_factory):
    if request.param == "python":
        return None
    if not shutil.which("cc"):
        pytest.skip("building the native test bridge requires cc")
    from deploy.build_release import build_mcp_bridge

    binary = tmp_path_factory.mktemp("native") / "cc-remote-mcp-bridge"
    build_mcp_bridge(Path(__file__).resolve().parents[1], binary)
    return binary


@pytest.fixture
def mount(monkeypatch, tmp_path):
    monkeypatch.setattr(tools.chrome_browser, "installed_state", lambda: None)
    monkeypatch.setattr(tools.desktop_computer, "installed_helper", lambda: None)
    runtime = SimpleNamespace(machine=SimpleNamespace(_session_messages=None))
    return tools.AntigravityTools(runtime, str(tmp_path))


@asynccontextmanager
async def connected(mount, relay, monkeypatch, count=1):
    """Use the actual mount and remove the MCP parser to control socket pressure."""
    opened = asyncio.Queue()

    async def accept(server, reader, writer):
        opened.put_nowait((reader, writer))

    def abort(writer):
        if not writer.is_closing():
            writer.transport.abort()

    async def stop(proc):
        if proc.returncode is None:
            proc.kill()
        await proc.communicate()

    monkeypatch.setattr(mount, "serve", accept)
    monkeypatch.setattr(tools, "_BRIDGE", relay or Path(mount.cwd) / "missing")
    async with AsyncExitStack() as stack:
        stack.push_async_callback(mount.close)
        commands = await mount.start()
        peers = []
        for index in range(count):
            launch = commands[index % len(commands)]
            assert launch["command"] == (str(relay) if relay else sys.executable)
            process = await asyncio.create_subprocess_exec(
                launch["command"], *launch["args"], stdin=-1, stdout=-1, stderr=-1, limit=16384)
            stack.push_async_callback(stop, process)
            reader, writer = await asyncio.wait_for(opened.get(), 5)
            stack.callback(abort, writer)
            peers.append((process, reader, writer))
        yield peers


@pytest.mark.asyncio
async def test_mount_close_interrupts_all_blocked_stdout(mount, relay, monkeypatch):
    async with connected(mount, relay, monkeypatch, count=4) as peers:
        for proc, _, writer in peers:
            writer.write(b"x" * 4_000_000)
            assert await asyncio.wait_for(proc.stdout.readexactly(1), 3) == b"x"
        await asyncio.sleep(.1)
        for _, _, writer in peers:
            assert writer.transport.get_write_buffer_size() > 0
            writer.transport.abort()
        await mount.close()
        # The subprocess transport can wait for the unread stdout pipe even
        # after waitpid. Test process exit without relieving the backpressure.
        async with asyncio.timeout(2):
            while any(p.returncode is None for p, _, _ in peers):
                await asyncio.sleep(.01)
        assert all(p.returncode == 0 for p, _, _ in peers)
        assert not Path(mount.directory.name).exists()


@pytest.mark.asyncio
async def test_slow_consumer_retains_last_frame_after_input_eof(mount, relay, monkeypatch):
    async with connected(mount, relay, monkeypatch) as peers, asyncio.timeout(6):
        (proc, reader, writer), = peers
        text = ("任务🧭" * 65_537 + "\n").encode()
        proc.stdin.write(text)
        proc.stdin.close()
        assert await reader.read() == text
        tail = text * 5
        writer.write(tail)
        writer.close()
        await asyncio.sleep(.4)
        assert proc.returncode is None
        assert await proc.stdout.read() == tail
        assert await proc.wait() == 0
        assert not await proc.stderr.read()


@pytest.mark.asyncio
async def test_mount_revocation_is_local_with_real_mcp_services(mount, relay, monkeypatch):
    import json

    sibling = tools.AntigravityTools(mount.runtime, mount.cwd)
    monkeypatch.setattr(tools, "_BRIDGE", relay or Path(mount.cwd) / "missing")
    children = []

    async def open_tools(owner):
        pair = []
        for spec in await owner.start():
            p = await asyncio.create_subprocess_exec(
                spec["command"], *spec["args"], stdin=-1, stdout=-1, stderr=-1)
            children.append(p)
            pair.append(p)
        return pair

    async def ping(processes):
        for process in processes:
            process.stdin.write(b'{"jsonrpc":"2.0","id":1,"method":"server/discover"}\n')
            assert json.loads(await process.stdout.readline())["error"]["code"] == -32601

    try:
        async with asyncio.timeout(8):
            a, b = await open_tools(mount), await open_tools(sibling)
            await ping(a + b)
            await mount.close()
            for process in a:
                assert await process.wait() == 0
            await ping(b)
            await sibling.close()
            for process in b:
                assert await process.wait() == 0
    finally:
        for process in children:
            if process.returncode is None:
                process.kill()
            await process.communicate()
        await mount.close()
        await sibling.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["missing", "wrong_abi", "loader", "symlink", "noexec", "writable"])
async def test_unavailable_bridge_uses_python_before_mount(mount, monkeypatch, fault):
    binary = Path(mount.cwd) / "bridge"
    if fault == "symlink":
        binary.symlink_to(sys.executable)
    elif fault != "missing":
        binary.write_bytes(b"not an executable" if fault == "loader" else
                           b"#!/bin/sh\necho cc-remote-mcp-bridge/0\n")
        binary.chmod({"noexec": 0o600, "writable": 0o777}.get(fault, 0o700))
    monkeypatch.setattr(tools, "_BRIDGE", binary)
    monkeypatch.setattr(tools.desktop_computer, "installed_helper", lambda: Path(mount.cwd))
    try:
        ask, preview, desktop = await mount.start()
        for item in (ask, preview):
            assert item["command"] == sys.executable
            assert item["args"][:-1] == ["-I", "-B", str(tools._STDIO)]
        assert desktop["command"] == sys.executable
        assert "--lifetime-socket" in desktop["args"]
    finally:
        await mount.close()


def test_bridge_fallback_reports_only_reason_once_and_rechecks(tmp_path, monkeypatch):
    warning = Mock()
    monkeypatch.setattr(tools.log, "warning", warning)
    monkeypatch.setattr(tools, "_bridge_warnings", set())
    binary = tmp_path / "private-name"
    assert not tools._usable_bridge(binary)
    warning.assert_not_called()
    binary.write_bytes(b"")
    binary.chmod(0o600)
    assert not tools._usable_bridge(binary)
    assert not tools._usable_bridge(binary)
    binary.chmod(0o777)
    assert not tools._usable_bridge(binary)
    binary.chmod(0o700)
    run = Mock(side_effect=[
        FileNotFoundError("private loader path"),
        subprocess.TimeoutExpired(str(binary), 2),
        subprocess.CalledProcessError(1, str(binary), stderr=b"private error"),
        subprocess.CompletedProcess([], 0, stdout=b"private output"),
        subprocess.CompletedProcess([], 0, stdout=b"cc-remote-mcp-bridge/1\n"),
    ])
    monkeypatch.setattr(subprocess, "run", run)
    for _ in range(4):
        assert not tools._usable_bridge(binary)
    assert tools._usable_bridge(binary)
    assert all(c.kwargs["env"] == {} for c in run.call_args_list)
    assert [c.kwargs for c in warning.call_args_list] == [
        {"reason": reason} for reason in (
            "not_executable", "unsafe_path", "launch_failed", "timeout", "probe_failed", "wrong_abi"
        )
    ]
    assert "private" not in repr(warning.call_args_list)


@pytest.mark.asyncio
async def test_close_during_bridge_probe_releases_lock_before_listen(mount, monkeypatch):
    import threading

    ready, release = threading.Event(), threading.Event()

    def probe(_):
        ready.set()
        assert release.wait(5)
        return True

    monkeypatch.setattr(tools, "_usable_bridge", probe)
    task = asyncio.create_task(mount.start())
    try:
        assert await asyncio.to_thread(ready.wait, 3)
        await mount.close()
        assert mount._lifetime.closed and not Path(mount.directory.name).exists()
    finally:
        release.set()
    with pytest.raises(OSError, match="closed"):
        await task
    assert not mount.listeners


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["fifo", "symlink", "permissions", "socket", "directory"])
async def test_relay_rejects_unsafe_mount(relay, bad):
    from tempfile import TemporaryDirectory

    with TemporaryDirectory(prefix="ccr-check-", dir="/tmp") as folder:
        root = Path(folder)
        endpoint, marker = root / "test.sock", root / "mount.lock"
        server = await asyncio.start_unix_server(lambda r, w: w.close(), str(endpoint))
        async with server:
            endpoint.chmod(0o600)
            if bad == "fifo":
                os.mkfifo(marker, 0o600)
            elif bad == "symlink":
                (root / "other").touch(mode=0o600)
                marker.symlink_to(root / "other")
            else:
                marker.touch(mode=0o600)
                {"socket": endpoint, "directory": root, "permissions": marker}[bad].chmod(0o755)
            args = [relay] if relay else [sys.executable, "-I", "-B", tools._STDIO]
            process = await asyncio.create_subprocess_exec(
                *args, endpoint, stdin=-1, stdout=-1, stderr=-1)
            try:
                output, error = await asyncio.wait_for(process.communicate(), 4)
                assert process.returncode == 1 and output == b""
                assert error == b"CC Remote session tool connection closed.\n"
            finally:
                if process.returncode is None:
                    process.kill()
                    await process.wait()
