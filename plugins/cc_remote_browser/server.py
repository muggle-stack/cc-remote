"""Opt-in MCP access to a task tab in an already running local Chrome."""

from __future__ import annotations

import argparse
import asyncio
import base64
from contextlib import suppress
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import stat
import struct
import sys
import time
from uuid import UUID
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import TextContent, Tool

HOST = "com.cc_remote.browser"
_HOST_PLATFORMS = {"darwin", "linux"}
PACKAGE = Path(__file__).resolve().parent
EXTENSION = PACKAGE / "extension"
EXTENSION_FILES = (
    "content.js", "icon-32.png", "icon-128.png", "manifest.json",
    "popup.html", "popup.js", "site-access.js", "worker.js",
)
MAX_MESSAGE = 128 * 1024
OFFLINE = "The Chrome extension is offline. In your running Chrome, open cc-remote Browser and click Connect."
UNKNOWN = "Chrome did not confirm the operation. Read the task page before retrying an action."
UPDATE = "Update the cc-remote Browser extension and reconnect its local bridge to use scoped reads and scrolling."
SCOPE_NOT_FOUND = "No visible region matches this scope."


def _property(kind, **constraints):
    return {"type": kind, **constraints}


def _tool(name, description, *, optional=(), **fields):
    return Tool(name="browser_" + name, description=description, inputSchema={
        "type": "object", "properties": fields, "required": [field for field in fields if field not in optional],
        "additionalProperties": False,
    })


URL = _property("string", minLength=1, maxLength=2048)
REF = _property("string", minLength=1, maxLength=80)
CURSOR = _property("integer", minimum=0, maximum=2**53 - 1)
SCOPE = {
    "type": "object",
    "properties": {
        "role": _property("string", enum=["main", "article", "region", "table", "list", "navigation", "form", "dialog"]),
        "name": _property("string", minLength=1, maxLength=160,
                          description="Part of the region's label, heading, or title. Use query for control names."),
        "index": {**CURSOR, "description": "Zero-based match index when multiple regions have this role and name."},
    },
    "required": ["role"],
    "additionalProperties": False,
}
CONTROL_ROLE = _property(
    "string", enum=["link", "button", "textbox", "searchbox", "spinbutton", "checkbox", "radio", "combobox"],
)
TOOLS = [
    _tool("open", "Open a background task tab or navigate your existing task tab to the requested URL.", url=URL),
    _tool("navigate", "Navigate your task tab to an approved website.", url=URL),
    _tool("back", "Go back to the previous page in your task tab."),
    _tool("read", "Read rendered text and control references. After opening or navigating, call browser_read "
          "with {} to inspect the page. Set scope only for a known page region. Use role or query to filter "
          "controls. Match applies to the control name and defaults to contains. "
          "Follow next_text_offset as text_offset or next_offset as offset with the same scope and filters. "
          "A null cursor means that section is complete. Use references from the latest control page.",
          optional=("offset", "text_offset", "scope", "role", "query", "match"), offset=CURSOR,
          text_offset=CURSOR, scope=SCOPE, role=CONTROL_ROLE, query=_property("string", minLength=1, maxLength=160),
          match=_property("string", enum=["contains", "prefix", "exact"])),
    _tool("click", "Click a normal in-page control using a reference from the latest browser_read.", ref=REF),
    _tool("fill", "Replace the text in a normal input or textarea using a fresh element reference.",
          ref=REF, text=_property("string", maxLength=4000)),
    _tool("scroll", "Scroll the task page or the scrollable container of a given scope. Read again after "
          "lazy-loaded content changes the list.", optional=("scope",), scope=SCOPE,
          pixels=_property("integer", minimum=-1600, maximum=1600)),
    _tool("release", "Hand the task page to the user, leaving it open and clearing the Agent cursor."),
]
TOOL_NAMES = {tool.name for tool in TOOLS}
_SCOPED_WIRE_TOOLS = {"browser_read_scoped", "browser_scroll_scoped"}


def extension_id():
    content = json.loads((EXTENSION / "manifest.json").read_text())
    digest = hashlib.sha256(base64.b64decode(content["key"], validate=True)).hexdigest()
    return digest[:32].translate(str.maketrans("0123456789abcdef", "abcdefghijklmnop"))


def extension_origins(store_id=None):
    ids = [extension_id()]
    if store_id is not None:
        if not re.fullmatch(r"[a-p]{32}", store_id):
            raise ValueError("Invalid Chrome Web Store extension ID")
        if store_id not in ids:
            ids.append(store_id)
    return [f"chrome-extension://{app_id}/" for app_id in ids]


def codex_thread(meta):
    """Extract the client-supplied thread ID, separate from tool arguments."""
    identities = []
    try:
        if "threadId" in meta:
            identities.append(meta["threadId"])
        if "x-codex-turn-metadata" in meta:
            raw = meta["x-codex-turn-metadata"]
            if isinstance(raw, str) and len(raw) <= 8192:
                raw = json.loads(raw)
            identities.append(raw["thread_id"])
        if identities and all(isinstance(item, str) and str(UUID(item)) == item == identities[0] for item in identities):
            return identities[0]
    except (TypeError, ValueError, KeyError) as exc:
        raise ValueError("Invalid native Codex thread identity") from exc
    raise ValueError("Missing or conflicting native Codex thread identity")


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


def _default_chrome_data_dir() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library/Application Support/Google/Chrome"
    if user_data := os.environ.get("CHROME_USER_DATA_DIR"):
        return Path(user_data)
    config = os.environ.get("CHROME_CONFIG_HOME") or os.environ.get("XDG_CONFIG_HOME")
    return (Path(config) if config else Path.home() / ".config") / "google-chrome"


def installed_state() -> Path | None:
    if sys.platform not in _HOST_PLATFORMS:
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
                    or tool not in TOOL_NAMES | _SCOPED_WIRE_TOOLS or not isinstance(args, dict)):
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


async def native_host(state, origin, *, store_id=None):
    import fcntl

    if origin.rstrip("/") + "/" not in extension_origins(store_id):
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
    wire_tool = tool
    if tool == "browser_read" and {"scope", "role", "query", "match", "text_offset"}.intersection(args):
        wire_tool = "browser_read_scoped"
    elif tool == "browser_scroll" and "scope" in args:
        wire_tool = "browser_scroll_scoped"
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
        writer.write(_json({"owner": owner, "tool": wire_tool, "args": args}) + b"\n")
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
        error = str(reply["error"])
        if wire_tool != tool and error in {"Invalid browser request", "Unknown browser action."}:
            raise RuntimeError(UPDATE)
        if tool == "browser_read" and "scope" in args and error.startswith(SCOPE_NOT_FOUND):
            raise RuntimeError(
                f"{SCOPE_NOT_FOUND} Call browser_read with {{}} to inspect the page, "
                "then use query to find a control by name."
            )
        raise RuntimeError(error)
    return reply["result"]


def mcp_server(state, require_thread=False, *, authorize=None):
    server = Server("cc_remote_browser", instructions=(
        "Use only your own background task tab in the connected local Chrome. "
        "After opening or navigating, call browser_read with {}. Use scope for a known page region. "
        "If the region is missing, read with {} again before retrying a scope. "
        "Follow next_text_offset for more text or next_offset for more controls. "
        "Use browser_navigate or browser_back to move within that tab, and refresh references after page changes. "
        "If a task tab is lost or handed back, stop and report it before opening another tab. "
        "Use browser_release when the user wants the tab back. Never switch browsers to repeat a write."
    ))
    connection = secrets.token_bytes(24)
    browser_open_turn: float | None = None

    @server.list_tools()
    async def list_tools():
        return TOOLS

    @server.call_tool()
    async def call_tool(name, arguments):
        nonlocal browser_open_turn
        turn_started = None
        args = arguments or {}
        if authorize is not None:
            _, turn = await authorize()
            turn_started = turn.started
            if name == "browser_open" and browser_open_turn == turn_started:
                args = {**args, "reuse_existing_tab": True}
        meta = server.request_context.meta
        fields = meta.model_dump() if meta else {}
        sid = ""
        # A Wrapper-owned Gemini mount already identifies one session. MCP
        # request metadata must not change which Chrome tab that mount owns.
        if authorize is None and (require_thread or {"threadId", "x-codex-turn-metadata"}.intersection(fields)):
            try:
                sid = codex_thread(fields)
            except ValueError as error:
                raise ValueError("Chrome requires a valid native Codex thread identity.") from error
        owner = hashlib.sha256(connection + sid.encode()).hexdigest()
        result = await browser_call(state, owner, name, args)
        if name == "browser_open" and turn_started is not None:
            browser_open_turn = turn_started
        return [TextContent(type="text", text=_json(result).decode("utf-8"))]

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


def _launcher_command():
    prefix = "#!/bin/sh\n"
    if __package__ != "plugins.cc_remote_browser":
        return prefix, [sys.executable, "-I", "-m", __package__]
    source = PACKAGE.parent.parent
    executable = sys.executable
    root = source.parent.parent
    current = root / "current"
    if (source.parent.name == "releases" and current.is_symlink()
            and (root / "installation.json").is_file()
            and (source / "release-manifest.json").is_file()
            and current.resolve(strict=True) == source
            and Path(sys.prefix).resolve() == source / ".venv"):
        # Resolve current just once. A concurrent activation must never pair the
        # interpreter from one generation with the package from another.
        source = current
        executable = "./.venv/bin/python"
    prefix += "cd " + shlex.quote(str(source)) + " || exit 1\n"
    return prefix, [executable, "-Es", "-m", __package__]


def install(state, chrome_data=None, *, store_id=None):
    if sys.platform not in _HOST_PLATFORMS:
        raise ValueError("Chrome Native Messaging registration supports macOS and Linux")
    directory = private_directory(state, create=True)
    socket_path(directory)
    chrome_data = chrome_data or _default_chrome_data_dir()
    if not chrome_data.is_absolute():
        raise ValueError("Chrome data directory must be absolute")
    settings = chrome_data / "NativeMessagingHosts"
    settings.mkdir(parents=True, exist_ok=True)
    manifest = settings / (HOST + ".json")
    launcher = directory / "native-host"
    development = {"name": HOST, "description": "cc-remote background Chrome",
                   "path": str(launcher), "type": "stdio", "allowed_origins": extension_origins()}
    payload = {**development, "allowed_origins": extension_origins(store_id)}
    if manifest.is_symlink():
        raise ValueError("Refusing to replace a browser registration symlink")
    if manifest.exists() and json.loads(manifest.read_text()) not in (development, payload):
        raise ValueError("A different cc-remote Chrome host is already registered")
    mcp_launcher = directory / "mcp"
    prefix, command = _launcher_command()
    command += ["--state-dir", str(directory)]
    native_options = ["--store-id", store_id] if store_id else []
    for path, args in ((launcher, ["native-host", *native_options]), (mcp_launcher, ["mcp"])):
        _install_file(path, prefix + "exec " + shlex.join([*command, *args]) + ' "$@"\n', 0o700)
    _install_file(manifest, json.dumps(payload, indent=2) + "\n", 0o600)
    print(manifest)
    print("Load unpacked extension:", EXTENSION)
    print("MCP command:", shlex.quote(str(mcp_launcher)))


def pack_extension(output):
    if output.suffix.lower() != ".zip":
        raise ValueError("Chrome Web Store packages use a .zip filename")
    files = {filename: (EXTENSION / filename).read_bytes() for filename in EXTENSION_FILES}
    manifest = json.loads(files["manifest.json"])
    manifest.pop("key", None)  # The store controls the publisher ID for this package.
    files["manifest.json"] = _json(manifest)
    files["LICENSE"] = (PACKAGE / "LICENSE").read_bytes()
    with ZipFile(output, "x", compression=ZIP_DEFLATED) as archive:
        for filename, contents in files.items():
            archive.writestr(ZipInfo(filename), contents, compress_type=ZIP_DEFLATED)
    print(output)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, default=default_state_dir())
    sub = parser.add_subparsers(dest="command", required=True)
    installer = sub.add_parser("install", help="Register the local Chrome Native Messaging host")
    installer.add_argument("--chrome-data-dir", type=Path)
    installer.add_argument("--store-id", help="Also accept this published Chrome Web Store extension ID")
    native = sub.add_parser("native-host")
    native.add_argument("origin")
    native.add_argument("--store-id")
    sub.add_parser("mcp").add_argument("--codex", action="store_true", help="Require native threadId metadata")
    sub.add_parser("pack-extension", help="Build a Chrome Web Store upload ZIP").add_argument("output", type=Path)
    args = parser.parse_args()
    try:
        if args.command == "install":
            install(args.state_dir, args.chrome_data_dir, store_id=args.store_id)
        elif args.command == "native-host":
            asyncio.run(native_host(args.state_dir, args.origin, store_id=args.store_id))
        elif args.command == "pack-extension":
            pack_extension(args.output)
        else:
            asyncio.run(run_mcp(args.state_dir, args.codex))
    except (OSError, ValueError) as error:
        parser.exit(1, f"cc-remote Browser: {error}\n")
