"""Installers remove files a release never uses."""
import importlib.util
import os
from pathlib import Path
import subprocess
import sys
import pytest


def _slim():
    path = Path(__file__).parents[1] / "deploy" / "slim_release.py"
    spec = importlib.util.spec_from_file_location("slim_release", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _release(root: Path) -> Path:
    package = root / ".venv/lib/python3.13/site-packages/claude_agent_sdk"
    (package / "_bundled").mkdir(parents=True)
    (package / "_bundled/claude").write_bytes(b"x" * 100_000)
    (package / "__init__.py").write_text("VALUE = 1\n" * 10_000)
    (root / ".venv/lib/python3.13/site-packages/native.so").write_bytes(b"n" * 100_000)
    (root / "cc_remote").mkdir()
    (root / "cc_remote/__init__.py").write_text("VALUE = 2\n")
    (root / "bin").mkdir()
    (root / "bin/uv").write_bytes(b"u" * 100_000)
    return root


def test_trim_drops_the_bundled_cli_and_precompiles(tmp_path):
    release = _release(tmp_path / "release")
    assert _slim().main(["trim", str(release)]) == 0
    assert not list(release.rglob("_bundled/claude"))
    assert list((release / "cc_remote/__pycache__").glob("*.pyc"))
    assert list(release.glob(".venv/lib/*/site-packages/claude_agent_sdk/__pycache__/*.pyc"))


def _driver(release: Path, payload: bytes) -> Path:
    driver = release / ".venv/lib/python3.13/site-packages/playwright/driver"
    driver.mkdir(parents=True)
    (driver / "node").write_bytes(payload)
    (driver / "node").chmod(0o755)
    return driver / "node"


@pytest.mark.skipif(os.name != "posix", reason="POSIX launcher")
@pytest.mark.parametrize("system", ["v22.1.0", "v18.0.0", None])
def test_playwright_node_still_runs_with_or_without_a_system_node(tmp_path, system):
    release = _release(tmp_path / "release")
    original = b"#!/bin/sh\necho bundled \"$@\"\n#" + b"n" * 100_000 + b"\n"
    node = _driver(release, original)
    slim = _slim()
    assert slim.compress_driver_node(release) > 90_000
    assert slim.compress_driver_node(release) == 0
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path / "home")}
    launcher = node.read_text()
    # Point the fixed system locations at a fixture, or at nothing.
    fixture = tmp_path / "node"
    if system:
        fixture.write_text(f'#!/bin/sh\n[ "$1" = --version ] && echo {system} && exit\necho system "$@"\n')
        fixture.chmod(0o755)
    node.write_text(launcher.replace(
        "/usr/bin/node /usr/local/bin/node /opt/homebrew/bin/node", str(fixture)))
    expected = "system" if system == "v22.1.0" else "bundled"
    for _ in range(2):  # the second call reuses the unpacked copy
        run = subprocess.run([node, "cli.js"], env=env, capture_output=True, text=True)
        assert run.returncode == 0, run.stderr
        assert run.stdout.split() == [expected, "cli.js"]
    unpacked = list((tmp_path / "home/.cache/cc-remote").glob("node-*"))
    assert [p.read_bytes() for p in unpacked] == ([original] if expected == "bundled" else [])


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux runtimes only")
@pytest.mark.parametrize("linked", [False, True])
def test_only_a_private_static_runtime_is_pruned(tmp_path, linked):
    slim = _slim()
    release = tmp_path / "app/releases/r1"
    runtime = tmp_path / "app/runtimes/cpython"
    release.mkdir(parents=True)
    for name in ("bin", "lib/tcl9.0", "lib/python3.13/idlelib", "lib/python3.13/json"):
        (runtime / name).mkdir(parents=True)
    (runtime / "bin/python3").write_bytes(b"ELF libpython3.so" if linked else b"ELF static")
    (runtime / "lib/libpython3.13.so.1.0").write_bytes(b"x" * 10)
    (runtime / "lib/tcl9.0/init.tcl").write_bytes(b"x" * 10)
    (runtime / "lib/python3.13/idlelib/a.py").write_bytes(b"x" * 10)

    assert slim.private_runtime(release, runtime) == runtime
    assert slim.private_runtime(release, tmp_path / "usr") is None
    assert slim.prune_runtime(runtime) == (0 if linked else 10)
    assert (runtime / "lib/libpython3.13.so.1.0").exists() is linked
    assert (runtime / "lib/tcl9.0/init.tcl").is_file()
    assert (runtime / "lib/python3.13/idlelib/a.py").is_file()


def test_a_runtime_this_user_cannot_write_is_left_alone(tmp_path, monkeypatch):
    slim = _slim()
    release = tmp_path / "releases" / "one"
    runtime = tmp_path / "runtimes" / "cpython"
    (runtime / "lib").mkdir(parents=True)
    release.mkdir(parents=True)
    assert slim.private_runtime(release, runtime) == runtime

    monkeypatch.setattr(slim.os, "access", lambda path, mode: False)
    assert slim.private_runtime(release, runtime) is None
