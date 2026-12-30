from __future__ import annotations

import base64
import json
from io import BytesIO
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from types import SimpleNamespace
from zipfile import ZipFile

import pytest
from claude_agent_sdk._internal.sdk_mcp_bridge import SdkMcpBridge
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from PIL import Image

from cc_remote.wrapper import artifact_inspection as preview
from cc_remote.wrapper.codex_stream import _legacy_mcp_result, _mcp_result_content
from tests.test_multisession import _mk_ctx, _mk_machine


def test_standalone_preview_starts_without_wire_protocol():
    subprocess.run(
        [sys.executable, "-B", "-s", "-c", """
import sys
from cc_remote.wrapper.artifact_inspection import make_artifact_server
make_artifact_server(".")
assert "cc_remote.protocol" not in sys.modules
"""],
        cwd=Path(__file__).resolve().parents[1], check=True, timeout=15,
    )


def png_bytes() -> bytes:
    pixels = BytesIO()
    Image.new("RGB", (48, 24), "blue").save(pixels, format="PNG")
    return pixels.getvalue()


async def call_file_tool(bridge, **arguments):
    return (await bridge.handle({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": preview.TOOL_NAME, "arguments": arguments},
    }))["result"]


@pytest.mark.asyncio
async def test_claude_bridge_returns_image_and_keeps_its_workspace(tmp_path: Path):
    root = tmp_path / "workspace"
    root.mkdir()
    original = png_bytes()
    (root / "view.png").write_bytes(original)
    other = tmp_path / "outside.png"
    other.write_bytes(original)
    (root / "escape.png").symlink_to(other)
    (root / "values.tsv").write_text("包名\t版本\ndsh\t0.123456789012345\n")
    bridge = SdkMcpBridge(preview.SERVER_NAME, preview.make_artifact_server(str(root)))

    try:
        await bridge.handle({
            "jsonrpc": "2.0", "id": 0, "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26", "capabilities": {},
                "clientInfo": {"name": "artifact-test", "version": "1"},
            },
        })
        await bridge.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})
        response = await call_file_tool(bridge, path="view.png")
        assert [(item["type"], item.get("mimeType")) for item in response["content"]] == [
            ("text", None), ("image", "image/png"),
        ]
        assert base64.b64decode(response["content"][1]["data"]) == original
        table = await call_file_tool(bridge, path="values.tsv", range="B2", view="data")
        assert json.loads(table["content"][0]["text"])["cells"] == {"B2": {"value": "0.123456789012345"}}
        assert (await call_file_tool(bridge, path="escape.png"))["isError"]

        # A tool stays tied to the original workspace even if its path is replaced.
        moved = root.rename(tmp_path / "old-workspace")
        root.mkdir()
        (root / "view.png").write_bytes(original)
        assert (await call_file_tool(bridge, path="view.png"))["isError"]
        assert (moved / "view.png").read_bytes() == original
    finally:
        await bridge.aclose()


def test_codex_fork_publishes_only_its_confirmed_workspace(tmp_path: Path):
    first, second = [preview.prepare_codex_scope(tmp_path, "primary", None, ephemeral_fork=True)
                     for _ in range(2)]
    with pytest.raises(ValueError, match="unavailable"):
        preview._codex_workspace(first)
    preview.bind_codex_scope(first, "fork-1", str(tmp_path), fork_account="primary")
    assert preview.prepare_codex_scope(tmp_path, "primary", "fork-1") == first
    with pytest.raises(sqlite3.IntegrityError):
        preview.bind_codex_scope(second, "fork-1", str(tmp_path.parent), fork_account="primary")
    with pytest.raises(ValueError, match="unavailable"):
        preview._codex_workspace(second)
    assert preview._codex_workspace(first) == preview._workspace(str(tmp_path))


@pytest.mark.asyncio
async def test_codex_mcp_reads_only_its_own_upload_even_with_shared_workspace(tmp_path):
    machine, _ = _mk_machine()
    state = machine.cfg.state_dir
    original = png_bytes()
    payload = [{"filename": "same.png", "data": base64.b64encode(original).decode()}]

    async def upload(thread, account):
        grant = preview.prepare_codex_scope(state, account, None)
        preview.bind_codex_scope(grant, thread, str(tmp_path))
        ctx = _mk_ctx(f"{account}-{thread}", thread)
        ctx.engine, ctx.sdk = "codex", SimpleNamespace(_artifact_scope=grant)
        [path] = await machine._artifacts.uploads(ctx, "msg", payload, native=True)
        return path

    mine = await upload("first", "primary")
    sibling = await upload("second", "primary")
    other = await upload("first", "other")
    resumed = preview.prepare_codex_scope(state, "primary", "first")
    config = preview.codex_mcp_config(resumed)
    params = StdioServerParameters(command=config["command"], args=config["args"], cwd=config["cwd"])
    async with stdio_client(params) as (reader, writer):
        async with ClientSession(reader, writer) as client:
            await client.initialize()
            response = await client.call_tool(preview.TOOL_NAME, {"path": mine})
            assert not response.isError
            assert base64.b64decode(response.content[1].data) == original
            for denied in (sibling, other, str(Path(mine).parent / "index.sqlite3")):
                assert (await client.call_tool(preview.TOOL_NAME, {"path": denied})).isError
            machine._artifacts.store.drop_session(machine.cfg.machine_id, "codex", "primary-first")
            assert (await client.call_tool(preview.TOOL_NAME, {"path": mine})).isError
            assert Path(sibling).exists() and Path(other).exists()


@pytest.mark.asyncio
async def test_claude_upload_preview_follows_rekey_and_checks_content_and_scope(tmp_path):
    from cc_remote.wrapper.sdk import SdkHandle

    machine, _ = _mk_machine()
    ctx = _mk_ctx("tmp-new")
    ctx.sdk = SdkHandle(machine.cfg)
    machine._configure_claude_sdk_callbacks(ctx, ctx.sdk)
    reader = ctx.sdk.artifact_uploads
    assert reader is not None
    store = machine._artifacts.store
    original = png_bytes()
    files = [{"filename": "view.png", "data": base64.b64encode(original).decode()}]
    [filename] = await machine._artifacts.uploads(ctx, "initial", files, native=True)
    path = Path(filename)
    old_scope = machine._artifacts.context_scope(ctx)
    ctx.key = ctx.session_id = "confirmed"
    store.move(old_scope, machine._artifacts.context_scope(ctx))
    [again] = await machine._artifacts.uploads(ctx, "initial", files, native=True)
    assert again == filename
    response = await preview.inspect_artifact(str(tmp_path), filename, uploads=reader)
    assert base64.b64decode(response[1].data) == original
    [another] = await machine._artifacts.uploads(ctx, "another", files, native=True)
    assert another != filename
    ctx.key = "unrelated"
    # Even a workspace above the private catalog cannot widen upload grants.
    with pytest.raises(ValueError, match="unavailable"):
        await preview.inspect_artifact(str(machine.cfg.state_dir), filename, uploads=reader)
    ctx.key = "confirmed"
    alias = tmp_path / "alias.png"
    alias.hardlink_to(path)
    with pytest.raises(ValueError, match="unavailable"):
        await preview.inspect_artifact(str(tmp_path), filename, uploads=reader)
    alias.unlink()
    path.unlink()
    path.symlink_to(another)
    with pytest.raises(ValueError, match="unavailable"):
        await preview.inspect_artifact(str(tmp_path), filename, uploads=reader)
    path.unlink()
    path.write_bytes(original + b"changed")
    with pytest.raises(ValueError, match="unavailable"):
        await preview.inspect_artifact(str(tmp_path), filename, uploads=reader)


@pytest.mark.asyncio
async def test_uploaded_html_has_no_relative_file_access(tmp_path, monkeypatch):
    machine, _ = _mk_machine()
    ctx = _mk_ctx("session", "session")
    reader = preview.UploadReader(machine.cfg.state_dir, claude_scope=lambda: machine._artifacts.context_scope(ctx))
    html = b'<img src="view.png">'
    [path] = await machine._artifacts.uploads(ctx, "msg", [
        {"filename": "page.html", "data": base64.b64encode(html).decode()}], native=True)

    async def render(data, page, *, assets):
        assert data == html and assets is None
        return png_bytes(), 1

    monkeypatch.setattr(preview, "render_static_page", render)
    assert await preview.inspect_artifact(str(tmp_path), path, uploads=reader)


@pytest.mark.asyncio
async def test_codex_tool_retargets_the_running_mcp_server_after_migration(tmp_path: Path):
    old = tmp_path / "old"
    new = tmp_path / "new"
    for directory in (old, new):
        directory.mkdir()
        (directory / "view.png").write_bytes(png_bytes())

    scope = preview.prepare_codex_scope(tmp_path, "primary", None)
    preview.bind_codex_scope(scope, "native-thread", str(old))
    config = preview.codex_mcp_config(scope)
    params = StdioServerParameters(command=config["command"], args=config["args"], cwd=config["cwd"])
    async with stdio_client(params) as (reader, writer):
        async with ClientSession(reader, writer) as client:
            await client.initialize()
            assert not (await client.call_tool(preview.TOOL_NAME, {"path": str(old / "view.png")})).isError

            # A new Wrapper handle and the already-loaded native server share one scope.
            resumed = preview.prepare_codex_scope(tmp_path, "primary", "native-thread")
            preview.bind_codex_scope(resumed, "native-thread", str(new))
            assert not (await client.call_tool(preview.TOOL_NAME, {"path": str(new / "view.png")})).isError
            assert (await client.call_tool(preview.TOOL_NAME, {"path": str(old / "view.png")})).isError


@pytest.mark.asyncio
async def test_pptx_selects_requested_slide_and_checks_source(tmp_path: Path, monkeypatch):
    calls = []

    async def render(data, kind, page):
        calls.append((data, kind, page))
        return png_bytes(), {"pageCount": 5, "partial": True}

    monkeypatch.setattr(preview, "_render_document", render)
    pptx = tmp_path / "slides.pptx"
    with ZipFile(pptx, "w") as zipped:
        zipped.writestr("[Content_Types].xml", "<Types/>")
        zipped.writestr("ppt/presentation.xml", "<presentation/>")

    result = await preview.inspect_artifact(os.fspath(tmp_path), pptx.name, page=3)
    assert calls == [(pptx.read_bytes(), "pptx", 3)]
    assert "slide 3 of 5 (some elements" in result[0].text

    pptx.write_bytes(b"not a pptx")
    with pytest.raises(ValueError, match="PPTX"):
        await preview.inspect_artifact(os.fspath(tmp_path), pptx.name)
    assert len(calls) == 1


def test_codex_artifact_replay_omits_image_bodies():
    content = {"content": [
        {"type": "text", "text": "Viewed slide 2"},
        {"type": "image", "data": "image contents", "mimeType": "image/png"},
    ]}
    assert _mcp_result_content({
        "server": preview.SERVER_NAME, "tool": preview.TOOL_NAME, "result": content,
    }) == "Viewed slide 2"
    assert _legacy_mcp_result({"Ok": content}, artifact_inspection=True) == (
        "Viewed slide 2", False,
    )


@pytest.mark.asyncio
async def test_animation_selects_a_single_frame(tmp_path):
    path = tmp_path / "animation.gif"
    Image.new("RGB", (16, 10), "red").save(
        path, save_all=True, append_images=[Image.new("RGB", (16, 10), "blue")],
    )
    result = await preview.inspect_artifact(str(tmp_path), path.name, frame=2)
    assert "frame 2 of 2" in result[0].text
    with Image.open(BytesIO(base64.b64decode(result[1].data))) as image:
        assert image.convert("RGB").getpixel((0, 0)) == (0, 0, 255)
    with pytest.raises(ValueError, match="out of range"):
        await preview.inspect_artifact(str(tmp_path), path.name, frame=3)


@pytest.mark.asyncio
async def test_word_validation_is_applied_before_headless_render(tmp_path, monkeypatch):
    path = tmp_path / "doc.docx"
    with ZipFile(path, "w") as zipped:
        zipped.writestr("[Content_Types].xml", "<Types/>")
        zipped.writestr("word/document.xml", "<document/>")

    async def render(data, kind, page):
        assert kind == "docx" and page == 2
        with ZipFile(BytesIO(data)) as zipped:
            assert zipped.read("word/document.xml") == b"<document/>"
        return png_bytes(), {"pageCount": 3}

    monkeypatch.setattr(preview, "_render_document", render)
    result = await preview.inspect_artifact(str(tmp_path), path.name, page=2)
    assert "page 2 of 3 (browser layout)" in result[0].text
    path.write_bytes(b"not a document")
    with pytest.raises(ValueError, match="DOCX"):
        await preview.inspect_artifact(str(tmp_path), path.name, page=2)
