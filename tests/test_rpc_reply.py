"""Local RPC readers can finish a reply while its caller is still sending."""

import asyncio
import gc
import json
from types import SimpleNamespace

import pytest
from websockets.protocol import State

from cc_remote.antigravity_service import GeminiController
from cc_remote.claude_service.client import Connection
from cc_remote.claude_service.wire import write_frame
from cc_remote.task_rpc import NativeTasks
from cc_remote.wrapper.antigravity_client import AcpError
from cc_remote.wrapper.codex_handle import CodexAppServerError, CodexHandle


class _BlockedWrite:
    """Hold a stream drain or WebSocket send until the reader has finished."""

    state = State.OPEN

    def __init__(self):
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.eof = asyncio.Event()
        self.transport = SimpleNamespace(abort=self.eof.set)
        self.fail = False

    def write(self, data):
        self.data = data

    async def drain(self):
        self.started.set()
        await self.release.wait()
        if self.fail:
            raise BrokenPipeError("write failed")

    async def send(self, data):
        self.write(data)
        await self.drain()

    def __aiter__(self):
        return self

    async def __anext__(self):
        await self.eof.wait()
        raise StopAsyncIteration


async def _race(target, finish):
    writer = _BlockedWrite()
    reader = asyncio.StreamReader()
    if target == "claude":
        client = Connection("unused")
        client.reader, client.writer = reader, writer
        closed = client.task = asyncio.create_task(client._read())
        call = client.call("callbacks")
    elif target == "gemini":
        client = GeminiController("unused", None)
        client.writer = writer
        closed = client.reader_task = asyncio.create_task(client._read(reader, writer))
        call = client.request({"op": "check_media"})
    elif target == "tasks":
        client = NativeTasks(writer)
        closed = client.reader
        call = client.rpc("thread/read", {})
    else:
        client = CodexHandle(SimpleNamespace(tool_result_max=8000, cc_cwd="/tmp"))
        client.proc = SimpleNamespace(stdin=writer)
        call = client._request("thread/read")

    request = asyncio.create_task(call)
    await writer.started.wait()
    if target == "codex":
        await client._dispatch({"id": json.loads(writer.data)["id"], "error": {"message": "denied"}})
        pending = client._pending
    else:
        reader.feed_eof()
        writer.eof.set()
        await closed
        pending = client.pending

    if finish == "cancel":
        request.cancel()
        expected = asyncio.CancelledError
    elif finish == "write_failure":
        writer.fail = True
        expected = AcpError if target == "gemini" else BrokenPipeError
    else:
        expected = {"codex": CodexAppServerError, "gemini": AcpError}.get(target, ConnectionError)
    writer.release.set()
    with pytest.raises(expected) as error:
        await request
    if expected is AcpError:
        assert error.value.unknown
    assert not pending


@pytest.mark.parametrize("target", ["claude", "gemini", "tasks", "codex"])
@pytest.mark.parametrize("finish", ["cancel", "write_failure", "reply_failure"])
def test_early_rpc_error_preserves_caller_outcome_without_unhandled_future(target, finish):
    reports = []

    async def run():
        loop = asyncio.get_running_loop()
        loop.set_exception_handler(lambda _, context: reports.append(context["message"]))
        async with asyncio.timeout(5):
            await _race(target, finish)
        # Release the completed task and any traceback cycle while the loop is observable.
        await asyncio.sleep(0)
        gc.collect()

    asyncio.run(run())
    assert reports == []


@pytest.mark.asyncio
async def test_claude_disconnect_before_write_rejects_queued_request():
    client = Connection("unused")
    client.reader, client.writer = asyncio.StreamReader(), _BlockedWrite()
    client.writer.release.set()
    client.task = asyncio.create_task(client._read())
    async with client.lock:
        queued = asyncio.create_task(client.call("callbacks"))
        await asyncio.sleep(0)
        assert client.pending
        client.reader.feed_eof()
        await client.task
    with pytest.raises(ConnectionError, match="connection closed"):
        await queued
    assert not client.writer.started.is_set()
    assert not client.pending


@pytest.mark.asyncio
async def test_late_cancellation_does_not_remove_retried_claude_reply():
    client = Connection("unused")
    client.reader, client.writer = asyncio.StreamReader(), _BlockedWrite()
    client.task = asyncio.create_task(client._read())
    async with asyncio.timeout(5):
        first = asyncio.create_task(client.call("answer", request_id="same"))
        await client.writer.started.wait()
        client.writer.started.clear()
        old = client.pending["same"]
        retry = asyncio.create_task(client.call("answer", request_id="same"))
        await asyncio.sleep(0)
        assert client.pending["same"] is not old
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert old.cancelled()
        client.writer.release.set()
        await client.writer.started.wait()
        server = _BlockedWrite()
        server.release.set()
        await write_frame(server, {"id": "same", "result": "ok"})
        client.reader.feed_data(server.data)
        assert await retry == "ok"
        assert not client.pending
    client.reader.feed_eof()
    await client.task
