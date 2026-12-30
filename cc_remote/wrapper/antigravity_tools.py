"""Serve existing Code tool handlers over Antigravity's stdio MCP transport."""
from __future__ import annotations

import asyncio
import fcntl
import os
import sys
from contextlib import suppress
from pathlib import Path
import stat
import subprocess
from tempfile import TemporaryDirectory
from threading import Lock
from uuid import uuid4

import anyio
from mcp import types
from mcp.shared.message import SessionMessage
from pydantic import ValidationError

from cc_remote.log import logger
from cc_remote.session_messages import make_server, reference
from cc_remote.wrapper.artifact_inspection import make_artifact_server
from cc_remote.wrapper.ask import ASK_USER_TOOL, make_ask_server
from plugins.cc_remote_browser import server as chrome_browser
from plugins.cc_remote_computer import server as desktop_computer

log = logger("antigravity_tools")
_STDIO = Path(__file__).resolve().with_name("antigravity_mcp_stdio.py")
_BRIDGE = _STDIO.parents[2] / "bin" / "cc-remote-mcp-bridge"
_bridge_warnings: set[str] = set()
_bridge_warning_lock = Lock()
_MAX_FRAME = 4 * 1024 * 1024
_MODES = ("default", "accept-edits", "plan")


def _bridge_fallback(reason: str) -> bool:
    # Concurrent mounts can probe on different threads. Suppress duplicate
    # diagnostics, never the probe itself. Keep paths and loader output private.
    with _bridge_warning_lock:
        if reason in _bridge_warnings:
            return False
        _bridge_warnings.add(reason)
    log.warning("Gemini MCP bridge unavailable, using Python", reason=reason)
    return False


def _usable_bridge(binary: Path) -> bool:
    # Check the actual loader and mount permissions before giving agy any
    # commands. Never retry a tool call after it may have reached its handler.
    try:
        for path, kind in ((binary, stat.S_ISREG), (binary.parent, stat.S_ISDIR)):
            info = path.lstat()
            if (not kind(info.st_mode) or info.st_uid not in (0, os.geteuid())
                    or info.st_mode & 0o022):
                return _bridge_fallback("unsafe_path")
        if not os.access(binary, os.X_OK):
            return _bridge_fallback("not_executable")
    except FileNotFoundError:
        return False  # Source installs and Python-only bundles omit the binary.
    except OSError:
        return _bridge_fallback("stat_failed")
    try:
        result = subprocess.run([binary, "--probe"], stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                env={}, timeout=2, check=True)
    except subprocess.TimeoutExpired:
        return _bridge_fallback("timeout")
    except subprocess.SubprocessError:
        return _bridge_fallback("probe_failed")
    except OSError:
        return _bridge_fallback("launch_failed")
    if result.stdout != b"cc-remote-mcp-bridge/1\n":
        return _bridge_fallback("wrong_abi")
    return True


class AntigravityTools:
    def __init__(self, runtime, cwd: str):
        self.runtime = runtime
        self.machine = runtime.machine
        self.cwd = cwd
        info = os.stat(cwd)
        self.workspace_id = info.st_dev, info.st_ino
        self.ctx = None
        self.handle = None
        # The permission exception must point to this mount, even when the
        # local agy settings define a server with the standard name.
        self.ask_server_name = f"cc-remote-ask-{uuid4().hex[:16]}"
        self.browser_server_name: str | None = None
        self.computer_server_name: str | None = None
        self.directory: TemporaryDirectory | None = None
        self._lifetime = None
        self.listeners: list[asyncio.Server] = []
        self.connections: set[asyncio.Task] = set()
        self.cursor_watches: dict[asyncio.StreamWriter, object] = {}
        self.closed = False

    def workspace_matches(self) -> bool:
        if self.closed:
            return False
        try:
            info = os.stat(self.cwd)
        except OSError:
            return False
        return self.workspace_id == (info.st_dev, info.st_ino)

    def bind(self, ctx) -> None:
        self.ctx, self.handle = ctx, ctx.sdk

    async def _listen(self, path, callback, **kwargs):
        listener = await asyncio.start_unix_server(callback, path=str(path), **kwargs)
        # A resident may disconnect while the first prompt is mounting tools.
        if self.closed:
            listener.close()
            await listener.wait_closed()
            raise OSError("Gemini tool mount closed during startup")
        self.listeners.append(listener)
        path.chmod(0o600)

    async def start(self) -> list[dict]:
        if self.closed or self.directory is not None:
            raise OSError("Gemini tool mount cannot be reused")
        # Browsing needs only the workspace identity. Allocate the short
        # socket path when ACP will actually receive the server list.
        self.directory = TemporaryDirectory(dir="/tmp", prefix="ccr-agy-")
        # All relays wait for shared locks on this private inode. Closing
        # our exclusive lock wakes every waiter, even on abrupt owner exit.
        lifetime = Path(self.directory.name) / "mount.lock"
        fd = os.open(lifetime, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        self._lifetime = os.fdopen(fd, "wb", buffering=0)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        native = await asyncio.to_thread(_usable_bridge, _BRIDGE)
        if self.closed:
            raise OSError("Gemini tool mount closed during startup")
        servers = [
            make_ask_server(self.ask, self.set_mode, ask_batch=self.ask_batch, modes=_MODES),
            make_artifact_server(self.cwd, before_inspect=self.active_context),
        ]
        if self.machine._session_messages is not None and self.machine._session_messages.enabled:
            servers.append(make_server(self.message))
        browser_state = chrome_browser.installed_state()
        if browser_state is not None:
            self.browser_server_name = f"cc_remote_browser_{uuid4().hex[:16]}"
            servers.append(chrome_browser.mcp_server(browser_state, authorize=self.active_context))
        mount_names = {"cc-remote-ask": self.ask_server_name}
        if self.browser_server_name is not None:
            mount_names["cc_remote_browser"] = self.browser_server_name
        commands = []
        for server in servers:
            path = Path(self.directory.name) / f"{server.name}.sock"

            async def connect(reader, writer, server=server):
                await self.serve(server, reader, writer)

            await self._listen(path, connect, limit=_MAX_FRAME)
            commands.append({
                "name": mount_names.get(server.name, server.name),
                "command": str(_BRIDGE) if native else sys.executable,
                "args": [str(path)] if native else ["-I", "-B", str(_STDIO), str(path)],
                "env": [],
            })
        helper = desktop_computer.installed_helper()
        if helper is not None:
            self.computer_server_name = f"cc_remote_computer_{uuid4().hex[:16]}"
            cursor_socket = Path(self.directory.name) / "computer-cursor.sock"
            await self._listen(cursor_socket, self.watch_computer_cursor)
            # agy can retain the stdio pipes after session/close. The desktop
            # helper needs a mount lifetime independent of per-turn cursors.
            lifetime = cursor_socket.with_name("computer-lifetime.sock")
            await self._listen(lifetime, self.watch_computer_lifetime)
            # Launch directly from agy so the helper can verify its native controller.
            commands.append({
                "name": self.computer_server_name,
                "command": sys.executable,
                "args": ["-I", "-B", desktop_computer.__file__, "--helper", str(helper),
                         "--allow-app-requests", "--cursor-socket", str(cursor_socket),
                         "--lifetime-socket", str(lifetime)],
                "env": [],
            })
        return commands

    async def watch_computer_lifetime(self, reader, writer) -> None:
        task = asyncio.current_task()
        try:
            if self.closed or len(self.connections) >= 8:
                return
            self.connections.add(task)
            writer.write(b"1")
            await writer.drain()
            await reader.read(1)
        except OSError:
            pass
        finally:
            self.connections.discard(task)
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()

    async def watch_computer_cursor(self, reader, writer) -> None:
        task = asyncio.current_task()
        try:
            if self.closed or self.handle is None or len(self.connections) >= 8:
                return
            self.connections.add(task)
            async with asyncio.timeout(1):
                await self.handle.wait_for_input()
                _, turn = await self.active_context()
            if turn.cursor_run_id is None:
                return
            # EOF ends this exact run even when the Wrapper disconnects.
            self.cursor_watches[writer] = turn
            writer.write(turn.cursor_run_id.encode("ascii") + b"\n")
            await writer.drain()
            await reader.read(1)
        except (OSError, TimeoutError, ValueError):
            pass
        finally:
            self.cursor_watches.pop(writer, None)
            self.connections.discard(task)
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()

    def end_computer_cursor(self, turn) -> None:
        if turn.cursor_run_id is None:
            return
        turn.cursor_run_id = None
        for writer, owner in self.cursor_watches.items():
            if owner is turn:
                writer.close()

    async def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        if self._lifetime is not None:
            self._lifetime.close()
        connections = tuple(self.connections)
        for listener in self.listeners:
            listener.close()
        for connection in connections:
            connection.cancel()
        try:
            await asyncio.gather(*connections, return_exceptions=True)
            await asyncio.gather(*(listener.wait_closed() for listener in self.listeners))
        finally:
            if self.directory is not None:
                self.directory.cleanup()

    async def serve(self, server, reader, writer) -> None:
        task = asyncio.current_task()
        try:
            if self.closed or len(self.connections) >= 8:
                return
            self.connections.add(task)
            receive, incoming = anyio.create_memory_object_stream[SessionMessage | Exception](0)
            outgoing, send = anyio.create_memory_object_stream[SessionMessage](0)

            async def write_message(message):
                payload = message.model_dump_json(by_alias=True, exclude_none=True)
                writer.write(payload.encode() + b"\n")
                await writer.drain()

            async def read():
                try:
                    async with receive:
                        while line := await reader.readline():
                            try:
                                message = types.JSONRPCMessage.model_validate_json(line)
                            except ValidationError as exc:
                                await receive.send(exc)
                            else:
                                request = message.root
                                if isinstance(request, types.JSONRPCRequest) and request.method == "server/discover":
                                    # agy probes the modern MCP handshake first.
                                    # The pinned server SDK uses initialize.
                                    await write_message(types.JSONRPCError(
                                        jsonrpc="2.0", id=request.id,
                                        error=types.ErrorData(code=types.METHOD_NOT_FOUND, message="Method not found"),
                                    ))
                                else:
                                    await receive.send(SessionMessage(message))
                except (OSError, ValueError):
                    pass
                finally:
                    group.cancel_scope.cancel()

            async def write():
                try:
                    async with send:
                        async for reply in send:
                            await write_message(reply.message)
                except OSError:
                    group.cancel_scope.cancel()

            async with incoming, outgoing, anyio.create_task_group() as group:
                group.start_soon(read)
                group.start_soon(write)
                try:
                    await server.run(incoming, outgoing, server.create_initialization_options())
                finally:
                    group.cancel_scope.cancel()
        finally:
            self.connections.discard(task)
            writer.transport.abort()
            with suppress(OSError):
                await writer.wait_closed()

    def require_active(self, turn) -> None:
        ctx, handle = self.ctx, self.handle
        if (self.closed or ctx is None or ctx.sdk is not handle
                or not self.machine._is_resident_context(ctx) or ctx.btw or ctx.space != "code"
                or not handle.connected or not self.workspace_matches()
                or ctx.write_state != "writable" or ctx.state != "running"
                or turn is None or handle.turn is not turn or turn.stopping
                or (not turn.autonomous and all(response.done() for _, response in turn.responses))):
            raise ValueError("Tool caller is no longer an active Gemini Code turn.")

    async def active_context(self):
        if self.handle is None:
            raise ValueError("Gemini Code session is not ready.")
        await self.handle.input_ready.wait()
        turn = self.handle.turn
        self.require_active(turn)
        return self.ctx, turn

    def owns_question(self, tool: object) -> bool:
        return tool == f"mcp_{self.ask_server_name}_{ASK_USER_TOOL}" and self._active()

    def owns_browser_tool(self, tool: object) -> bool:
        if self.browser_server_name is None or not isinstance(tool, str):
            return False
        prefix = f"mcp_{self.browser_server_name}_"
        return tool.startswith(prefix) and tool[len(prefix):] in chrome_browser.TOOL_NAMES and self._active()

    def owns_computer_tool(self, tool: object) -> bool:
        if self.computer_server_name is None or not isinstance(tool, str):
            return False
        prefix = f"mcp_{self.computer_server_name}_"
        return tool.startswith(prefix) and tool[len(prefix):] in desktop_computer.TOOL_NAMES and self._active()

    def _active(self) -> bool:
        if self.handle is None:
            return False
        try:
            self.require_active(self.handle.turn)
        except ValueError:
            return False
        return True

    async def ask(self, question, options):
        ctx, turn = await self.active_context()
        with turn.interaction():
            return await self.machine._on_mcp_ask(
                ctx, question, options, timeout=float("inf"), dismiss_actions=["cancel"],
                guard=lambda: self.require_active(turn))

    async def ask_batch(self, questions):
        ctx, turn = await self.active_context()
        with turn.interaction():
            return await self.machine._on_mcp_ask_batch(
                ctx, questions, timeout=float("inf"), dismiss_actions=["cancel"],
                guard=lambda: self.require_active(turn))

    async def set_mode(self, mode):
        ctx, turn = await self.active_context()
        async with ctx.query_lock:
            self.require_active(turn)
            await self.runtime.apply_option(ctx, "mode", mode)

    async def message(self, name, args, _meta):
        ctx, _ = await self.active_context()
        bus = self.machine._session_messages
        if bus is None:
            raise ValueError("Session messaging is disabled.")
        return await bus.call(reference("antigravity", ctx.key), name, args)
