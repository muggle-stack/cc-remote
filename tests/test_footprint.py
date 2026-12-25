"""Memory and disk footprint: idle release, state compaction, release slimming."""
import importlib.util
import os
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from cc_remote.protocol import Query, SetModel, ToolUse
from cc_remote.wrapper import footprint
from tests.test_multisession import _mk_ctx, _mk_machine

HOUR = 3600.0


def _slim():
    path = Path(__file__).parents[1] / "deploy" / "slim_release.py"
    spec = importlib.util.spec_from_file_location("slim_release", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _claude(machine, name="idle"):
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
