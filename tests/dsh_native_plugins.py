"""Explicit native plugin update probe using a loopback-only npm fixture."""
import asyncio
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import tarfile
from threading import Event, Thread
from uuid import uuid4

from cc_remote.protocol import ReadDsh, SetDshControl


async def exercise(machine, runtime, sid, *, controls=False):
    package = "cc-remote-offline-bundle"
    tarballs, manifests = {}, {}
    versions = ["1.0.0", "1.1.0", "1.2.0"]
    if controls:
        versions.append("1.3.0")
    for version in versions:
        manifest = {"name": package, "version": version, "type": "module",
                    "dsh": {"bundle": {"patch": "./bundle.yml"}}}
        if version == "1.3.0":
            manifest["engines"] = {"dsh": ">=99.0.0"}
        manifests[version] = manifest
        content = io.BytesIO()
        with tarfile.open(fileobj=content, mode="w:gz") as archive:
            files = {"package.json": json.dumps(manifest), "bundle.yml": "[]\n", "README.md": "# Offline plugin\n\n- Native rich detail\n\n```sh\necho fixture\n```\n"}
            # Installation failure after the old version was removed exercises
            # native rollback without executing package scripts or a model.
            if version == "1.2.0":
                files.pop("bundle.yml")
            for name, text in files.items():
                raw = text.encode()
                info = tarfile.TarInfo("package/" + name)
                info.size, info.mode = len(raw), 0o644
                archive.addfile(info, io.BytesIO(raw))
        tarballs[version] = content.getvalue()

    download_started, resume_download = Event(), Event()

    class Registry(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            if self.path == "/index.json":
                body = json.dumps({"format": 1, "title": "Offline market", "plugins": [{
                    "name": package, "title": "Offline plugin", "description": "Loopback acceptance fixture",
                    "versions": [{"version": "1.0.0", "publishTimestamp": 1, "source": {
                        "type": "npm", "registry": f"http://127.0.0.1:{self.server.server_port}"}, "engines": {}}]}]}).encode()
                kind = "application/json"
            elif self.path.split("?")[0] == "/" + package:
                body = json.dumps({"name": package, "dist-tags": {"latest": "1.2.0"}, "versions": {
                    version: {**manifest, "dist": {"tarball": f"http://127.0.0.1:{self.server.server_port}/{version}.tgz",
                        "shasum": hashlib.sha1(tarballs[version]).hexdigest()}}
                    for version, manifest in manifests.items()}}).encode()
                kind = "application/json"
            elif self.path.removeprefix("/").removesuffix(".tgz") in tarballs:
                if controls and self.path == "/1.0.0.tgz" and not resume_download.is_set():
                    download_started.set()
                    if not resume_download.wait(20):
                        self.send_error(408)
                        return
                    # The cancelled package manager has closed this connection.
                    return
                body = tarballs[self.path.removeprefix("/").removesuffix(".tgz")]
                kind = "application/octet-stream"
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Registry)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    origin = f"http://127.0.0.1:{server.server_port}"

    async def manage(body):
        return await machine._handle(SetDshControl(sid=sid, kind="manage", value=json.dumps(body),
            cmd_id=uuid4().hex, client_id="offline-plugin-probe"))

    try:
        market = await manage({"action": "bundle_enable", "name": "@deepseek-ai/dsh-experimental-plugin-market-bundle"})
        assert market.status == "success", market
        async def read(query):
            page = await machine._handle(ReadDsh(sid=sid, kind="bundles", query=json.dumps(query), cmd_id=uuid4().hex, client_id="offline-plugin-probe"))
            assert not page.error, page
            return page.items
        sources = await read({"sources": True})
        if sources[0].data["gitSupported"]:
            added = await manage({"action": "market_source_add", "git": True,
                                  "url": "https://example.invalid/group/repo.git", "path": "market/index.json",
                                  "ref": "release/test", "revision": sources[0].data["revision"]})
            assert added.status == "success", added
            sources = await read({"sources": True})
            source = next(row for row in sources if row.data.get("url") ==
                          "git+https://example.invalid/group/repo.git?path=market%2Findex.json&ref=release%2Ftest")
            removed = await manage({"action": "market_source_remove", "source": source.id, "revision": source.data["revision"]})
            assert removed.status == "success", removed
            sources = await read({"sources": True})
            print("PASS native Git market index save, readback and removal", flush=True)
        added = await manage({"action": "market_source_add", "url": origin + "/index.json", "revision": sources[0].data["revision"]})
        assert added.status == "success", added
        sources = await read({"sources": True})
        source = next(row for row in sources if row.data.get("url") == origin + "/index.json")
        results = await read({"market": True, "source": source.id, "text": package})
        target = next(row for row in results if row.id == package).data["installTarget"]
        assert target and "registry" not in target and "spec" not in target
        if controls:
            token = uuid4().hex
            installing = asyncio.create_task(manage({"action": "market_install", "operation": token, **target}))
            try:
                assert await asyncio.to_thread(download_started.wait, 12), "offline package transfer did not start"
                assert any(op.started for op in runtime.features.installations.values())
                async with asyncio.timeout(12):
                    cancelled = await manage({"action": "bundle_cancel", "operation": token})
                    assert cancelled.status == "success", cancelled
            finally:
                resume_download.set()
                outcome = await installing
            assert outcome.status == "error" and "取消" in outcome.text, outcome
            assert not any(row["name"] == package for row in await runtime.client.rpc("pluginManager/listBundles"))
            print("PASS native cancellation during download with no installed bundle", flush=True)
        installed = await manage({"action": "market_install", "operation": uuid4().hex, **target})
        assert installed.status == "success", installed
        bundles = await runtime.client.rpc("pluginManager/listBundles")
        bundle = next(row for row in bundles if row["name"] == package)
        assert (bundle.get("updatable") or bundle.get("update") == "registry") and bundle["version"] == "1.0.0", bundle
        panel = await machine._handle(ReadDsh(sid=sid, kind="bundles", cmd_id=uuid4().hex, client_id="offline-plugin-probe"))
        assert next(row for row in panel.items if row.id == package).data["update"] == "registry"
        detail = await read({"detail": True, "name": package})
        assert "# Offline plugin" in detail[0].detail and "Native rich detail" in detail[0].detail
        page = await machine._handle(ReadDsh(sid=sid, kind="bundles", query=json.dumps({"versions": True, "name": package}),
            cmd_id=uuid4().hex, client_id="offline-plugin-probe"))
        assert not page.error and {row.id for row in page.items} == set(versions[1:]), page
        if controls:
            incompatible = next(r for r in page.items if r.id == "1.3.0")
            assert incompatible.state == "incompatible" and incompatible.data.get("exemption"), incompatible
            choice = {"action": "exemption", "package": package + "@1.3.0", "runtime": incompatible.data["exemption"]}
            grant = await manage({**choice, "enabled": True, "acceptRisk": True})
            assert grant.status == "success", grant
            listed = await read({"versions": True, "name": package})
            assert next(row for row in listed if row.id == "1.3.0").state == "compatible"
            revoke = await manage({**choice, "enabled": False})
            assert revoke.status == "success", revoke
            listed = await read({"versions": True, "name": package})
            assert next(row for row in listed if row.id == "1.3.0").state == "incompatible"
            print("PASS native exact version exemption, re-evaluation and revocation", flush=True)
        updated = await manage({"action": "bundle_update", "operation": uuid4().hex, "name": package, "version": "1.1.0"})
        assert updated.status == "success", updated
        assert next(row for row in await runtime.client.rpc("pluginManager/listBundles") if row["name"] == package)["version"] == "1.1.0"
        failed = await manage({"action": "bundle_update", "name": package, "version": "1.2.0"})
        assert failed.status == "error" and "恢复" in failed.text, failed
        assert next(row for row in await runtime.client.rpc("pluginManager/listBundles") if row["name"] == package)["version"] == "1.1.0"
        removed = await manage({"action": "bundle_remove", "name": package})
        assert removed.status == "success", removed
        sources = await read({"sources": True})
        assert (await manage({"action": "market_source_remove", "source": source.id, "revision": sources[0].data["revision"]})).status == "success"
        print("PASS native market source add/search/install/remove, rich detail, version update and failed-install restoration", flush=True)
    finally:
        await asyncio.to_thread(server.shutdown)
        server.server_close()
        thread.join(timeout=2)
