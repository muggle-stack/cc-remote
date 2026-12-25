"""Memory and disk footprint: idle release, state compaction, release slimming."""
import importlib.util
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from cc_remote.protocol import Query, SetModel, StateEvent, ToolUse
from cc_remote.wrapper import footprint
from cc_remote.wrapper import machine as machine_module
from cc_remote.wrapper.ringbuffer import RingBuffer
from tests.test_multisession import _mk_ctx, _mk_machine

HOUR = 3600.0


def _slim():
    path = Path(__file__).parents[1] / "deploy" / "slim_release.py"
    spec = importlib.util.spec_from_file_location("slim_release", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _claude(machine, name="idle"):
    machine.cfg.claude_idle_release_minutes = 60
    ctx = _mk_ctx(name, f"{name}-session")
    ctx.engine = "claude"
    ctx.sdk = SimpleNamespace(disconnect=AsyncMock())
    machine.sessions[name] = ctx
    return ctx


@pytest.mark.asyncio
async def test_idle_claude_process_is_released_only_after_the_full_window():
    machine, _ = _mk_machine()
    ctx = _claude(machine)
    viewed = _claude(machine, "viewed")
    machine.focused_sid = viewed.key
    await machine._release_idle_claude_processes(0.0)  # clock starts
    await machine._release_idle_claude_processes(HOUR - 1)
    assert ctx.key in machine.sessions
    await machine._release_idle_claude_processes(HOUR)
    assert ctx.key not in machine.sessions and viewed.key in machine.sessions
    ctx.sdk.disconnect.assert_awaited_once()
    exited, cwd = machine._released_claude_sessions[ctx.key]
    assert exited.result() is True and cwd == ctx.cwd
    await machine._command_scheduler.close()


@pytest.mark.asyncio
async def test_new_traffic_restarts_the_idle_window():
    machine, _ = _mk_machine()
    ctx = _claude(machine)
    for now in (0.0, 60.0):
        await machine._release_idle_claude_processes(now)
    ctx.next_seq()
    await machine._release_idle_claude_processes(HOUR + 60.0)
    await machine._release_idle_claude_processes(HOUR + 120.0)
    assert ctx.key in machine.sessions
    await machine._command_scheduler.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("protected", [
    "running", "queue", "timer", "codex", "broker", "service", "disabled",
])
async def test_idle_release_leaves_processes_it_cannot_safely_recreate(protected):
    machine, _ = _mk_machine()
    ctx = _claude(machine)
    if protected == "running":
        ctx.state = "running"
    elif protected == "queue":
        ctx.queued_queries.append(Query(prompt="queued", msg_id="pending"))
    elif protected == "timer":
        ctx.claude_holds_process_state = True
    elif protected == "codex":
        ctx.engine = "codex"
    elif protected == "broker":
        ctx.sdk.is_claude_broker = True
    elif protected == "service":
        machine.cfg.claude_service_socket = "/run/claude.sock"
    else:
        machine.cfg.claude_idle_release_minutes = 0
    for now in (0.0, 60.0, 10 * HOUR):
        await machine._release_idle_claude_processes(now)
    assert machine.sessions[ctx.key] is ctx
    ctx.sdk.disconnect.assert_not_awaited()
    await machine._command_scheduler.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("tool,arguments,held", [
    ("CronCreate", {}, True),
    ("ScheduleWakeup", {}, True),
    ("Monitor", {}, True),
    ("Bash", {"command": "serve", "run_in_background": True}, True),
    ("Bash", {"command": "ls"}, False),
    ("Read", {"file_path": "/tmp/x"}, False),
])
async def test_tools_that_live_inside_the_process_pin_it(tool, arguments, held):
    machine, _ = _mk_machine()
    ctx = _claude(machine)
    await machine._emit(ctx, ToolUse(
        message_id="m", tool_use_id="t", tool=tool, input=arguments))
    assert ctx.claude_holds_process_state is held
    await machine._command_scheduler.close()


@pytest.mark.asyncio
async def test_session_control_resumes_a_released_session(monkeypatch):
    machine, _ = _mk_machine()
    _claude(machine)
    resumed = AsyncMock(return_value=None)
    monkeypatch.setattr(machine, "_resume_released_claude_session", resumed)
    for now in (0.0, 60.0, 2 * HOUR):
        await machine._release_idle_claude_processes(now)
    await machine._handle(SetModel(sid="idle", model="claude-sonnet-5"))
    resumed.assert_awaited_once_with("idle")
    await machine._command_scheduler.close()


class _FreshClaude:
    permission_mode = "bypassPermissions"
    effort = applied_effort = model = None

    def __init__(self, *_args, **_kwargs):
        pass

    @staticmethod
    def preflight(_binary):
        return None

    async def connect(self, **_kwargs):
        return None

    async def disconnect(self):
        return None


@pytest.mark.asyncio
async def test_resumed_session_continues_its_event_sequence(monkeypatch, tmp_path):
    # A browser drops events at or below the last sequence it saw.
    machine, _ = _mk_machine()
    ctx = _claude(machine)
    machine.sessions.pop(ctx.key)
    ctx.key = ctx.session_id  # a resident session is pooled under its wire id
    machine.sessions[ctx.key] = ctx
    ctx.seq = 41
    await machine._detach_idle_session(ctx.key)
    monkeypatch.setattr(machine_module, "SdkHandle", _FreshClaude)
    monkeypatch.setattr(machine_module, "get_session_info",
                        lambda *_a, **_k: SimpleNamespace(cwd=str(tmp_path)))

    resumed = await machine._spawn(
        resume_id=ctx.session_id, cwd=str(tmp_path), preload_history=False)

    await machine._emit(resumed, StateEvent(state="running"))
    assert resumed.buffer.tail_seq == resumed.seq > 41
    await machine._command_scheduler.close()


def test_resumed_ring_reports_only_what_the_viewer_missed():
    ring = RingBuffer(8, 4096)
    ring.resume_after(41)
    kwargs = dict(cc_session_id="s", state="idle")
    current = ring.replay_from(41, **kwargs)
    assert [frame.type for frame in current] == ["replay_start", "replay_end"]
    assert not current[0].truncated and current[-1].to_seq == 41
    assert ring.replay_from(12, **kwargs)[0].truncated


@pytest.mark.asyncio
@pytest.mark.parametrize("low,released", [(True, True), (False, False)])
async def test_low_memory_shortens_the_idle_window(monkeypatch, low, released):
    machine, _ = _mk_machine()
    ctx = _claude(machine)
    monkeypatch.setattr(machine_module, "memory_is_low", lambda: low)
    for now in (0.0, 5 * 60.0):
        await machine._release_idle_claude_processes(now)
    assert (ctx.key not in machine.sessions) is released
    await machine._command_scheduler.close()


@pytest.mark.parametrize("available,low", [(100, True), (600, False), (None, False)])
def test_memory_pressure_comes_from_meminfo(monkeypatch, tmp_path, available, low):
    meminfo = tmp_path / "meminfo"
    if available is not None:
        meminfo.write_text(f"MemTotal: 1000 kB\nMemAvailable: {available} kB\n")
    monkeypatch.setattr(footprint, "_MEMINFO", meminfo)
    assert footprint.memory_is_low() is low


def _database(path: Path, rows: int, keep: int) -> None:
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA journal_mode=WAL")
    with connection:
        connection.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, body BLOB)")
        connection.executemany(
            "INSERT INTO t VALUES (?, zeroblob(65536))", [(i,) for i in range(rows)])
    with connection:
        connection.execute("DELETE FROM t WHERE id >= ?", (keep,))
    connection.close()


def test_compaction_reclaims_mostly_empty_databases_only(tmp_path):
    (tmp_path / "session-artifacts").mkdir()
    empty = tmp_path / "history-index.sqlite3"
    nested = tmp_path / "session-artifacts" / "index.sqlite3"
    full = tmp_path / "turn-changes.sqlite3"
    _database(empty, 200, 10)
    _database(nested, 200, 0)
    _database(full, 200, 200)
    (tmp_path / "damaged.sqlite3").write_bytes(b"not a database" * 500_000)
    before = full.stat().st_size

    assert footprint.compact_databases(tmp_path) > 20 * 1024 * 1024
    assert empty.stat().st_size < 2 * 1024 * 1024
    assert nested.stat().st_size < 1024 * 1024
    assert full.stat().st_size == before
    connection = sqlite3.connect(empty)
    assert connection.execute("SELECT count(*) FROM t").fetchone() == (10,)
    connection.close()
    assert footprint.compact_databases(tmp_path / "missing") == 0


def test_compaction_skips_a_database_in_use(tmp_path):
    path = tmp_path / "history-index.sqlite3"
    _database(path, 200, 0)
    writer = sqlite3.connect(path, isolation_level=None)
    writer.execute("BEGIN IMMEDIATE")
    try:
        assert footprint.compact_databases(tmp_path) == 0
    finally:
        writer.execute("ROLLBACK")
        writer.close()


def test_allocator_keeps_an_operators_explicit_limits(monkeypatch):
    calls = []
    libc = SimpleNamespace(mallopt=lambda *args: calls.append(args))
    monkeypatch.setattr(footprint, "_glibc", lambda: libc)
    monkeypatch.setenv("MALLOC_ARENA_MAX", "8")
    monkeypatch.setenv("GLIBC_TUNABLES", "glibc.malloc.trim_threshold=131072")
    monkeypatch.delenv("MALLOC_MMAP_THRESHOLD_", raising=False)
    assert footprint.configure_allocator() is True
    assert calls == [(footprint._M_MMAP_THRESHOLD, footprint._THRESHOLD_BYTES)]
    monkeypatch.setattr(footprint, "_glibc", lambda: None)
    assert footprint.configure_allocator() is False
    footprint.release_free_memory()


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


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux releases only")
def test_share_links_identical_binaries_but_never_sources(tmp_path):
    previous, release = _release(tmp_path / "old"), _release(tmp_path / "new")
    changed = release / "bin/uv"
    changed.write_bytes(b"v" * 100_000)
    library = ".venv/lib/python3.13/site-packages/native.so"
    source = ".venv/lib/python3.13/site-packages/claude_agent_sdk/__init__.py"

    saved = _slim().share_identical_files(release, previous)

    assert saved == 200_000  # the library and the bundled binary
    assert os.path.samefile(release / library, previous / library)
    assert not os.path.samefile(release / source, previous / source)
    assert changed.read_bytes() == b"v" * 100_000
    assert (previous / "bin/uv").read_bytes() == b"u" * 100_000
    assert not list(release.rglob("*.share"))
    assert _slim().share_identical_files(release, release) == 0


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
