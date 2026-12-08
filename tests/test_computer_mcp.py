import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from plugins.cc_remote_computer.server import Bridge, CursorLifecycle, launch_helper, mcp_server


@pytest.mark.asyncio
async def test_a_cancelled_action_cannot_leave_its_reply_for_the_next_call():
    awaiting_reply = asyncio.Event()

    class Helper:
        def __init__(self):
            self.writes = 0
            self.closed = False

        def write(self, _):
            self.writes += 1

        async def drain(self):
            pass

        async def readline(self):
            awaiting_reply.set()
            await asyncio.Future()

        def is_closing(self):
            return self.closed

        def close(self):
            self.closed = True

    helper = Helper()
    bridge = Bridge(helper, helper)
    call = asyncio.create_task(bridge.call("press_return", {}))
    await asyncio.wait_for(awaiting_reply.wait(), timeout=1)

    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    assert helper.closed

    with pytest.raises(RuntimeError, match="inspect the window"):
        await bridge.call("inspect", {})
    assert helper.writes == 1


@pytest.mark.asyncio
async def test_cursor_lifecycle_sends_end_to_an_idle_helper():
    requests = []
    ended = asyncio.Event()
    leases = set()
    run = "1" * 32

    class Helper:
        def is_closing(self):
            return False

        def write(self, payload):
            requests.append(json.loads(payload))
            if requests[-1]["action"] == "cursor_end":
                ended.set()

        async def drain(self):
            pass

        async def readline(self):
            return b'{"result": {}}\n'

    async def subscribe(reader, writer):
        try:
            leases.add(writer)
            writer.write(run.encode() + b"\n")
            await writer.drain()
            await reader.read(1)
        finally:
            leases.discard(writer)
            writer.close()

    with TemporaryDirectory(dir="/tmp", prefix="ccr-cursor-test-") as directory:
        path = Path(directory) / "cursor.sock"
        async with await asyncio.start_unix_server(subscribe, path):
            helper = Helper()
            bridge = Bridge(helper, helper)
            bridge.cursor = CursorLifecycle(bridge, path)
            try:
                await bridge.call("inspect", {"window_id": 1})
                await bridge.call("click", {"control_id": 2})
                assert requests == [
                    {"action": "inspect", "cursor_run": run, "window_id": 1},
                    {"action": "click", "cursor_run": run, "control_id": 2},
                ]
                assert len(bridge.cursor.watches) == 1
                for lease in tuple(leases):
                    lease.close()
                await asyncio.wait_for(ended.wait(), timeout=1)
                assert requests[-1] == {"action": "cursor_end", "cursor_run": run}

                run = "2" * 32
                await bridge.call("inspect", {"window_id": 3})
                assert requests[-1] == {"action": "inspect", "cursor_run": run, "window_id": 3}
            finally:
                await bridge.cursor.close()


@pytest.mark.asyncio
async def test_window_actions_require_an_observation_and_validate_coordinates():
    calls = []

    class Helper:
        async def call(self, action, arguments):
            calls.append((action, arguments))
            return {"status": "dispatched"}

    server = mcp_server(Helper())
    async with create_connected_server_and_client_session(server) as session:
        tools = {tool.name: tool.inputSchema for tool in (await session.list_tools()).tools}
        for name in ("click", "set_text", "press_return", "perform_action", "select_text",
                     "click_at", "scroll", "drag", "press_key", "type_text", "paste"):
            assert "snapshot_id" in tools[f"computer_{name}"]["required"]

        for name, arguments in [
            ("open_app", {"app_id": "*"}),
            ("open_app", {"app_id": "com.apple.TextEdit", "allow": True}),
            ("get_app_state", {"app": ""}),
            ("click", {"snapshot_id": "window"}),
            ("click", {"snapshot_id": "window", "control_id": 0, "point": {"x": 0.5, "y": 0.5}}),
            ("click", {"snapshot_id": "window", "point": {"x": 0.5, "y": 1.0}}),
            ("click_at", {"point": {"x": 8, "y": 10}}),
            ("click_at", {"snapshot_id": "window", "point": {"x": -1, "y": 10}}),
            ("press_key", {"snapshot_id": "window", "key": "Tab", "app_id": "com.apple.TextEdit"}),
        ]:
            result = await session.call_tool(f"computer_{name}", arguments)
            assert result.isError
        assert calls == []

        arguments = {"snapshot_id": "window", "point": {"x": 8, "y": 10},
                     "to": {"x": 14, "y": 34}}
        result = await session.call_tool("computer_drag", arguments)
        assert not result.isError
        assert json.loads(result.content[0].text) == {"status": "dispatched"}
        assert calls == [("drag", arguments)]

        paste = {"snapshot_id": "window", "text": "你好\nSecond line"}
        for arguments in (paste, {**paste, "control_id": 0}):
            result = await session.call_tool("computer_paste", arguments)
            assert not result.isError
            assert calls[-1] == ("paste", arguments)

        invalid = await session.call_tool("computer_paste", {**paste, "control_id": -1})
        assert invalid.isError
        assert len(calls) == 3


@pytest.mark.asyncio
async def test_app_workflow_returns_next_snapshot_and_separates_screenshots_from_json():
    calls = []

    class Helper:
        async def call(self, action, arguments):
            calls.append((action, arguments))
            if action == "get_app_state":
                return {"status": "ready", "snapshot_id": "start", "window_id": 1}
            if action == "click":
                return {"status": "dispatched", "state": {"snapshot_id": "clicked", "focused_control_id": 0}}
            if action == "type_text":
                return {"status": "dispatched", "state": {"snapshot_id": "typed", "jpeg_base64": "AQ=="}}
            return {"status": "dispatched", "observation_error": "Window closed after dispatch"}

    async with create_connected_server_and_client_session(mcp_server(Helper())) as session:
        responses = [
            ("get_app_state", {"app": "Test editor", "query": "Compose"},
             {"status": "ready", "snapshot_id": "start", "window_id": 1}),
            ("click", {"snapshot_id": "start", "point": {"x": 0.25, "y": 0.75}},
             {"status": "dispatched", "state": {"snapshot_id": "clicked", "focused_control_id": 0}}),
            ("type_text", {"snapshot_id": "clicked", "control_id": 0, "text": "你好", "screenshot": True},
             {"status": "dispatched", "state": {"snapshot_id": "typed"}}),
            ("press_key", {"snapshot_id": "typed", "key": "Return"},
             {"status": "dispatched", "observation_error": "Window closed after dispatch"}),
        ]
        for action, arguments, expected in responses:
            result = await session.call_tool(f"computer_{action}", arguments)
            assert not result.isError
            assert json.loads(result.content[0].text) == expected
            if action == "type_text":
                assert result.content[1].type == "image"
                assert result.content[1].data == "AQ=="
        assert calls == [(action, arguments) for action, arguments, _ in responses]


@pytest.mark.asyncio
async def test_click_wait_validates_conditions_and_forwards_one_click():
    calls = []

    class Helper:
        async def call(self, action, arguments):
            calls.append((action, arguments))
            return {"status": "dispatched", "wait_for": {"status": "matched"},
                    "state": {"status": "ready", "snapshot_id": "after"}}

    click = {"snapshot_id": "before", "control_id": 1}
    control = {"text": "Current task", "role": "AXTextArea", "scope": "focused"}
    async with create_connected_server_and_client_session(mcp_server(Helper())) as session:
        for wait_for in (
            {}, {"window_changed": False}, {"window_changed": True, "control": control},
            {"control": {**control, "text": " "}}, {"control": {**control, "scope": "sidebar"}},
            {"window_changed": True, "timeout_ms": 49}, {"control": control, "timeout_ms": 2001},
        ):
            rejected = await session.call_tool("computer_click", {**click, "wait_for": wait_for})
            assert rejected.isError
        assert not calls

        for wait_for in ({"control": control, "timeout_ms": 800}, {"window_changed": True}):
            arguments = {**click, "wait_for": wait_for}
            result = await session.call_tool("computer_click", arguments)
            assert not result.isError
            assert json.loads(result.content[0].text)["wait_for"] == {"status": "matched"}
            assert calls[-1] == ("click", arguments)
        assert len(calls) == 2


@pytest.mark.asyncio
async def test_existing_app_state_helper_without_click_wait_keeps_original_click_schema():
    calls = []

    class Helper:
        async def call(self, action, arguments):
            calls.append((action, arguments))
            return {"status": "dispatched"}

    async with create_connected_server_and_client_session(mcp_server(Helper(), click_wait=False)) as session:
        tools = {tool.name: tool.inputSchema for tool in (await session.list_tools()).tools}
        assert "computer_get_app_state" in tools
        assert "wait_for" not in tools["computer_click"]["properties"]
        click = {"snapshot_id": "before", "point": {"x": 0.5, "y": 0.3}}
        assert (await session.call_tool("computer_click", {**click, "wait_for": {"window_changed": True}})).isError
        assert not (await session.call_tool("computer_click", click)).isError
        assert calls == [("click", click)]


@pytest.mark.asyncio
async def test_older_helper_keeps_pixel_coordinates_and_the_legacy_catalog():
    calls = []

    class Helper:
        async def call(self, action, arguments):
            calls.append((action, arguments))
            return {"status": "dispatched"}

    async with create_connected_server_and_client_session(mcp_server(Helper(), workflow=False)) as session:
        names = {item.name for item in (await session.list_tools()).tools}
        assert "computer_get_app_state" not in names
        assert "computer_actions" not in names
        assert "computer_inspect" in names

        args = {"snapshot_id": "observed", "point": {"x": 0.25, "y": 0.5}}
        assert (await session.call_tool("computer_click", args)).isError
        assert (await session.call_tool("computer_click", {"snapshot_id": "observed", "control_id": 0,
                                                           "wait_for": {"window_changed": True}})).isError
        assert (await session.call_tool("computer_click_at", {**args, "coordinate_space": "normalized"})).isError
        assert (await session.call_tool("computer_get_app_state", {"app": "Editor"})).isError
        batch = {"snapshot_id": "observed", "actions": [{"action": "press_key", "key": "Tab"}]}
        assert (await session.call_tool("computer_actions", batch)).isError
        assert calls == []

        assert not (await session.call_tool("computer_click_at", args)).isError
        assert calls == [("click_at", args)]


@pytest.mark.asyncio
async def test_keyboard_sequence_validates_the_entire_batch_and_preserves_a_partial_receipt():
    calls = []
    stopped = {
        "status": "stopped", "actions": ["dispatched"], "failed_action_index": 1,
        "error": "The focused control changed. Inspect the window again.",
    }

    class Helper:
        async def call(self, action, arguments):
            calls.append((action, arguments))
            return stopped

    async with create_connected_server_and_client_session(mcp_server(Helper())) as session:
        select_all = {"action": "press_key", "key": "Command+a"}
        paste = {"action": "paste", "text": "你好\nSecond line"}
        for actions in (
            [],
            [select_all] * 7,
            [select_all, {"action": "paste"}],
            [select_all, {**paste, "snapshot_id": "another-window"}],
            [select_all, {**paste, "control_id": 0}],
            [select_all, {"action": "click_at", "point": {"x": 4, "y": 4}}],
        ):
            result = await session.call_tool("computer_actions", {"snapshot_id": "window", "actions": actions})
            assert result.isError
        assert calls == []

        arguments = {"snapshot_id": "window", "actions": [select_all, paste]}
        result = await session.call_tool("computer_actions", arguments)
        assert not result.isError
        assert json.loads(result.content[0].text) == stopped
        assert calls == [("actions", arguments)]


@pytest.mark.asyncio
async def test_form_workflow_scopes_observations_and_keeps_replacement_receipts():
    calls = []
    table = {"row_text": ["Wednesday", "Robotics"], "column": "Hours"}
    ready = {
        "status": "ready", "snapshot_id": "scoped-window",
        "controls": [{"control_id": 0, "editable": True, "value": "0.0",
                      "table": {"table_index": 0, "row_index": 1, "column_index": 2,
                                "column": "Hours", "row_text": ["Wednesday", "Robotics"]}}],
    }
    stopped = {
        "status": "stopped", "steps": ["select_all", "paste"], "value_observed": False,
        "failure": {"reason": "focus_changed", "dispatch_status": "not_dispatched",
                    "previous_focus": {"role": "AXTextField"},
                    "current_focus": {"role": "AXButton", "label": "Apply"}},
        "state": {**ready, "snapshot_id": "new-window"},
    }

    class Helper:
        async def call(self, action, arguments):
            calls.append((action, arguments))
            return stopped if action == "replace_text" else ready

    observe = {"app": "Editor", "query": "AXTextField", "table": table, "screenshot": False}
    wait = {"control": {"scope": "window", "text": "Robotics total: 3"}, "timeout_ms": 800}
    replace = {"snapshot_id": "scoped-window", "control_id": 0, "expected_text": "0.0", "text": "3",
               "blur": True, "table": table, "wait_for": wait}
    batch = {"snapshot_id": "new-window", "actions": [{"action": "press_key", "key": "Tab"}],
             "query": "AXStaticText", "table": table, "wait_for": wait, "screenshot": False}

    async with create_connected_server_and_client_session(mcp_server(Helper(), form_workflow=True)) as session:
        for unsupported in ({}, {"row_text": []}, {"row_text": [" "]}, {"table_index": -1}):
            result = await session.call_tool("computer_get_app_state", {**observe, "table": unsupported})
            assert result.isError
        assert calls == []

        for name, args, expected in (("get_app_state", observe, ready), ("replace_text", replace, stopped),
                                     ("actions", batch, ready)):
            result = await session.call_tool("computer_" + name, args)
            assert not result.isError
            assert json.loads(result.content[0].text) == expected
        assert calls == [("get_app_state", observe), ("replace_text", replace), ("actions", batch)]

    calls.clear()
    async with create_connected_server_and_client_session(mcp_server(Helper())) as session:
        assert (await session.call_tool("computer_get_app_state", observe)).isError
        assert (await session.call_tool("computer_replace_text", replace)).isError
        assert (await session.call_tool("computer_actions", batch)).isError
        assert calls == []


@pytest.mark.asyncio
async def test_configured_apps_are_forwarded_only_as_request_filters(monkeypatch, tmp_path):
    launches = []
    client = None

    class Launcher:
        async def wait(self):
            return 0

    async def launch(*argv):
        nonlocal client
        launches.append(argv)
        socket_path = argv[argv.index("--connect") + 1]
        _, client = await asyncio.open_unix_connection(socket_path)
        return Launcher()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    try:
        async with launch_helper(tmp_path, ["com.apple.calculator", "com.apple.TextEdit"]):
            assert len(launches) == 1
            argv = launches[0]
            trailing_arguments = argv[argv.index("--connect") + 2:]
            assert trailing_arguments == (
                "--restrict-app", "com.apple.calculator", "--restrict-app", "com.apple.TextEdit",
            )
    finally:
        if client is not None:
            client.close()
            await client.wait_closed()
