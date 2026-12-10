"""Device file previews over a real Relay-to-Wrapper connection."""
import base64
from pathlib import Path

import httpx
import pytest

from cc_remote.device_preview import DevicePreviewRequest
from tests import test_viewer
from tests.test_multisession import _mk_machine
from tests.test_viewer import live_viewer

publication = test_viewer.publication
isolated_login_limiter = test_viewer.isolated_login_limiter

PIXEL_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a1l8AAAAASUVORK5CYII="
)


@pytest.mark.asyncio
async def test_device_preview_reads_file_images_and_download_without_target_session(tmp_path, publication):
    machine, _ = _mk_machine()
    async with live_viewer(
        tmp_path, publication, mode="bridge", media_previews=machine.media_previews,
        file_preview=machine.device_file_preview,
    ) as (client, app, cfg, site):
        root = Path(site.root) / "deliverables"
        root.mkdir()
        document = root / "复现报告.md"
        image = root / "chart.png"
        image.write_bytes(PIXEL_PNG)
        # Exceed a Viewer control frame so the real binary channel must carry it.
        original = ("# Mac 上的报告\n\n![图](./chart.png)\n" + "结果。\n" * 12_000).encode("utf-8")
        document.write_bytes(original)
        outside = Path(site.root) / "outside.png"
        outside.write_bytes(PIXEL_PNG)
        mesh = root / "part.stl"
        mesh.write_bytes(b"solid part\nendsolid part\n")
        endpoint = "/api/device-previews/device"
        headers = {"Origin": cfg.public_origin}

        assert app.state.viewers.peers["device"].file_previews
        assert not machine.sessions
        async with httpx.AsyncClient(base_url=cfg.public_origin, cookies=client.cookies) as browser:
            response = await browser.post(endpoint, headers=headers, json={"path": str(document)})
            assert response.status_code == 200 and response.headers["cache-control"] == "private, no-store"
            preview = response.json()
            assert preview["path"] == str(document.resolve())
            assert preview["format"] == "markdown" and preview["writable"] is False
            assert preview["content"].encode("utf-8") == original
            assert "sid" not in preview and "error" not in preview
            media_id = preview["media_id"]
            download = await browser.get(f"/api/media/device/{media_id}?download=1")
            assert download.status_code == 200 and download.content == original
            assert download.headers["content-disposition"] == "attachment"
            asset = await browser.post(endpoint, headers=headers, json={
                "path": str(image), "document_media_id": media_id,
            })
            assert asset.json()["type"] == "preview_asset"
            assert base64.b64decode(asset.json()["data"]) == PIXEL_PNG
            denied_asset = await browser.post(endpoint, headers=headers, json={
                "path": str(outside), "document_media_id": media_id,
            })
            assert denied_asset.json()["error"] and "data" not in denied_asset.json()
            foreign = await machine.device_file_preview(DevicePreviewRequest(
                path=str(image), document_media_id=media_id), "foreign-owner", "foreign-request")
            assert foreign.error and foreign.data is None
            document.write_text("Replaced", encoding="utf-8")
            expired_asset = await browser.post(endpoint, headers=headers, json={
                "path": str(image), "document_media_id": media_id,
            })
            assert expired_asset.json()["error"] and "data" not in expired_asset.json()
            model = (await browser.post(endpoint, headers=headers, json={"path": str(mesh)})).json()
            assert model["format"] == "stl" and "data" not in model
            streamed = await browser.get(f"/api/media/device/{model['media_id']}")
            assert streamed.headers["content-type"] == "model/stl" and streamed.content == mesh.read_bytes()
        assert not machine.sessions


@pytest.mark.asyncio
async def test_device_preview_checks_login_origin_target_and_absolute_path_before_dispatch(tmp_path, publication):
    calls = []

    async def preview(*args):
        calls.append(args)
        pytest.fail("invalid or unauthorized request reached the device")

    async with live_viewer(tmp_path, publication, mode="bridge", file_preview=preview) as (client, app, cfg, _):
        endpoint = "/api/device-previews/device"
        headers = {"Origin": cfg.public_origin}
        payload = {"path": "/tmp/report.md"}
        assert (await client.post(endpoint, json=payload)).status_code == 403
        assert (await client.post(endpoint, headers={**headers, "Cookie": ""}, json=payload)).status_code == 401
        assert (await client.post(endpoint, headers={"Origin": "https://untrusted.example"}, json=payload)).status_code == 403
        assert (await client.post(endpoint, headers=headers, json={"path": "./report.md"})).status_code == 400
        offline = await client.post("/api/device-previews/offline", headers=headers, json=payload)
        assert offline.status_code == 503 and offline.json()["error"] == "device_offline"
        peer = app.state.viewers.peers["device"]
        peer.file_previews = False
        unsupported = await client.post(endpoint, headers=headers, json=payload)
        assert unsupported.status_code == 503 and unsupported.json()["error"] == "device_preview_unavailable"
        peer.file_previews = True

        async def deny(_claims, _machine_id):
            return False

        app.state.viewers.allow_machine = deny
        blocked = await client.post(endpoint, headers=headers, json=payload)
        assert blocked.status_code == 403 and blocked.json()["error"] == "device_denied"
        assert not calls
