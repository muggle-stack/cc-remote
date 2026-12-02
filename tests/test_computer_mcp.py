import asyncio
import json

import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from plugins.cc_remote_computer.server import Bridge, mcp_server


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
