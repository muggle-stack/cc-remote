"""Opt-in MCP access to a task tab in an already running local Chrome."""

from __future__ import annotations

import argparse
import asyncio
import base64
from contextlib import suppress
import fcntl
import hashlib
import json
import os
from pathlib import Path
import secrets
import shlex
import stat
import struct
import sys
import time

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import TextContent, Tool

from cc_remote.task_store import request_thread

HOST = "com.cc_remote.browser"
ROOT = Path(__file__).resolve().parent.parent
EXTENSION = ROOT / "integrations/chrome-browser"
MAX_MESSAGE = 128 * 1024
OFFLINE = "The Chrome extension is offline. In your running Chrome, open cc-remote Browser and click Connect."
UNKNOWN = "Chrome did not confirm the operation. Read the task page before retrying an action."


def _property(kind, **constraints):
    return {"type": kind, **constraints}


def _tool(name, description, *, optional=(), **fields):
    return Tool(name="browser_" + name, description=description, inputSchema={
        "type": "object", "properties": fields, "required": [field for field in fields if field not in optional],
        "additionalProperties": False,
    })


URL = _property("string", minLength=1, maxLength=2048)
REF = _property("string", minLength=1, maxLength=80)
TOOLS = [
    _tool("open", "Open one task tab in the running, signed-in Chrome without selecting it.", url=URL),
    _tool("navigate", "Navigate your task tab to an approved website.", url=URL),
    _tool("read", "Read the task page and up to 120 control references. Pass a non-null next_offset as offset to continue.",
          optional=("offset",), offset=_property("integer", minimum=0, maximum=2**53 - 1)),
    _tool("click", "Click a normal in-page control using a reference from the latest browser_read.", ref=REF),
    _tool("fill", "Replace the text in a normal input or textarea using a fresh element reference.",
          ref=REF, text=_property("string", maxLength=4000)),
    _tool("scroll", "Scroll the task page without moving the system pointer.",
          pixels=_property("integer", minimum=-1600, maximum=1600)),
    _tool("release", "Hand the task page to the user, leaving it open and clearing the Agent indicator."),
]
TOOL_NAMES = {tool.name for tool in TOOLS}


def extension_id():
    content = json.loads((EXTENSION / "manifest.json").read_text())
    digest = hashlib.sha256(base64.b64decode(content["key"], validate=True)).hexdigest()
    return digest[:32].translate(str.maketrans("0123456789abcdef", "abcdefghijklmnop"))


def private_directory(path: Path, *, create=False):
    if not path.is_absolute():
        raise ValueError("Browser state directory must be absolute")
    if create:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("Browser state directory must be private and owned by this user")
    return path


def default_state_dir() -> Path:
    return Path.home() / ".cc-remote/chrome-browser"


def installed_state() -> Path | None:
    if sys.platform != "darwin":
        return None
    try:
        state = private_directory(default_state_dir())
        launcher = (state / "mcp").lstat()
        if stat.S_ISREG(launcher.st_mode) and launcher.st_uid == os.getuid() and stat.S_IMODE(launcher.st_mode) == 0o700:
            return state
    except (OSError, ValueError):
        pass
    return None


def socket_path(state: Path):
    path = private_directory(state) / "chrome.sock"
    if len(os.fsencode(path)) >= 104:
        raise ValueError("Browser socket path is too long. Choose a shorter --state-dir.")
    return path


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _request(raw):
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError("Expected a browser message object")
    return value


def _write_native(message):
    raw = _json(message)
    if len(raw) > MAX_MESSAGE:
        raise ValueError("Browser message too large")
    sys.stdout.buffer.write(struct.pack("=I", len(raw)) + raw)
    sys.stdout.buffer.flush()


async def _read_native(stream):
    size = struct.unpack("=I", await stream.readexactly(4))[0]
    if not 0 < size <= MAX_MESSAGE:
        raise ValueError("Invalid Chrome message size")
    return _request(await stream.readexactly(size))


class ChromeBridge:
    def __init__(self):
        self.pending = None

    async def read_chrome(self, stream):
        while True:
            message = await _read_native(stream)
            if self.pending is None:
                continue
            request_id, future = self.pending
            if message.get("id") == request_id and not future.done():
                future.set_result({k: v for k, v in message.items() if k != "id"})

    async def handle(self, reader, writer):
        try:
            request = _request(await asyncio.wait_for(reader.readline(), 3))
            owner = request.get("owner")
            tool, args = request.get("tool"), request.get("args")
            if (not isinstance(owner, str) or len(owner) != 64
                    or any(c not in "0123456789abcdef" for c in owner)
                    or tool not in TOOL_NAMES or not isinstance(args, dict)):
                reply = {"error": "Invalid browser request"}
            elif self.pending is not None:
                reply = {"error": "Chrome is finishing another operation. No action was sent."}
            else:
                reply = await self.forward(owner, tool, args)
        except (ValueError, TypeError, UnicodeError, asyncio.TimeoutError):
            reply = {"error": "Invalid browser request"}
        except OSError:
            reply = {"error": UNKNOWN}
        try:
            raw = _json(reply)
            if len(raw) > MAX_MESSAGE:
                raw = _json({"error": "Chrome page result exceeds the tool limit."})
            writer.write(raw + b"\n")
            await writer.drain()
        except OSError:
            pass
        finally:
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()

    async def forward(self, owner, tool, args):
        request_id = secrets.token_hex(12)
        future = asyncio.get_running_loop().create_future()
        self.pending = (request_id, future)
        try:
            _write_native({"id": request_id, "owner": owner, "tool": tool, "args": args,
                           "expires": int(time.time() * 1000) + 16_000})
            return await asyncio.wait_for(future, 18)
        except asyncio.TimeoutError:
            return {"error": UNKNOWN}
        finally:
            self.pending = None


async def native_host(state, origin):
    if origin.rstrip("/") != "chrome-extension://" + extension_id():
        raise ValueError("Unexpected Chrome extension")
    path = socket_path(state)
    lock = os.open(path.parent / "host.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(lock, "r+b"):
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            info = path.lstat()
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
                raise ValueError("Unexpected file at Chrome browser socket path")
            path.unlink()

        bridge = ChromeBridge()
        previous = os.umask(0o077)
        try:
            server = await asyncio.start_unix_server(bridge.handle, str(path), limit=MAX_MESSAGE)
            path.chmod(0o600)
        finally:
            os.umask(previous)
        try:
            async with server:
                stream = asyncio.StreamReader(limit=MAX_MESSAGE)
                await asyncio.get_running_loop().connect_read_pipe(
                    lambda: asyncio.StreamReaderProtocol(stream), sys.stdin.buffer,
                )
                _write_native({"connected": True})
                try:
                    await bridge.read_chrome(stream)
                except asyncio.IncompleteReadError:
                    pass
        finally:
            with suppress(FileNotFoundError):
                path.unlink()


async def browser_call(state, owner, tool, args):
    try:
        path = socket_path(state)
        info = path.lstat()
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("Browser socket is not private")
        reader, writer = await asyncio.wait_for(
            asyncio.open_unix_connection(str(path), limit=MAX_MESSAGE), 3,
        )
    except (OSError, asyncio.TimeoutError) as error:
        raise RuntimeError(OFFLINE) from error

    try:
        writer.write(_json({"owner": owner, "tool": tool, "args": args}) + b"\n")
        await writer.drain()
        line = await asyncio.wait_for(reader.readline(), 21)
        if not line:
            raise RuntimeError(UNKNOWN)
        reply = _request(line)
    except (OSError, asyncio.TimeoutError, ValueError) as error:
        raise RuntimeError(UNKNOWN) from error
    finally:
        writer.close()
        with suppress(OSError):
            await writer.wait_closed()
    if "error" in reply:
        raise RuntimeError(str(reply["error"]))
    return reply["result"]


def mcp_server(state, require_thread=False, *, authorize=None):
    server = Server("cc_remote_browser", instructions=(
        "Use only your own background task tab in the connected local Chrome. "
        "Use browser_open, then browser_read. Follow next_offset if you need more controls. "
        "Refresh references after page changes. "
        "If the user takes over or the page needs a real user gesture, report it. "
        "Use browser_release when finished. Never switch to a different browser to repeat a write."
    ))
    connection = secrets.token_bytes(24)

    @server.list_tools()
    async def list_tools():
        return TOOLS

    @server.call_tool()
    async def call_tool(name, arguments):
        if authorize is not None:
            await authorize()
        meta = server.request_context.meta
        fields = meta.model_dump() if meta else {}
        sid = ""
        if require_thread or {"threadId", "x-codex-turn-metadata"}.intersection(fields):
            try:
                sid = request_thread(fields)
            except ValueError as error:
                raise ValueError("Chrome requires a valid native Codex thread identity.") from error
        owner = hashlib.sha256(connection + sid.encode()).hexdigest()
        result = await browser_call(state, owner, name, arguments or {})
        return [TextContent(type="text", text=json.dumps(result, ensure_ascii=False))]

    return server


async def run_mcp(state, require_thread):
    server = mcp_server(state, require_thread)
    async with stdio_server() as (reader, writer):
        await server.run(reader, writer, server.create_initialization_options())


def _install_file(path, body, mode):
    if path.is_symlink():
        raise ValueError("Refusing to replace a browser registration symlink")
    scratch = path.with_name(path.name + "." + secrets.token_hex(6))
    try:
        with scratch.open("x", encoding="utf-8") as file:
            os.fchmod(file.fileno(), mode)
            file.write(body)
        scratch.replace(path)
    finally:
        scratch.unlink(missing_ok=True)


def install(state, chrome_data=None):
    if sys.platform != "darwin":
        raise ValueError("Chrome Native Messaging registration currently supports macOS")
    directory = private_directory(state, create=True)
    socket_path(directory)
    chrome_data = chrome_data or Path.home() / "Library/Application Support/Google/Chrome"
    if not chrome_data.is_absolute():
        raise ValueError("Chrome data directory must be absolute")
    settings = chrome_data / "NativeMessagingHosts"
    settings.mkdir(parents=True, exist_ok=True)
    manifest = settings / (HOST + ".json")
    launcher = directory / "native-host"
    payload = {"name": HOST, "description": "cc-remote background Chrome",
               "path": str(launcher), "type": "stdio",
               "allowed_origins": ["chrome-extension://" + extension_id() + "/"]}
    if manifest.is_symlink():
        raise ValueError("Refusing to replace a browser registration symlink")
    if manifest.exists() and json.loads(manifest.read_text()) != payload:
        raise ValueError("A different cc-remote Chrome host is already registered")
    command = [sys.executable, "-m", "cc_remote.chrome_browser", "--state-dir", str(directory)]
    mcp_launcher = directory / "mcp"
    prefix = "#!/bin/sh\ncd " + shlex.quote(str(ROOT)) + " || exit 1\nexec "
    for path, subcommand in ((launcher, "native-host"), (mcp_launcher, "mcp")):
        _install_file(path, prefix + shlex.join([*command, subcommand]) + ' "$@"\n', 0o700)
    _install_file(manifest, json.dumps(payload, indent=2) + "\n", 0o600)
    print(manifest)
    print("Load unpacked extension:", EXTENSION)
    print("MCP command:", shlex.quote(str(mcp_launcher)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, default=default_state_dir())
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("install").add_argument("--chrome-data-dir", type=Path)
    sub.add_parser("native-host").add_argument("origin")
    sub.add_parser("mcp").add_argument("--codex", action="store_true", help="Require native threadId metadata")
    args = parser.parse_args()
    try:
        if args.command == "install":
            install(args.state_dir, args.chrome_data_dir)
        elif args.command == "native-host":
            asyncio.run(native_host(args.state_dir, args.origin))
        else:
            asyncio.run(run_mcp(args.state_dir, args.codex))
    except (OSError, ValueError) as error:
        parser.exit(1, f"cc-remote Browser: {error}\n")


if __name__ == "__main__":
    main()
