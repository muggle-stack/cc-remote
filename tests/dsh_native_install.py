"""Offline opt-in installer probe. Real Web processes, disposable HOME, no launchctl."""
import argparse
import json
import os
from pathlib import Path
import plistlib
import shutil
import signal
import socket
import subprocess
import tempfile
import time
from unittest.mock import patch

from cc_remote.config import wrapper_config
from cc_remote.wrapper.dsh_client import DshConnection
from cc_remote.wrapper.dsh_pair import save_connection
from deploy import install_dsh_handoff as setup


class Jobs:
    process = None

    def start(self, path):
        assert self.process is None
        payload = plistlib.loads(path.read_bytes())
        with open(payload["StandardOutPath"], "ab") as stream:
            self.process = subprocess.Popen(
                payload["ProgramArguments"], cwd=payload["WorkingDirectory"],
                env=payload["EnvironmentVariables"], stdout=stream,
                stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, start_new_session=True)

    def stop(self, _path):
        if self.process and self.process.poll() is None:
            os.killpg(self.process.pid, signal.SIGTERM)
            self.process.wait(timeout=10)
        self.process = None

    def loaded(self, _path):
        return self.process is not None and self.process.poll() is None


def exercise(home, installation, upgrade):
    jobs = Jobs()
    modules = installation / "node_modules"
    version = json.loads((modules / "@deepseek-ai/dsh/package.json").read_bytes())["version"]
    (home / "node_modules").symlink_to(modules, target_is_directory=True)
    profile = home / ".dsh/profiles/web"
    profile.mkdir(parents=True)
    shutil.copyfile(setup.ROOT / "tests/fixtures/dsh/scripted-adapter.mjs", home / "offline.mjs")
    (profile / "cordis.patch.yml").write_text(f"""- id: llm-deepseek
  disabled: true
- id: llm-pi-ai
  disabled: true
- insert:
    - id: offline-model
      name: {home}/offline.mjs
""")
    agents = home / "Library/LaunchAgents"
    agents.mkdir(parents=True)
    wrapper = agents / "wrapper.plist"
    env = {"HOME": str(home), "PATH": str(modules / ".bin") + ":" + os.environ["PATH"],
           "DSH_HOME": str(home / ".dsh")}
    args = ["setup", "--wrapper-plist", str(wrapper), "--backup", str(home / "backup")]
    desktop = profile.parent / "desktop/cordis.patch.yml"
    desktop.parent.mkdir()
    desktop.write_text("# existing desktop settings\n[]\n")
    previous = None
    with patch.dict(os.environ, env, clear=True), patch.multiple(
        setup, start=jobs.start, stop=jobs.stop, loaded=jobs.loaded, other_web_running=lambda: False,
        desktop_installed=lambda _: version), patch.object(setup.sys, "argv", args):
        try:
            if upgrade:
                old = home / "old.patch.yml"
                old.write_text(f"- insert:\n    - id: cc-remote-metadata\n      name: {setup.ROOT}/integrations/dsh/cc-remote.mjs\n")
                with socket.socket() as sock:
                    sock.bind(("127.0.0.1", 0))
                    port = sock.getsockname()[1]
                service = agents / "org.test.cc-remote-dsh.plist"
                log = home / "private.log"
                log.touch(mode=0o600)
                previous = plistlib.dumps({
                    "Label": service.stem, "WorkingDirectory": str(home), "RunAtLoad": True,
                    "EnvironmentVariables": env, "StandardOutPath": str(log),
                    "ProgramArguments": [shutil.which("node"), str(modules / ".bin/dsh"),
                                         "--profile", "web", "--patch", str(old),
                                         "--host", "127.0.0.1", "--port", str(port), "--no-open"],
                })
                service.write_bytes(previous)
                jobs.start(service)
                deadline = time.monotonic() + 20
                while not any(line.startswith("dsh web: http:") for line in log.read_text().splitlines()):
                    assert time.monotonic() < deadline and jobs.loaded(service)
                    time.sleep(.1)
                url = next(line.split(" ", 2)[2] for line in log.read_text().splitlines()
                           if line.startswith("dsh web: http:"))
                control = home / "control.json"
                save_connection(DshConnection.from_launch_url(url), control)
                env = {**env, "CC_REMOTE_DSH_CONNECTION_FILE": str(control)}
            if upgrade:
                wrapper.write_bytes(plistlib.dumps({"EnvironmentVariables": env}))
            before = jobs.process
            with patch.object(setup.sys, "argv", args[:-2] + ["--prepare"]):
                assert setup.main() == 0
                assert jobs.process is before and not (home / "backup").exists()
                assert desktop.read_text() == "# existing desktop settings\n[]\n"
            if not upgrade:
                assert not wrapper.exists()
                wrapper.write_bytes(plistlib.dumps({"EnvironmentVariables": env}))
            if not upgrade:
                desktop.write_text("- id: broken\n  config: [PRIVATE-SENTINEL\n")
                try:
                    setup.main()
                except setup.SetupError as error:
                    assert "PRIVATE-SENTINEL" not in str(error)
                else:
                    raise AssertionError("invalid YAML accepted")
                assert not jobs.process and "PRIVATE-SENTINEL" in desktop.read_text()
                desktop.write_text("# existing desktop settings\n[]\n")
                print("PASS invalid YAML stayed private and blocked startup")
            assert setup.main() == 0
            cfg = wrapper_config()
            assert cfg.dsh_handoff_version == version
            assert Path(cfg.dsh_handoff_socket).is_socket()
            assert cfg.dsh_desktop_socket and not Path(cfg.dsh_desktop_socket).exists()
            pid = jobs.process.pid
            journal = home / "backup/changes.json"
            before = journal.read_bytes()
            with patch.object(setup.sys, "argv", args + ["--check"]):
                assert setup.main() == 0 and jobs.process.pid == pid
                assert journal.read_bytes() == before
            with patch.object(setup.sys, "argv", args[:-2]):
                assert setup.main() == 0 and jobs.process.pid == pid
            with patch.object(setup.sys, "argv", args + ["--restore"]):
                assert setup.main() == 0
            assert desktop.read_text() == "# existing desktop settings\n[]\n"
            assert not wrapper_config().dsh_handoff_socket
            if upgrade:
                assert service.read_bytes() == previous and jobs.loaded(service)
                assert DshConnection.load(control) != DshConnection.from_launch_url(url)
            else:
                assert not jobs.process
            print("PASS", "upgrade and fresh pairing on rollback" if upgrade else "first install and rollback")
        finally:
            jobs.stop(None)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--installation", required=True, type=Path)
    installation = parser.parse_args().installation.resolve()
    for upgrade in (False, True):
        with tempfile.TemporaryDirectory(dir="/tmp", prefix="dsi-") as tmp:
            exercise(Path(tmp).resolve(), installation, upgrade)
