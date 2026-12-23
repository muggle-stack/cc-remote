"""Zero-token tests for Codex external-terminal ownership detection."""
from __future__ import annotations
from unittest.mock import AsyncMock

import asyncio
import ctypes
import json
import os
import select
import shutil
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from cc_remote.protocol import (
    MAX_SAFE_WIRE_INTEGER,
    History,
    Query,
    SessionActivity,
    Takeover,
)
from cc_remote.wrapper import machine as machine_module
from cc_remote.wrapper import codex_external
from cc_remote.wrapper.codex_external import (
    CodexTuiLogTracker, HolderScan, ProcessIdentity,
    _darwin_writable_rollout_holders,
    codex_app_server_client_socket, codex_app_server_proxy_socket,
    parse_turn_markers,
    writable_rollout_holders,
)
from cc_remote.wrapper.process_scan import (
    _darwin_needs_engine_argv,
    _parse_darwin_procargs,
    process_command,
    process_command_environment_value,
    process_environment_value,
    process_identity,
)
from tests.test_multisession import _mk_ctx, _mk_machine


def _event(kind: str, turn_id: str) -> bytes:
    return (json.dumps({
        "type": "event_msg",
        "payload": {"type": kind, "turn_id": turn_id},
    }) + "\n").encode()


def _fake_process(root: Path, pid: int, start: int, *, tty: int = 0,
                  cmdline: tuple[str, ...] = (), cwd: Path | None = None,
                  ppid: int = 0) -> Path:
    proc = root / str(pid)
    (proc / "fd").mkdir(parents=True)
    (proc / "fdinfo").mkdir()
    # /proc/<pid>/stat fields after comm start at field 3; starttime is field 22.
    fields = ["S"] + ["0"] * 18 + [str(start)] + ["0"] * 4
    fields[1] = str(ppid)
    fields[4] = str(tty)
    (proc / "stat").write_text(f"{pid} (codex) " + " ".join(fields))
    if cmdline:
        (proc / "cmdline").write_bytes(
            b"\0".join(arg.encode() for arg in cmdline) + b"\0")
    if cwd is not None:
        (proc / "cwd").symlink_to(cwd)
    return proc


def _fake_fd(proc: Path, fd: int, target: Path, flags: int) -> None:
    (proc / "fd" / str(fd)).symlink_to(target)
    (proc / "fdinfo" / str(fd)).write_text(f"flags:\t0{flags:o}\n")


def _codex_log_db(path: Path) -> sqlite3.Connection:
    db = sqlite3.connect(path)
    db.execute(
        "CREATE TABLE logs ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, target TEXT NOT NULL, "
        "feedback_log_body TEXT, process_uuid TEXT, thread_id TEXT)"
    )
    return db


def _log(db: sqlite3.Connection, target: str, body: str,
         *, process_uuid: str = "host-1") -> None:
    db.execute(
        "INSERT INTO logs(target, feedback_log_body, process_uuid, thread_id) "
        "VALUES (?, ?, ?, NULL)",
        (target, body, process_uuid),
    )
    db.commit()


def _watch(path: Path) -> dict:
    st = path.stat()
    return {
        "path": str(path), "size": st.st_size,
        "file_id": (st.st_dev, st.st_ino), "engine": "codex",
        "external_ts": 0.0, "flagged": False, "external": False,
        "holders": set(), "writers": set(), "active_external_turns": {},
        "pending_wrapper_turns": {}, "takeover_holders": set(),
        "takeover_interactive_holders": set(),
        "partial": b"",
    }


def test_codex_app_server_proxy_socket_requires_one_absolute_socket(
    monkeypatch,
):
    identity = ProcessIdentity(99, 123)

    def socket_for(args: tuple[bytes, ...] | None) -> str | None:
        monkeypatch.setattr(
            "cc_remote.wrapper.codex_external.process_command",
            lambda exact_identity: args if exact_identity == identity else None,
        )
        return codex_app_server_proxy_socket(identity)

    expected = str(Path("/tmp/codex-stack.sock").resolve())
    assert socket_for((
        b"/usr/local/bin/codex", b"app-server", b"proxy",
        b"--sock", b"/tmp/codex-stack.sock",
    )) == expected
    assert socket_for((
        b"codex", b"app-server", b"proxy",
        b"--sock=/tmp/codex-stack.sock",
    )) == expected
    for args in (
        None,
        (b"codex", b"app-server", b"daemon"),
        (b"codex", b"app-server", b"proxy"),
        (b"codex", b"app-server", b"proxy", b"--sock"),
        (b"codex", b"app-server", b"proxy", b"--sock", b"relative.sock"),
        (
            b"codex", b"app-server", b"proxy",
            b"--sock=/tmp/one.sock", b"--sock=/tmp/two.sock",
        ),
    ):
        assert socket_for(args) is None


def test_codex_app_server_client_socket_routes_implicit_profile_home(
    monkeypatch,
):
    identity = ProcessIdentity(99, 123)
    args: tuple[bytes, ...] = (
        b"/usr/local/bin/codex", b"app-server", b"proxy",
    )
    home: str | None = None
    monkeypatch.setattr(
        "cc_remote.wrapper.codex_external.process_command_environment_value",
        lambda exact_identity, key: (
            (True, args, home)
            if exact_identity == identity and key == "CODEX_HOME"
            else (False, None, None)
        ),
    )

    default_home = "/Users/test/.codex"
    assert codex_app_server_client_socket(
        identity, default_codex_home=default_home,
    ) == (True, str(Path(default_home, "app-server-control",
                         "app-server-control.sock").resolve()))

    home = "/Volumes/Stack/.codex"
    assert codex_app_server_client_socket(
        identity, default_codex_home=default_home,
    ) == (True, str(Path(home, "app-server-control",
                         "app-server-control.sock").resolve()))

    args = (b"/usr/local/bin/codex", b"resume", b"session-id")
    assert codex_app_server_client_socket(
        identity, default_codex_home=default_home,
    ) == (True, str(Path(home, "app-server-control",
                         "app-server-control.sock").resolve()))

    home = "relative/profile"
    assert codex_app_server_client_socket(
        identity, default_codex_home=default_home,
    ) == (False, None)

    monkeypatch.setattr(
        "cc_remote.wrapper.codex_external.process_command_environment_value",
        lambda exact_identity, key: (False, args, None),
    )
    assert codex_app_server_client_socket(
        identity, default_codex_home=default_home,
    ) == (False, None)

    socket_with_spaces = "/Volumes/Muggle SSD/codex socket.sock"
    args = (
        b"/usr/local/bin/codex", b"app-server", b"proxy", b"--sock",
        os.fsencode(socket_with_spaces),
    )
    assert codex_app_server_client_socket(
        identity, default_codex_home=default_home,
    ) == (True, os.path.realpath(socket_with_spaces))


def test_darwin_holder_scan_exposes_interactive_tui_as_daemon_client(
    tmp_path, monkeypatch,
):
    rollout = tmp_path / "rollout.jsonl"
    rollout.write_text("", encoding="utf-8")
    identity = ProcessIdentity(77, 456)

    class Completed:
        returncode = 1
        stdout = ""

    monkeypatch.setattr(
        "cc_remote.wrapper.codex_external.subprocess.run",
        lambda *args, **kwargs: Completed(),
    )
    monkeypatch.setattr(
        "cc_remote.wrapper.codex_external.darwin_process_snapshot",
        lambda: ([
            (
                identity,
                1,
                1,
                (b"/usr/local/bin/codex", b"resume", b"session-id"),
            ),
        ], True),
    )

    scan = _darwin_writable_rollout_holders(
        {"session-id": str(rollout)}, set(),
    )

    assert scan.complete is True
    assert scan.holders == {"session-id": {identity}}
    assert scan.logical_holders == {"session-id": {identity}}
    assert scan.client_proxies == {
        identity: identity.start_ticks,
    }


def test_darwin_writable_fd_supersedes_resume_argv_evidence(
    tmp_path, monkeypatch,
):
    sid = "session-id"
    rollout = tmp_path / "rollout.jsonl"
    rollout.write_text("", encoding="utf-8")
    stat = rollout.stat()
    identity = ProcessIdentity(79, 458)
    process = (
        identity,
        1,
        1,
        (b"/usr/local/bin/codex", b"resume", sid.encode()),
    )

    class Completed:
        returncode = 0
        stdout = (
            f"p{identity.pid}\nf5\naw\nD{stat.st_dev}\n"
            f"i{stat.st_ino}\nn{rollout}\n"
        )

    monkeypatch.setattr(
        "cc_remote.wrapper.codex_external.subprocess.run",
        lambda *args, **kwargs: Completed(),
    )
    monkeypatch.setattr(
        "cc_remote.wrapper.codex_external._darwin_process_info",
        lambda _pid: process,
    )

    scan = _darwin_writable_rollout_holders(
        {sid: str(rollout)}, set(),
        process_snapshot=([process], True),
    )

    assert scan.complete is True
    assert scan.holders == {sid: {identity}}
    assert scan.logical_holders == {sid: set()}


def test_parse_darwin_procargs_preserves_spaces_unicode_and_equals():
    args = (
        b"/usr/local/bin/codex",
        b"app-server",
        b"proxy",
        "--sock=/Volumes/Muggle SSD/神话.sock".encode(),
    )
    environment = (
        "CODEX_HOME=/Volumes/Muggle SSD/帐号=a".encode(),
        b"UNCHANGED=value=with=equals",
    )
    raw = (
        len(args).to_bytes(
            ctypes.sizeof(ctypes.c_int), sys.byteorder, signed=True)
        + b"/usr/local/bin/codex\0\0"
        + b"\0".join(args)
        + b"\0"
        + b"\0".join(environment)
        + b"\0\0"
    )

    assert _parse_darwin_procargs(raw) == (args, environment)


def test_darwin_argv_scan_ignores_other_user_node_processes(monkeypatch):
    identity = ProcessIdentity(78, 457)
    monkeypatch.setattr(
        "cc_remote.wrapper.process_scan.os.getuid", lambda: 501)

    assert _darwin_needs_engine_argv(
        (identity, 1, 0, 501, b"node", b"node")) is True
    assert _darwin_needs_engine_argv(
        (identity, 1, 0, 0, b"node", b"node")) is False


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS kernel API")
def test_darwin_kernel_payload_preserves_spaced_profile_home():
    profile_home = "/tmp/cc remote/CODEX_HOME=stack"
    argument = "argument with spaces=value"
    environment = dict(os.environ)
    environment["CODEX_HOME"] = profile_home
    child = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import time; print('ready', flush=True); time.sleep(30)",
            argument,
        ],
        env=environment,
        stdout=subprocess.PIPE,
    )
    try:
        # Popen may return before macOS exposes the post-exec identity. Read
        # only after this fixture is running, without weakening PID validation.
        assert child.stdout is not None
        assert select.select([child.stdout], [], [], 5)[0]
        assert child.stdout.readline() == b"ready\n"
        identity = process_identity(child.pid)
        assert identity is not None
        complete, args, value = process_command_environment_value(
            identity, "CODEX_HOME")
        assert complete is True
        assert args is not None and args[-1] == os.fsencode(argument)
        assert value == profile_home
    finally:
        child.terminate()
        try:
            child.wait(timeout=2)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait(timeout=2)


def test_process_command_is_bound_to_exact_process_identity(tmp_path):
    proc_root = tmp_path / "proc"
    _fake_process(
        proc_root,
        100,
        456,
        cmdline=("codex", "app-server", "proxy", "--sock", "/tmp/x.sock"),
    )

    assert process_command(
        ProcessIdentity(100, 456), proc_root=str(proc_root),
    ) == (b"codex", b"app-server", b"proxy", b"--sock", b"/tmp/x.sock")
    assert process_command(
        ProcessIdentity(100, 455), proc_root=str(proc_root),
    ) is None


def test_process_environment_value_distinguishes_absent_from_failed_read(
    tmp_path,
):
    proc_root = tmp_path / "proc"
    proc = _fake_process(
        proc_root, 101, 457,
        cmdline=("codex", "resume", "session-id"),
    )
    identity = ProcessIdentity(101, 457)
    (proc / "environ").write_bytes(
        b"CODEX_HOME=/Volumes/Stack/.codex\0SECRET=not-returned\0")

    assert process_environment_value(
        identity, "CODEX_HOME", proc_root=str(proc_root),
    ) == (True, "/Volumes/Stack/.codex")
    assert process_environment_value(
        identity, "MISSING", proc_root=str(proc_root),
    ) == (True, None)
    assert process_environment_value(
        ProcessIdentity(101, 458), "CODEX_HOME", proc_root=str(proc_root),
    ) == (False, None)

    (proc / "environ").write_bytes(
        b"CODEX_HOME=/one\0CODEX_HOME=/two\0")
    assert process_environment_value(
        identity, "CODEX_HOME", proc_root=str(proc_root),
    ) == (False, None)


def test_process_command_environment_value_keeps_exact_argv_and_home(
    tmp_path,
):
    proc_root = tmp_path / "proc"
    proc = _fake_process(
        proc_root, 102, 458,
        cmdline=(
            "codex", "app-server", "proxy", "--sock",
            "/Volumes/Muggle SSD/socket=name.sock",
        ),
    )
    (proc / "environ").write_bytes(
        "CODEX_HOME=/Volumes/Muggle SSD/profile=name\0".encode())
    identity = ProcessIdentity(102, 458)

    assert process_command_environment_value(
        identity, "CODEX_HOME", proc_root=str(proc_root),
    ) == (
        True,
        (
            b"codex", b"app-server", b"proxy", b"--sock",
            b"/Volumes/Muggle SSD/socket=name.sock",
        ),
        "/Volumes/Muggle SSD/profile=name",
    )


def test_incomplete_codex_owner_scan_is_a_write_barrier(tmp_path):
    machine, _transport = _mk_machine()
    rollout = tmp_path / "rollout.jsonl"
    rollout.write_text("", encoding="utf-8")
    sid = "codex-sid"
    watch = _watch(rollout)
    watch["scan_complete"] = False
    machine._watch[sid] = watch

    assert machine._is_external(sid) is True
    watch["scan_complete"] = True
    assert machine._is_external(sid) is False


class _CodexSdk:
    def __init__(self, owned=()):
        self._owned = set(owned)
        self.turn_start_pending = False
        self.review_attribution_pending = False
        self.turn_active = False
        self.proc = None

    @property
    def owned_turn_ids(self):
        return frozenset(self._owned)

    @property
    def turn_attribution_pending(self):
        return self.turn_start_pending or self.review_attribution_pending

    def remember_owned_turn_id(self, turn_id):
        self._owned.add(turn_id)


def _shared_watch(machine, tmp_path):
    path = tmp_path / "rollout.jsonl"
    path.touch()
    ctx = _mk_ctx("sid", "sid")
    ctx.engine = "codex"
    ctx.space = "code"
    ctx.sdk = _CodexSdk()
    ctx.sdk.using_daemon_proxy = True
    machine.sessions["sid"] = ctx
    machine._watch["sid"] = _watch(path)
    machine._push_mirrored_history = AsyncMock()
    return ctx


def test_darwin_timeout_rechecks_files_without_flashing_cli_or_replaying_query(
    tmp_path, monkeypatch,
):
    async def go():
        machine, _ = _mk_machine()
        ctx = _shared_watch(machine, tmp_path)
        monkeypatch.setattr(sys, "platform", "darwin")
        monkeypatch.setattr(codex_external, "darwin_process_snapshot", lambda: ([], True))
        attempts = []
        timeouts = iter([False, True, False, True, True, False])

        def run(argv, **kwargs):
            assert argv[0] == "/usr/sbin/lsof"
            assert "-X" in argv
            attempts.append(kwargs["timeout"])
            if next(timeouts):
                raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
            return subprocess.CompletedProcess(argv, 1, stdout="")

        monkeypatch.setattr(subprocess, "run", run)
        assert not await machine._prime_codex_ownership("sid")
        assert ctx.control_mode == "codex_shared"
        revision = ctx.control_revision
        assert not await machine._prime_codex_ownership("sid")
        assert len(attempts) == 3 and sum(attempts[1:]) <= 3
        assert ctx.control_revision == revision

        ctx.sdk.query = AsyncMock()
        monkeypatch.setattr(machine, "_watch_session", AsyncMock())
        monkeypatch.setattr(machine, "_ensure_codex_daemon_generation", AsyncMock(return_value=True))
        error = await machine._handle_query(Query(sid="sid", prompt="hello", msg_id="q"))
        assert error.code == "busy" and error.msg_id == "q"
        assert "未发送" in error.message and "接管" not in error.message
        assert len(attempts) == 5
        assert ctx.write_state == "read_only" and ctx.control_mode == "codex_shared"
        assert not ctx.terminal_attached and not ctx.control_can_takeover
        assert machine._is_external("sid")
        assert not machine._watch["sid"]["external"]
        await machine._poll_watches_once()
        assert ctx.write_state == "writable" and not machine._is_external("sid")
        assert len(attempts) == 6
        assert ctx.turn_task is None and ctx.state == "idle"
        ctx.sdk.query.assert_not_called()
        machine._push_mirrored_history.assert_not_awaited()

    asyncio.run(go())


@pytest.mark.parametrize("preflight_blocked", [False, True])
def test_darwin_slow_poll_cannot_delay_or_overwrite_fresh_preflight(
    tmp_path, monkeypatch, preflight_blocked,
):
    async def go():
        machine, _ = _mk_machine()
        ctx = _shared_watch(machine, tmp_path)
        started = asyncio.Event()
        release = threading.Event()
        loop = asyncio.get_running_loop()
        monkeypatch.setattr(sys, "platform", "darwin")
        monkeypatch.setattr(codex_external, "darwin_process_snapshot", lambda: ([], True))

        def run(argv, **kwargs):
            if not started.is_set():
                loop.call_soon_threadsafe(started.set)
                assert release.wait(5)
                return subprocess.CompletedProcess(argv, 1 if preflight_blocked else 2, stdout="")
            if preflight_blocked:
                raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
            return subprocess.CompletedProcess(argv, 1, stdout="")

        monkeypatch.setattr(subprocess, "run", run)
        pending = asyncio.create_task(machine._poll_watches_once())
        expected = "read_only" if preflight_blocked else "writable"
        try:
            await asyncio.wait_for(started.wait(), timeout=2)
            blocked = await asyncio.wait_for(machine._prime_codex_ownership("sid"), timeout=2)
            assert blocked is preflight_blocked
            assert ctx.write_state == expected
        finally:
            release.set()
            await pending
        assert ctx.write_state == expected
        assert machine._watch["sid"]["scan_complete"] is not preflight_blocked

    asyncio.run(go())


def test_darwin_only_replaced_rollout_is_inconclusive(tmp_path, monkeypatch):
    machine, _ = _mk_machine()
    changed, stable = tmp_path / "changed", tmp_path / "stable"
    for path in (changed, stable):
        path.touch()
    paths = {"changed": str(changed), "stable": str(stable)}
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(codex_external, "darwin_process_snapshot", lambda: ([], True))

    def replace_during_scan(argv, **kwargs):
        changed.rename(tmp_path / "previous")
        changed.touch()
        return subprocess.CompletedProcess(argv, 1, stdout="")

    monkeypatch.setattr(subprocess, "run", replace_during_scan)
    scan = asyncio.run(machine._probe_codex_holders(paths))
    assert not scan.complete
    assert scan.incomplete_sids == {"changed"}
    assert machine._owner_scan_complete_for_sid(scan, "stable")


def test_darwin_timeout_retry_still_detects_real_terminal(tmp_path, monkeypatch):
    machine, _ = _mk_machine()
    ctx = _shared_watch(machine, tmp_path)
    ctx.sdk.using_daemon_proxy = False
    path = tmp_path / "rollout.jsonl"
    st = path.stat()
    writer = ProcessIdentity(303, 123)
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(codex_external, "darwin_process_snapshot", lambda: ([], True))
    monkeypatch.setattr(codex_external, "_darwin_process_info",
                        lambda pid: (writer, 1, 1, (b"codex",)))
    calls = 0

    def run(argv, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        return subprocess.CompletedProcess(
            argv, 0,
            stdout=f"p303\nf7\naw\nD{st.st_dev}\ni{st.st_ino}\nn{path}\n",
        )

    monkeypatch.setattr(subprocess, "run", run)
    assert asyncio.run(machine._prime_codex_ownership("sid"))
    assert calls == 2 and machine._watch["sid"]["holders"] == {writer}
    assert ctx.control_mode == "external_cli" and ctx.write_state == "read_only"
    assert ctx.terminal_attached and ctx.control_can_takeover


def test_writable_holder_matches_inode_and_excludes_own_process(tmp_path):
    rollout = tmp_path / "rollout.jsonl"
    rollout.write_bytes(b"")
    proc_root = tmp_path / "proc"
    writer = _fake_process(proc_root, 101, 1001)
    reader = _fake_process(proc_root, 102, 1002)
    own = _fake_process(proc_root, 103, 1003)
    _fake_fd(writer, 7, rollout, os.O_WRONLY | os.O_APPEND)
    _fake_fd(reader, 8, rollout, os.O_RDONLY)
    _fake_fd(own, 9, rollout, os.O_RDWR)

    scan = writable_rollout_holders(
        {"sid": str(rollout)}, {ProcessIdentity(103, 1003)},
        proc_root=str(proc_root),
    )
    assert scan.complete is True
    assert scan.holders == {"sid": {ProcessIdentity(101, 1001)}}


def test_writable_holder_uses_inode_not_path_text(tmp_path):
    rollout = tmp_path / "rollout.jsonl"
    rollout.write_bytes(b"")
    alias = tmp_path / "alias.jsonl"
    alias.symlink_to(rollout)
    proc_root = tmp_path / "proc"
    writer = _fake_process(proc_root, 201, 2001)
    _fake_fd(writer, 3, alias, os.O_WRONLY)

    scan = writable_rollout_holders(
        {"sid": str(rollout)}, proc_root=str(proc_root))
    assert scan.complete is True
    assert scan.holders["sid"] == {ProcessIdentity(201, 2001)}


def test_headless_app_server_holder_is_classified_passive(tmp_path):
    rollout = tmp_path / "rollout.jsonl"
    rollout.write_bytes(b"")
    proc_root = tmp_path / "proc"
    passive = _fake_process(
        proc_root, 211, 2101,
        cmdline=("codex", "-c", "features.code_mode_host=true",
                 "app-server", "--listen", "unix://"),
    )
    interactive = _fake_process(
        proc_root, 212, 2102, tty=34817,
        cmdline=("codex", "app-server", "--stdio"),
    )
    _fake_fd(passive, 4, rollout, os.O_WRONLY | os.O_APPEND)
    _fake_fd(interactive, 5, rollout, os.O_WRONLY | os.O_APPEND)

    scan = writable_rollout_holders(
        {"sid": str(rollout)}, proc_root=str(proc_root))
    assert scan.complete is True
    assert scan.holders["sid"] == {
        ProcessIdentity(211, 2101), ProcessIdentity(212, 2102)}
    assert scan.passive_holders["sid"] == {ProcessIdentity(211, 2101)}
    assert scan.private_holders["sid"] == {ProcessIdentity(211, 2101)}


def test_headless_daemon_and_stdio_proxy_are_both_passive(tmp_path):
    rollout = tmp_path / "rollout.jsonl"
    rollout.write_bytes(b"")
    proc_root = tmp_path / "proc"
    daemon = _fake_process(
        proc_root, 213, 2103,
        cmdline=("codex", "-c", "features.code_mode_host=true",
                 "app-server", "--remote-control", "--listen", "unix://"),
    )
    proxy = _fake_process(
        proc_root, 214, 2104,
        cmdline=("codex", "app-server", "--stdio"),
    )
    _fake_fd(daemon, 4, rollout, os.O_WRONLY | os.O_APPEND)
    _fake_fd(proxy, 5, rollout, os.O_WRONLY | os.O_APPEND)

    scan = writable_rollout_holders(
        {"sid": str(rollout)}, proc_root=str(proc_root))

    expected = {ProcessIdentity(213, 2103), ProcessIdentity(214, 2104)}
    assert scan.complete is True
    assert scan.holders["sid"] == expected
    assert scan.passive_holders["sid"] == expected
    assert scan.private_holders["sid"] == {ProcessIdentity(214, 2104)}


def test_headless_external_proxy_is_reported_for_connection_binding(tmp_path):
    rollout = tmp_path / "rollout.jsonl"
    rollout.write_bytes(b"")
    proc_root = tmp_path / "proc"
    proxy = _fake_process(
        proc_root, 215, 2105,
        cmdline=("codex", "app-server", "proxy"),
    )
    identity = ProcessIdentity(215, 2105)

    scan = writable_rollout_holders(
        {"sid": str(rollout)}, proc_root=str(proc_root))

    assert scan.complete is True
    assert scan.holders["sid"] == set()
    assert set(scan.client_proxies) == {identity}
    assert scan.client_proxies[identity] > 0
    assert proxy.exists()


def test_tui_log_tracker_binds_only_exact_resumed_thread(tmp_path):
    first = "019f49bc-f146-70b3-bfcb-1b7f2a50901d"
    second = "019f49bc-f146-70b3-bfcb-1b7f2a50901e"
    proxy = ProcessIdentity(216, 2106)
    log_path = tmp_path / "logs.sqlite"
    db = _codex_log_db(log_path)
    _log(
        db,
        "codex_app_server::message_processor",
        "app-server request: initialize connection_id=ConnectionId(7)",
    )
    _log(
        db,
        "codex_rollout::recorder",
        "app_server.request{otel.name=\"thread/resume\" "
        "rpc.transport=\"unix_socket\" app_server.connection_id=7 "
        "app_server.client_name=\"codex-tui\"}:"
        "resume_running_thread: Resumed rollout with 1 items, thread ID: "
        f"Some(ThreadId {{ uuid: {first} }}), parse errors: 0",
    )
    db.close()
    tracker = CodexTuiLogTracker(str(log_path))

    bindings, complete = tracker.bindings(
        {first, second}, {proxy: 1_000_000_000})

    assert complete is True
    assert bindings == {first: {proxy}, second: set()}


def test_tui_log_tracker_binds_loaded_thread_then_clears_on_unsubscribe(
    tmp_path,
):
    sid = "019fdcfa-cb1f-7bc0-88d6-913290e49e16"
    sibling = "019fdcfa-cb1f-7bc0-88d6-913290e49e17"
    proxy = ProcessIdentity(219, 2109)
    log_path = tmp_path / "logs.sqlite"
    db = _codex_log_db(log_path)
    _log(
        db,
        "codex_app_server::request_processors::thread_processor",
        "app_server.request{otel.name=\"thread/resume\" "
        "rpc.transport=\"unix_socket\" app_server.connection_id=9 "
        "app_server.client_name=\"codex-tui\"}:"
        "resume_running_thread: thread/resume overrides ignored for loaded "
        f"thread {sid}: permissions override was provided and ignored",
    )
    tracker = CodexTuiLogTracker(str(log_path))

    first, complete = tracker.bindings(
        {sid, sibling}, {proxy: 1_000_000_000})

    assert complete is True
    assert first == {sid: {proxy}, sibling: set()}

    _log(
        db,
        "codex_app_server::message_processor",
        "app-server request: thread/unsubscribe "
        "connection_id=ConnectionId(9) request_id=Integer(12)",
    )
    db.close()
    second, complete = tracker.bindings(
        {sid, sibling}, {proxy: 1_000_000_000})

    assert complete is True
    assert second == {sid: set(), sibling: set()}


def test_tui_loaded_thread_parser_rejects_unscoped_uuid_text():
    sid = "019fdcfa-cb1f-7bc0-88d6-913290e49e16"

    assert CodexTuiLogTracker._thread_id(f"loaded thread {sid}") is None
    assert CodexTuiLogTracker._thread_id(
        f"thread/start overrides ignored for loaded thread {sid}"
    ) is None


def test_tui_log_tracker_clears_binding_on_unsubscribe(tmp_path):
    sid = "019f49bc-f146-70b3-bfcb-1b7f2a50901d"
    proxy = ProcessIdentity(217, 2107)
    log_path = tmp_path / "logs.sqlite"
    db = _codex_log_db(log_path)
    _log(
        db,
        "codex_app_server::message_processor",
        "app-server request: initialize connection_id=ConnectionId(8)",
    )
    _log(
        db,
        "codex_rollout::recorder",
        "app_server.request{otel.name=\"thread/resume\" "
        "rpc.transport=\"unix_socket\" app_server.connection_id=8 "
        "app_server.client_name=\"codex-tui\"}:"
        f"resume_running_thread: Resuming rollout from /tmp/rollout-x-{sid}.jsonl",
    )
    tracker = CodexTuiLogTracker(str(log_path))
    first, complete = tracker.bindings({sid}, {proxy: 1_000_000_000})
    assert complete is True and first[sid] == {proxy}

    _log(
        db,
        "codex_app_server::message_processor",
        "app-server request: thread/unsubscribe "
        "connection_id=ConnectionId(8) request_id=Integer(9)",
    )
    db.close()
    second, complete = tracker.bindings({sid}, {proxy: 1_000_000_000})

    assert complete is True
    assert second == {sid: set()}


def test_machine_merges_exact_tui_proxy_binding(monkeypatch):
    async def go():
        machine, _transport = _mk_machine()
        proxy = ProcessIdentity(218, 2108)

        class Tracker:
            @staticmethod
            def bindings(paths, proxies):
                assert set(paths) == {"target", "sibling"}
                assert set(proxies) == {proxy}
                return {"target": {proxy}, "sibling": set()}, True

        machine._codex_tui_log_tracker = Tracker()
        monkeypatch.setattr(
            machine_module,
            "writable_rollout_holders",
            lambda _paths, _own: HolderScan(
                {"target": set(), "sibling": set()},
                True,
                {"target": set(), "sibling": set()},
                {proxy: 1_000_000_000},
            ),
        )

        scan = await machine._probe_codex_holders({
            "target": "/tmp/target.jsonl",
            "sibling": "/tmp/sibling.jsonl",
        })

        assert scan.complete is True
        assert scan.holders == {"target": {proxy}, "sibling": set()}

    asyncio.run(go())


def test_idle_codex_resume_tui_is_a_logical_interactive_holder(tmp_path):
    sid = "019f49bc-f146-70b3-bfcb-1b7f2a50901d"
    rollout = tmp_path / "rollout.jsonl"
    rollout.write_bytes(b"")
    proc_root = tmp_path / "proc"
    passive = _fake_process(
        proc_root, 221, 2201,
        cmdline=("codex", "-c", "features.code_mode_host=true",
                 "app-server", "--listen", "unix://"),
    )
    tui = _fake_process(
        proc_root, 222, 2202, tty=34818,
        cmdline=("codex", "resume", sid, "--no-alt-screen"),
    )
    _fake_fd(passive, 4, rollout, os.O_WRONLY | os.O_APPEND)

    scan = writable_rollout_holders(
        {sid: str(rollout)}, proc_root=str(proc_root))

    assert scan.complete is True
    assert scan.holders[sid] == {
        ProcessIdentity(221, 2201), ProcessIdentity(222, 2202)}
    assert scan.passive_holders[sid] == {ProcessIdentity(221, 2201)}
    assert scan.logical_holders[sid] == {ProcessIdentity(222, 2202)}
    assert ProcessIdentity(222, 2202) in scan.client_proxies
    assert tui.exists()


def test_codex_resume_tui_matches_only_explicit_target_sid(tmp_path):
    target = "019f49bc-f146-70b3-bfcb-1b7f2a50901d"
    sibling = "019f49bc-f146-70b3-bfcb-1b7f2a50901e"
    target_rollout = tmp_path / "target.jsonl"
    sibling_rollout = tmp_path / "sibling.jsonl"
    target_rollout.write_bytes(b"")
    sibling_rollout.write_bytes(b"")
    proc_root = tmp_path / "proc"
    identity = ProcessIdentity(223, 2203)
    tui = _fake_process(
        proc_root, identity.pid, identity.start_ticks, tty=34819,
        # The second UUID is the optional PROMPT. It must not make a sibling
        # session appear terminal-attached merely because its text is a SID.
        cmdline=(
            "codex", "resume", "--no-alt-screen", "-C", "/repo",
            target, sibling,
        ),
    )
    _fake_fd(tui, 5, target_rollout, os.O_WRONLY | os.O_APPEND)

    scan = writable_rollout_holders(
        {target: str(target_rollout), sibling: str(sibling_rollout)},
        proc_root=str(proc_root),
    )

    assert scan.complete is True
    assert scan.holders[target] == {identity}
    assert scan.holders[sibling] == set()
    assert scan.passive_holders[target] == set()
    assert scan.passive_holders[sibling] == set()
    assert scan.logical_holders[target] == set()
    assert scan.logical_holders[sibling] == set()


def test_codex_resume_last_does_not_treat_uuid_prompt_as_target(tmp_path):
    prompt_sid = "019f49bc-f146-70b3-bfcb-1b7f2a50901d"
    rollout = tmp_path / "rollout.jsonl"
    rollout.write_bytes(b"")
    proc_root = tmp_path / "proc"
    _fake_process(
        proc_root, 225, 2205, tty=34821,
        cmdline=("codex", "resume", "--last", prompt_sid),
    )

    scan = writable_rollout_holders(
        {prompt_sid: str(rollout)}, proc_root=str(proc_root))

    assert scan.complete is True
    assert scan.holders[prompt_sid] == set()
    assert scan.passive_holders[prompt_sid] == set()


def test_codex_resume_skips_repeated_image_values_before_target(tmp_path):
    image_named_like_sid = "019f49bc-f146-70b3-bfcb-1b7f2a50901d"
    target = "019f49bc-f146-70b3-bfcb-1b7f2a50901e"
    image_rollout = tmp_path / "image-name.jsonl"
    target_rollout = tmp_path / "target.jsonl"
    image_rollout.write_bytes(b"")
    target_rollout.write_bytes(b"")
    proc_root = tmp_path / "proc"
    identity = ProcessIdentity(226, 2206)
    _fake_process(
        proc_root, identity.pid, identity.start_ticks, tty=34822,
        cmdline=(
            "codex", "resume",
            "-i", image_named_like_sid,
            "--image", "/tmp/second.png",
            target,
        ),
    )

    scan = writable_rollout_holders(
        {
            image_named_like_sid: str(image_rollout),
            target: str(target_rollout),
        },
        proc_root=str(proc_root),
    )

    assert scan.complete is True
    assert scan.holders[image_named_like_sid] == set()
    assert scan.holders[target] == {identity}


def test_codex_resume_logical_holder_clears_when_process_exits(tmp_path):
    sid = "019f49bc-f146-70b3-bfcb-1b7f2a50901d"
    rollout = tmp_path / "rollout.jsonl"
    rollout.write_bytes(b"")
    proc_root = tmp_path / "proc"
    tui = _fake_process(
        proc_root, 224, 2204, tty=34820,
        cmdline=("codex", "resume", sid),
    )

    first = writable_rollout_holders(
        {sid: str(rollout)}, proc_root=str(proc_root))
    assert first.holders[sid] == {ProcessIdentity(224, 2204)}

    shutil.rmtree(tui)
    second = writable_rollout_holders(
        {sid: str(rollout)}, proc_root=str(proc_root))
    assert second.complete is True
    assert second.holders[sid] == set()
    assert second.passive_holders[sid] == set()


@pytest.mark.parametrize("npm_launcher", [False, True])
def test_plain_codex_tui_uses_exact_startup_shell_snapshot(tmp_path, npm_launcher):
    target = "019f49bc-f146-70b3-bfcb-1b7f2a50901d"
    sibling = "019f49bc-f146-70b3-bfcb-1b7f2a50901e"
    cwd = tmp_path / "repo"
    cwd.mkdir()
    target_rollout = tmp_path / "target.jsonl"
    sibling_rollout = tmp_path / "sibling.jsonl"
    def meta(sid: str) -> bytes:
        return (json.dumps({
            "type": "session_meta",
            "payload": {"id": sid, "session_id": sid, "cwd": str(cwd)},
        }) + "\n").encode()
    target_rollout.write_bytes(meta(target))
    sibling_rollout.write_bytes(meta(sibling))
    proc_root = tmp_path / "proc"
    identity = ProcessIdentity(227, 2207)
    if npm_launcher:
        _fake_process(
            proc_root, 226, 2206, tty=34823,
            cmdline=("/usr/bin/node", "/opt/npm/bin/codex.js", "--no-alt-screen"),
            cwd=cwd,
        )
    _fake_process(
        proc_root, identity.pid, identity.start_ticks, tty=34823,
        cmdline=("/opt/codex", "--no-alt-screen"), cwd=cwd,
        ppid=226 if npm_launcher else 0,
    )
    snapshots = tmp_path / "shell_snapshots"
    snapshots.mkdir()
    (snapshots / f"{target}.123456789.sh").write_text("snapshot")

    scan = writable_rollout_holders(
        {target: str(target_rollout), sibling: str(sibling_rollout)},
        proc_root=str(proc_root), shell_snapshot_root=str(snapshots),
    )

    assert scan.complete is True
    assert scan.holders[target] == {identity}
    assert scan.holders[sibling] == set()
    assert scan.passive_holders[target] == set()
    assert set(scan.client_proxies) == {identity}


def test_plain_codex_tui_snapshot_binding_fails_closed_when_ambiguous(tmp_path):
    first = "019f49bc-f146-70b3-bfcb-1b7f2a50901d"
    second = "019f49bc-f146-70b3-bfcb-1b7f2a50901e"
    cwd = tmp_path / "repo"
    cwd.mkdir()
    paths = {}
    for sid in (first, second):
        rollout = tmp_path / f"{sid}.jsonl"
        rollout.write_text(json.dumps({
            "type": "session_meta",
            "payload": {"id": sid, "session_id": sid, "cwd": str(cwd)},
        }) + "\n")
        paths[sid] = str(rollout)
    proc_root = tmp_path / "proc"
    for pid, start in ((228, 2208), (229, 2209)):
        _fake_process(
            proc_root, pid, start, tty=34824,
            cmdline=("codex", "--no-alt-screen"), cwd=cwd,
        )
    snapshots = tmp_path / "shell_snapshots"
    snapshots.mkdir()
    for sid in (first, second):
        (snapshots / f"{sid}.123456789.sh").write_text("snapshot")

    scan = writable_rollout_holders(
        paths, proc_root=str(proc_root), shell_snapshot_root=str(snapshots),
    )

    assert scan.complete is True
    assert scan.holders == {first: set(), second: set()}


def test_holder_scan_reports_missing_proc_as_incomplete(tmp_path):
    rollout = tmp_path / "rollout.jsonl"
    rollout.write_bytes(b"")
    scan = writable_rollout_holders(
        {"sid": str(rollout)}, proc_root=str(tmp_path / "missing-proc"))
    assert scan.complete is False and scan.holders == {"sid": set()}


@pytest.mark.parametrize("completion_kind", ["task_complete", "task_completed"])
def test_turn_marker_parser_preserves_partial_and_skips_malformed(completion_kind):
    start = _event("task_started", "external-1")
    split = len(start) // 2
    first = parse_turn_markers(start[:split])
    assert not first.started and first.partial == start[:split]
    second = parse_turn_markers(
        start[split:] + b"not-json\n" + _event(completion_kind, "external-1"),
        first.partial,
    )
    assert second.started == {"external-1"}
    assert second.finished == {"external-1"}
    assert second.partial == b""
    assert second.ordered == (
        ("task_started", "external-1"),
        (completion_kind, "external-1"),
    )
    assert len(second.terminals) == 1
    assert second.terminals[0].turn_id == "external-1"
    assert second.terminals[0].status == "completed"


@pytest.mark.parametrize("completion_kind", ["task_complete", "task_completed"])
def test_turn_marker_parser_bounds_terminal_wire_metadata(completion_kind):
    records = [
        {
            "type": "event_msg",
            "payload": {
                "type": completion_kind,
                "turn_id": "valid-terminal",
                "duration_ms": float("inf"),
                "completed_at": float("nan"),
            },
        },
        {
            "type": "event_msg",
            "payload": {
                "type": completion_kind,
                "turn_id": "oversized-terminal",
                "duration_ms": MAX_SAFE_WIRE_INTEGER + 1,
                "completed_at": MAX_SAFE_WIRE_INTEGER + 1,
            },
        },
        {
            "type": "event_msg",
            "payload": {
                "type": completion_kind,
                "turn_id": "not/a/wire/id",
                "duration_ms": 1,
            },
        },
    ]
    parsed = parse_turn_markers(
        (
            b'{"type":"event_msg","payload":{"type":"task_complete",'
            b'"turn_id":"huge-number","duration_ms":'
            + b"9" * 5000
            + b"}}\n"
            + b"".join(
                (json.dumps(record) + "\n").encode() for record in records
            )
        )
    )

    assert {"valid-terminal", "oversized-terminal"} <= parsed.finished
    assert "not/a/wire/id" not in parsed.finished
    by_id = {marker.turn_id: marker for marker in parsed.terminals}
    for turn_id in ("valid-terminal", "oversized-terminal"):
        assert by_id[turn_id].duration_ms is None
        assert by_id[turn_id].completed_at is None


@pytest.mark.parametrize("completion_kind", ["task_complete", "task_completed"])
def test_task_complete_with_provider_error_is_a_failed_terminal(completion_kind):
    parsed = parse_turn_markers((json.dumps({"type": "event_msg", "payload": {
        "type": completion_kind, "turn_id": "capacity-failed", "duration_ms": 337204,
        "error": {"codex_error_info": "server_overloaded"},
    }}) + "\n").encode())
    assert parsed.finished == {"capacity-failed"}
    assert parsed.terminals[0].status == "failed"
    assert parsed.terminals[0].duration_ms == 337204


def test_turn_marker_parser_reports_visible_user_message_without_turn_id():
    visible = (json.dumps({
        "type": "event_msg",
        "payload": {"type": "user_message", "message": "CLI prompt"},
    }) + "\n").encode()
    envelope = (json.dumps({
        "type": "event_msg",
        "payload": {"type": "user_message", "message": "<environment_context>"},
    }) + "\n").encode()
    ambient_request = (json.dumps({
        "type": "event_msg",
        "payload": {"type": "user_message", "message": (
            "<in-app-browser-context>ambient</in-app-browser-context>\n\n"
            "## My request for Codex:\n继续修复"
        )},
    }) + "\n").encode()

    assert parse_turn_markers(visible).has_visible_user_message is True
    assert parse_turn_markers(envelope).has_visible_user_message is False
    assert parse_turn_markers(ambient_request).has_visible_user_message is True


def test_turn_marker_parser_accepts_codex_0147_user_items():
    visible = (json.dumps({
        "type": "event_msg",
        "payload": {
            "type": "item_completed",
            "turn_id": "turn-modern",
            "item": {
                "id": "user-modern",
                "type": "UserMessage",
                "content": [{"type": "text", "text": "CLI prompt"}],
            },
        },
    }) + "\n").encode()
    internal = (json.dumps({
        "type": "event_msg",
        "payload": {
            "type": "item_completed",
            "turn_id": "turn-modern",
            "item": {
                "id": "user-internal",
                "type": "UserMessage",
                "content": [{
                    "type": "text",
                    "text": "<permissions>internal</permissions>",
                }],
            },
        },
    }) + "\n").encode()

    assert parse_turn_markers(visible).has_visible_user_message is True
    assert parse_turn_markers(internal).has_visible_user_message is False


def test_codex_own_delayed_flush_does_not_mirror_or_lock(tmp_path):
    async def go():
        machine, _ = _mk_machine()
        path = tmp_path / "rollout.jsonl"
        path.write_bytes(b"")
        ctx = _mk_ctx("sid", "sid")
        ctx.engine = "codex"
        ctx.sdk = _CodexSdk({"own-1"})
        machine.sessions["sid"] = ctx
        watch = _watch(path)
        machine._watch["sid"] = watch
        pushed = []

        async def push(sid):
            pushed.append((sid, machine._is_external(sid)))

        machine._push_mirrored_history = push
        path.write_bytes(_event("task_started", "own-1")
                         + _event("task_complete", "own-1"))
        await machine._poll_codex_watch("sid", watch, set(), 1000.0)
        assert pushed == []
        assert machine._is_external("sid") is False
        assert ctx.needs_reload is False

    asyncio.run(go())


def test_codex_holder_locks_and_unlocks_without_ttl(tmp_path):
    async def go():
        machine, _ = _mk_machine()
        path = tmp_path / "rollout.jsonl"
        path.write_bytes(b"")
        ctx = _mk_ctx("sid", "sid")
        ctx.engine = "codex"
        ctx.sdk = _CodexSdk()
        machine.sessions["sid"] = ctx
        watch = _watch(path)
        machine._watch["sid"] = watch
        pushed = []

        async def push(sid):
            pushed.append(machine._is_external(sid))

        machine._push_mirrored_history = push
        holder = ProcessIdentity(301, 3001)
        await machine._poll_codex_watch("sid", watch, {holder}, 1000.0)
        await machine._poll_codex_watch("sid", watch, set(), 1001.0)
        assert pushed == [True, False]
        assert ctx.needs_reload is True

    asyncio.run(go())


def test_idle_passive_app_server_does_not_lock_or_stale_context(tmp_path, monkeypatch):
    async def go():
        machine, _ = _mk_machine()
        path = tmp_path / "rollout.jsonl"
        path.write_bytes(b"")
        ctx = _mk_ctx("sid", "sid")
        ctx.engine = "codex"
        ctx.sdk = _CodexSdk()
        machine.sessions["sid"] = ctx
        watch = _watch(path)
        machine._watch["sid"] = watch
        holder = ProcessIdentity(351, 3501)

        async def passive(_paths):
            return HolderScan(
                {"sid": {holder}}, True, {"sid": {holder}})

        pushed = []
        monkeypatch.setattr(machine, "_probe_codex_holders", passive)
        machine._push_mirrored_history = lambda sid: _record_async(pushed, sid)
        assert await machine._prime_codex_ownership("sid") is False
        assert watch["holders"] == set()
        assert ctx.needs_reload is False and pushed == []

    asyncio.run(go())


def test_passive_app_server_locks_only_for_active_external_turn(tmp_path):
    async def go():
        machine, _ = _mk_machine()
        path = tmp_path / "rollout.jsonl"
        path.write_bytes(b"")
        ctx = _mk_ctx("sid", "sid")
        ctx.engine = "codex"
        ctx.sdk = _CodexSdk()
        machine.sessions["sid"] = ctx
        watch = _watch(path)
        machine._watch["sid"] = watch
        pushed = []
        async def push(sid):
            pushed.append(machine._is_external(sid))
            return History(
                session_id=sid, revision=machine._history_revision(sid),
                sid=sid, events=[], has_more=False,
                external=machine._is_external(sid))

        machine._push_mirrored_history = push

        path.write_bytes(_event("task_started", "passive-turn"))
        await machine._poll_codex_watch("sid", watch, set(), 1000.0)
        assert pushed == [True] and machine._is_external("sid") is True
        path.write_bytes(path.read_bytes() + _event("task_complete", "passive-turn"))
        await machine._poll_codex_watch("sid", watch, set(), 1001.0)
        assert pushed == [True, False]
        assert machine._is_external("sid") is False
        assert ctx.needs_reload is True

    asyncio.run(go())


def test_active_passive_writer_prevents_orphan_timeout_until_writer_exits(tmp_path):
    async def go():
        machine, _ = _mk_machine()
        path = tmp_path / "rollout.jsonl"
        path.write_bytes(b"")
        ctx = _mk_ctx("sid", "sid")
        ctx.engine = "codex"
        ctx.sdk = _CodexSdk()
        machine.sessions["sid"] = ctx
        watch = _watch(path)
        machine._watch["sid"] = watch
        writer = ProcessIdentity(361, 3601)
        machine._push_mirrored_history = lambda sid: _record_async([], sid)

        path.write_bytes(_event("task_started", "long-passive-turn"))
        await machine._poll_codex_watch(
            "sid", watch, set(), 1000.0, writers={writer})
        assert machine._is_external("sid") is True
        await machine._poll_codex_watch(
            "sid", watch, set(), 1061.0, writers={writer})
        assert set(watch["active_external_turns"]) == {"long-passive-turn"}
        assert machine._is_external("sid") is True
        await machine._poll_codex_watch(
            "sid", watch, set(), 1122.0, writers=set())
        assert watch["active_external_turns"] == {}
        assert machine._is_external("sid") is False

    asyncio.run(go())


def test_external_turn_mirrors_and_marks_context_stale(tmp_path):
    async def go():
        machine, _ = _mk_machine()
        path = tmp_path / "rollout.jsonl"
        path.write_bytes(b"")
        ctx = _mk_ctx("sid", "sid")
        ctx.engine = "codex"
        ctx.sdk = _CodexSdk()
        machine.sessions["sid"] = ctx
        watch = _watch(path)
        machine._watch["sid"] = watch
        pushed = []

        async def push(sid):
            pushed.append(machine._is_external(sid))

        machine._push_mirrored_history = push
        path.write_bytes(_event("task_started", "foreign-1"))
        holder = ProcessIdentity(401, 4001)
        await machine._poll_codex_watch("sid", watch, {holder}, 1000.0)
        assert pushed == [True]
        assert ctx.needs_reload is True
        path.write_bytes(path.read_bytes() + _event("task_complete", "foreign-1"))
        await machine._poll_codex_watch("sid", watch, {holder}, 1001.0)
        assert pushed == [True, True]
        await machine._poll_codex_watch("sid", watch, set(), 1002.0)
        assert pushed == [True, True, False]

    asyncio.run(go())


def test_short_lived_external_turn_mirrors_without_stale_lock(tmp_path):
    async def go():
        machine, _ = _mk_machine()
        path = tmp_path / "rollout.jsonl"
        path.write_bytes(b"")
        ctx = _mk_ctx("sid", "sid")
        ctx.engine = "codex"
        ctx.sdk = _CodexSdk()
        machine.sessions["sid"] = ctx
        watch = _watch(path)
        machine._watch["sid"] = watch
        pushed = []
        machine._push_mirrored_history = lambda sid: _record_async(pushed, sid)
        path.write_bytes(_event("task_started", "foreign-2")
                         + _event("task_complete", "foreign-2"))
        await machine._poll_codex_watch("sid", watch, set(), 1000.0)
        assert pushed == ["sid"]
        assert machine._is_external("sid") is False
        assert ctx.needs_reload is True

    asyncio.run(go())


async def _record_async(items: list, item) -> None:
    items.append(item)


def test_turn_start_race_is_attributed_to_wrapper(tmp_path):
    async def go():
        machine, _ = _mk_machine()
        path = tmp_path / "rollout.jsonl"
        path.write_bytes(b"")
        ctx = _mk_ctx("sid", "sid")
        ctx.engine = "codex"
        ctx.state = "running"
        sdk = _CodexSdk()
        sdk.turn_start_pending = True
        sdk.turn_active = True
        ctx.sdk = sdk
        machine.sessions["sid"] = ctx
        watch = _watch(path)
        machine._watch["sid"] = watch
        pushed = []
        machine._push_mirrored_history = lambda sid: _record_async(pushed, sid)
        path.write_bytes(_event("task_started", "racing-own"))
        await machine._poll_codex_watch("sid", watch, set(), 1000.0)
        assert sdk.owned_turn_ids == set()
        assert "racing-own" in watch["pending_wrapper_turns"]
        # A loaded app-server can take longer than the automatic-continuation
        # grace to return turn/start. The still-pending RPC remains authoritative.
        await machine._poll_codex_watch(
            "sid", watch, set(),
            1000.0 + machine.CODEX_TURN_ATTRIBUTION_GRACE + 0.01,
        )
        assert "racing-own" in watch["pending_wrapper_turns"]
        assert watch["active_external_turns"] == {}
        assert machine._is_external("sid") is False
        sdk.remember_owned_turn_id("racing-own")
        sdk.turn_start_pending = False
        await machine._poll_codex_watch("sid", watch, set(), 1004.0)
        assert sdk.owned_turn_ids == {"racing-own"}
        assert watch["pending_wrapper_turns"] == {}
        assert pushed == [] and ctx.needs_reload is False

    asyncio.run(go())


def test_review_nested_rollout_waits_for_execution_id_attribution(tmp_path):
    async def go():
        machine, _ = _mk_machine()
        path = tmp_path / "rollout.jsonl"
        path.write_bytes(b"")
        ctx = _mk_ctx("review-sid", "review-sid")
        ctx.engine = "codex"
        ctx.state = "running"
        sdk = _CodexSdk({"review-outer"})
        sdk.turn_active = True
        sdk.review_attribution_pending = True
        ctx.sdk = sdk
        machine.sessions[ctx.key] = ctx
        watch = _watch(path)
        machine._watch[ctx.session_id] = watch

        # The rollout writer can flush task_started after review/start returned
        # the outer id but before stdout announces the nested execution id.
        path.write_bytes(_event("task_started", "review-inner"))
        await machine._poll_codex_watch(
            ctx.session_id, watch, set(), 1000.0)
        assert "review-inner" in watch["pending_wrapper_turns"]
        assert watch["active_external_turns"] == {}
        assert machine._is_external(ctx.session_id) is False

        # Even beyond the ordinary continuation grace, Review's explicit nested
        # attribution window prevents a fake terminal owner/read-only mirror.
        await machine._poll_codex_watch(
            ctx.session_id, watch, set(),
            1000.0 + machine.CODEX_TURN_ATTRIBUTION_GRACE + 0.01,
        )
        assert "review-inner" in watch["pending_wrapper_turns"]
        assert machine._is_external(ctx.session_id) is False

        sdk.remember_owned_turn_id("review-inner")
        sdk.review_attribution_pending = False
        await machine._poll_codex_watch(
            ctx.session_id, watch, set(), 1004.0)
        assert watch["pending_wrapper_turns"] == {}
        assert watch["active_external_turns"] == {}
        assert machine._is_external(ctx.session_id) is False

    asyncio.run(go())


def test_foreign_marker_during_turn_start_is_not_claimed_by_local_response(tmp_path):
    async def go():
        machine, _ = _mk_machine()
        path = tmp_path / "rollout.jsonl"
        path.write_bytes(b"")
        ctx = _mk_ctx("sid", "sid")
        ctx.engine = "codex"
        ctx.state = "running"
        sdk = _CodexSdk()
        sdk.turn_start_pending = True
        sdk.turn_active = True
        ctx.sdk = sdk
        machine.sessions["sid"] = ctx
        watch = _watch(path)
        machine._watch["sid"] = watch
        pushed = []
        machine._push_mirrored_history = lambda sid: _record_async(pushed, sid)

        path.write_bytes(_event("task_started", "foreign-during-rpc")
                         + _event("task_complete", "foreign-during-rpc"))
        await machine._poll_codex_watch("sid", watch, set(), 1000.0)
        assert sdk.owned_turn_ids == set()
        assert "foreign-during-rpc" in watch["pending_wrapper_turns"]

        # The authoritative turn/start response names a different, local turn.
        sdk.remember_owned_turn_id("actual-local")
        sdk.turn_start_pending = False
        await machine._poll_codex_watch(
            "sid", watch, set(),
            1000.0 + machine.CODEX_TURN_ATTRIBUTION_GRACE + 0.01,
        )
        assert sdk.owned_turn_ids == {"actual-local"}
        assert watch["pending_wrapper_turns"] == {}
        assert ctx.needs_reload is True and pushed == ["sid"]

    asyncio.run(go())


def test_running_before_turn_start_does_not_hide_external_short_turn(tmp_path):
    async def go():
        machine, _ = _mk_machine()
        path = tmp_path / "rollout.jsonl"
        path.write_bytes(b"")
        ctx = _mk_ctx("sid", "sid")
        ctx.engine = "codex"
        ctx.state = "running"  # claimed by _handle_query, but turn/start not sent
        ctx.sdk = _CodexSdk()
        machine.sessions["sid"] = ctx
        watch = _watch(path)
        machine._watch["sid"] = watch
        pushed = []
        machine._push_mirrored_history = lambda sid: _record_async(pushed, sid)
        path.write_bytes(_event("task_started", "foreign-race")
                         + _event("task_complete", "foreign-race"))
        await machine._poll_codex_watch("sid", watch, set(), 1000.0)
        assert pushed == ["sid"] and ctx.needs_reload is True

    asyncio.run(go())


def test_completed_wrapper_turn_does_not_hide_external_short_turn(tmp_path):
    async def go():
        machine, _ = _mk_machine()
        path = tmp_path / "rollout.jsonl"
        path.write_bytes(b"")
        ctx = _mk_ctx("sid", "sid")
        ctx.engine = "codex"
        ctx.state = "running"
        sdk = _CodexSdk()
        # A stale diagnostic flag must not attribute an unknown marker to us;
        # turn_start_pending is the only unavoidable pre-response race window.
        sdk.turn_active = True
        ctx.sdk = sdk
        machine.sessions["sid"] = ctx
        watch = _watch(path)
        machine._watch["sid"] = watch
        pushed = []
        machine._push_mirrored_history = lambda sid: _record_async(pushed, sid)
        path.write_bytes(_event("task_started", "foreign-after-own")
                         + _event("task_complete", "foreign-after-own"))
        await machine._poll_codex_watch("sid", watch, set(), 1000.0)
        assert sdk.owned_turn_ids == set()
        assert pushed == [] and ctx.needs_reload is False
        await machine._poll_codex_watch(
            "sid", watch, set(),
            1000.0 + machine.CODEX_TURN_ATTRIBUTION_GRACE + 0.01,
        )
        assert pushed == ["sid"] and ctx.needs_reload is True

    asyncio.run(go())


def test_automatic_own_marker_waits_for_turn_started_notification(tmp_path):
    async def go():
        machine, _ = _mk_machine()
        path = tmp_path / "rollout.jsonl"
        path.write_bytes(b"")
        ctx = _mk_ctx("sid", "sid")
        ctx.engine = "codex"
        sdk = _CodexSdk()
        sdk.turn_active = True
        ctx.sdk = sdk
        machine.sessions["sid"] = ctx
        watch = _watch(path)
        machine._watch["sid"] = watch
        pushed = []
        machine._push_mirrored_history = lambda sid: _record_async(pushed, sid)

        path.write_bytes(_event("task_started", "automatic-own"))
        await machine._poll_codex_watch("sid", watch, set(), 1000.0)
        assert ctx.needs_reload is False and pushed == []
        assert "automatic-own" in watch["pending_wrapper_turns"]

        # Simulate the authoritative app-server turn/started notification arriving
        # after the rollout writer. The next poll reconciles it without a mirror.
        sdk.remember_owned_turn_id("automatic-own")
        await machine._poll_codex_watch("sid", watch, set(), 1001.0)
        assert watch["pending_wrapper_turns"] == {}
        assert ctx.needs_reload is False and pushed == []

    asyncio.run(go())


def test_unknown_marker_during_active_turn_becomes_external_after_grace(tmp_path):
    async def go():
        machine, _ = _mk_machine()
        path = tmp_path / "rollout.jsonl"
        path.write_bytes(b"")
        ctx = _mk_ctx("sid", "sid")
        ctx.engine = "codex"
        sdk = _CodexSdk()
        sdk.turn_active = True
        ctx.sdk = sdk
        machine.sessions["sid"] = ctx
        watch = _watch(path)
        machine._watch["sid"] = watch
        pushed = []
        machine._push_mirrored_history = lambda sid: _record_async(pushed, sid)

        path.write_bytes(_event("task_started", "foreign-no-notification")
                         + _event("task_complete", "foreign-no-notification"))
        await machine._poll_codex_watch("sid", watch, set(), 1000.0)
        assert ctx.needs_reload is False and pushed == []
        await machine._poll_codex_watch(
            "sid", watch, set(),
            1000.0 + machine.CODEX_TURN_ATTRIBUTION_GRACE + 0.01,
        )
        assert watch["pending_wrapper_turns"] == {}
        assert ctx.needs_reload is True and pushed == ["sid"]

    asyncio.run(go())


def test_pending_unknown_marker_resolves_external_when_wrapper_turn_ends(tmp_path):
    async def go():
        machine, _ = _mk_machine()
        path = tmp_path / "rollout.jsonl"
        path.write_bytes(b"")
        ctx = _mk_ctx("sid", "sid")
        ctx.engine = "codex"
        sdk = _CodexSdk()
        sdk.turn_active = True
        ctx.sdk = sdk
        machine.sessions["sid"] = ctx
        watch = _watch(path)
        machine._watch["sid"] = watch
        pushed = []
        machine._push_mirrored_history = lambda sid: _record_async(pushed, sid)

        path.write_bytes(_event("task_started", "foreign-turn-ended")
                         + _event("task_complete", "foreign-turn-ended"))
        await machine._poll_codex_watch("sid", watch, set(), 1000.0)
        sdk.turn_active = False
        await machine._poll_codex_watch("sid", watch, set(), 1000.1)
        assert watch["pending_wrapper_turns"] == {}
        assert ctx.needs_reload is True and pushed == ["sid"]

    asyncio.run(go())


def test_pending_attribution_cap_fails_stale(tmp_path):
    async def go():
        machine, _ = _mk_machine()
        machine.CODEX_TURN_TRACK_MAX = 1
        path = tmp_path / "rollout.jsonl"
        path.write_bytes(b"")
        ctx = _mk_ctx("sid", "sid")
        ctx.engine = "codex"
        sdk = _CodexSdk()
        sdk.turn_active = True
        ctx.sdk = sdk
        machine.sessions["sid"] = ctx
        watch = _watch(path)
        machine._watch["sid"] = watch
        pushed = []
        machine._push_mirrored_history = lambda sid: _record_async(pushed, sid)

        path.write_bytes(_event("task_started", "unknown-1")
                         + _event("task_started", "unknown-2"))
        await machine._poll_codex_watch("sid", watch, set(), 1000.0)
        assert len(watch["pending_wrapper_turns"]) == 1
        assert ctx.needs_reload is True and pushed == ["sid"]

    asyncio.run(go())


def test_query_is_rejected_before_state_claim_when_codex_is_external(monkeypatch):
    async def go():
        machine, transport = _mk_machine()
        ctx = _mk_ctx("sid", "sid")
        ctx.engine = "codex"
        ctx.sdk = _CodexSdk()
        machine.sessions["sid"] = ctx
        monkeypatch.setattr(machine, "_watch_session", AsyncMock(side_effect=lambda sid: None))

        async def occupied(sid):
            return True

        monkeypatch.setattr(machine, "_prime_codex_ownership", occupied)
        result = await machine._handle_query(Query(
            sid="sid", prompt="hello", msg_id="msg-1"))
        assert result.code == "busy" and result.msg_id == "msg-1"
        assert ctx.state == "idle" and ctx.turn_task is None
        assert transport.sent[-1] is result

    asyncio.run(go())


def test_codex_takeover_ignores_exact_current_holder_and_unlocks(tmp_path, monkeypatch):
    async def go():
        machine, _ = _mk_machine()
        path = tmp_path / "rollout.jsonl"
        path.write_bytes(b"")
        ctx = _mk_ctx("sid", "sid")
        ctx.engine = "codex"
        ctx.sdk = _CodexSdk()
        machine.sessions["sid"] = ctx
        holder = ProcessIdentity(451, 4501)
        watch = _watch(path)
        watch.update({"external": True, "holders": {holder}})
        machine._watch["sid"] = watch

        scans = [
            HolderScan({"sid": {holder}}, True),
            HolderScan({"sid": {holder}}, True),
        ]

        async def probe(_paths):
            return scans.pop(0)

        pushed = []
        monkeypatch.setattr(machine, "_probe_codex_holders", probe)
        async def push(sid):
            pushed.append(machine._is_external(sid))
            return History(
                session_id=sid, revision=machine._history_revision(sid),
                sid=sid, events=[], has_more=False,
                external=machine._is_external(sid))

        machine._push_mirrored_history = push
        result = await machine._handle_takeover(Takeover(
            sid="sid", cmd_id="takeover-direct-1"))
        assert result is None
        assert watch["takeover_holders"] == {holder}
        assert watch["external"] is False and ctx.needs_reload is True
        assert pushed[-1] is False
        assert await machine._prime_codex_ownership("sid") is False
        assert watch["takeover_holders"] == {holder}

    asyncio.run(go())


def test_codex_takeover_relocks_for_new_holder(tmp_path, monkeypatch):
    async def go():
        machine, _ = _mk_machine()
        path = tmp_path / "rollout.jsonl"
        path.write_bytes(b"")
        ctx = _mk_ctx("sid", "sid")
        ctx.engine = "codex"
        ctx.sdk = _CodexSdk()
        machine.sessions["sid"] = ctx
        old = ProcessIdentity(461, 4601)
        new = ProcessIdentity(462, 4602)
        watch = _watch(path)
        watch["takeover_holders"] = {old}
        machine._watch["sid"] = watch

        async def probe(_paths):
            return HolderScan({"sid": {old, new}}, True)

        monkeypatch.setattr(machine, "_probe_codex_holders", probe)
        machine._push_mirrored_history = lambda sid: _record_async([], sid)
        assert await machine._prime_codex_ownership("sid") is True
        assert watch["holders"] == {new}

    asyncio.run(go())


def test_codex_takeover_relocks_when_ignored_holder_starts_new_turn(
        tmp_path, monkeypatch):
    async def go():
        machine, _ = _mk_machine()
        path = tmp_path / "rollout.jsonl"
        path.write_bytes(b"")
        ctx = _mk_ctx("sid", "sid")
        ctx.engine = "codex"
        ctx.sdk = _CodexSdk()
        machine.sessions["sid"] = ctx
        holder = ProcessIdentity(471, 4701)
        watch = _watch(path)
        watch["takeover_holders"] = {holder}
        watch["takeover_interactive_holders"] = {holder}
        machine._watch["sid"] = watch

        async def probe(_paths):
            return HolderScan({"sid": {holder}}, True)

        pushed = []
        monkeypatch.setattr(machine, "_probe_codex_holders", probe)
        machine._push_mirrored_history = lambda sid: _record_async(
            pushed, machine._is_external(sid))
        path.write_bytes(_event("task_started", "terminal-speaks-again"))
        assert await machine._prime_codex_ownership("sid") is True
        assert pushed == [True] and ctx.needs_reload is True
        assert watch["takeover_holders"] == set()
        path.write_bytes(
            path.read_bytes() + _event("task_complete", "terminal-speaks-again"))
        assert await machine._prime_codex_ownership("sid") is True
        assert machine._is_external("sid") is True

    asyncio.run(go())


def test_codex_takeover_relocks_when_captured_holder_turn_was_pending(
        tmp_path):
    async def go():
        machine, _ = _mk_machine()
        path = tmp_path / "rollout.jsonl"
        path.write_bytes(b"")
        ctx = _mk_ctx("sid", "sid")
        ctx.engine = "codex"
        sdk = _CodexSdk()
        sdk.turn_start_pending = True
        sdk.turn_active = True
        ctx.sdk = sdk
        machine.sessions["sid"] = ctx
        holder = ProcessIdentity(472, 4702)
        watch = _watch(path)
        watch["takeover_holders"] = {holder}
        watch["takeover_interactive_holders"] = {holder}
        machine._watch["sid"] = watch
        machine._push_mirrored_history = lambda sid: _record_async([], sid)

        path.write_bytes(
            _event("task_started", "captured-during-own-rpc")
            + _event("task_complete", "captured-during-own-rpc"))
        await machine._poll_codex_watch("sid", watch, set(), 1000.0)
        assert "captured-during-own-rpc" in watch["pending_wrapper_turns"]

        # The turn/start response proves the marker was not the wrapper's turn.
        sdk.remember_owned_turn_id("actual-local")
        sdk.turn_start_pending = False
        await machine._poll_codex_watch("sid", watch, set(), 1000.1)
        assert watch["pending_wrapper_turns"] == {}
        assert watch["takeover_holders"] == set()
        assert watch["holders"] == {holder}
        assert machine._is_external("sid") is True

    asyncio.run(go())


def test_codex_takeover_fails_closed_when_holder_scan_is_incomplete(
        tmp_path, monkeypatch):
    async def go():
        machine, transport = _mk_machine()
        path = tmp_path / "rollout.jsonl"
        path.write_bytes(b"")
        ctx = _mk_ctx("sid", "sid")
        ctx.engine = "codex"
        ctx.sdk = _CodexSdk()
        machine.sessions["sid"] = ctx
        holder = ProcessIdentity(481, 4801)
        watch = _watch(path)
        watch.update({"external": True, "holders": {holder}})
        machine._watch["sid"] = watch

        async def incomplete(_paths):
            return HolderScan({"sid": set()}, False)

        monkeypatch.setattr(machine, "_probe_codex_holders", incomplete)
        result = await machine._handle_takeover(Takeover(
            sid="sid", cmd_id="takeover-direct-2"))
        assert result.code == "busy"
        assert watch["external"] is True
        assert watch["takeover_holders"] == set()
        assert transport.sent[-1] is result

    asyncio.run(go())


def test_codex_takeover_queues_until_external_turn_finishes(
        tmp_path, monkeypatch):
    async def go():
        machine, transport = _mk_machine()
        path = tmp_path / "rollout.jsonl"
        path.write_bytes(b"")
        ctx = _mk_ctx("sid", "sid")
        ctx.engine = "codex"
        ctx.sdk = _CodexSdk()
        machine.sessions["sid"] = ctx
        holder = ProcessIdentity(491, 4901)
        watch = _watch(path)
        watch.update({
            "external": True,
            "holders": {holder},
            "active_external_turns": {"terminal-running": 1000.0},
            "external_ts": 1000.0,
        })
        machine._watch["sid"] = watch

        async def complete(_paths):
            return HolderScan({"sid": {holder}}, True)

        monkeypatch.setattr(machine, "_probe_codex_holders", complete)
        result = await machine._handle_takeover(Takeover(
            sid="sid", cmd_id="takeover-direct-3"))
        assert result is None
        assert watch["external"] is True
        assert watch["takeover_holders"] == set()
        assert watch["takeover_pending"]["writers"] == {holder}
        assert transport.sent[-1].type == "takeover_state"
        assert transport.sent[-1].pending is True

        path.write_bytes(_event("task_complete", "terminal-running"))
        assert await machine._prime_codex_ownership("sid") is False
        assert watch["takeover_pending"] is None
        assert watch["takeover_holders"] == {holder}
        assert watch["external"] is False

    asyncio.run(go())


def test_queued_takeover_never_captures_a_new_holder(tmp_path, monkeypatch):
    async def go():
        machine, _ = _mk_machine()
        path = tmp_path / "rollout.jsonl"
        path.write_bytes(b"")
        ctx = _mk_ctx("sid", "sid")
        ctx.engine = "codex"
        ctx.sdk = _CodexSdk()
        machine.sessions["sid"] = ctx
        owner = ProcessIdentity(492, 4902)
        newcomer = ProcessIdentity(493, 4903)
        watch = _watch(path)
        watch.update({
            "external": True,
            "holders": {owner},
            "active_external_turns": {"owner-turn": 1000.0},
            "external_ts": 1000.0,
        })
        machine._watch["sid"] = watch
        scans = [
            HolderScan({"sid": {owner}}, True),
            HolderScan({"sid": {owner, newcomer}}, True),
        ]

        async def probe(_paths):
            return scans.pop(0)

        monkeypatch.setattr(machine, "_probe_codex_holders", probe)
        machine._push_mirrored_history = lambda sid: _record_async([], sid)
        await machine._handle_takeover(Takeover(
            sid="sid", cmd_id="takeover-new-holder"))
        path.write_bytes(_event("task_complete", "owner-turn"))

        assert await machine._prime_codex_ownership("sid") is True
        assert watch["takeover_pending"] is None
        assert watch["takeover_holders"] == set()
        assert watch["holders"] == {owner, newcomer}

    asyncio.run(go())


def test_queued_takeover_is_not_cleared_when_rollout_stat_fails(tmp_path):
    async def go():
        machine, transport = _mk_machine()
        missing = tmp_path / "missing-rollout.jsonl"
        missing.write_bytes(b"")
        owner = ProcessIdentity(496, 4906)
        newcomer = ProcessIdentity(497, 4907)
        watch = _watch(missing)
        missing.unlink()
        watch["takeover_pending"] = {
            "writers": {owner},
            "interactive": {owner},
            "turn_ids": {"owner-turn"},
        }
        machine._watch["sid"] = watch

        await machine._poll_codex_watch(
            "sid", watch, {owner, newcomer}, 1000.0,
            writers={owner, newcomer})

        assert watch["takeover_pending"]["writers"] == {owner}
        assert transport.sent == []

    asyncio.run(go())


def test_pending_cancel_without_resident_context_pushes_authoritative_history(
        tmp_path):
    async def go():
        machine, _ = _mk_machine()
        path = tmp_path / "rollout.jsonl"
        path.write_bytes(b"")
        owner = ProcessIdentity(498, 4908)
        newcomer = ProcessIdentity(499, 4909)
        watch = _watch(path)
        watch.update({
            "external": True,
            "holders": {owner},
            "writers": {owner},
            "takeover_pending": {
                "writers": {owner},
                "interactive": {owner},
                "turn_ids": {"owner-turn"},
            },
        })
        machine._watch["sid"] = watch
        pushed = []
        machine._push_mirrored_history = lambda sid: _record_async(pushed, sid)

        await machine._poll_codex_watch(
            "sid", watch, {owner, newcomer}, 1000.0,
            writers={owner, newcomer})

        assert watch["takeover_pending"] is None
        assert watch["external"] is True
        assert pushed == ["sid"]

    asyncio.run(go())


def test_queued_takeover_cancels_when_terminal_starts_another_turn(
        tmp_path, monkeypatch):
    async def go():
        machine, _ = _mk_machine()
        path = tmp_path / "rollout.jsonl"
        path.write_bytes(b"")
        ctx = _mk_ctx("sid", "sid")
        ctx.engine = "codex"
        ctx.sdk = _CodexSdk()
        machine.sessions["sid"] = ctx
        holder = ProcessIdentity(494, 4904)
        watch = _watch(path)
        watch.update({
            "external": True,
            "holders": {holder},
            "active_external_turns": {"first-turn": 1000.0},
            "external_ts": 1000.0,
        })
        machine._watch["sid"] = watch

        async def probe(_paths):
            return HolderScan({"sid": {holder}}, True)

        monkeypatch.setattr(machine, "_probe_codex_holders", probe)
        machine._push_mirrored_history = lambda sid: _record_async([], sid)
        await machine._handle_takeover(Takeover(
            sid="sid", cmd_id="takeover-next-turn"))
        path.write_bytes(
            _event("task_complete", "first-turn")
            + _event("task_started", "second-turn")
            + _event("task_complete", "second-turn"))

        assert await machine._prime_codex_ownership("sid") is True
        assert watch["takeover_pending"] is None
        assert watch["takeover_holders"] == set()
        assert watch["holders"] == {holder}

    asyncio.run(go())


def test_queued_takeover_waits_for_complete_holder_scan(
        tmp_path, monkeypatch):
    async def go():
        machine, _ = _mk_machine()
        path = tmp_path / "rollout.jsonl"
        path.write_bytes(b"")
        ctx = _mk_ctx("sid", "sid")
        ctx.engine = "codex"
        ctx.sdk = _CodexSdk()
        machine.sessions["sid"] = ctx
        holder = ProcessIdentity(495, 4905)
        watch = _watch(path)
        watch.update({
            "external": True,
            "holders": {holder},
            "writers": {holder},
            "active_external_turns": {"scan-turn": 1000.0},
            "external_ts": 1000.0,
        })
        machine._watch["sid"] = watch
        scans = [
            HolderScan({"sid": {holder}}, True),
            HolderScan({"sid": set()}, False),
            HolderScan({"sid": {holder}}, True),
        ]

        async def probe(_paths):
            return scans.pop(0)

        monkeypatch.setattr(machine, "_probe_codex_holders", probe)
        machine._push_mirrored_history = lambda sid: _record_async([], sid)
        await machine._handle_takeover(Takeover(
            sid="sid", cmd_id="takeover-incomplete-scan"))
        path.write_bytes(_event("task_complete", "scan-turn"))

        assert await machine._prime_codex_ownership("sid") is True
        assert watch["takeover_pending"]
        assert watch["takeover_holders"] == set()
        assert await machine._prime_codex_ownership("sid") is False
        assert watch["takeover_pending"] is None
        assert watch["takeover_holders"] == {holder}

    asyncio.run(go())


def test_prime_publishes_holder_edges_and_marks_context_stale(tmp_path, monkeypatch):
    async def go():
        machine, _ = _mk_machine()
        path = tmp_path / "rollout.jsonl"
        path.write_bytes(b"")
        ctx = _mk_ctx("sid", "sid")
        ctx.engine = "codex"
        ctx.sdk = _CodexSdk()
        machine.sessions["sid"] = ctx
        watch = _watch(path)
        machine._watch["sid"] = watch
        holder = ProcessIdentity(501, 5001)
        scans = [HolderScan({"sid": {holder}}, True), HolderScan({"sid": set()}, True)]

        async def probe(_paths):
            return scans.pop(0)

        pushed = []
        monkeypatch.setattr(machine, "_probe_codex_holders", probe)
        machine._push_mirrored_history = lambda sid: _record_async(
            pushed, machine._is_external(sid))
        assert await machine._prime_codex_ownership("sid") is True
        assert await machine._prime_codex_ownership("sid") is False
        assert pushed == [True, False]
        assert ctx.needs_reload is True

    asyncio.run(go())


def test_prime_consumes_short_lived_external_growth_before_query(tmp_path, monkeypatch):
    class Journal:
        def __init__(self):
            self.cleaned = False

        def cleanup(self, *, force=False):
            assert force is True
            self.cleaned = True

    async def go():
        machine, _ = _mk_machine()
        path = tmp_path / "rollout.jsonl"
        path.write_bytes(b"")
        ctx = _mk_ctx("sid", "sid")
        ctx.engine = "codex"
        ctx.sdk = _CodexSdk()
        journal = Journal()
        ctx.codex_checkpoint = journal
        machine.sessions["sid"] = ctx
        watch = _watch(path)
        machine._watch["sid"] = watch
        path.write_bytes(_event("task_started", "short-external")
                         + _event("task_complete", "short-external"))

        async def probe(_paths):
            return HolderScan({"sid": set()}, True)

        pushed = []
        monkeypatch.setattr(machine, "_probe_codex_holders", probe)
        machine._push_mirrored_history = lambda sid: _record_async(pushed, sid)
        assert await machine._prime_codex_ownership("sid") is False
        assert ctx.needs_reload is True and pushed == ["sid"]
        assert journal.cleaned is True
        assert ctx.codex_checkpoint is None
        assert watch["size"] == path.stat().st_size

    asyncio.run(go())


def test_incomplete_prime_preserves_existing_lock(tmp_path, monkeypatch):
    async def go():
        machine, _ = _mk_machine()
        path = tmp_path / "rollout.jsonl"
        path.write_bytes(b"")
        watch = _watch(path)
        holder = ProcessIdentity(601, 6001)
        watch.update({"external": True, "holders": {holder}})
        machine._watch["sid"] = watch

        async def incomplete(_paths):
            return HolderScan({"sid": set()}, False)

        pushed = []
        monkeypatch.setattr(machine, "_probe_codex_holders", incomplete)
        machine._push_mirrored_history = lambda sid: _record_async(pushed, sid)
        assert await machine._prime_codex_ownership("sid") is True
        assert watch["holders"] == {holder} and pushed == []

    asyncio.run(go())


def test_incomplete_prime_keeps_new_positive_holder_evidence(tmp_path, monkeypatch):
    async def go():
        machine, _ = _mk_machine()
        path = tmp_path / "rollout.jsonl"
        path.write_bytes(b"")
        watch = _watch(path)
        machine._watch["sid"] = watch
        new_holder = ProcessIdentity(611, 6101)

        async def incomplete_with_positive(_paths):
            return HolderScan({"sid": {new_holder}}, False)

        monkeypatch.setattr(machine, "_probe_codex_holders", incomplete_with_positive)
        machine._push_mirrored_history = lambda sid: _record_async([], sid)
        assert await machine._prime_codex_ownership("sid") is True
        assert watch["holders"] == {new_holder}

    asyncio.run(go())


def test_rotation_marks_resident_context_stale_and_mirrors(tmp_path):
    async def go():
        machine, _ = _mk_machine()
        path = tmp_path / "rollout.jsonl"
        path.write_bytes(b"old\n")
        ctx = _mk_ctx("sid", "sid")
        ctx.engine = "codex"
        ctx.sdk = _CodexSdk()
        machine.sessions["sid"] = ctx
        watch = _watch(path)
        machine._watch["sid"] = watch
        replacement = tmp_path / "replacement.jsonl"
        replacement.write_bytes(_event("task_started", "foreign-rotated")
                                + _event("task_complete", "foreign-rotated"))
        replacement.replace(path)
        pushed = []
        machine._push_mirrored_history = lambda sid: _record_async(pushed, sid)
        await machine._poll_codex_watch("sid", watch, set(), 1000.0)
        assert ctx.needs_reload is True and pushed == ["sid"]
        assert watch["file_id"] == (path.stat().st_dev, path.stat().st_ino)
        assert watch["size"] == path.stat().st_size

    asyncio.run(go())


def test_cold_codex_history_registers_codex_watcher(tmp_path, monkeypatch):
    path = tmp_path / "rollout.jsonl"
    path.write_bytes(b"")
    machine, _ = _mk_machine()
    monkeypatch.setattr(
        machine_module, "codex_rollout_path",
        lambda sid: str(path) if sid == "cold-codex" else None)
    monkeypatch.setattr(machine_module, "transcript_path", lambda _sid: None)
    asyncio.run(machine._watch_session("cold-codex"))
    assert machine._watch["cold-codex"]["engine"] == "codex"
    assert machine._watch["cold-codex"]["path"] == str(path)


@pytest.mark.asyncio
async def test_focused_codex_watch_rebases_history_on_catalog_continuation(tmp_path, monkeypatch):
    sid = "resumed-codex"
    first = tmp_path / "older.jsonl"
    current = tmp_path / "continuation.jsonl"
    first.write_bytes(b"")
    current.write_bytes(b"")
    machine, _ = _mk_machine()
    machine.focused_sid = sid
    watch = machine._watch[sid] = _watch(first)
    before = machine._history_revision(sid)
    # Both paths exist and the old one is unchanged. Only the catalog moved.
    monkeypatch.setattr(machine, "_codex_catalog_rollout_for_wire", lambda _sid: str(current))
    mirror = AsyncMock()
    monkeypatch.setattr(machine, "_push_mirrored_history", mirror)
    await machine._poll_codex_watch(sid, watch, set(), 100)
    updated = machine._history_revision(sid)
    assert updated != before and watch["path"] == str(current)
    mirror.assert_awaited_once_with(sid)
    await machine._poll_codex_watch(sid, watch, set(), 106)
    assert machine._history_revision(sid) == updated


def test_cold_codex_watcher_seeds_unfinished_external_turn(tmp_path, monkeypatch):
    path = tmp_path / "rollout.jsonl"
    path.write_bytes(
        _event("task_started", "finished")
        + _event("task_complete", "finished")
        + _event("task_started", "still-running"))
    machine, _ = _mk_machine()
    monkeypatch.setattr(
        machine_module, "codex_rollout_path",
        lambda sid: str(path) if sid == "cold-active" else None)
    monkeypatch.setattr(machine_module, "transcript_path", lambda _sid: None)
    asyncio.run(machine._watch_session("cold-active"))
    watch = machine._watch["cold-active"]
    assert set(watch["active_external_turns"]) == {"still-running"}
    assert watch["external"] is True


def test_cold_codex_watcher_seeds_latest_completed_terminal_fence(
    tmp_path, monkeypatch,
):
    path = tmp_path / "rollout.jsonl"
    path.write_bytes(
        _event("task_started", "cold-completed")
        + _event("task_complete", "cold-completed")
    )
    machine, _ = _mk_machine()
    monkeypatch.setattr(
        machine_module, "codex_rollout_path",
        lambda sid: str(path) if sid == "cold-completed-session" else None,
    )
    monkeypatch.setattr(machine_module, "transcript_path", lambda _sid: None)

    asyncio.run(machine._watch_session("cold-completed-session"))

    fences = machine._codex_terminal_ledger.snapshot(
        "cold-completed-session",
        path,
        revision=machine._history_revision("cold-completed-session"),
    )
    assert [(fence.turn_id, fence.status) for fence in fences] == [
        ("cold-completed", "completed")]
    assert not machine._codex_terminal_persist_tasks

    # Falling back from an incomplete official projection advances only the
    # read-side History revision. The source-bound cold terminal must remain
    # available to the rollout page assembled under that new revision.
    machine._activate_codex_rollout_history("cold-completed-session")
    rebased = machine._codex_terminal_ledger.snapshot(
        "cold-completed-session",
        path,
        revision=machine._history_revision("cold-completed-session"),
    )
    assert [(fence.turn_id, fence.status) for fence in rebased] == [
        ("cold-completed", "completed")]


def test_sidebar_watch_preserves_private_app_seed_without_stable_writer(
        tmp_path, monkeypatch):
    async def go():
        path = tmp_path / "rollout.jsonl"
        path.write_bytes(_event("task_started", "private-app-turn"))
        machine, _ = _mk_machine()
        monkeypatch.setattr(
            machine_module, "codex_rollout_path",
            lambda sid: str(path) if sid == "private-app" else None)
        monkeypatch.setattr(machine_module, "transcript_path", lambda _sid: None)

        await machine._watch_session("private-app", sidebar=True)
        watch = machine._watch["private-app"]
        scan = HolderScan({"private-app": set()}, True)
        holders, writers, private_holders = machine._codex_holder_sets(
            watch, scan, "private-app")
        machine._push_mirrored_history = lambda sid: _record_async([], sid)
        await machine._poll_codex_watch(
            "private-app", watch, holders, 1000.0, writers=writers)

        assert private_holders == set()
        assert set(watch["active_external_turns"]) == {"private-app-turn"}
        assert machine._codex_sidebar_watch_state(watch) == "running"

    asyncio.run(go())


def test_sidebar_watch_emits_running_and_idle_lifecycle(tmp_path, monkeypatch):
    async def go():
        path = tmp_path / "rollout.jsonl"
        path.write_bytes(b"")
        machine, transport = _mk_machine()
        monkeypatch.setattr(
            machine_module, "codex_rollout_path",
            lambda sid: str(path) if sid == "private-app" else None)
        monkeypatch.setattr(machine_module, "transcript_path", lambda _sid: None)
        await machine._watch_session("private-app", sidebar=True)
        watch = machine._watch["private-app"]
        machine._push_mirrored_history = lambda sid: _record_async([], sid)

        with path.open("ab") as stream:
            stream.write(_event("task_started", "private-app-turn"))
        await machine._poll_codex_watch(
            "private-app", watch, set(), 1000.0, writers=set())
        with path.open("ab") as stream:
            stream.write(_event("task_complete", "private-app-turn"))
        await machine._poll_codex_watch(
            "private-app", watch, set(), 1001.0, writers=set())

        activity = [message for message in transport.sent
                    if isinstance(message, SessionActivity)]
        assert [(message.session_id, message.state) for message in activity] == [
            ("private-app", "running"),
            ("private-app", "idle"),
        ]

    asyncio.run(go())


def test_interrupted_rollout_terminal_commits_after_quiet_grace_even_with_writer(
    tmp_path,
):
    async def go():
        path = tmp_path / "interrupted.jsonl"
        path.write_bytes(b"")
        machine, _ = _mk_machine()
        sid = "interrupted-session"
        ctx = _mk_ctx(sid, sid)
        ctx.engine = "codex"
        ctx.sdk = _CodexSdk()
        machine.sessions[sid] = ctx
        watch = _watch(path)
        machine._watch[sid] = watch
        machine._codex_rollout_for_wire = lambda _sid: str(path)
        machine._push_mirrored_history = lambda sid: _record_async([], sid)
        passive_writer = ProcessIdentity(901, 9001)

        path.write_bytes(
            _event("task_started", "interrupted-turn")
            + _event("turn_aborted", "interrupted-turn")
        )
        await machine._poll_codex_watch(
            sid,
            watch,
            set(),
            1000.0,
            writers={passive_writer},
        )
        assert machine._codex_terminal_ledger.snapshot(
            sid, path, revision=machine._history_revision(sid),
        ) == ()

        with path.open("ab") as stream:
            stream.write(
                b'{"type":"event_msg","payload":{"type":"agent_message",'
                b'"message":"trailing flush"}}\n'
            )
        await machine._poll_codex_watch(
            sid,
            watch,
            set(),
            1002.0,
            writers={passive_writer},
        )
        await machine._poll_codex_watch(
            sid,
            watch,
            set(),
            1004.0,
            writers={passive_writer},
        )
        assert machine._codex_terminal_ledger.snapshot(
            sid, path, revision=machine._history_revision(sid),
        ) == ()

        await machine._poll_codex_watch(
            sid,
            watch,
            set(),
            1006.0,
            writers={passive_writer},
        )
        fences = machine._codex_terminal_ledger.snapshot(
            sid, path, revision=machine._history_revision(sid),
        )
        assert [(fence.turn_id, fence.status) for fence in fences] == [
            ("interrupted-turn", "interrupted")]
        tasks = list(machine._codex_terminal_persist_tasks)
        if tasks:
            await asyncio.gather(*tasks)

    asyncio.run(go())


def test_interrupted_rollout_terminal_drops_proven_compaction_continuation(
    tmp_path,
):
    async def go():
        path = tmp_path / "compact-continuation.jsonl"
        path.write_bytes(b"")
        machine, _ = _mk_machine()
        sid = "compact-continuation-session"
        ctx = _mk_ctx(sid, sid)
        ctx.engine = "codex"
        ctx.sdk = _CodexSdk()
        ctx.sdk.compaction_continuation_turn_ids = frozenset({"compact-turn"})
        machine.sessions[sid] = ctx
        watch = _watch(path)
        machine._watch[sid] = watch
        machine._codex_rollout_for_wire = lambda _sid: str(path)
        machine._push_mirrored_history = lambda sid: _record_async([], sid)

        path.write_bytes(
            _event("task_started", "compact-turn")
            + _event("turn_aborted", "compact-turn")
        )
        await machine._poll_codex_watch(sid, watch, set(), 1000.0)
        await machine._poll_codex_watch(sid, watch, set(), 1004.0)

        assert watch["terminal_candidates"] == {}
        assert machine._codex_terminal_ledger.snapshot(
            sid, path, revision=machine._history_revision(sid),
        ) == ()

    asyncio.run(go())


def test_newer_rollout_lifecycle_retires_provisional_interrupt(tmp_path):
    async def go():
        path = tmp_path / "newer-lifecycle.jsonl"
        path.write_bytes(b"")
        machine, _ = _mk_machine()
        sid = "newer-lifecycle-session"
        ctx = _mk_ctx(sid, sid)
        ctx.engine = "codex"
        ctx.sdk = _CodexSdk()
        machine.sessions[sid] = ctx
        watch = _watch(path)
        machine._watch[sid] = watch
        machine._codex_rollout_for_wire = lambda _sid: str(path)
        machine._push_mirrored_history = lambda sid: _record_async([], sid)

        path.write_bytes(
            _event("task_started", "old-interrupt")
            + _event("turn_aborted", "old-interrupt")
        )
        await machine._poll_codex_watch(sid, watch, set(), 1000.0)
        assert set(watch["terminal_candidates"]) == {"old-interrupt"}

        with path.open("ab") as stream:
            stream.write(
                _event("task_started", "new-completion")
                + _event("task_complete", "new-completion")
            )
        await machine._poll_codex_watch(sid, watch, set(), 1001.0)

        assert watch["terminal_candidates"] == {}
        fences = machine._codex_terminal_ledger.snapshot(
            sid, path, revision=machine._history_revision(sid),
        )
        assert [(fence.turn_id, fence.status) for fence in fences] == [
            ("new-completion", "completed")]
        tasks = list(machine._codex_terminal_persist_tasks)
        if tasks:
            await asyncio.gather(*tasks)

    asyncio.run(go())


def test_cold_orphan_seed_unlocks_on_first_complete_empty_holder_scan(
        tmp_path, monkeypatch):
    async def go():
        path = tmp_path / "rollout.jsonl"
        path.write_bytes(_event("task_started", "crashed-yesterday"))
        machine, _ = _mk_machine()
        ctx = _mk_ctx("cold-orphan", "cold-orphan")
        ctx.engine = "codex"
        ctx.sdk = _CodexSdk()
        machine.sessions["cold-orphan"] = ctx
        monkeypatch.setattr(
            machine_module, "codex_rollout_path",
            lambda sid: str(path) if sid == "cold-orphan" else None)
        monkeypatch.setattr(machine_module, "transcript_path", lambda _sid: None)
        await machine._watch_session("cold-orphan")
        watch = machine._watch["cold-orphan"]
        assert watch["external"] is True

        async def empty_scan(_paths):
            return HolderScan({"cold-orphan": set()}, True)

        monkeypatch.setattr(machine, "_probe_codex_holders", empty_scan)
        machine._push_mirrored_history = lambda sid: _record_async([], sid)
        assert await machine._prime_codex_ownership("cold-orphan") is False
        assert watch["active_external_turns"] == {}
        assert watch["seeded_external_turns"] == set()

    asyncio.run(go())


def test_codex_tail_seed_ignores_old_orphan_after_later_completed_turn(tmp_path):
    path = tmp_path / "rollout.jsonl"
    path.write_bytes(
        _event("task_started", "old-orphan")
        + _event("task_started", "later")
        + _event("task_complete", "later"))
    active, partial = machine_module.WrapperMachine._codex_tail_state(
        str(path), path.stat().st_size)
    assert active == set() and partial == b""


def test_codex_tail_seed_finds_start_before_more_than_old_four_mib_window(tmp_path):
    path = tmp_path / "rollout.jsonl"
    # Regression: WATCH_READ_MAX is 4 MiB, but a single Codex output record in a
    # real rollout can exceed that. The cold seed has its own larger bounded tail.
    large_output = (
        b'{"type":"event_msg","payload":{"type":"agent_message_delta",'
        b'"delta":"' + (b"x" * (5 * 1024 * 1024)) + b'"}}\n')
    path.write_bytes(_event("task_started", "large-active") + large_output)
    active, partial = machine_module.WrapperMachine._codex_tail_state(
        str(path), path.stat().st_size)
    assert active == {"large-active"} and partial == b""


def test_reverse_cold_watch_resumes_across_oversized_records(tmp_path):
    from cc_remote.wrapper.codex_stream import codex_cold_turn_start

    path = tmp_path / "rollout.jsonl"
    partial = _event("task_complete", "desktop").rstrip()
    path.write_bytes(
        _event("task_started", "desktop")
        + b'{"type":"response_item","output":"' + b"x" * (2 * 1024 * 1024) + b'"}\n'
        + partial)
    size = path.stat().st_size
    started, cursor = codex_cold_turn_start(path, size, page_bytes=1024 * 1024)
    assert started is None and 0 < cursor < size
    assert codex_cold_turn_start(path, cursor) == ("desktop", 0)
    with path.open("ab") as f:
        f.write(b"\n")
    assert codex_cold_turn_start(path, size + 1) == (None, 0)


@pytest.mark.parametrize("terminal", [None, "task_completed", "turn_aborted"])
def test_cold_desktop_writer_recovers_long_turn_beyond_watch_tail(
        tmp_path, monkeypatch, terminal):
    async def go():
        machine, transport = _mk_machine()
        sid = "cold-desktop"
        path = tmp_path / "rollout.jsonl"
        path.write_bytes(
            _event("task_started", "older-orphan")
            + _event("task_started", "desktop")
            + (_event(terminal, "desktop") if terminal else b"")
            + b'{"type":"response_item","payload":{"output":"' + b"x" * 4096 + b'"}}\n'
            + b'{"type":"response_item","payload":{"type":"task_started","turn_id":"fake"}}\n')
        monkeypatch.setattr(machine_module, "codex_rollout_path", lambda _: str(path))
        monkeypatch.setattr(type(machine), "CODEX_TAIL_READ_MAX", 128)
        sent = []
        machine._push_mirrored_history = lambda key: _record_async(sent, key)
        await machine._watch_session(sid)
        watch = machine._watch[sid]
        writer = {ProcessIdentity(999, 1)}

        async def poll(now, private):
            await machine._poll_codex_watch(
                sid, watch, set(), now, writers=private, private_holders=private)

        await poll(1, set())
        assert not watch["active_external_turns"]
        await poll(2, writer)
        await poll(3, writer)
        if terminal:
            assert not watch["external"] and not sent
            return
        assert watch["desktop_active"] and watch["external"]
        assert set(watch["active_external_turns"]) == {"desktop"}
        assert sent == [sid]
        with path.open("ab") as f:
            f.write(_event("task_complete", "desktop"))
        await poll(4, writer)
        assert not watch["external"] and not watch["active_external_turns"]
        assert [e.state for e in transport.sent if isinstance(e, SessionActivity)] == ["running", "idle"]
        assert sent == [sid, sid]

    asyncio.run(go())


def test_codex_tail_seed_preserves_partial_record_for_next_poll(
        tmp_path, monkeypatch):
    async def go():
        complete = _event("task_started", "split-start")
        split = len(complete) // 2
        path = tmp_path / "rollout.jsonl"
        path.write_bytes(complete[:split])
        machine, _ = _mk_machine()
        monkeypatch.setattr(
            machine_module, "codex_rollout_path",
            lambda sid: str(path) if sid == "cold-partial" else None)
        monkeypatch.setattr(machine_module, "transcript_path", lambda _sid: None)
        await machine._watch_session("cold-partial")
        watch = machine._watch["cold-partial"]
        assert watch["partial"] == complete[:split]
        with path.open("ab") as stream:
            stream.write(complete[split:])
        machine._push_mirrored_history = lambda sid: _record_async([], sid)
        await machine._poll_codex_watch("cold-partial", watch, set(), 1000.0)
        assert set(watch["active_external_turns"]) == {"split-start"}
        assert watch["external"] is True

    asyncio.run(go())


def test_final_turn_preflight_cancels_before_sdk_query(monkeypatch):
    class RunSdk(_CodexSdk):
        effort = "high"
        applied_effort = "high"
        tier_dirty = False

        def __init__(self):
            super().__init__()
            self.queries = 0

        async def query(self, _prompt, images=None):
            self.queries += 1

    async def go():
        machine, transport = _mk_machine()
        ctx = _mk_ctx("sid", "sid")
        ctx.engine = "codex"
        ctx.state = "running"
        ctx.active_msg_id = "msg-final"
        sdk = RunSdk()
        ctx.sdk = sdk
        machine.sessions["sid"] = ctx

        async def occupied(_sid):
            return True

        monkeypatch.setattr(machine, "_prime_codex_ownership", occupied)
        await machine._run_turn(ctx, "hello")
        assert sdk.queries == 0 and ctx.state == "idle"
        assert any(getattr(event, "code", None) == "busy"
                   and event.msg_id == "msg-final" for event in transport.sent)

    asyncio.run(go())


class _RunTurnSdk(_CodexSdk):
    model = "gpt-test"
    effort = "high"
    applied_effort = "high"
    service_tier = None
    tier_dirty = False

    def __init__(self):
        super().__init__()
        self.queries = 0
        self.reconnects = 0

    async def force_reconnect(self, **_kwargs):
        self.reconnects += 1

    async def query(
        self, _prompt, images=None, *, client_user_message_id=None,
    ):
        self.queries += 1

    async def receive_response(self):
        yield {
            "method": "turn/completed",
            "params": {"turn": {"id": "remote", "status": "completed"}},
        }


def test_final_preflight_reloads_short_external_turn_before_query(monkeypatch):
    async def go():
        machine, _ = _mk_machine()
        ctx = _mk_ctx("sid", "sid")
        ctx.engine = "codex"
        ctx.state = "running"
        ctx.active_msg_id = "msg-reload"
        sdk = _RunTurnSdk()
        ctx.sdk = sdk
        machine.sessions["sid"] = ctx
        probes = 0

        async def changed_then_clean(_sid):
            nonlocal probes
            probes += 1
            if probes == 1:
                ctx.needs_reload = True
            return False

        monkeypatch.setattr(machine, "_prime_codex_ownership", changed_then_clean)
        await machine._run_turn(ctx, "hello")
        assert probes == 2
        assert sdk.reconnects == 1 and sdk.queries == 1
        assert ctx.needs_reload is False and ctx.state == "idle"

    asyncio.run(go())


def test_final_preflight_cancels_if_transcript_changes_during_reload(monkeypatch):
    async def go():
        machine, transport = _mk_machine()
        ctx = _mk_ctx("sid", "sid")
        ctx.engine = "codex"
        ctx.state = "running"
        ctx.active_msg_id = "msg-race"
        sdk = _RunTurnSdk()
        ctx.sdk = sdk
        machine.sessions["sid"] = ctx
        probes = 0

        async def changes_on_both_probes(_sid):
            nonlocal probes
            probes += 1
            ctx.needs_reload = True
            return False

        monkeypatch.setattr(machine, "_prime_codex_ownership", changes_on_both_probes)
        await machine._run_turn(ctx, "hello")
        assert probes == 2
        assert sdk.reconnects == 1 and sdk.queries == 0
        assert ctx.needs_reload is True and ctx.state == "idle"
        assert any(getattr(event, "code", None) == "busy"
                   and event.msg_id == "msg-race" for event in transport.sent)

    asyncio.run(go())


def test_interrupt_during_first_final_preflight_never_starts_query(monkeypatch):
    async def go():
        machine, _ = _mk_machine()
        ctx = _mk_ctx("sid", "sid")
        ctx.engine = "codex"
        ctx.state = "running"
        ctx.active_msg_id = "msg-interrupt-first"
        sdk = _RunTurnSdk()
        ctx.sdk = sdk
        machine.sessions["sid"] = ctx

        async def interrupted(_sid):
            ctx.interrupt_event.set()
            ctx.state = "interrupting"
            return False

        monkeypatch.setattr(machine, "_prime_codex_ownership", interrupted)
        await machine._run_turn(ctx, "hello")
        assert sdk.reconnects == 0 and sdk.queries == 0
        assert ctx.state == "idle"

    asyncio.run(go())


def test_interrupt_during_second_final_preflight_never_starts_query(monkeypatch):
    async def go():
        machine, _ = _mk_machine()
        ctx = _mk_ctx("sid", "sid")
        ctx.engine = "codex"
        ctx.state = "running"
        ctx.active_msg_id = "msg-interrupt-second"
        sdk = _RunTurnSdk()
        ctx.sdk = sdk
        machine.sessions["sid"] = ctx
        probes = 0

        async def dirty_then_interrupted(_sid):
            nonlocal probes
            probes += 1
            if probes == 1:
                ctx.needs_reload = True
            else:
                ctx.interrupt_event.set()
                ctx.state = "interrupting"
            return False

        monkeypatch.setattr(machine, "_prime_codex_ownership", dirty_then_interrupted)
        await machine._run_turn(ctx, "hello")
        assert probes == 2
        assert sdk.reconnects == 1 and sdk.queries == 0
        assert ctx.state == "idle"

    asyncio.run(go())
