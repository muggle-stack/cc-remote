"""Regression tests for Viewer work surviving a disconnect and starving DNS."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import fcntl
import json
import os
import threading

import pytest

from cc_remote.viewer_home import HomePages
from cc_remote.wrapper import viewer_probe, viewer_transport
from cc_remote.wrapper.viewer_transport import ViewerTransport


class ViewerSocket:
    def __init__(self):
        self.commands = asyncio.Queue()
        self.replies = asyncio.Queue()

    def __aiter__(self):
        return self

    async def __anext__(self):
        message = await self.commands.get()
        if message is None:
            raise StopAsyncIteration
        return json.dumps(message)

    async def send(self, data):
        message = json.loads(data)
        if message["type"] == "metadata":
            self.replies.put_nowait(message)

    def locate(self, index, path):
        self.commands.put_nowait({
            "type": "metadata", "action": "locate", "request_id": f"{index:032x}",
            "payload": {"paths": [str(path)]},
        })


@pytest.fixture
def blocked_publication(tmp_path, monkeypatch):
    home = tmp_path / "home"
    folder = home / "Documents"
    folder.mkdir(parents=True)
    path = folder / "sensitive-name.html"
    path.write_text("<p>viewer</p>")
    pages = HomePages(tmp_path / "auto.json", home=home)
    viewer = ViewerTransport("ws://localhost/ws", "unused", "device",
                             tmp_path / "manual.json", home_pages=pages)
    # Hold the actual registry lock. The worker signals immediately before
    # entering the blocking syscall, independent of Python startup speed.
    markers = tmp_path / "markers"
    markers.mkdir()
    prefix = f"""
import sys, os
def signal_lock(event, args):
    if event == 'fcntl.flock':
        open(os.path.join({str(markers)!r}, str(os.getpid())), 'wb').close()
sys.addaudithook(signal_lock)
"""
    monkeypatch.setattr(viewer_probe, "_WORKER", prefix + viewer_probe._WORKER)
    lock = os.open(str(pages.path) + ".lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield viewer, path, markers, lock
    finally:
        os.close(lock)


def assert_reaped(markers, count):
    assert not viewer_probe._running
    children = list(markers.iterdir())
    assert len(children) == count
    for child in children:
        with pytest.raises(ProcessLookupError):
            os.kill(int(child.name), 0)
        child.unlink()


@pytest.mark.asyncio
async def test_repeated_viewer_disconnect_reaps_workers_and_leaves_dns_available(blocked_publication):
    viewer, path, markers, _ = blocked_publication
    loop = asyncio.get_running_loop()
    loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
    limit = viewer_probe.MAX_PROBES
    for _ in range(4):
        ws = ViewerSocket()
        connection = asyncio.create_task(viewer.serve(ws, {}))
        try:
            for index in range(limit):
                ws.locate(index, path)
            async with asyncio.timeout(5):
                while len(list(markers.iterdir())) < limit:
                    await asyncio.sleep(0.01)
            # Other callers, including the live write observer, share this cap.
            with pytest.raises(viewer_probe.ProbeBusy):
                await viewer_probe.probe_pages(viewer.registry, viewer.home_pages, "locate", [str(path)])
            assert await asyncio.wait_for(loop.getaddrinfo("localhost", 443), 1)
        finally:
            ws.commands.put_nowait(None)
            await asyncio.wait_for(connection, 2)
        assert_reaped(markers, limit)
        assert ws.replies.empty()
        assert not viewer.home_pages.path.exists()


@pytest.mark.asyncio
async def test_timeout_fails_closed_then_same_connection_can_retry(
    blocked_publication, monkeypatch,
):
    viewer, path, markers, lock = blocked_publication
    monkeypatch.setattr(viewer_probe, "PROBE_TIMEOUT", 2.0)
    logged = []
    monkeypatch.setattr(viewer_probe.log, "warning", lambda *a, **kw: logged.append((a, kw)))
    ws = ViewerSocket()
    connection = asyncio.create_task(viewer.serve(ws, {}))
    try:
        ws.locate(1, path)
        reply = await asyncio.wait_for(ws.replies.get(), 5)
        assert reply["error"] == "page_request_failed" and "result" not in reply
        assert_reaped(markers, 1)
        assert not viewer.home_pages.path.exists()
        assert logged[0][1]["reason"] == "TimeoutError"
        assert logged[0][1]["operation"] == "locate" and logged[0][1]["elapsed_ms"] > 0
        assert path.name not in str(logged) and str(path.parent) not in str(logged)
        fcntl.flock(lock, fcntl.LOCK_UN)
        ws.locate(2, path)
        page, = (await asyncio.wait_for(ws.replies.get(), 5))["result"]
        assert page["reference"] == str(path)
        assert page["site_id"].startswith("auto-")
    finally:
        ws.commands.put_nowait(None)
        await asyncio.wait_for(connection, 2)


@pytest.mark.asyncio
async def test_disconnect_during_verify_stops_openat(tmp_path, monkeypatch):
    # Force the home-relative openat to block in the kernel on a FIFO, without
    # involving a real user's protected directories or prompting for access.
    folder = tmp_path / "Documents"
    folder.mkdir()
    (folder / "page.html").write_text("ok")
    pages = HomePages(tmp_path / "pages.json", home=tmp_path)
    viewer = ViewerTransport("ws://localhost/ws", "unused", "device",
                             tmp_path / "manual.json", home_pages=pages)
    page, = pages.locate(viewer.registry, ["~/Documents/page.html"])
    entries = [{"site_id": page["site_id"], "entry": page["entry"]}]
    markers = tmp_path / "markers"
    markers.mkdir()
    os.mkfifo(tmp_path / "hold")
    prefix = f"""
import os
original_open = os.open
def blocked_open(name, flags, *args, **kwargs):
    if name == 'Documents' and 'dir_fd' in kwargs:
        open(os.path.join({str(markers)!r}, str(os.getpid())), 'wb').close()
        return original_open('hold', os.O_RDONLY, dir_fd=kwargs['dir_fd'])
    return original_open(name, flags, *args, **kwargs)
os.open = blocked_open
"""
    ws = ViewerSocket()
    with monkeypatch.context() as patch:
        patch.setattr(viewer_probe, "_WORKER", prefix + viewer_probe._WORKER)
        connection = asyncio.create_task(viewer.serve(ws, {}))
        try:
            ws.commands.put_nowait({"type": "metadata", "action": "verify",
                                    "request_id": "a" * 32, "payload": {"entries": entries}})
            async with asyncio.timeout(5):
                while not any(markers.iterdir()):
                    await asyncio.sleep(0.01)
        finally:
            ws.commands.put_nowait(None)
            await asyncio.wait_for(connection, 2)
    assert_reaped(markers, 1)
    assert ws.replies.empty()
    verified, = await viewer_probe.probe_pages(viewer.registry, pages, "verify", entries)
    assert verified["content_revision"] == page["content_revision"]


@pytest.mark.asyncio
async def test_cancel_during_spawn_keeps_slot_until_reaped(blocked_publication, monkeypatch):
    viewer, path, _, _ = blocked_publication
    entered = asyncio.Event()
    allow_return = asyncio.Event()
    spawn = asyncio.create_subprocess_exec
    children = []

    async def delayed_spawn(*args, **kwargs):
        proc = await spawn(*args, **kwargs)
        children.append(proc)
        entered.set()
        await allow_return.wait()
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", delayed_spawn)
    monkeypatch.setattr(viewer_probe, "MAX_PROBES", 1)
    task = asyncio.create_task(viewer_probe.probe_pages(
        viewer.registry, viewer.home_pages, "locate", [str(path)]))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 2)
        with pytest.raises(viewer_probe.ProbeBusy):
            await viewer_probe.probe_pages(viewer.registry, viewer.home_pages, "locate", [str(path)])
    finally:
        allow_return.set()
        await asyncio.wait_for(asyncio.gather(*viewer_probe._running, return_exceptions=True), 3)
    assert len(children) == 1 and children[0].returncode is not None
    assert not viewer_probe._running


@pytest.mark.asyncio
async def test_viewer_stream_io_cannot_starve_dns():
    loop = asyncio.get_running_loop()
    loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
    started = asyncio.Event()
    release = threading.Event()

    def blocked_read():
        loop.call_soon_threadsafe(started.set)
        release.wait(5)

    read = asyncio.create_task(viewer_transport._file_io(blocked_read))
    try:
        await asyncio.wait_for(started.wait(), 2)
        assert await asyncio.wait_for(loop.getaddrinfo("localhost", 443), 1)
        assert not read.done()
    finally:
        release.set()
        await read
