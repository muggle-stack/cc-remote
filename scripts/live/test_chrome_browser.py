"""Live, local Chrome extension + native host + MCP test using a disposable profile."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from threading import Thread

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from playwright.async_api import async_playwright
import pytest

from cc_remote.chrome_browser import EXTENSION, TOOL_NAMES, extension_id, install

FRONT = b'<title>Your current tab</title><input id="draft" value="Typing in my own tab">'
TASK = b"""<!doctype html><meta charset="utf-8"><title>Signed-in task page</title>
<link rel="stylesheet" href="/task.css"><script src="/task.js" defer></script>
<article><h1>Signed-in task page</h1>
<p>Only the test Chrome session can read this page.</p>
<label>Notes <input id=notes type=text></label>
<label>Password <input type=password value="fixture-password"></label>
<button id=count>Count 0</button>
<a id=link target=_blank href="/front">Open another window</a></article>"""
TASK_CSS = b"""
body{font:16px system-ui;background:#10121a;color:#ededf9;margin:0;padding:58px 28px;min-height:1500px}
article{max-width:680px;border:1px solid #36394f;background:#1c2031;padding:22px;border-radius:14px}
button,input{font:inherit;color:#edeaff;background:#303454;border:1px solid #6764a0;border-radius:6px;padding:8px}
"""
TASK_JS = b"document.getElementById('count').onclick = event => { event.target.textContent = 'Count 1'; };"
EMBEDDED = b"""<title>Embedded form</title><link rel="stylesheet" href="/task.css">
<label>Embedded notes <input id="embedded-notes"></label>"""
LONG_FORM = (
    "<title>Long form</title><button disabled>Disabled</button><button hidden>Hidden</button>"
    + "".join(f"<p><button>Control {index}</button></p>" for index in range(1, 122))
    + '<label>Late notes <input id="late-notes"></label>'
).encode()
THREAD_A = "00000000-0000-4000-8000-000000000001"
THREAD_B = "00000000-0000-4000-8000-000000000002"


class Fixture(BaseHTTPRequestHandler):
    def do_GET(self):
        mime = "text/html"
        if self.path == "/front":
            body = FRONT
        elif self.path == "/task" and "fixture=logged_in" in self.headers.get("Cookie", ""):
            body = TASK
        elif self.path == "/task.css":
            body, mime = TASK_CSS, "text/css"
        elif self.path == "/task.js":
            body, mime = TASK_JS, "text/javascript"
        elif self.path == "/framed":
            body = (
                '<title>Framed task</title><button>Outer control</button>'
                '<iframe name="same-origin" src="/embedded"></iframe>'
                f'<iframe name="cross-origin" src="http://localhost:{self.server.server_port}/embedded"></iframe>'
                "<iframe name='inline' srcdoc='<link rel=stylesheet href=/task.css>"
                "<input id=embedded-notes>'></iframe>"
            ).encode()
        elif self.path == "/embedded":
            body = EMBEDDED
        elif self.path == "/long-form":
            body = LONG_FORM
        else:
            self.send_error(403)
            return
        self.send_response(200)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; script-src 'self'; style-src 'self'; frame-src 'self' http://localhost:*")
        if self.path == "/front":
            self.send_header("Set-Cookie", "fixture=logged_in; Path=/; HttpOnly; SameSite=Lax")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


@contextmanager
def fixture():
    with ThreadingHTTPServer(("127.0.0.1", 0), Fixture) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()


async def ready(worker):
    for _ in range(80):
        if await worker.evaluate("connection === 'connected'"):
            return
        await asyncio.sleep(0.1)
    raise AssertionError("Chrome Native Messaging host did not connect")


async def call_browser(client, name, args=None, thread=THREAD_A):
    meta = {"threadId": thread} if thread else None
    return await client.call_tool("browser_" + name, args, meta=meta)


async def browser_result(client, name, args=None, thread=THREAD_A):
    result = await call_browser(client, name, args, thread)
    assert not result.isError, result.content
    return json.loads(result.content[0].text)


async def check_tasks(client, context, worker, front, base):
    call = partial(call_browser, client)
    ok = partial(browser_result, client)

    async def focused():
        return await worker.evaluate("""async () => ({
          tabs: (await chrome.tabs.query({active:true})).map(tab => tab.url),
          windows: (await chrome.windows.getAll({windowTypes:['normal']})).length
        })""")

    initial = await focused()
    assert initial["tabs"] == [base + "/front"]
    assert (await call("open", {"url": base + "/task"}, thread=None)).isError
    assert (await call("open", {"url": "https://example.invalid/"})).isError

    async with context.expect_page() as new_page:
        assert (await ok("open", {"url": base + "/task"}))["status"] == "opened"
    task = await new_page.value
    await task.wait_for_load_state("load")
    await task.wait_for_selector("#count")
    await task.locator("#notes").dispatch_event("pointerdown")
    assert (await call("read", thread=THREAD_B)).isError
    conflict = await client.call_tool("browser_read", meta={
        "threadId": THREAD_A, "x-codex-turn-metadata": {"thread_id": THREAD_B},
    })
    assert conflict.isError
    native_meta_read = await client.call_tool("browser_read", meta={
        "x-codex-turn-metadata": json.dumps({"thread_id": THREAD_A}),
    })
    assert not native_meta_read.isError, native_meta_read.content
    view = await ok("read")
    assert "Only the test Chrome session can read this page." in view["text"]
    assert "fixture-password" not in json.dumps(view)
    refs = {entry["name"]: entry["ref"] for entry in view["elements"]}
    assert (await call("click", {"ref": refs["Open another window"]})).isError
    await ok("fill", {"ref": refs["Notes"], "text": "Background input"})
    await ok("click", {"ref": refs["Count 0"]})
    assert await task.locator("#count").inner_text() == "Count 1"
    assert await task.locator("#notes").input_value() == "Background input"
    assert await task.locator("[data-cc-remote-browser]").count() == 1
    assert await front.locator("[data-cc-remote-browser]").count() == 0
    assert await focused() == initial
    assert await front.evaluate("document.activeElement.id") == "draft"
    assert await front.locator("#draft").input_value() == "Typing in my own tab"

    screenshot = os.environ.get("CC_REMOTE_CHROME_TEST_SCREENSHOT")
    if screenshot:
        await task.screenshot(path=screenshot)

    assert (await ok("scroll", {"pixels": 360}))["offset"] > 0
    assert (await call("click", {"ref": refs["Count 0"]})).isError
    await task.bring_to_front()
    await ok("read")  # Viewing the tab alone leaves it available to the agent.
    await task.locator("#notes").click()
    assert await task.locator("[data-cc-remote-browser]").count() == 0
    assert (await call("read")).isError

    async with context.expect_page() as new_page:
        await ok("open", {"url": base + "/task"})
    second = await new_page.value
    await second.wait_for_selector("#count")
    await ok("read")
    assert (await call("navigate", {"url": "https://example.invalid/"})).isError
    assert (await ok("navigate", {"url": base + "/front"}))["status"] == "navigating"
    await second.wait_for_url(base + "/front")
    await second.wait_for_load_state("load")
    assert (await ok("read"))["url"] == base + "/front"
    assert (await ok("release"))["status"] == "released"
    assert not second.is_closed()
    assert await second.locator("[data-cc-remote-browser]").count() == 0

    for navigate_first in (False, True):
        async with context.expect_page() as new_page:
            await ok("open", {"url": base + "/task"})
        early = await new_page.value
        await early.wait_for_selector("#count")
        field = "#notes"
        if navigate_first:
            await ok("read")
            await ok("navigate", {"url": base + "/front"})
            await early.wait_for_url(base + "/front")
            field = "#draft"
        # Take over before the first MCP read in this document.
        await early.bring_to_front()
        await early.locator(field).click()
        await early.locator(field).press("End")
        await early.keyboard.type(" edited")
        edited = await early.locator(field).input_value()
        assert " edited" in edited
        if navigate_first:
            assert (await call("navigate", {"url": base + "/task"})).isError
        assert (await call("read")).isError
        assert (await call("scroll", {"pixels": 360})).isError
        assert await early.locator(field).input_value() == edited
        assert await early.locator("[data-cc-remote-browser]").count() == 0


async def check_iframe_takeover(client, context, worker, _front, base):
    origin = base.replace("127.0.0.1", "localhost")
    cases = [("same-origin", False), ("cross-origin", False), ("cross-origin", True), ("inline", True)]
    for name, scroll in cases:
        if scroll and name == "cross-origin":
            await worker.evaluate("origins => chrome.storage.local.set({allowedOrigins:origins})", [base, origin])
        async with context.expect_page() as new_page:
            await browser_result(client, "open", {"url": base + "/framed"})
        task = await new_page.value
        await task.wait_for_url(base + "/framed", wait_until="load")
        field = task.frame_locator(f'iframe[name="{name}"]').locator("#embedded-notes")
        await field.wait_for(state="visible")
        await task.bring_to_front()
        if scroll:
            view = await browser_result(client, "read")
            assert [entry["name"] for entry in view["elements"]] == ["Outer control"]
            assert "Embedded notes" not in view["text"]
            box = await field.bounding_box()
            assert box is not None
            await task.mouse.move(box["x"] + 4, box["y"] + 4)
            await task.mouse.wheel(0, 250)
            frame = task.frame(name=name)
            assert frame is not None
            await frame.wait_for_function("() => window.scrollY > 0", timeout=5000)
        else:
            # The user can take over through the frame before the first read.
            await field.click()
            await task.keyboard.type("Manual input")
            assert await field.input_value() == "Manual input"
        assert (await call_browser(client, "read")).isError, (name, scroll)
        assert await task.locator("[data-cc-remote-browser]").count() == 0
        await task.close()


async def check_long_form(client, context, _worker, _front, base):
    async with context.expect_page() as new_page:
        await browser_result(client, "open", {"url": base + "/long-form"})
    task = await new_page.value
    await task.wait_for_url(base + "/long-form", wait_until="load")
    first = await browser_result(client, "read")
    assert [entry["name"] for entry in first["elements"]] == [f"Control {i}" for i in range(1, 121)]
    assert (await browser_result(client, "scroll", {"pixels": 1600}))["offset"] > 0
    assert first.get("next_offset") == 120, "The controls after the first page must be reachable"
    later = await browser_result(client, "read", {"offset": first["next_offset"]})
    assert [entry["name"] for entry in later["elements"]] == ["Control 121", "Late notes"]
    assert later["next_offset"] is None
    assert (await call_browser(client, "click", {"ref": first["elements"][0]["ref"]})).isError
    await browser_result(client, "fill", {"ref": later["elements"][-1]["ref"], "text": "Found on the second page"})
    assert await task.locator("#late-notes").input_value() == "Found on the second page"
    assert (await call_browser(client, "read", {"offset": -1})).isError


async def acceptance(temp, base, scenario):
    ext = temp / "extension"
    shutil.copytree(EXTENSION, ext)
    manifest = ext / "manifest.json"
    data = json.loads(manifest.read_text())
    data["host_permissions"] = ["http://127.0.0.1/*", "http://localhost/*"]
    manifest.write_text(json.dumps(data))
    state = temp / "bridge"
    profile = temp / "profile"
    install(state, profile)
    params = StdioServerParameters(command=str(state / "mcp"), args=["--codex"])
    async with async_playwright() as playwright:
        context = await playwright.chromium.launch_persistent_context(
            user_data_dir=profile, channel="chromium", headless=True, viewport={"width": 1040, "height": 640},
            ignore_default_args=["--disable-popup-blocking"],
            args=[f"--disable-extensions-except={ext}", f"--load-extension={ext}"],
        )
        try:
            front = context.pages[0]
            await front.goto(base + "/front")
            await front.locator("#draft").focus()
            worker = next((w for w in context.service_workers if extension_id() in w.url), None)
            if worker is None:
                worker = await context.wait_for_event("serviceworker")
            assert worker.url == "chrome-extension://" + extension_id() + "/worker.js"
            # The disposable profile stands in for a user who already approved the fixture site.
            await worker.evaluate("origin => chrome.storage.local.set({allowedOrigins:[origin]})", base)
            await worker.evaluate("connect()")
            await ready(worker)

            async with stdio_client(params) as (reader, writer), ClientSession(reader, writer) as client:
                await client.initialize()
                assert {tool.name for tool in (await client.list_tools()).tools} == TOOL_NAMES
                await scenario(client, context, worker, front, base)
        finally:
            await context.close()


@pytest.mark.parametrize("scenario", [check_tasks, check_iframe_takeover, check_long_form], ids=lambda case: case.__name__)
def test_background_chrome_extension(scenario):
    with TemporaryDirectory(prefix="ccr-browser-test-", dir="/tmp") as path, fixture() as base:
        asyncio.run(acceptance(Path(path), base, scenario))
