import asyncio
import json
from pathlib import Path
import shlex
import subprocess
import sys
from tempfile import TemporaryDirectory
import tomllib
from zipfile import ZipFile

import pytest

from plugins.cc_remote_browser import server


def test_chrome_store_package_uses_standalone_plugin_assets(tmp_path):
    package = tmp_path / "extension.zip"
    other = tmp_path / "same-extension.zip"
    server.pack_extension(package)
    server.pack_extension(other)
    assert package.read_bytes() == other.read_bytes()
    with ZipFile(package) as archive:
        assert set(archive.namelist()) == {*server.EXTENSION_FILES, "LICENSE"}
        manifest = json.loads(archive.read("manifest.json"))
        metadata = tomllib.loads((server.PACKAGE / "pyproject.toml").read_text())
        assert manifest["manifest_version"] == 3
        assert manifest["version"] == metadata["project"]["version"]
        assert manifest["icons"]["128"] == "icon-128.png"
        assert "key" not in manifest
        assert archive.read("LICENSE") == (server.PACKAGE / "LICENSE").read_bytes()


def test_store_origin_is_explicit_and_exact():
    store_id = "a" * 32
    dev = f"chrome-extension://{server.extension_id()}/"
    assert server.extension_origins() == [dev]
    assert server.extension_origins(store_id) == [dev, f"chrome-extension://{store_id}/"]
    with pytest.raises(ValueError):
        server.extension_origins("*")


@pytest.mark.skipif(sys.platform not in {"darwin", "linux"}, reason="Requires POSIX launchers")
def test_managed_launchers_follow_the_next_activation(monkeypatch):
    with TemporaryDirectory(prefix="ccr-bridge-", dir="/tmp") as directory:
        root = Path(directory).resolve() / "managed root's"
        old, new = (root / "releases" / name for name in ("old", "new"))
        for release in (old, new):
            python = release / ".venv/bin/python"
            python.parent.mkdir(parents=True)
            python.write_text(f"#!/bin/sh\necho {release.name}\npwd -P\n")
            python.chmod(0o700)
            (release / "release-manifest.json").write_text("{}")
        (root / "installation.json").write_text("{}")
        current = root / "current"
        current.symlink_to(old)
        monkeypatch.setattr(server, "PACKAGE", old / "plugins/cc_remote_browser")
        monkeypatch.setattr(server.sys, "prefix", str(current / ".venv"))
        state = root / "state"
        server.install(state, root / "chrome")
        for release in (old, new):
            current.unlink()
            current.symlink_to(release)
            for name in ("native-host", "mcp"):
                path = state / name
                assert shlex.quote(str(current)) in path.read_text()
                assert str(old) not in path.read_text()
                assert subprocess.check_output([path], text=True).splitlines() == [release.name, str(release)]
        # An explicitly selected checkout outside the active release stays pinned.
        prefix, command = server._launcher_command()
        assert shlex.quote(str(old)) in prefix and command[0] == sys.executable


@pytest.mark.skipif(sys.platform not in {"darwin", "linux"}, reason="The browser host uses macOS or Linux")
def test_install_can_add_a_store_id_to_its_existing_registration():
    with TemporaryDirectory(prefix="ccr-browser-host-", dir="/tmp") as directory:
        root = Path(directory)
        state, chrome = root / "state", root / "chrome"
        server.install(state, chrome)
        path = chrome / "NativeMessagingHosts" / (server.HOST + ".json")
        assert json.loads(path.read_text())["allowed_origins"] == server.extension_origins()
        store_id = "a" * 32
        server.install(state, chrome, store_id=store_id)
        registered = path.read_bytes()
        assert json.loads(registered)["allowed_origins"] == server.extension_origins(store_id)
        assert f"native-host --store-id {store_id}" in (state / "native-host").read_text()
        with pytest.raises(ValueError, match="already registered"):
            server.install(state, chrome, store_id="b" * 32)
        assert path.read_bytes() == registered


@pytest.mark.parametrize(("environment", "data_dir"), [
    ({}, ".config/google-chrome"),
    ({"XDG_CONFIG_HOME": "xdg"}, "xdg/google-chrome"),
    ({"XDG_CONFIG_HOME": "xdg", "CHROME_CONFIG_HOME": "chrome-config"}, "chrome-config/google-chrome"),
    ({"CHROME_CONFIG_HOME": "chrome-config", "CHROME_USER_DATA_DIR": "custom-profile"}, "custom-profile"),
])
def test_linux_registers_and_discovers_chrome_native_host(monkeypatch, environment, data_dir):
    with TemporaryDirectory(prefix="ccr-browser-linux-", dir="/tmp") as directory:
        home = Path(directory)
        monkeypatch.setattr(server.sys, "platform", "linux")
        monkeypatch.setenv("HOME", str(home))
        for variable in ("XDG_CONFIG_HOME", "CHROME_CONFIG_HOME", "CHROME_USER_DATA_DIR"):
            monkeypatch.delenv(variable, raising=False)
        for variable, value in environment.items():
            monkeypatch.setenv(variable, str(home / value))

        state = server.default_state_dir()
        assert server.installed_state() is None
        server.install(state)
        manifest = home / data_dir / "NativeMessagingHosts" / f"{server.HOST}.json"
        assert json.loads(manifest.read_text())["path"] == str(state / "native-host")
        assert server.installed_state() == state


@pytest.mark.asyncio
async def test_legacy_extension_cannot_silently_scroll_the_whole_page():
    async def legacy_bridge(reader, writer):
        request = json.loads(await reader.readline())
        assert request["tool"] == "browser_scroll_scoped"
        writer.write(b'{"error":"Unknown browser action."}\n')
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    with TemporaryDirectory(prefix="ccr-old-browser-", dir="/tmp") as directory:
        state = Path(directory)
        path = server.socket_path(state)
        async with await asyncio.start_unix_server(legacy_bridge, str(path)):
            path.chmod(0o600)
            with pytest.raises(RuntimeError, match="Update the cc-remote Browser extension"):
                await server.browser_call(state, "a" * 64, "browser_scroll", {
                    "scope": {"role": "list"}, "pixels": 400,
                })


@pytest.mark.asyncio
async def test_scoped_read_miss_guides_the_caller_to_read_the_page():
    requests = []

    async def chrome_bridge(reader, writer):
        requests.append(json.loads(await reader.readline()))
        writer.write(b'{"error":"No visible region matches this scope. Try a different role, name, or index."}\n')
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    with TemporaryDirectory(prefix="ccr-browser-scope-", dir="/tmp") as directory:
        state = Path(directory)
        path = server.socket_path(state)
        async with await asyncio.start_unix_server(chrome_bridge, str(path)):
            path.chmod(0o600)
            args = {"scope": {"role": "form", "name": "登录"}, "role": "button", "query": "登录"}
            with pytest.raises(RuntimeError, match=r"Call browser_read with \{\}") as failure:
                await server.browser_call(state, "a" * 64, "browser_read", args)

    assert "use query to find" in str(failure.value)
    assert [(req["tool"], req["args"]) for req in requests] == [("browser_read_scoped", args)]
