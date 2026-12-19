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

FRONT = b"""<title>Your current tab</title><input id="draft" value="Typing in my own tab">
<a href="/task">Return to task</a>"""
TASK = b"""<!doctype html><meta charset="utf-8"><title>Signed-in task page</title>
<link rel="stylesheet" href="/task.css"><script src="/task.js" defer></script>
<article><h1>Signed-in task page</h1>
<p>Only the test Chrome session can read this page.</p>
<label>Notes <input id=notes type=text></label>
<label>Work hours <input id=hours inputmode=decimal value="0.0"></label>
<output id=recorded-hours>0.0</output>
<label>Password <input type=password value="fixture-password"></label>
<button id=count>Count 0</button>
<a id=link target=_blank href="/front">Open another window</a>
<a id=outside target=_blank href="https://example.invalid/">Unapproved link</a>
<a id=cancelled href="/front">Cancel navigation</a>
<a id=same-document href="#bottom">Jump down</a>
<a id=same-tab href="/front">Open in this tab</a>
<button id=client-route>Open an in-page route</button></article><div id=bottom>Bottom</div>"""
TASK_CSS = b"""
body{font:16px system-ui;background:#10121a;color:#ededf9;margin:0;padding:58px 28px;min-height:1500px}
article{max-width:680px;border:1px solid #36394f;background:#1c2031;padding:22px;border-radius:14px}
button,input{font:inherit;color:#edeaff;background:#303454;border:1px solid #6764a0;border-radius:6px;padding:8px}
#bottom{margin-top:1200px}
"""
TASK_JS = b"""
document.getElementById('count').onclick = event => { event.target.textContent = 'Count 1'; };
const hours = document.getElementById('hours');
const recordedHours = document.getElementById('recorded-hours');
hours.addEventListener('change', event => {
  if (event.isTrusted) recordedHours.textContent = hours.value;
  else hours.value = recordedHours.textContent;
});
document.getElementById('cancelled').onclick = event => event.preventDefault();
document.getElementById('client-route').onclick = () => {
  setTimeout(() => history.pushState({}, '', '/task?panel=files'), 50);
};
"""
EMBEDDED = b"""<title>Embedded form</title><link rel="stylesheet" href="/task.css">
<label>Embedded notes <input id="embedded-notes"></label>"""
LONG_FORM = (
    "<!doctype html><meta charset=utf-8><title>Long form</title>"
    "<button disabled>Disabled</button><button hidden>Hidden</button>"
    + "".join(f'<p>第 {index} 段。{"中🙂 &quot;quoted&quot; " * 27}</p>' for index in range(65))
    + "".join(f"<p><button>Control {index}</button></p>" for index in range(1, 122))
    + '<button aria-label="' + "x" * 159 + '🙂oversize">Long label</button>'
    + '<label>Late notes <input id="late-notes"></label>'
).encode()
SCOPED_PAGE = (
    '<!doctype html><title>Project files</title><link rel=stylesheet href=/scoped.css>'
    '<script src=/scoped.js defer></script><nav><a href=/front>runtime-sidebar</a></nav>'
    '<main aria-labelledby=heading><h1 id=heading>Repository files</h1>'
    '<table aria-label="Different files"><tr><td><a href=/front>runtime-other-table</a></table>'
    '<div id=scrollbox><table aria-label="Source files"><tbody id=rows>'
    + "".join(f"<tr><td><a href=/front>runtime-{i:03}.ts</a>" for i in range(140))
    + '<tr><td><button>runtime-button</button><tr><td><a hidden href=/front>runtime-hidden</a>'
    '<tr><td><a href=/front>docs-runtime-match</a></tbody></table></div></main>'
).encode()
SCOPED_CSS = b"#scrollbox {height: 140px; overflow-y: auto} tr {height: 28px}"
SCOPED_JS = b"""
const container = document.getElementById('scrollbox');
container.addEventListener('scroll', () => {
  document.getElementById('rows').insertAdjacentHTML('beforeend', '<tr><td><a href="/front">runtime-lazy.ts</a>');
}, {once:true});
"""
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
        elif self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", f"http://localhost:{self.server.server_port}/embedded")
            self.end_headers()
            return
        elif self.path == "/long-form":
            body = LONG_FORM
        elif self.path == "/scoped":
            body = SCOPED_PAGE
        elif self.path == "/scoped.css":
            body, mime = SCOPED_CSS, "text/css"
        elif self.path == "/scoped.js":
            body, mime = SCOPED_JS, "text/javascript"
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
    session = await context.new_cdp_session(task)
    await session.send("Emulation.setFocusEmulationEnabled", {"enabled": False})
    assert not await task.evaluate("document.hasFocus()")
    overlay = task.locator("[data-cc-remote-browser]")
    assert await overlay.count() == 0
    tab_count = len(context.pages)
    assert (await ok("open", {"url": base + "/task"}))["status"] == "opened"
    assert len(context.pages) == tab_count
    await task.locator("#notes").dispatch_event("beforeinput")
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
    assert await overlay.count() == 0
    assert "Only the test Chrome session can read this page." in view["text"]
    assert "fixture-password" not in json.dumps(view)
    refs = {entry["name"]: entry["ref"] for entry in view["elements"]}
    assert (await call("click", {"ref": refs["Unapproved link"]})).isError
    assert task.url == base + "/task" and len(context.pages) == tab_count
    await ok("fill", {"ref": refs["Notes"], "text": "Background input"})
    assert await ok("fill", {"ref": refs["Work hours"], "text": "5.0"}) == {"status": "applied", "value": "5.0"}
    assert await task.locator("#hours").input_value() == "5.0"
    assert await task.locator("#recorded-hours").inner_text() == "5.0"
    await ok("click", {"ref": refs["Count 0"]})
    assert await task.locator("#count").inner_text() == "Count 1"
    assert await task.locator("#notes").input_value() == "Background input"
    await overlay.wait_for(state="visible", timeout=5000)
    screenshot = os.environ.get("CC_REMOTE_CHROME_TEST_SCREENSHOT")
    if screenshot:
        await task.screenshot(path=screenshot, animations="disabled")
    assert await front.locator("[data-cc-remote-browser]").count() == 0
    assert await focused() == initial
    assert await front.evaluate("document.activeElement.id") == "draft"
    assert await front.locator("#draft").input_value() == "Typing in my own tab"

    assert (await ok("scroll", {"pixels": 360}))["offset"] > 0
    assert (await call("click", {"ref": refs["Count 0"]})).isError
    view = await ok("read")
    link = next(entry["ref"] for entry in view["elements"] if entry["name"] == "Open another window")
    assert (await ok("click", {"ref": link}))["status"] == "navigating"
    await task.wait_for_url(base + "/front", wait_until="load")
    assert await overlay.count() == 0
    assert (await ok("back"))["status"] == "navigating"
    await task.wait_for_url(base + "/task", wait_until="load")
    assert (await ok("read"))["url"] == base + "/task"
    assert len(context.pages) == tab_count
    assert await focused() == initial

    await task.bring_to_front()
    view = await ok("read")
    assert view["url"] == base + "/task"
    count = next(entry["ref"] for entry in view["elements"] if entry["name"].startswith("Count "))
    heading = task.get_by_role("heading", name="Signed-in task page")
    await heading.click()
    await heading.hover()
    before_scroll = await task.evaluate("window.scrollY")
    await task.mouse.wheel(0, 350)
    await task.wait_for_function("previous => window.scrollY > previous", arg=before_scroll, timeout=5000)
    scrolled = await task.evaluate("scrollY")
    await ok("click", {"ref": count})
    assert await task.evaluate("scrollY") < scrolled
    await task.keyboard.press("Home")
    await task.wait_for_function("() => window.scrollY === 0", timeout=5000)
    await task.locator("#count").click()
    await task.locator("#notes").click()
    assert (await ok("read"))["url"] == base + "/task"
    await task.keyboard.type("manual")
    assert "manual" in await task.locator("#notes").input_value()
    await task.locator("#cancelled").click()
    assert (await ok("read"))["url"] == base + "/task"
    await task.locator("#same-document").click()
    assert (await ok("read"))["url"] == base + "/task#bottom"
    assert await overlay.is_visible()
    await task.locator("#same-tab").click()
    await task.wait_for_url(base + "/front", wait_until="load")
    await overlay.wait_for(state="detached", timeout=5000)
    denied = await call("read")
    assert denied.isError and "took over" in denied.content[0].text
    blocked = await call("open", {"url": base + "/front"})
    assert blocked.isError and "took over" in blocked.content[0].text
    assert len(context.pages) == tab_count
    await task.close()
    lost = await worker.evaluate("""async url => {
      try {
        await handle({ owner: '0'.repeat(64), tool: 'browser_open', expires: Date.now() + 2000,
          args: {url, reuse_existing_tab: true} }, host);
      } catch (error) {
        return error.message;
      }
    }""", base + "/task")
    assert "lost or closed" in lost

    async with context.expect_page() as new_page:
        await ok("open", {"url": base + "/task"})
    second = await new_page.value
    await second.wait_for_selector("#count")
    await ok("read")
    assert (await call("navigate", {"url": "https://example.invalid/"})).isError
    tab_count = len(context.pages)
    assert (await ok("open", {"url": base + "/front"}))["status"] == "navigating"
    await second.wait_for_url(base + "/front")
    assert len(context.pages) == tab_count
    await second.wait_for_load_state("load")
    assert (await ok("read"))["url"] == base + "/front"
    await ok("back")
    await second.wait_for_url(base + "/task", wait_until="load")
    before_route = await ok("read")
    route = next(entry["ref"] for entry in before_route["elements"] if entry["name"] == "Open an in-page route")
    await ok("click", {"ref": route})
    await second.wait_for_url(base + "/task?panel=files")
    assert (await ok("read"))["url"] == base + "/task?panel=files"
    assert (await ok("release"))["status"] == "released"
    assert not second.is_closed()
    assert await second.locator("[data-cc-remote-browser]").count() == 0

    for navigate_first in (False, True):
        async with context.expect_page() as new_page:
            await ok("open", {"url": base + "/task"})
        early = await new_page.value
        await early.wait_for_selector("#count")
        if navigate_first:
            await ok("read")
            await ok("navigate", {"url": base + "/front"})
            await early.wait_for_url(base + "/front")
        # Take over before the first MCP read in this document.
        await early.bring_to_front()
        if navigate_first:
            await early.get_by_role("link", name="Return to task").click()
            await early.wait_for_url(base + "/task", wait_until="load")
            assert (await call("navigate", {"url": base + "/front"})).isError
        else:
            await early.locator("#client-route").click()
            await early.wait_for_url(base + "/task?panel=files")
        denied = await call("read")
        assert denied.isError and "took over" in denied.content[0].text
        assert (await call("scroll", {"pixels": 360})).isError
        await early.locator("[data-cc-remote-browser]").wait_for(state="detached", timeout=5000)
        await early.close()


async def check_iframe_observation(client, context, _worker, _front, base):
    for name in ("same-origin", "cross-origin", "inline"):
        async with context.expect_page() as new_page:
            await browser_result(client, "open", {"url": base + "/framed"})
        task = await new_page.value
        await task.wait_for_url(base + "/framed", wait_until="load")
        field = task.frame_locator(f'iframe[name="{name}"]').locator("#embedded-notes")
        await field.wait_for(state="visible")
        await task.bring_to_front()
        await field.click()
        await field.hover(position={"x": 4, "y": 4})
        await task.mouse.wheel(0, 250)
        frame = task.frame(name=name)
        assert frame is not None
        await frame.wait_for_function("() => window.scrollY > 0", timeout=5000)
        view = await browser_result(client, "read")
        assert [entry["name"] for entry in view["elements"]] == ["Outer control"]
        assert "Embedded notes" not in view["text"]
        overlay = task.locator("[data-cc-remote-browser]")
        assert await overlay.count() == 0
        await field.click()
        await task.keyboard.type("Manual input")
        assert await field.input_value() == "Manual input"
        assert (await browser_result(client, "read"))["url"] == base + "/framed"
        await task.close()


async def check_long_form(client, context, _worker, _front, base):
    async def read(args=None):
        result = await call_browser(client, "read", args)
        assert not result.isError, result.content
        raw = result.content[0].text
        assert len(raw.encode("utf-8")) <= 8192
        return json.loads(raw)

    async with context.expect_page() as new_page:
        await browser_result(client, "open", {"url": base + "/long-form"})
    task = await new_page.value
    await task.wait_for_url(base + "/long-form", wait_until="load")
    first = await read()
    assert first["elements"][0]["name"] == "Control 1"
    assert first["next_offset"] and first["next_text_offset"]
    expected = await task.locator("body").inner_text()
    chunks = [first["text"]]
    cursor = first["next_text_offset"]
    while cursor is not None:
        later = await read({"text_offset": cursor})
        assert not later["elements"]
        chunks.append(later["text"])
        next_cursor = later["next_text_offset"]
        assert next_cursor is None or cursor < next_cursor < len(expected.encode("utf-16-le")) // 2
        cursor = next_cursor
    assert "".join(chunks) == expected
    await browser_result(client, "click", {"ref": first["elements"][0]["ref"]})
    result = await browser_result(client, "scroll", {"pixels": 1600})
    assert result["url"] == task.url and result["offset"] > 0
    controls = list(first["elements"])
    cursor = first["next_offset"]
    while cursor is not None:
        later = await read({"offset": cursor})
        assert later["text"] == ""
        controls.extend(later["elements"])
        next_cursor = later["next_offset"]
        assert next_cursor is None or cursor < next_cursor <= 123
        cursor = next_cursor
    assert [entry["name"] for entry in controls] == [
        *(f"Control {index}" for index in range(1, 122)), "x" * 159, "Late notes",
    ]
    assert (await call_browser(client, "click", {"ref": first["elements"][0]["ref"]})).isError
    await browser_result(client, "fill", {"ref": controls[-1]["ref"], "text": "Found on the last page"})
    assert await task.locator("#late-notes").input_value() == "Found on the last page"
    assert (await call_browser(client, "read", {"offset": -1})).isError
    assert (await call_browser(client, "read", {"text_offset": -1})).isError


async def check_scoped_reads(client, context, worker, _front, base):
    async with context.expect_page() as new_page:
        await browser_result(client, "open", {"url": base + "/scoped"})
    page = await new_page.value
    await page.wait_for_url(base + "/scoped", wait_until="load")
    for _ in range(40):
        if await worker.evaluate(
            "async url => (await chrome.tabs.query({status:'complete'})).some(tab => tab.url === url)", page.url,
        ):
            break
        await asyncio.sleep(0.05)
    else:
        raise AssertionError("Chrome did not report the task tab ready")

    main = await browser_result(client, "read", {"scope": {"role": "main", "name": "Repository"}})
    assert main["scope"] == {"role": "main", "name": "Repository files"}
    assert "runtime-000.ts" in main["text"] and "runtime-sidebar" not in main["text"]
    scope = {"role": "table", "name": "source files"}
    query = {"scope": scope, "role": "link", "query": "RUNTIME-", "match": "prefix"}
    controls = []
    next_offset = 0
    while next_offset is not None:
        raw = await call_browser(client, "read", {**query, "offset": next_offset})
        assert not raw.isError, raw.content
        text = raw.content[0].text
        assert len(text.encode("utf-8")) <= 8192
        chunk = json.loads(text)
        assert chunk["text"] == ""
        controls.extend(chunk["elements"])
        cursor = chunk["next_offset"]
        assert cursor is None or next_offset < cursor < 140
        next_offset = cursor
    assert [row["name"] for row in controls] == [f"runtime-{index:03}.ts" for index in range(140)]
    assert all(row["href"] == base + "/front" and row["role"] == "link" for row in controls)
    assert await page.locator("#scrollbox").evaluate("node => node.scrollTop") == 0

    lazy = {**query, "query": "runtime-lazy.ts", "match": "exact"}
    assert (await browser_result(client, "read", lazy))["elements"] == []
    moved = await browser_result(client, "scroll", {"scope": scope, "pixels": 350})
    assert moved["url"] == page.url and moved["offset"] > 0
    assert await page.evaluate("window.scrollY") == 0
    await page.get_by_role("link", name="runtime-lazy.ts").wait_for(timeout=5000)
    result = await browser_result(client, "read", lazy)
    assert [row["name"] for row in result["elements"]] == ["runtime-lazy.ts"]
    await browser_result(client, "click", {"ref": result["elements"][0]["ref"]})
    await page.wait_for_url(base + "/front", wait_until="load")
    assert (await call_browser(client, "read", {"scope": {"role": "table"}})).isError


async def check_all_sites(client, context, worker, front, base):
    assert await worker.evaluate("allSitesGranted()")
    origin = base.replace("127.0.0.1", "localhost")
    async with context.expect_page() as new_page:
        await browser_result(client, "open", {"url": base + "/redirect"})
    task = await new_page.value
    await task.wait_for_url(origin + "/embedded", wait_until="load")
    view = await browser_result(client, "read")
    assert view["url"] == origin + "/embedded"
    assert view["title"] == "Embedded form"
    await browser_result(client, "navigate", {"url": base + "/front"})
    await task.wait_for_url(base + "/front", wait_until="load")
    assert (await browser_result(client, "read"))["url"] == base + "/front"
    active = await worker.evaluate("async () => (await chrome.tabs.query({active: true})).map(tab => tab.url)")
    assert active == [front.url]
    assert await front.evaluate("document.activeElement.id") == "draft"
    assert (await call_browser(client, "navigate", {"url": "chrome://settings/"})).isError
    await browser_result(client, "release")

    popup = await context.new_page()
    await popup.goto(f"chrome-extension://{extension_id()}/popup.html")
    await popup.get_by_role("button", name="网站访问 所有网站").click()
    await popup.get_by_role("button", name="改为按站点").wait_for()
    assert not await popup.locator("#site-settings").is_visible()
    await popup.get_by_role("button", name="返回").click()
    assert await popup.get_by_role("button", name="网站访问 所有网站").is_visible()


async def acceptance(temp, base, scenario):
    ext = temp / "extension"
    shutil.copytree(EXTENSION, ext)
    manifest = ext / "manifest.json"
    data = json.loads(manifest.read_text())
    all_sites = scenario is check_all_sites
    data["host_permissions"] = (
        data["optional_host_permissions"] if all_sites else ["http://127.0.0.1/*", "http://localhost/*"]
    )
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
            # Test Chrome starts with the selected host grants in the copied manifest.
            if not all_sites:
                await worker.evaluate("origin => chrome.storage.local.set({allowedOrigins:[origin]})", base)
            await worker.evaluate("connect()")
            await ready(worker)

            async with stdio_client(params) as (reader, writer), ClientSession(reader, writer) as client:
                await client.initialize()
                assert {tool.name for tool in (await client.list_tools()).tools} == TOOL_NAMES
                await scenario(client, context, worker, front, base)
        finally:
            await context.close()


@pytest.mark.parametrize(
    "scenario", [check_tasks, check_iframe_observation, check_long_form, check_scoped_reads, check_all_sites],
    ids=lambda case: case.__name__,
)
def test_background_chrome_extension(scenario):
    with TemporaryDirectory(prefix="ccr-browser-test-", dir="/tmp") as path, fixture() as base:
        asyncio.run(acceptance(Path(path), base, scenario))
