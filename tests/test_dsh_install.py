"""Installer tests with temporary homes and no access to the login session."""
from __future__ import annotations

import json
import os
from pathlib import Path
import plistlib
import pty
import stat
import subprocess
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from cc_remote.config import WrapperConfig, wrapper_config
from cc_remote.wrapper.dsh_client import DSH_030_VERSION, DshConnection, DshDesktop, DshError, TESTED_DSH_VERSION
from cc_remote.wrapper.dsh_pair import save_connection
from deploy import dsh_cli, install_dsh_handoff as installer


@pytest.fixture
def host(monkeypatch):
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        home = Path(tmp).resolve()
        state = home / ".cc-remote"
        base = state / "dsh-handoff"
        base.mkdir(mode=0o700, parents=True)
        agents = home / "Library/LaunchAgents"
        agents.mkdir(parents=True)
        patch = home / ".dsh/profiles/desktop/cordis.patch.yml"
        patch.parent.mkdir(parents=True)
        patch.write_text("# preserve my preferences\n- id: ui-settings\n")
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("CC_REMOTE_STATE_DIR", str(state))
        for key in ("DSH_HOME", "CC_REMOTE_DSH_DESKTOP_SOCKET", "CC_REMOTE_DSH_HANDOFF_SOCKET",
                    "CC_REMOTE_DSH_CONNECTION_FILE"):
            monkeypatch.delenv(key, raising=False)
        monkeypatch.setattr(installer, "desktop_installed", lambda _: TESTED_DSH_VERSION)
        monkeypatch.setattr(installer, "other_web_running", lambda: False)
        monkeypatch.setattr(installer.dsh_cli, "command", Mock(return_value=("/bin/node", "/bin/dsh")))
        monkeypatch.setattr(installer, "launchctl", Mock(side_effect=AssertionError("unexpected launchctl")))
        active = set()
        calls = []

        def start(path):
            assert path not in active
            calls.append("start")
            active.add(path)

        def stop(path):
            active.remove(path)
            calls.append("stop")

        def profiles(argv, desktop, layers, common, plugins, sockets, version):
            if desktop is not None and not desktop.endswith("# desktop\n"):
                desktop += "# desktop\n"
            return {"desktop": desktop, "web": "# web\n"}

        monkeypatch.setattr(installer, "profiles", profiles)
        monkeypatch.setattr(installer, "start", start)
        monkeypatch.setattr(installer, "stop", stop)
        monkeypatch.setattr(installer, "loaded", active.__contains__)
        monkeypatch.setattr(installer, "ready", AsyncMock(return_value=False))
        yield SimpleNamespace(home=home, state=state, base=base, agents=agents, original=patch.read_bytes(),
                              patch=patch, env={}, calls=calls, active=active, reg=state / "dsh-service.json",
                              backup=home / "backup")


def install(h, **kwargs):
    return installer.install(h.home, h.state, h.env, h.backup, **kwargs)


def old_service(h):
    log = h.home / "old.log"
    log.touch(mode=0o600)
    overlay = h.home / "old.yml"
    overlay.write_text("# keep\n")
    job = h.agents / "org.fixture.cc-remote-dsh.plist"
    job.write_bytes(plistlib.dumps({
        "Label": job.stem, "RunAtLoad": True,
        "ProgramArguments": ["/bin/node", "/pkg/dsh", "--profile", "web", "--patch", str(overlay),
                             "--host", "127.0.0.1", "--port", "3080", "--no-open"],
        "EnvironmentVariables": {"HOME": str(h.home)}, "StandardOutPath": str(log),
    }))
    h.active.add(job)
    pairing = h.home / "connection.json"
    save_connection(DshConnection("http://127.0.0.1:3080", "x" * 43), pairing)
    h.env["CC_REMOTE_DSH_CONNECTION_FILE"] = str(pairing)
    return job


def test_legacy_binding_remains_pinned_after_restart(host):
    host.reg.write_text(json.dumps({"socket": str(host.base / "desktop.sock"),
                                    "handoff_socket": str(host.base / "web.sock")}))
    host.reg.chmod(0o600)
    assert wrapper_config().dsh_handoff_version == DSH_030_VERSION
    with pytest.raises(installer.SetupError, match="版本不同"):
        install(host, check=True)
    assert not host.calls


@pytest.mark.parametrize("case", ["relative", "other", "missing", "invalid", "name", "valid"])
def test_web_only_install_validates_cli_before_reading_package(host, monkeypatch, case):
    monkeypatch.setattr(installer, "desktop_installed", lambda _: None)
    job = old_service(host)
    service = plistlib.loads(job.read_bytes())
    root = host.home / "node_modules/@deepseek-ai/dsh"
    root.mkdir(parents=True)
    path = root / "lib/bin.js"
    service["ProgramArguments"][1] = str(path.relative_to(host.home) if case == "relative"
                                        else root / "lib/other.js" if case == "other" else path)
    job.write_bytes(plistlib.dumps(service))
    if case != "missing":
        (root / "package.json").write_text("{" if case == "invalid" else json.dumps({
            "name": "other" if case == "name" else "@deepseek-ai/dsh", "version": TESTED_DSH_VERSION}))
    if case == "valid":
        install(host, prepare=True)
    else:
        with pytest.raises(installer.SetupError):
            install(host, prepare=True)
    assert not host.calls and not host.reg.exists()


def test_first_enable_repeated_upgrade_and_restore(host, monkeypatch):
    assert install(host) == (True, False)
    assert host.calls == ["start"]
    argv = plistlib.loads(next(iter(host.active)).read_bytes())["ProgramArguments"]
    assert argv[-5:] == ["--host", "127.0.0.1", "--port", "0", "--no-open"]
    assert host.patch.read_bytes().startswith(host.original)
    assert stat.S_IMODE(host.reg.stat().st_mode) == 0o600
    assert not WrapperConfig().dsh_handoff_socket
    assert wrapper_config().dsh_handoff_socket == str(host.base / "web.sock")
    assert wrapper_config().dsh_handoff_version == TESTED_DSH_VERSION
    assert wrapper_config().dsh_desktop_socket == str(host.base / "desktop.sock")
    before = {path: path.stat().st_ino for path in (host.reg, host.patch, host.base / "web.patch.yml")}
    assert install(host) == (True, False)
    assert host.calls == ["start"] and all(path.stat().st_ino == ino for path, ino in before.items())
    monkeypatch.setenv("CC_REMOTE_DSH_DESKTOP_SOCKET", "/manual/desktop")
    cfg = wrapper_config()
    assert cfg.dsh_desktop_socket == "/manual/desktop" and not cfg.dsh_handoff_socket
    monkeypatch.setattr(installer, "idle", AsyncMock())
    installer.restore(host.backup)
    installer.restore(host.backup)
    installer.idle.assert_awaited_once_with(DshDesktop(host.base / "web.sock"))
    assert host.calls == ["start", "stop"] and not host.active
    assert host.patch.read_bytes() == host.original and not host.reg.exists()
    assert not list(host.agents.iterdir())


def test_prepare_does_not_change_services_or_desktop(host):
    install(host, prepare=True)
    dsh_cli.command.assert_called_once_with(host.base, prepare=True, version=TESTED_DSH_VERSION)
    assert not host.calls and not list(host.agents.iterdir())
    assert host.patch.read_bytes() == host.original and not host.reg.exists()
    assert not host.backup.exists()
    install(host)
    dsh_cli.command.assert_called_with(host.base, prepare=False, version=TESTED_DSH_VERSION)


def test_existing_web_skips_cli_install(host):
    old_service(host)
    install(host, prepare=True)
    dsh_cli.command.assert_not_called()
    assert host.calls == [] and not host.reg.exists()


@pytest.mark.parametrize("version", [DSH_030_VERSION, TESTED_DSH_VERSION])
def test_lock_only_uses_integrity_pinned_registry_dependencies(version):
    manifest = json.loads((dsh_cli.LOCKS[version] / "package.json").read_bytes())
    packages = json.loads((dsh_cli.LOCKS[version] / "package-lock.json").read_bytes())["packages"]
    assert packages.pop("")["dependencies"] == manifest["dependencies"] == {
        "@deepseek-ai/dsh": version}
    for package in packages.values():
        assert package["resolved"].startswith("https://registry.npmjs.org/")
        assert package["integrity"].startswith("sha512-")
    for name in ("dsh", "dsh-agent", "dsh-llm", "dsh-tools", "dsh-web-app"):
        assert packages["node_modules/@deepseek-ai/" + name]["version"] == version


def test_reuse_compatible_cli_needs_no_download(tmp_path, monkeypatch):
    monkeypatch.setattr(dsh_cli.shutil, "which", lambda name: f"/opt/tools/{name}")
    monkeypatch.setattr(dsh_cli, "compatible", lambda node, cli, version: True)
    monkeypatch.setattr(dsh_cli, "download_node", Mock(side_effect=AssertionError))
    assert dsh_cli.command(tmp_path, prepare=True) == ("/opt/tools/node", str(Path("/opt/tools/dsh").resolve()))
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("missing", [True, False])
def test_private_cli_is_staged_once_and_never_fetched_while_stopped(tmp_path, monkeypatch, missing):
    monkeypatch.setattr(dsh_cli.platform, "machine", lambda: "arm64")
    monkeypatch.setattr(dsh_cli.shutil, "which", lambda name: None if missing else f"/old/{name}")
    monkeypatch.setattr(dsh_cli, "compatible", lambda node, cli, version: cli.is_file())
    def install_cli(stage, arch, version):
        assert arch == "arm64"
        (stage / dsh_cli.CLI).parent.mkdir(parents=True)
        (stage / dsh_cli.CLI).touch()
    fetch = Mock()
    monkeypatch.setattr(dsh_cli, "download_node", fetch)
    monkeypatch.setattr(dsh_cli, "install_packages", install_cli)
    with pytest.raises(dsh_cli.CliError, match="准备"):
        dsh_cli.command(tmp_path, prepare=False)
    fetch.assert_not_called()
    node, cli = dsh_cli.command(tmp_path, prepare=True)
    assert Path(node).is_relative_to(tmp_path) and Path(cli).is_file()
    for prepare in (False, True):
        assert dsh_cli.command(tmp_path, prepare=prepare) == (node, cli)
    fetch.assert_called_once()
    Path(cli).unlink()
    with pytest.raises(dsh_cli.CliError, match="已有"):
        dsh_cli.command(tmp_path, prepare=True)
    fetch.assert_called_once()


def test_bad_node_download_never_executes_or_publishes(tmp_path, monkeypatch):
    monkeypatch.setattr(dsh_cli.shutil, "which", lambda name: None)
    monkeypatch.setattr(dsh_cli.platform, "machine", lambda: "x86_64")
    def fake_download(argv, **kwargs):
        assert argv[-1].endswith("darwin-x64.tar.gz")
        Path(argv[-2]).write_bytes(b"unverified")
    monkeypatch.setattr(dsh_cli.subprocess, "run", fake_download)
    monkeypatch.setattr(dsh_cli, "install_packages", Mock(side_effect=AssertionError))
    with pytest.raises(dsh_cli.CliError, match="校验"):
        dsh_cli.command(tmp_path, prepare=True)
    assert not list(tmp_path.iterdir())


def test_failed_npm_install_drops_config_and_partial_files(tmp_path, monkeypatch):
    monkeypatch.setattr(dsh_cli.shutil, "which", lambda name: None)
    monkeypatch.setattr(dsh_cli.platform, "machine", lambda: "arm64")
    monkeypatch.setattr(dsh_cli, "download_node", Mock())
    monkeypatch.setenv("NPM_TOKEN", "PRIVATE-SENTINEL")
    monkeypatch.setenv("NODE_OPTIONS", "PRIVATE-SENTINEL")
    def fail(argv, *, env, **kwargs):
        assert "ci" in argv and "--ignore-scripts" in argv
        assert "PRIVATE-SENTINEL" not in str(env)
        assert env["npm_config_userconfig"] != env["npm_config_globalconfig"]
        raise subprocess.CalledProcessError(1, argv, stderr="PRIVATE-SENTINEL")
    monkeypatch.setattr(dsh_cli.subprocess, "run", fail)
    with pytest.raises(dsh_cli.CliError) as exc:
        dsh_cli.command(tmp_path, prepare=True)
    assert "PRIVATE-SENTINEL" not in str(exc.value)
    assert not list(tmp_path.iterdir())


def test_no_desktop_web_only_then_enable_desktop_without_restarting_web(host, monkeypatch):
    monkeypatch.setattr(installer, "desktop_installed", lambda _: False)
    assert install(host) == (False, False)
    assert host.patch.read_bytes() == host.original
    monkeypatch.setattr(installer, "desktop_installed", lambda _: TESTED_DSH_VERSION)
    host.backup = host.home / "second"
    assert install(host) == (True, False)
    assert host.calls == ["start"]
    assert host.patch.read_bytes() != host.original


@pytest.mark.parametrize("reason", ["paired", "other_host", "manual", "unexpected", "long_path", "symbolic"])
def test_no_ambiguous_or_unsafe_takeover(host, monkeypatch, reason):
    if reason == "paired":
        host.env["CC_REMOTE_DSH_CONNECTION_FILE"] = "/manual"
    elif reason == "other_host":
        monkeypatch.setattr(installer, "other_web_running", lambda: True)
    elif reason == "manual":
        host.env["CC_REMOTE_DSH_DESKTOP_SOCKET"] = "/manual"
    elif reason == "unexpected":
        (host.base / "web.sock").touch()
    elif reason == "long_path":
        host.state = host.home / ("x" * 105)
    else:
        host.patch.rename(host.home / "target")
        host.patch.symlink_to(host.home / "target")
    with pytest.raises((installer.SetupError, OSError)):
        install(host)
    assert host.calls == [] and host.patch.read_bytes() == host.original
    assert not host.reg.exists() and not host.backup.exists()


@pytest.mark.parametrize("error", ["busy", "two_jobs", "port", "wrong_home", "public_log"])
def test_existing_web_must_be_identified_and_idle(host, monkeypatch, error):
    old = old_service(host)
    if error == "two_jobs":
        (host.agents / "second.plist").write_bytes(old.read_bytes())
    elif error in {"port", "wrong_home"}:
        value = plistlib.loads(old.read_bytes())
        if error == "port":
            value["ProgramArguments"][-2] = "3081"
        else:
            value["EnvironmentVariables"]["DSH_HOME"] = "/elsewhere"
        old.write_bytes(plistlib.dumps(value))
    elif error == "public_log":
        (host.home / "old.log").chmod(0o644)
    before = old.read_bytes()
    idle = AsyncMock(side_effect=installer.SetupError("busy"))
    monkeypatch.setattr(installer, "idle", idle)
    with pytest.raises(installer.SetupError):
        install(host)
    assert idle.await_count == int(error == "busy")
    assert host.calls == [] and old.read_bytes() == before and host.active == {old}
    assert host.patch.read_bytes() == host.original and not host.reg.exists()


def test_rollback_keeps_manual_changes_and_does_not_steal_the_job(host):
    install(host)
    host.patch.write_text("edited from Desktop\n")
    with pytest.raises(installer.SetupError, match="变化"):
        installer.restore(host.backup)
    assert host.patch.read_text() == "edited from Desktop\n"
    assert host.calls == ["start"] and (host.backup / "changes.json").exists()


def test_failed_handshake_restores_previous_agent_and_original_overlay(host, monkeypatch):
    job = old_service(host)
    original = job.read_bytes()
    monkeypatch.setattr(installer, "idle", AsyncMock())
    monkeypatch.setattr(installer, "ready", AsyncMock(side_effect=DshError("metadata_required", "bad")))
    restart = AsyncMock()
    monkeypatch.setattr(installer, "restart_paired", restart)
    with pytest.raises(DshError):
        install(host)
    assert not host.reg.exists()
    assert (host.home / "old.yml").read_text() == "# keep\n"
    installer.restore(host.backup)
    assert host.calls == ["stop", "start", "stop"]
    restart.assert_awaited_once_with(job, host.home / "connection.json")
    assert job.read_bytes() == original and host.patch.read_bytes() == host.original


@pytest.mark.parametrize("kind", ["permissions", "same", "symlink", "missing", "malformed"])
def test_bad_registration_does_not_fall_through_to_paired_writer(host, monkeypatch, kind):
    monkeypatch.setenv("CC_REMOTE_DSH_CONNECTION_FILE", "/legacy")
    data = {"socket": "/desktop", "handoff_socket": "/web"}
    if kind == "same":
        data["socket"] = "/web"
    if kind == "missing":
        del data["socket"]
    host.reg.write_text("{" if kind == "malformed" else json.dumps(data))
    host.reg.chmod(0o644 if kind == "permissions" else 0o600)
    if kind == "symlink":
        host.reg.rename(host.home / "other")
        host.reg.symlink_to(host.home / "other")
    cfg = wrapper_config()
    assert not cfg.dsh_connection_file and not cfg.dsh_handoff_socket and not cfg.dsh_desktop_socket


@pytest.mark.asyncio
@pytest.mark.parametrize("pending", ["active", "input", "queue", "terminal", "job", "unknown"])
async def test_native_work_prevents_restart(monkeypatch, pending):
    client = AsyncMock()
    client.host_version.return_value = TESTED_DSH_VERSION
    client.list_sessions.return_value = [{"sessionId": "a", "running": pending == "active", "agentAvailable": True}]
    client.rpc.side_effect = [
        {"running": False, "queue": ["busy"] if pending == "queue" else [],
         "pendingInput": "question" if pending == "input" else None},
        [{"state": "running"}] if pending == "terminal" else [],
    ]
    jobs = [{"status": "stopping"}] if pending == "job" else []
    monkeypatch.setattr(installer, "DshClient", lambda _: client)
    monkeypatch.setattr(installer, "first", AsyncMock(return_value={
        "type": "error" if pending == "unknown" else "rows", "jobs": jobs}))
    with pytest.raises(installer.SetupError):
        await installer.idle(DshDesktop(Path("/web")))
    client.close.assert_awaited_once()


@pytest.mark.parametrize("code", ["invalid_connection", "disconnected", "metadata_required", "auth_required"])
@pytest.mark.asyncio
async def test_only_offline_desktop_is_pending(monkeypatch, code):
    monkeypatch.setattr(installer, "verify_handoff", AsyncMock())
    monkeypatch.setattr(installer, "verify", AsyncMock(side_effect=[None, DshError(code, "error")]))
    with pytest.raises(DshError):
        await installer.ready({"socket": "/desktop", "handoff_socket": "/web"})


@pytest.mark.parametrize(("answer", "previous", "pair", "enabled"), [
    ("y", "", "", "1"), ("", "", "", "1"), ("N", "", "", "0"), ("invalid\nno", "", "", "0"),
    ("y", "/existing", "", "0"), ("y", "", "automatic", "0"),
])
def test_first_pairing_prompt_defaults_to_yes_only_when_interactive(host, answer, previous, pair, enabled):
    source = (installer.ROOT / "deploy/install-wrapper.sh").read_text()
    block = source[source.index('  if [ "$system" = darwin ] && [ "$dsh_handoff"'):source.index('  pair_args=(pair "$relay")')]
    (host.home / "Applications/DeepSeek Harness.app").mkdir(parents=True)
    master, terminal = pty.openpty()
    try:
        os.write(master, (answer + "\n").encode())
        result = subprocess.run(["bash", "-eu", "-c", block + 'echo "enabled=$dsh_handoff"'],
                                stdin=terminal, text=True, capture_output=True, timeout=3,
                                env={"PATH": "/usr/bin:/bin", "system": "darwin", "previous": previous,
                                     "target_home": str(host.home), "pair_code": pair, "dsh_handoff": "0"})
        assert result.returncode == 0
        assert result.stdout.rstrip().endswith(f"enabled={enabled}")
        assert ("[Y/n]" in result.stdout) == (not previous and not pair)
        assert ("registry.npmjs.org" in result.stdout) == (not previous and not pair)
    finally:
        os.close(master)
        os.close(terminal)


def test_previous_desktop_chooses_its_own_cli_pin(host, monkeypatch):
    monkeypatch.setattr(installer, "desktop_installed", lambda _: DSH_030_VERSION)
    install(host, prepare=True)
    dsh_cli.command.assert_called_once_with(host.base, prepare=True, version=DSH_030_VERSION)


def test_unidentified_store_does_not_select_new_cli(host, monkeypatch):
    monkeypatch.setattr(installer, "desktop_installed", lambda _: None)
    (host.home / ".dsh/sessions").mkdir()
    with pytest.raises(installer.SetupError, match="已有 DSH 数据"):
        install(host, prepare=True)
    dsh_cli.command.assert_not_called()
    assert not host.calls and not host.reg.exists()


def test_web_dump_does_not_load_an_existing_home_or_disclose_overlay(tmp_path, monkeypatch):
    secret = "private-fixture-value"
    monkeypatch.setenv("DSH_HOME", str(tmp_path))

    def run(argv, **opts):
        home = opts["cwd"]
        assert home != tmp_path and opts["env"]["DSH_HOME"] == str(home / ".dsh")
        assert not (home / ".dsh/cordis.patch.yml").exists()
        assert not (home / ".dsh/profiles/web/cordis.patch.yml").exists()
        assert argv[-1] == "--dump-config" and secret not in str(argv)
        assert argv[-2].read_text() == secret
        assert opts["stdout"] == opts["stderr"] == subprocess.DEVNULL
        return SimpleNamespace(returncode=1)

    monkeypatch.setattr(installer.subprocess, "run", run)
    with pytest.raises(installer.SetupError, match="配置合并失败") as failure:
        installer.check_web_config("node", "cli", [""], "", secret)
    assert secret not in str(failure.value) and not list(tmp_path.iterdir())
