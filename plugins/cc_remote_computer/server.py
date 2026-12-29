"""Opt-in stdio MCP for macOS desktop applications."""

import argparse
import asyncio
import json
import os
import re
import stat
import sys
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from tempfile import TemporaryDirectory

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import ImageContent, TextContent, Tool

HELPER = Path(__file__).resolve().parent / ".build/cc-remote Computer.app"
SNAPSHOT = {"snapshot_id": {"type": "string", "minLength": 1, "maxLength": 128}}
CONTROL = {
    **SNAPSHOT,
    "control_id": {"type": "integer", "minimum": 0},
}
EXPECTED = {"type": "string", "maxLength": 4096}
QUERY = {"type": "string", "maxLength": 200}
VIEW = {"query": QUERY, "screenshot": {"type": "boolean"}}
TABLE = {
    "type": "object",
    "properties": {
        "table_index": {"type": "integer", "minimum": 0},
        "row_text": {
            "type": "array", "minItems": 1, "maxItems": 8,
            "items": {**QUERY, "minLength": 1, "pattern": r"\S"},
        },
        "column": {**QUERY, "minLength": 1, "pattern": r"\S"},
    },
    "minProperties": 1,
    "additionalProperties": False,
}
CLICK_WAIT = {
    "type": "object",
    "properties": {
        "window_changed": {"const": True},
        "control": {
            "type": "object",
            "properties": {
                "text": {**QUERY, "minLength": 1, "pattern": r"\S"},
                "role": {"type": "string", "minLength": 1, "maxLength": 80},
                "scope": {"enum": ["window", "focused", "selected"]},
            },
            "required": ["text", "scope"],
            "additionalProperties": False,
        },
        "timeout_ms": {"type": "integer", "minimum": 50, "maximum": 2000, "default": 1200},
    },
    "oneOf": [{"required": ["window_changed"]}, {"required": ["control"]}],
    "additionalProperties": False,
}
CLICK_DESCRIPTION = (
    "Click a control_id from the latest snapshot. If no control is exposed, pass a point with x and y "
    "as fractions of the latest screenshot (0 <= x,y < 1). With get_app_state snapshots, returns the new state. "
    "Use query or screenshot to customize that view."
)
APP_ID = {"type": "string", "minLength": 1, "maxLength": 255, "pattern": "^[A-Za-z0-9._-]+$"}
POINT = {
    "type": "object",
    "properties": {axis: {"type": "number", "minimum": 0} for axis in ("x", "y")},
    "required": ["x", "y"],
    "additionalProperties": False,
}
NORMALIZED_POINT = {**POINT, "properties": {
    axis: {"type": "number", "minimum": 0, "exclusiveMaximum": 1} for axis in ("x", "y")
}}
POINTER = {**SNAPSHOT, "point": POINT}
POINTER_OPTIONS = {"coordinate_space": {"enum": ["screenshot", "normalized"]}}


def tool(action, description, properties=None, required=(), *, one_of=()):
    return Tool(
        name=f"computer_{action}",
        description=description,
        inputSchema={
            "type": "object",
            "properties": properties or {},
            "required": list(required),
            "additionalProperties": False,
            **({"oneOf": [{"required": list(keys)} for keys in one_of]} if one_of else {}),
        },
    )


TOOLS = [
    tool(
        "get_app_state",
        "Start here for desktop UI work. Locate an app by name or bundle id and observe its focused window, "
        "clickable controls, and editor. Query can match text inside a clickable row. "
        "Use open=true to launch the app in the background or request missing app access on the Mac. "
        "A screenshot is returned when controls are unavailable, or when requested. "
        "Actions using this snapshot return a fresh state. Use that state instead of inspecting after every action.",
        {"app": {**QUERY, "minLength": 1}, "window_id": {"type": "integer", "minimum": 1, "maximum": 4294967295},
         "open": {"type": "boolean"}, **VIEW},
        ("app",),
    ),
    tool("status", "Check macOS desktop availability, app access policy, and system permissions."),
    tool(
        "list_apps",
        "Find eligible local apps by name or bundle id; includes whether each app is running. "
        "Listing an app does not grant access.",
        {"query": QUERY},
    ),
    tool(
        "open_app",
        "Open an installed app in the background. On first use the Mac may ask the user to approve access. "
        "Use computer_windows with this app id to find its window afterwards.",
        {"app_id": APP_ID},
        ("app_id",),
    ),
    tool(
        "windows", "List available windows belonging to approved apps on this Mac.",
        {"app_id": APP_ID},
    ),
    tool(
        "inspect",
        "Observe one window. Returns its screenshot and accessibility controls. "
        "Use query to find a control by label, role, or value. Inspection replaces the previous snapshot.",
        {
            "window_id": {"type": "integer", "minimum": 1, "maximum": 4294967295},
            "query": QUERY,
            "screenshot": {"type": "boolean", "default": True},
        },
        ("window_id",),
    ),
    tool(
        "click",
        CLICK_DESCRIPTION + " Use wait_for with a get_app_state snapshot to wait after the click for a changed "
        "window or a control with the expected text and scope. For a changed editor or selected row, use focused "
        "or selected scope to distinguish it from text elsewhere. On timeout, observe again before acting.",
        {**CONTROL, "point": NORMALIZED_POINT, **VIEW, "wait_for": CLICK_WAIT},
        (*SNAPSHOT,),
        one_of=(("control_id",), ("point",)),
    ),
    tool(
        "set_text",
        "Set a writable text field only if its current value equals expected_text. "
        "An empty field has expected_text ''. Inspect the result before submitting.",
        {**CONTROL, "expected_text": EXPECTED, "text": EXPECTED},
        (*CONTROL, "expected_text", "text"),
    ),
    tool(
        "press_return",
        "Send Return to the target app only if the observed window and text field have focus within it, "
        "and the text still matches expected_text. Inspect after dispatch. Never retry a submission blindly.",
        {**CONTROL, "expected_text": {**EXPECTED, "minLength": 1}},
        (*CONTROL, "expected_text"),
    ),
    tool(
        "perform_action",
        "Perform an Accessibility action listed for the observed control, such as opening its menu.",
        {**CONTROL, "ax_action": {"type": "string", "minLength": 1, "maxLength": 128}},
        (*CONTROL, "ax_action"),
    ),
    tool(
        "select_text",
        "Select matching text or place the caret in an observed text control. "
        "Use adjacent prefix or suffix to disambiguate repeated matches.",
        {**CONTROL, "text": {**EXPECTED, "minLength": 1}, "prefix": EXPECTED, "suffix": EXPECTED,
         "selection": {"type": "string", "enum": ["text", "cursor_before", "cursor_after"]}},
        (*CONTROL, "text"),
    ),
    tool(
        "click_at",
        "Click a point in the latest window screenshot using pixels from its top left. "
        "Use coordinate_space=normalized for fractions of the screenshot; click also accepts a normalized point.",
        {**POINTER, "button": {"type": "string", "enum": ["left", "right", "middle"]},
         "click_count": {"type": "integer", "minimum": 1, "maximum": 3}, **POINTER_OPTIONS, **VIEW},
        tuple(POINTER),
    ),
    tool(
        "scroll",
        "Scroll at a point in the latest window screenshot. Default coordinates are screenshot pixels. "
        "Use coordinate_space=normalized for fractions of the screenshot.",
        {**POINTER, "direction": {"type": "string", "enum": ["up", "down", "left", "right"]},
         "pixels": {"type": "integer", "minimum": 1, "maximum": 4000}, **POINTER_OPTIONS, **VIEW},
        (*POINTER, "direction"),
    ),
    tool(
        "drag",
        "Drag between two points in the same window screenshot. Default coordinates are screenshot pixels. "
        "Use coordinate_space=normalized for fractions of the screenshot.",
        {**POINTER, "to": POINT, **POINTER_OPTIONS, **VIEW},
        (*POINTER, "to"),
    ),
    tool(
        "press_key",
        "Send a key or shortcut to the observed window. With get_app_state snapshots, Return verifies the "
        "observed editor internally and returns the UI state after dispatch. Verify the outcome in that state.",
        {**SNAPSHOT, "key": {"type": "string", "minLength": 1, "maxLength": 80}, **VIEW},
        (*SNAPSHOT, "key"),
    ),
    tool(
        "type_text",
        "Insert text. Pass control_id to insert Unicode or multiline text into that unchanged editor. "
        "Without control_id, type printable text into the focused target window. "
        "With get_app_state snapshots, returns the editor state after input.",
        {**CONTROL, "text": {**EXPECTED, "minLength": 1}, **VIEW},
        (*SNAPSHOT, "text"),
    ),
    tool(
        "paste",
        "Paste plain text into an observed editor with readable text and selection. "
        "Pass control_id to focus the chosen editable field, or use the current focused editor. "
        "The helper preserves the existing clipboard. If the result is unconfirmed, inspect before retrying.",
        {**CONTROL, "text": {"type": "string", "minLength": 1, "maxLength": 65536}, **VIEW},
        (*SNAPSHOT, "text"),
    ),
]


def keyboard_action_schema(action):
    schema = action.inputSchema
    scoped_fields = {"snapshot_id", "control_id", *VIEW}
    return {
        "type": "object",
        "properties": {
            "action": {"const": action.name.removeprefix("computer_")},
            **{key: value for key, value in schema["properties"].items() if key not in scoped_fields},
        },
        "required": ["action", *(key for key in schema["required"] if key not in scoped_fields)],
        "additionalProperties": False,
    }


TOOLS.append(tool(
    "actions",
    "Send a short series of keys, text or pastes to the same observed focused window. "
    "For example, use Command+a followed by paste and then inspect. Stops if focus changes or an action fails. "
    "After a stop, inspect what took effect before retrying any action.",
    {
        **SNAPSHOT,
        "actions": {
            "type": "array",
            "minItems": 1,
            "maxItems": 6,
            "items": {"oneOf": [
                keyboard_action_schema(item) for item in TOOLS
                if item.name in {"computer_press_key", "computer_type_text", "computer_paste"}
            ]},
        },
    },
    (*SNAPSHOT, "actions"),
))
REPLACE_TEXT = tool(
    "replace_text",
    "Replace the expected old value in a specific editable control with normal keyboard input. "
    "Use blur=true to move focus with Tab after verifying the new field value. "
    "Use wait_for to verify a unique visible result and use the returned state to continue. "
    "Dispatched steps are reported even if a later step stops.",
    {
        **CONTROL, "expected_text": EXPECTED, "text": EXPECTED, "blur": {"type": "boolean"},
        **VIEW, "table": TABLE, "wait_for": CLICK_WAIT,
    },
    (*CONTROL, "expected_text", "text"),
)
TOOL_NAMES = frozenset(item.name for item in (*TOOLS, REPLACE_TEXT))


def tool_catalog(workflow, click_wait=True, form_workflow=False):
    if workflow:
        catalog = []
        for item in TOOLS:
            name = item.name
            description = item.description
            schema = dict(item.inputSchema)
            properties = dict(schema["properties"])
            if name == "computer_click" and not click_wait:
                properties.pop("wait_for")
                description = CLICK_DESCRIPTION
            if form_workflow:
                if name in {"computer_get_app_state", "computer_click", "computer_actions"}:
                    properties["table"] = TABLE
                if name == "computer_get_app_state":
                    description += " On dense tables, query by role and use table.row_text and table.column."
                if name == "computer_actions":
                    properties.update(VIEW, wait_for=CLICK_WAIT)
                if name == "computer_set_text":
                    description += " For forms that react to normal typing, use computer_replace_text."
            catalog.append(item.model_copy(update={
                "inputSchema": {**schema, "properties": properties}, "description": description,
            }))
        if form_workflow:
            catalog.append(REPLACE_TEXT)
        return catalog

    catalog = []
    legacy_descriptions = {
        "computer_click": "Click a control_id from the latest inspection, then inspect the result.",
        "computer_click_at": "Click using pixels from the latest window screenshot.",
        "computer_scroll": "Scroll at a point in pixels from the latest window screenshot.",
        "computer_drag": "Drag between two points in pixels from the latest window screenshot.",
        "computer_press_key": "Send a key or shortcut to the observed app's focused window.",
        "computer_type_text": "Type printable text into the focused target. Use computer_paste for multiline text.",
        "computer_paste": "Paste text into the observed window and inspect the result.",
    }
    for item in TOOLS:
        if item.name in {"computer_get_app_state", "computer_actions"}:
            continue
        if item.name not in legacy_descriptions:
            catalog.append(item)
            continue
        schema = dict(item.inputSchema)
        properties = {key: value for key, value in schema["properties"].items()
                      if key not in (*VIEW, *POINTER_OPTIONS)}
        if item.name == "computer_click":
            schema.pop("oneOf")
            schema["required"] = list(CONTROL)
            properties.pop("point")
            properties.pop("wait_for")
        if item.name == "computer_type_text":
            properties.pop("control_id")
        schema["properties"] = properties
        catalog.append(item.model_copy(update={"inputSchema": schema, "description": legacy_descriptions[item.name]}))
    return catalog


def installed_helper() -> Path | None:
    if sys.platform != "darwin":
        return None
    root = Path.home() / ".cc-remote/computer-use"
    helper = root / "cc-remote Computer.app"
    executable = helper / "Contents/MacOS/cc-remote-computer"
    try:
        directory = root.lstat()
        binary = executable.lstat()
        if (stat.S_ISDIR(directory.st_mode) and directory.st_uid == os.getuid()
                and not directory.st_mode & 0o077 and helper.resolve() == helper
                and stat.S_ISREG(binary.st_mode) and binary.st_uid == os.getuid()
                and not binary.st_mode & 0o022 and executable.resolve() == executable
                and os.access(executable, os.X_OK)):
            return helper
    except (OSError, RuntimeError):
        pass
    return None


class Bridge:
    def __init__(self, reader, writer):
        self.reader = reader
        self.writer = writer
        self.lock = asyncio.Lock()
        self.cursor: CursorLifecycle | None = None

    async def call(self, action, arguments):
        async with self.lock:
            if self.writer.is_closing():
                raise RuntimeError("The macOS helper stopped. Restart it and inspect the window before acting.")
            if self.cursor is not None and action != "cursor_end":
                arguments = {**arguments, "cursor_run": await self.cursor.acquire()}
            payload = json.dumps({**arguments, "action": action}).encode() + b"\n"
            try:
                timeout = {"open_app": 50, "actions": 30}.get(action, 15)
                if action == "get_app_state" and arguments.get("open") is True:
                    timeout = 50
                async with asyncio.timeout(timeout):
                    self.writer.write(payload)
                    await self.writer.drain()
                    reply = json.loads(await self.reader.readline())
                    if not isinstance(reply, dict) or not (
                        isinstance(reply.get("result"), dict) or isinstance(reply.get("error"), str)
                    ):
                        raise ValueError("Invalid helper reply")
            except asyncio.CancelledError:
                # A cancelled action may have reached the app, and the pending reply
                # cannot belong to the next request.
                self.writer.close()
                raise
            except (OSError, TimeoutError, ValueError) as error:
                self.writer.close()
                raise RuntimeError(
                    "The macOS helper did not return a result. Restart it and inspect before retrying an action."
                ) from error
            if "error" in reply:
                raise RuntimeError(reply["error"])
            return reply["result"]


class CursorLifecycle:
    def __init__(self, bridge: Bridge, path: Path):
        self.bridge = bridge
        self.path = path
        self.watches: dict[str, tuple[asyncio.StreamWriter, asyncio.Task]] = {}

    async def acquire(self) -> str:
        writer = None
        try:
            # Check ownership at dispatch so an old run's end cannot bind a
            # subsequent call to that run. Keep just one watch per run.
            async with asyncio.timeout(1):
                reader, writer = await asyncio.open_unix_connection(self.path, limit=128)
                run = (await reader.readline()).decode("ascii").strip()
            if re.fullmatch(r"[a-f0-9]{32}", run) is None:
                return ""
            if run not in self.watches:
                self.watches[run] = writer, asyncio.create_task(self.watch(run, reader, writer))
                writer = None
            return run
        except (OSError, TimeoutError, ValueError):
            # Desktop input and its permission checks do not depend on the overlay.
            return ""
        finally:
            if writer is not None:
                writer.close()

    async def watch(self, run, reader, writer) -> None:
        try:
            with suppress(OSError):
                await reader.read(1)
            with suppress(RuntimeError):
                await self.bridge.call("cursor_end", {"cursor_run": run})
        finally:
            writer.close()
            self.watches.pop(run, None)

    async def close(self) -> None:
        watches = tuple(self.watches.values())
        for writer, task in watches:
            writer.close()
            task.cancel()
        await asyncio.gather(*(task for _, task in watches), return_exceptions=True)
        self.watches.clear()


def mcp_server(bridge, *, workflow=True, click_wait=True, form_workflow=False):
    catalog = tool_catalog(workflow, click_wait, form_workflow)
    available = {item.name for item in catalog}
    guide = (
        "Start with computer_get_app_state. Use the new state returned by each action. "
        if workflow else
        "Choose an app with computer_list_apps and computer_open_app, then use computer_windows and computer_inspect. "
    )
    if workflow and form_workflow:
        guide += ("For forms, find an editable control by table row text and column, then use "
                  "computer_replace_text and verify the returned page state. ")
    server = Server(
        "cc_remote_computer",
        instructions=guide + (
            "Respect the permission decision made on the Mac. "
            "Verify the result of a submission or other change in an observation before continuing."
        ),
    )

    @server.list_tools()
    async def list_tools():
        return catalog

    @server.call_tool()
    async def call_tool(name, arguments):
        if name not in available:
            raise ValueError("This tool is unavailable with the installed macOS helper.")
        result = await bridge.call(name.removeprefix("computer_"), arguments)
        state = result.get("state", result)
        jpeg = state.pop("jpeg_base64", None)
        contents = [TextContent(type="text", text=json.dumps(result, ensure_ascii=False))]
        if jpeg is not None:
            contents.append(ImageContent(type="image", data=jpeg, mimeType="image/jpeg"))
        return contents

    return server


@asynccontextmanager
async def launch_helper(helper, restricted_apps):
    native_arguments = [arg for app in restricted_apps for arg in ("--restrict-app", app)]
    # LaunchServices makes the helper the macOS permission subject. A child
    # process spawned directly would inherit the invoking harness's identity.
    # Keep it inactive with -g. Launching it hidden would suppress its cursor window.
    with TemporaryDirectory(prefix="ccr-computer-", dir="/tmp") as directory:
        path = str(Path(directory) / "native.sock")
        connected = asyncio.get_running_loop().create_future()

        def accept(reader, writer):
            if connected.done():
                writer.close()
            else:
                connected.set_result((reader, writer))

        listener = await asyncio.start_unix_server(accept, path, limit=4 * 1024 * 1024)
        try:
            launcher = await asyncio.create_subprocess_exec(
                "/usr/bin/open", "-g", "-n", "-a", helper, "--args", "--connect", path, *native_arguments,
            )
            if await launcher.wait() != 0:
                raise RuntimeError("macOS could not launch the computer helper app.")
            try:
                reader, writer = await asyncio.wait_for(connected, timeout=10)
            except TimeoutError as error:
                raise RuntimeError("The computer helper app did not connect.") from error
            listener.close()
            yield Bridge(reader, writer)
        finally:
            listener.close()
            if connected.done() and not connected.cancelled():
                _, writer = connected.result()
                writer.close()
                with suppress(OSError):
                    await writer.wait_closed()
            await listener.wait_closed()


async def _serve(helper, restricted_apps, cursor_socket, stdin=None):
    async with launch_helper(helper, restricted_apps) as bridge:
        # A wrapper update can coexist with an older helper from a separate install.
        try:
            capabilities = await bridge.call("capabilities", {})
        except RuntimeError as error:
            if str(error) != "Unknown computer action.":
                raise
            capabilities = {}
        server = mcp_server(bridge, workflow=capabilities.get("app_state") is True,
                            click_wait=capabilities.get("click_wait_for") is True,
                            form_workflow=capabilities.get("form_workflow") is True)
        if cursor_socket is not None and capabilities.get("cursor_lifecycle") is True:
            bridge.cursor = CursorLifecycle(bridge, cursor_socket)
        try:
            async with stdio_server(stdin=stdin) as (reader, writer):
                await server.run(reader, writer, server.create_initialization_options())
        finally:
            if bridge.cursor is not None:
                await bridge.cursor.close()


async def serve(helper, restricted_apps, cursor_socket=None, lifetime_socket=None):
    if lifetime_socket is None:
        return await _serve(helper, restricted_apps, cursor_socket)

    # A late agy spawn must not start an App for an already closed mount.
    try:
        async with asyncio.timeout(5):
            owner, link = await asyncio.open_unix_connection(lifetime_socket)
    except (OSError, TimeoutError):
        return
    try:
        try:
            async with asyncio.timeout(5):
                if await owner.read(1) != b"1":
                    return
        except (OSError, TimeoutError):
            return

        # The SDK normally reads stdin on a worker thread. Cancelling that
        # task cannot interrupt a blocking read while agy holds the pipe open.
        stdin = asyncio.StreamReader(limit=4 * 1024 * 1024)
        pipe, _ = await asyncio.get_running_loop().connect_read_pipe(
            lambda: asyncio.StreamReaderProtocol(stdin), sys.stdin.buffer)
        service = asyncio.create_task(_serve(helper, restricted_apps, cursor_socket, stdin))
        closed = asyncio.create_task(owner.read(1))
        try:
            await asyncio.wait((service, closed), return_when=asyncio.FIRST_COMPLETED)
            if service.done():
                await service
        finally:
            closed.cancel()
            service.cancel()
            pipe.close()
            await asyncio.gather(closed, service, return_exceptions=True)
    finally:
        link.close()
        with suppress(OSError):
            await link.wait_closed()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--allow-app", action="append", default=[], metavar="BUNDLE_ID",
                        help="Restrict requests to these apps. Each app still needs approval on the Mac.")
    parser.add_argument("--allow-app-requests", action="store_true",
                        help="Ask on the Mac when a task needs access to a new app.")
    parser.add_argument("--helper", type=Path, default=HELPER)
    parser.add_argument("--cursor-socket", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--lifetime-socket", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if sys.platform != "darwin":
        parser.error("The computer helper requires macOS.")
    if not (args.helper / "Contents/MacOS/cc-remote-computer").is_file():
        parser.error("Build the helper first with sh plugins/cc_remote_computer/build.sh.")
    if not (args.helper / "Contents/XPCServices/io.cc-remote.computer.approvals.xpc").is_dir():
        parser.error("Rebuild the helper with sh plugins/cc_remote_computer/build.sh to enable app approvals.")
    if any(re.fullmatch(APP_ID["pattern"], app) is None
           or len(app) > APP_ID["maxLength"] or app in {".", ".."} for app in args.allow_app):
        parser.error("Provide explicit macOS app bundle identifiers.")
    if not args.allow_app and not args.allow_app_requests:
        parser.error("Configure --allow-app or opt in to --allow-app-requests.")
    asyncio.run(serve(args.helper.resolve(), args.allow_app, args.cursor_socket, args.lifetime_socket))


if __name__ == "__main__":
    main()
