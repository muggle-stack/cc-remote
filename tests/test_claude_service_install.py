"""Validate service syntax with the system manager that consumes it."""

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from deploy import claude_service_upgrade
from deploy.install_claude_service import unit_text


@pytest.mark.parametrize("disappears", [True, False])
def test_wait_for_launchd_to_release_label(monkeypatch, tmp_path, disappears):
    upgrade = claude_service_upgrade
    monkeypatch.setattr(upgrade.sys, "platform", "darwin")
    tmp_path.chmod(0o700)
    service = upgrade.Service(str(tmp_path / "service.sock"))
    states = iter([41, 0, None] if disappears else [41])
    monkeypatch.setattr(service, "pid", lambda: next(states, 0))
    now = [0.0]
    monkeypatch.setattr(upgrade.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(upgrade.time, "sleep", lambda delay: now.__setitem__(0, now[0] + delay))
    commands = []

    def manager(*args):
        commands.append(args)
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(upgrade, "manager", manager)
    if disappears:
        service.stop()
        assert now[0] == 0.5
    else:
        with pytest.raises(upgrade.MigrationError, match="stop could not be verified"):
            service.stop()
        assert now[0] == 30
    assert commands == [("bootout", service.label)]


def test_systemd_stop_allows_the_manager_to_finish(monkeypatch):
    from cc_remote.wrapper import codex_service

    upgrade = claude_service_upgrade
    monkeypatch.setattr(upgrade.sys, "platform", "linux")
    monkeypatch.setattr(codex_service, "user_manager_environment", lambda: {})
    monkeypatch.setattr(upgrade.subprocess, "run", lambda argv, **kwargs: kwargs["timeout"])
    assert upgrade.manager("stop", upgrade.UNIT) > 90
    assert upgrade.manager("show", upgrade.UNIT) == 20


@pytest.mark.skipif(sys.platform != "linux" or not shutil.which("systemd-analyze"),
                    reason="systemd unit verification requires Linux")
def test_service_unit_with_spaces_is_accepted_by_systemd(tmp_path):
    source = tmp_path / "release with spaces"
    source.mkdir()
    state = tmp_path / "state with spaces"
    state.mkdir()
    unit = tmp_path / "claude-test.service"
    unit.write_text(unit_text(source, state))
    result = subprocess.run(["systemd-analyze", "verify", str(unit)],
                            capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("platform", ["darwin", "linux"])
@pytest.mark.parametrize("failure", [None, "new-handshake", "new-exited", "old-busy"])
def test_upgrade_preserves_service_binding_and_restores_original_runtime(tmp_path, monkeypatch, platform, failure):
    old = tmp_path / "old release"
    target = tmp_path / "new release"
    socket = tmp_path / "private" / "service.sock"
    socket.parent.mkdir(mode=0o700)
    monkeypatch.setattr(claude_service_upgrade.sys, "platform", platform)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    service = claude_service_upgrade.Service(str(socket))
    service.path.parent.mkdir(parents=True)
    old_definition = service.definition(old)
    service.path.write_bytes(old_definition)
    pid, runtime, registered = 1, old, True
    calls = []

    def manager(*args):
        nonlocal pid, runtime, registered
        if args[0] == "print":
            if not registered:
                return subprocess.CompletedProcess(args, 113, stdout="")
            stdout = f"\tpath = {service.path}\n\tpid = {pid}\n"
        elif args[0] == "show":
            stdout = f"LoadState=loaded\nMainPID={pid}\nFragmentPath={service.path}\nDropInPaths=\n"
        elif args[0] in {"bootout", "stop"}:
            calls.append("stop")
            if platform == "darwin":
                registered = False
            pid, stdout = 0, ""
        elif args[0] in {"bootstrap", "start"}:
            if platform == "darwin":
                assert not registered
                registered = True
            runtime = old if service.path.read_bytes() == old_definition else target
            calls.append("start")
            pid, stdout = (0 if runtime == target and failure == "new-exited" else 2), ""
        else:
            assert args[0] == "daemon-reload"
            stdout = ""
        return subprocess.CompletedProcess(args, 0, stdout=stdout)

    monkeypatch.setattr(claude_service_upgrade, "manager", manager)
    monkeypatch.setattr(claude_service_upgrade.Service, "probe",
                        lambda self, source, sdk, *, pid, require_idle=False:
                        source == runtime and pid > 0 and not (require_idle and failure == "old-busy"))

    def wait(_self, source, _sdk):
        if failure in {"new-handshake", "new-exited"} and source == target:
            raise claude_service_upgrade.MigrationError("new service failed readiness")
        assert runtime == source

    monkeypatch.setattr(claude_service_upgrade.Service, "wait", wait)
    current = {"socket": str(socket), "source": str(old), "pid": 1, "sdk": "0.2.174"}
    if failure == "old-busy":
        with pytest.raises(claude_service_upgrade.MigrationError, match="unfinished work"):
            claude_service_upgrade.migrate("switch", current, target, "0.2.184")
        claude_service_upgrade.migrate("restore", current, target, "0.2.184")
        assert calls == [] and service.path.read_bytes() == old_definition
    elif failure in {"new-handshake", "new-exited"}:
        with pytest.raises(claude_service_upgrade.MigrationError, match="failed readiness"):
            claude_service_upgrade.migrate("switch", current, target, "0.2.184")
        claude_service_upgrade.migrate("restore", current, target, "0.2.184")
        claude_service_upgrade.migrate("restore", current, target, "0.2.184")
        assert calls == (["stop", "start", "start"] if platform == "linux" and failure == "new-exited"
                         else ["stop", "start", "stop", "start"])
        assert service.path.read_bytes() == old_definition
    else:
        claude_service_upgrade.migrate("plan", current, target, "0.2.184")
        assert calls == []
        claude_service_upgrade.migrate("switch", current, target, "0.2.184")
        claude_service_upgrade.migrate("verify", current, target, "0.2.184")
        assert calls == ["stop", "start"]
        assert service.path.read_bytes() == service.definition(target)


def test_independent_user_units_share_xdg_root_and_migration_binding(tmp_path, monkeypatch):
    from deploy import install_claude_service as claude, install_gemini_service as gemini

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", "relative")
    assert gemini.unit_destination(tmp_path).parent == tmp_path / ".config/systemd/user"
    root = tmp_path / "custom config"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(root))
    unit = root / "systemd/user" / claude.UNIT
    assert gemini.unit_destination(tmp_path).parent == unit.parent
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    socket = str(private / "service.sock")
    assert claude_service_upgrade.Service(socket).path == unit
    monkeypatch.delenv("XDG_CONFIG_HOME")
    unit.parent.mkdir(parents=True)
    unit.write_bytes(b"test")
    result = subprocess.CompletedProcess([], 0, stdout=f"LoadState=loaded\nMainPID=7\nFragmentPath={unit}\n")
    monkeypatch.setattr(claude_service_upgrade, "manager", lambda *a: result)
    service = claude_service_upgrade.Service(socket)
    assert service.pid() == 7 and service.path == unit and service.matches(b"test")
    result.stdout = result.stdout.replace("custom config", "different")
    with pytest.raises(claude_service_upgrade.MigrationError):
        service.pid()


@pytest.mark.parametrize("explicit", [False, True])
def test_upgrade_pins_real_unit_directory_but_refuses_symlink_leaf(tmp_path, monkeypatch, explicit):
    from deploy.claude_service_upgrade import UNIT, Service, MigrationError

    monkeypatch.setattr(sys, "platform", "linux")
    home = tmp_path.resolve()
    monkeypatch.setenv("HOME", str(home))
    alias, actual = home / "config", home / "actual"
    alias.symlink_to(actual, target_is_directory=True)
    if explicit:
        monkeypatch.setenv("XDG_CONFIG_HOME", str(alias))
    else:
        monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    unit = actual / "systemd/user" / UNIT
    unit.parent.mkdir(parents=True)
    unit.write_bytes(b"managed")
    private = home / "private"
    private.mkdir(mode=0o700)
    service = Service(str(private / "service.sock"))
    fragment = unit if explicit else alias / "systemd/user" / UNIT
    result = subprocess.CompletedProcess([], 0, stdout=f"LoadState=loaded\nMainPID=9\nFragmentPath={fragment}\n")
    monkeypatch.setattr(claude_service_upgrade, "manager", lambda *a: result)
    assert service.pid() == 9 and service.path == unit and service.matches(b"managed")
    result.stdout = result.stdout.replace(str(fragment), str(alias / "systemd/user" / UNIT))
    assert service.pid() == 9
    unit.rename(actual / "other")
    unit.symlink_to(actual / "other")
    with pytest.raises(MigrationError):
        service.pid()
    unit.unlink()
    alias.unlink()
    alias.symlink_to(home / "unrecognized", target_is_directory=True)
    with pytest.raises(MigrationError):
        service.pid()


@pytest.mark.parametrize("step", ["show", "daemon-reload"])
def test_failed_claude_registration_can_be_retried(tmp_path, monkeypatch, step):
    from deploy import install_claude_service as installer

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    state = tmp_path / "state"
    unit = installer.user_unit(installer.UNIT)

    def fail(args, **kwargs):
        if args[2] == step:
            raise subprocess.CalledProcessError(1, args)

    monkeypatch.setattr(subprocess, "run", fail)
    with pytest.raises(subprocess.CalledProcessError):
        installer.install(tmp_path, state)
    assert not unit.exists()
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: None)
    installer.install(tmp_path, state)
    assert unit.read_text() == installer.unit_text(tmp_path, state)
    with pytest.raises(RuntimeError, match="existing Claude service"):
        installer.install(tmp_path, state)
    assert unit.is_file()


@pytest.mark.parametrize("changed", ["replace", "edit"])
def test_failed_reload_preserves_concurrent_claude_definition(tmp_path, monkeypatch, changed):
    from deploy import install_claude_service as installer

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    unit = installer.user_unit(installer.UNIT)

    def fail(args, **kwargs):
        if args[2] == "daemon-reload":
            if changed == "replace":
                unit.unlink()
            unit.write_text("managed elsewhere")
            raise subprocess.CalledProcessError(1, args)

    monkeypatch.setattr(subprocess, "run", fail)
    with pytest.raises(subprocess.CalledProcessError):
        installer.install(tmp_path, tmp_path / "state")
    assert unit.read_text() == "managed elsewhere"
