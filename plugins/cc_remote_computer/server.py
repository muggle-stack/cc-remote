"""Opt-in stdio MCP for macOS desktop applications."""

import argparse
import asyncio
import json
import re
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
APP_ID = {"type": "string", "minLength": 1, "maxLength": 255, "pattern": "^[A-Za-z0-9._-]+$"}
POINT = {
    "type": "object",
    "properties": {axis: {"type": "number", "minimum": 0} for axis in ("x", "y")},
    "required": ["x", "y"],
    "additionalProperties": False,
}
POINTER = {**SNAPSHOT, "point": POINT}


def tool(action, description, properties=None, required=()):
    return Tool(
        name=f"computer_{action}",
        description=description,
        inputSchema={
            "type": "object",
            "properties": properties or {},
            "required": list(required),
            "additionalProperties": False,
        },
    )


TOOLS = [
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
        "Perform the Accessibility press action on a control from the latest snapshot. "
        "Inspect again to check the result and before another action.",
        CONTROL,
        tuple(CONTROL),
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
        "Use this when Accessibility does not expose the target.",
        {**POINTER, "button": {"type": "string", "enum": ["left", "right", "middle"]},
         "click_count": {"type": "integer", "minimum": 1, "maximum": 3}},
        tuple(POINTER),
    ),
    tool(
        "scroll",
        "Scroll at a point in the latest window screenshot. Coordinates are screenshot pixels from its top left.",
        {**POINTER, "direction": {"type": "string", "enum": ["up", "down", "left", "right"]},
         "pixels": {"type": "integer", "minimum": 1, "maximum": 4000}},
        (*POINTER, "direction"),
    ),
    tool(
        "drag",
        "Drag between two points in the same window screenshot. Coordinates are screenshot pixels from its top left.",
        {**POINTER, "to": POINT},
        (*POINTER, "to"),
    ),
    tool(
        "press_key",
        "Send a key or shortcut, such as Tab, Left, or Command+a, to the observed app's focused window.",
        {**SNAPSHOT, "key": {"type": "string", "minLength": 1, "maxLength": 80}},
        (*SNAPSHOT, "key"),
    ),
    tool(
        "type_text",
        "Type into the focused control in the observed window. Use paste for multiline text.",
        {**SNAPSHOT, "text": {**EXPECTED, "minLength": 1}},
        (*SNAPSHOT, "text"),
    ),
    tool(
        "paste",
        "Replace the selection in a focused Accessibility text control with plain text. "
        "Pass Markdown source as text. This tool does not use the system clipboard.",
        {**SNAPSHOT, "text": {"type": "string", "minLength": 1, "maxLength": 65536}},
        (*SNAPSHOT, "text"),
    ),
]


class Bridge:
    def __init__(self, reader, writer):
        self.reader = reader
        self.writer = writer
        self.lock = asyncio.Lock()

    async def call(self, action, arguments):
        payload = json.dumps({**arguments, "action": action}).encode() + b"\n"
        async with self.lock:
            if self.writer.is_closing():
                raise RuntimeError("The macOS helper stopped. Restart it and inspect the window before acting.")
            try:
                async with asyncio.timeout(50 if action == "open_app" else 15):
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


def mcp_server(bridge):
    server = Server(
        "cc_remote_computer",
        instructions=(
            "Choose an app with list_apps and open_app, then use windows and inspect. "
            "Respect the permission decision made on the Mac. "
            "Inspect before each change. Dispatch is not evidence of completion. "
            "After submitting a message or other change, verify the result in a new observation."
        ),
    )

    @server.list_tools()
    async def list_tools():
        return TOOLS

    @server.call_tool()
    async def call_tool(name, arguments):
        result = await bridge.call(name.removeprefix("computer_"), arguments)
        jpeg = result.pop("jpeg_base64", None)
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


async def serve(helper, restricted_apps):
    async with launch_helper(helper, restricted_apps) as bridge:
        server = mcp_server(bridge)
        async with stdio_server() as (reader, writer):
            await server.run(reader, writer, server.create_initialization_options())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--allow-app", action="append", default=[], metavar="BUNDLE_ID",
                        help="Restrict requests to these apps. Each app still needs approval on the Mac.")
    parser.add_argument("--allow-app-requests", action="store_true",
                        help="Ask on the Mac when a task needs access to a new app.")
    parser.add_argument("--helper", type=Path, default=HELPER)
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
    asyncio.run(serve(args.helper.resolve(), args.allow_app))


if __name__ == "__main__":
    main()
