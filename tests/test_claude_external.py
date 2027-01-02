"""Zero-token regressions for Claude terminal ownership and takeover."""
from __future__ import annotations
from unittest.mock import AsyncMock

import asyncio
import json
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from claude_agent_sdk.types import ResultMessage, SystemMessage

from cc_remote.wrapper import claude_external as claude_external_module
from cc_remote.wrapper import machine as machine_module
from cc_remote.protocol import (
    Query, QueryQueueState, Takeover, TurnBinding, UpdateQueuedQuery, UserMsg,
)
from cc_remote.wrapper.claude_controls import ClaudeControls
from cc_remote.wrapper.claude_external import (
    claude_session_holders,
    classify_claude_growth,
)
from cc_remote.wrapper.codex_external import HolderScan, ProcessIdentity
from tests.test_multisession import _mk_ctx, _mk_machine


def _watch(path) -> dict:
    stat = path.stat()
    return {
        "path": str(path),
        "size": stat.st_size,
        "file_id": (stat.st_dev, stat.st_ino),
        "engine": "claude",
        "external_ts": 0.0,
        "external": False,
        "holders": set(),
        "takeover_pending": False,
        "scan_complete": True,
        "file_available": True,
    }


@pytest.fixture
def cost_state_row() -> bytes:
    return (json.dumps({
        "type": "cost-state",
        "sessionId": "sid",
        "totalCostUSD": 0.06,
        "totalAPIDuration": 1200,
        "totalDuration": 10000,
        "modelUsage": {
            "test-model": {"inputTokens": 12, "outputTokens": 3},
        },
    }) + "\n").encode()


@pytest.fixture
def task_notification_rows() -> tuple[bytes, ...]:
    content = (
        "<task-notification>\n<task-id>finished-task</task-id>\n"
        "<tool-use-id>toolu_finished</tool-use-id>\n"
        "<status>completed</status>\n<summary>Done</summary>\n</task-notification>"
    )
    return tuple((json.dumps(row) + "\n").encode() for row in (
        {"type": "queue-operation", "operation": "enqueue", "sessionId": "sid", "content": content},
        {"type": "queue-operation", "operation": "dequeue", "sessionId": "sid"},
        {"type": "user", "uuid": "notification-user", "entrypoint": "sdk-py",
         "promptSource": "system", "origin": {"kind": "task-notification"},
         "message": {"role": "user", "content": content}},
    ))


@pytest.fixture
def fork_copy_notice() -> dict:
    return {
        "type": "user",
        "isMeta": True,
        "origin": {"kind": "task-notification"},
        "message": {
            "role": "user",
            "content": (
                "<task-notification>\n<task-id>a1713754a4a554a7f</task-id>\n"
                "<note>This conversation is a copy. This background work belongs "
                "to the original conversation, and its result goes there. "
                "Don't wait for it here.</note>\n</task-notification>"
            ),
        },
    }


@pytest.fixture
def resume_bookkeeping() -> bytes:
    # Claude Code 2.1.347 can write these on resume or disconnect without a turn.
    return (
        b'{"type":"last-prompt","lastPrompt":"Latest prompt","leafUuid":"cached-leaf"}\n'
        b'{"type":"custom-title","customTitle":"Fork"}\n'
        b'{"type":"tools-used","tools":["Agent"]}\n'
        b'{"type":"api-request-route","provider":"firstParty"}\n'
        b'{"type":"api-request-shape","shapeHash":"shape"}\n'
        b'{"type":"api-request-blob","message":{"role":"user","content":"copied"}}\n'
        b'{"type":"api-request","requestDigest":"digest"}\n'
    )


def _fake_process(
    root: Path,
    pid: int,
    start: int,
    *,
    parent_pid: int = 1,
    cwd: Path | None = None,
    cmdline: tuple[str, ...] = (),
    environ: tuple[str, ...] | None = None,
) -> Path:
    proc = root / str(pid)
    proc.mkdir(parents=True)
    fields = ["S"] + ["0"] * 18 + [str(start)] + ["0"] * 4
    fields[1] = str(parent_pid)
    (proc / "stat").write_text(f"{pid} (claude) " + " ".join(fields))
    (proc / "cmdline").write_bytes(
        b"\0".join(arg.encode() for arg in cmdline) + (b"\0" if cmdline else b""))
    if cwd is not None:
        (proc / "cwd").symlink_to(cwd)
    if environ is not None:
        (proc / "environ").write_bytes(
            b"\0".join(item.encode() for item in environ)
            + (b"\0" if environ else b"")
        )
    return proc


def test_claude_process_scan_scopes_identical_uuid_by_config_dir(tmp_path):
    native_id = "11111111-1111-4111-8111-111111111111"
    personal_sid = f"personal@{native_id}"
    company_sid = f"company@{native_id}"
    project = tmp_path / "project"
    project.mkdir()
    personal_root = tmp_path / "personal"
    company_root = tmp_path / "company"
    proc_root = tmp_path / "proc"
    _fake_process(
        proc_root,
        105,
        1005,
        cwd=project,
        cmdline=("/usr/local/bin/claude", "--resume", native_id),
        environ=(f"CLAUDE_CONFIG_DIR={company_root}",),
    )

    scan = claude_session_holders(
        {personal_sid: "personal.jsonl", company_sid: "company.jsonl"},
        {personal_sid: str(project), company_sid: str(project)},
        wrapper_pid=900,
        proc_root=str(proc_root),
        config_dirs={
            personal_sid: str(personal_root),
            company_sid: str(company_root),
        },
        native_session_ids={
            personal_sid: native_id,
            company_sid: native_id,
        },
        default_config_dir=str(personal_root),
    )

    assert scan.complete is True
    assert scan.holders[personal_sid] == set()
    assert scan.holders[company_sid] == {ProcessIdentity(105, 1005)}


def test_claude_profile_scan_fails_closed_when_environment_is_unreadable(
    tmp_path,
):
    native_id = "11111111-1111-4111-8111-111111111111"
    sid = f"personal@{native_id}"
    project = tmp_path / "project"
    project.mkdir()
    proc_root = tmp_path / "proc"
    _fake_process(
        proc_root,
        106,
        1006,
        cwd=project,
        cmdline=("claude", "--resume", native_id),
    )

    scan = claude_session_holders(
        {sid: "personal.jsonl"},
        {sid: str(project)},
        wrapper_pid=900,
        proc_root=str(proc_root),
        config_dirs={sid: str(tmp_path / "personal")},
        native_session_ids={sid: native_id},
        default_config_dir=str(tmp_path / "personal"),
    )

    assert scan.complete is False
    assert scan.holders[sid] == set()


@pytest.mark.parametrize("failure", ["cwd", "catalog", "registry", "global"])
def test_proc_scan_isolates_failures_only_after_account_is_known(tmp_path, failure):
    root = tmp_path / "proc"
    a, b = tmp_path / "a", tmp_path / "b"
    _fake_process(
        root, 111, 1111, cmdline=("claude", "-c"),
        cwd=None if failure in {"cwd", "global"} else tmp_path,
        environ=(f"CLAUDE_CONFIG_DIR={a}",))
    if failure == "registry":
        (a / "sessions").mkdir(parents=True)
        (a / "sessions/111.json").write_text("bad")
    if failure == "global":
        _fake_process(root, 113, 1113, cmdline=("claude",))
    # An explicit resume on the other account needs no cwd. Neither account
    # may inherit ownership from the other's identical native UUID.
    _fake_process(
        root, 112, 1112, cmdline=("claude", "--resume", "same"),
        environ=(f"CLAUDE_CONFIG_DIR={b}",))
    scan = claude_session_holders(
        {"a": "a", "b": "b", "sibling": "c"},
        {sid: str(tmp_path) for sid in ("a", "b", "sibling")},
        wrapper_pid=900, proc_root=str(root),
        config_dirs={"a": str(a), "b": str(b), "sibling": str(b)},
        native_session_ids={"a": "same", "b": "same", "sibling": "other"},
        continue_resolver=lambda *_: None if failure == "catalog" else "a")
    assert not scan.complete
    assert scan.holders == {"a": set(), "b": {ProcessIdentity(112, 1112)}, "sibling": set()}
    assert scan.incomplete_sids == ({"a", "b", "sibling"} if failure == "global" else {"a"})


def test_proc_scan_relative_config_needs_cwd_to_identify_account(tmp_path):
    root = tmp_path / "proc"
    proc = _fake_process(
        root, 114, 1114, cmdline=("claude", "--resume", "same"),
        environ=("CLAUDE_CONFIG_DIR=personal",))

    def scan():
        return claude_session_holders(
            {"a": "one", "b": "two"}, {}, wrapper_pid=900, proc_root=str(root),
            config_dirs={"a": str(tmp_path / "personal"), "b": str(tmp_path / "other")},
            native_session_ids={"a": "same", "b": "same"})

    unknown = scan()
    assert not unknown.complete and unknown.incomplete_sids == {"a", "b"}
    (proc / "cwd").symlink_to(tmp_path)
    known = scan()
    assert known.complete and known.holders == {"a": {ProcessIdentity(114, 1114)}, "b": set()}


def test_claude_process_scan_tracks_explicit_owner_only(tmp_path):
    sid = "11111111-1111-4111-8111-111111111111"
    sibling = "22222222-2222-4222-8222-222222222222"
    other = "33333333-3333-4333-8333-333333333333"
    project = tmp_path / "project"
    elsewhere = tmp_path / "elsewhere"
    project.mkdir()
    elsewhere.mkdir()
    proc_root = tmp_path / "proc"
    _fake_process(
        proc_root, 101, 1001, cwd=elsewhere,
        cmdline=("claude", "--resume", sid),
    )
    _fake_process(
        proc_root, 103, 1003, parent_pid=900, cwd=project,
        cmdline=("claude", "--resume", sibling),
    )
    _fake_process(
        proc_root, 104, 1004, cwd=elsewhere,
        cmdline=("claude", f"--session-id={sibling}"),
    )
    paths = {sid: "a", sibling: "b", other: "c"}
    scan = claude_session_holders(
        paths,
        {sid: str(project), sibling: str(project), other: str(elsewhere)},
        wrapper_pid=900,
        proc_root=str(proc_root),
    )

    assert scan.complete is True
    assert scan.holders[sid] == {ProcessIdentity(101, 1001)}
    assert scan.holders[sibling] == {ProcessIdentity(104, 1004)}
    assert scan.holders[other] == set()


def test_claude_process_scan_assigns_unqualified_owner_for_unique_cwd(tmp_path):
    sid = "11111111-1111-4111-8111-111111111111"
    project = tmp_path / "project"
    project.mkdir()
    proc_root = tmp_path / "proc"
    _fake_process(
        proc_root, 102, 1002, cwd=project,
        cmdline=("/usr/local/bin/claude",),
    )

    scan = claude_session_holders(
        {sid: "transcript"}, {sid: str(project)}, wrapper_pid=900,
        proc_root=str(proc_root),
    )

    assert scan.complete is True
    assert scan.holders[sid] == {ProcessIdentity(102, 1002)}


def test_claude_process_scan_bare_resume_uses_unique_cwd_fallback(tmp_path):
    sid = "11111111-1111-4111-8111-111111111111"
    project = tmp_path / "project"
    project.mkdir()
    proc_root = tmp_path / "proc"
    commands = (
        ("/usr/local/bin/claude", "--resume"),
        ("/usr/local/bin/claude", "-r"),
        ("/usr/local/bin/claude", "--resume="),
    )
    for offset, command in enumerate(commands):
        _fake_process(
            proc_root, 102 + offset, 1002 + offset,
            cwd=project, cmdline=command,
        )

    scan = claude_session_holders(
        {sid: "transcript"}, {sid: str(project)}, wrapper_pid=900,
        proc_root=str(proc_root),
    )

    assert scan.complete is True
    assert scan.holders[sid] == {
        ProcessIdentity(102, 1002),
        ProcessIdentity(103, 1003),
        ProcessIdentity(104, 1004),
    }


def test_claude_process_scan_never_reassigns_explicit_unknown_session(tmp_path):
    sid = "11111111-1111-4111-8111-111111111111"
    unknown = "99999999-9999-4999-8999-999999999999"
    project = tmp_path / "project"
    project.mkdir()
    proc_root = tmp_path / "proc"
    _fake_process(
        proc_root, 102, 1002, cwd=project,
        cmdline=("/usr/local/bin/claude", "--resume", unknown),
    )

    scan = claude_session_holders(
        {sid: "transcript"}, {sid: str(project)}, wrapper_pid=900,
        proc_root=str(proc_root),
    )

    assert scan.complete is True
    assert scan.holders[sid] == set()


def test_claude_process_scan_does_not_fan_out_ambiguous_cwd_owner(tmp_path):
    sid = "11111111-1111-4111-8111-111111111111"
    sibling = "22222222-2222-4222-8222-222222222222"
    project = tmp_path / "project"
    project.mkdir()
    proc_root = tmp_path / "proc"
    _fake_process(
        proc_root, 102, 1002, cwd=project,
        cmdline=("/usr/local/bin/claude",),
    )

    scan = claude_session_holders(
        {sid: "a", sibling: "b"},
        {sid: str(project), sibling: str(project)},
        wrapper_pid=900,
        proc_root=str(proc_root),
    )

    assert scan.complete is True
    assert scan.holders == {sid: set(), sibling: set()}


def test_claude_continue_uses_native_latest_and_sticks_until_process_exit(
    tmp_path,
):
    older = "11111111-1111-4111-8111-111111111111"
    latest = "22222222-2222-4222-8222-222222222222"
    project = tmp_path / "project"
    project.mkdir()
    older_path = tmp_path / "older.jsonl"
    latest_path = tmp_path / "latest.jsonl"
    older_path.write_bytes(b"older\n")
    latest_path.write_bytes(b"latest\n")
    proc_root = tmp_path / "proc"
    _fake_process(
        proc_root, 150, 1500, cwd=project,
        cmdline=("/usr/local/bin/claude", "-c"),
    )
    identity = ProcessIdentity(150, 1500)
    bindings: dict[ProcessIdentity, str] = {}
    paths = {older: str(older_path), latest: str(latest_path)}
    cwds = {older: str(project), latest: str(project)}
    resolved = []

    def resolver(cwd):
        resolved.append(cwd)
        return latest

    first = claude_session_holders(
        paths, cwds, wrapper_pid=900, proc_root=str(proc_root),
        continue_bindings=bindings,
        continue_resolver=resolver,
    )
    assert first.complete is True
    assert first.holders == {older: set(), latest: {identity}}
    assert bindings == {identity: latest}
    assert resolved == [str(project)]

    # Native catalog changes do not move a still-running process after its
    # startup selection has been recorded.
    second = claude_session_holders(
        paths, cwds, wrapper_pid=900, proc_root=str(proc_root),
        continue_bindings=bindings,
        continue_resolver=lambda _cwd: older,
    )
    assert second.holders == {older: set(), latest: {identity}}
    assert bindings == {identity: latest}
    assert resolved == [str(project)]

    empty_proc = tmp_path / "empty-proc"
    empty_proc.mkdir()
    exited = claude_session_holders(
        paths, cwds, wrapper_pid=900, proc_root=str(empty_proc),
        continue_bindings=bindings,
        continue_resolver=resolver,
    )
    assert exited.complete is True
    assert bindings == {}


def test_claude_continue_never_guesses_from_old_watched_subset(tmp_path):
    older = "11111111-1111-4111-8111-111111111111"
    newer = "22222222-2222-4222-8222-222222222222"
    project = tmp_path / "project"
    project.mkdir()
    proc_root = tmp_path / "proc"
    _fake_process(
        proc_root, 151, 1501, cwd=project,
        cmdline=("/usr/local/bin/claude", "--continue"),
    )
    identity = ProcessIdentity(151, 1501)
    bindings: dict[ProcessIdentity, str] = {}
    candidates: dict[ProcessIdentity, str] = {}
    calls = []

    def resolver(cwd):
        calls.append(cwd)
        return newer

    old_only = claude_session_holders(
        {older: "old.jsonl"}, {older: str(project)}, wrapper_pid=900,
        proc_root=str(proc_root), continue_bindings=bindings,
        continue_candidates=candidates,
        continue_resolver=resolver,
    )
    assert old_only.complete is True
    assert old_only.holders == {older: set()}
    assert bindings == {}
    assert candidates == {identity: newer}

    both = claude_session_holders(
        {older: "old.jsonl", newer: "new.jsonl"},
        {older: str(project), newer: str(project)}, wrapper_pid=900,
        proc_root=str(proc_root), continue_bindings=bindings,
        continue_candidates=candidates,
        continue_resolver=resolver,
    )
    assert both.complete is True
    assert both.holders == {older: set(), newer: {identity}}
    assert bindings == {identity: newer}
    assert calls == [str(project)]


def test_claude_continue_catalog_failure_is_incomplete_not_old_owner(tmp_path):
    older = "11111111-1111-4111-8111-111111111111"
    project = tmp_path / "project"
    project.mkdir()
    proc_root = tmp_path / "proc"
    _fake_process(
        proc_root, 152, 1502, cwd=project,
        cmdline=("/usr/local/bin/claude", "-c"),
    )
    bindings: dict[ProcessIdentity, str] = {}
    candidates: dict[ProcessIdentity, str] = {}

    def failed_catalog(_cwd):
        raise RuntimeError("catalog unavailable")

    scan = claude_session_holders(
        {older: "old.jsonl"}, {older: str(project)}, wrapper_pid=900,
        proc_root=str(proc_root), continue_bindings=bindings,
        continue_candidates=candidates,
        continue_resolver=failed_catalog,
    )
    assert scan.complete is False
    assert scan.holders == {older: set()}
    assert bindings == {}
    assert candidates == {}


def test_claude_continue_empty_catalog_retries_without_caching(tmp_path):
    session_id = "11111111-1111-4111-8111-111111111111"
    project = tmp_path / "project"
    project.mkdir()
    proc_root = tmp_path / "proc"
    _fake_process(
        proc_root, 153, 1503, cwd=project,
        cmdline=("/usr/local/bin/claude", "--continue"),
    )
    identity = ProcessIdentity(153, 1503)
    bindings: dict[ProcessIdentity, str] = {}
    candidates: dict[ProcessIdentity, str] = {}
    results = iter((None, session_id))
    calls = []

    def racing_catalog(cwd):
        calls.append(cwd)
        return next(results)

    first = claude_session_holders(
        {session_id: "session.jsonl"}, {session_id: str(project)},
        wrapper_pid=900, proc_root=str(proc_root),
        continue_bindings=bindings,
        continue_candidates=candidates,
        continue_resolver=racing_catalog,
    )
    assert first.complete is False
    assert first.holders == {session_id: set()}
    assert bindings == {}
    assert candidates == {}

    second = claude_session_holders(
        {session_id: "session.jsonl"}, {session_id: str(project)},
        wrapper_pid=900, proc_root=str(proc_root),
        continue_bindings=bindings,
        continue_candidates=candidates,
        continue_resolver=racing_catalog,
    )
    assert second.complete is True
    assert second.holders == {session_id: {identity}}
    assert bindings == {identity: session_id}
    assert candidates == {identity: session_id}
    assert calls == [str(project), str(project)]


def test_prime_claude_ownership_resolves_against_all_watched_sessions(
    tmp_path, monkeypatch,
):
    async def go():
        machine, _ = _mk_machine()
        project = tmp_path / "project"
        project.mkdir()
        first_path = tmp_path / "first.jsonl"
        second_path = tmp_path / "second.jsonl"
        first_path.write_bytes(b"")
        second_path.write_bytes(b"")
        machine._watch["first"] = {
            **_watch(first_path), "cwd": str(project),
        }
        machine._watch["second"] = {
            **_watch(second_path), "cwd": str(project),
        }
        observed = []

        async def probe(paths, cwds):
            observed.append((dict(paths), dict(cwds)))
            return HolderScan(
                {"first": set(), "second": {ProcessIdentity(160, 1600)}},
                True,
            )

        monkeypatch.setattr(machine, "_probe_claude_holders", probe)

        assert await machine._prime_claude_ownership("first") is False
        assert set(observed[0][0]) == {"first", "second"}
        assert set(observed[0][1]) == {"first", "second"}

    asyncio.run(go())


def test_claude_scan_only_accepts_actual_entrypoints(tmp_path):
    proc = tmp_path / "proc"
    script = "/opt/node_modules/@anthropic-ai/claude-code/cli.js"
    for pid, cmd in enumerate([
        ("tail", "-f", "claude"), ("cat", "/home/me/claude/versions/2.1.311"),
        ("vim", script), ("node", "-e", "claude"), ("node", "app.js", "claude"),
        ("node", script, "daemon"), ("node", "--no-warnings", script),
        ("node", "claude"), ("node", "./claude"),
        ("node", "--eval", "code", script), ("node", "--print=true", script),
        ("node", "--require", script, "app.js"), ("node", "--no-deprecation", "app.js", script),
        ("node", "--no-deprecation", script, "daemon"), ("node", "-r"),
    ], 300):
        _fake_process(proc, pid, pid + 1, cwd=tmp_path, cmdline=cmd)
    scan = claude_session_holders(
        {"sid": "transcript"}, {"sid": str(tmp_path)}, wrapper_pid=900, proc_root=str(proc))
    assert scan.complete
    assert scan.holders["sid"] == {ProcessIdentity(306, 307)}


@pytest.mark.parametrize("flags", [
    ("--no-deprecation",), ("--trace-warnings", "--max-old-space-size=4096", "--"),
    ("-r", "preload", "--import=node:path"), ("--require=preload", "--conditions", "dev"),
])
def test_node_flags_before_claude_are_not_session_arguments(tmp_path, monkeypatch, flags):
    proc = tmp_path / "proc"
    script = "/opt/node_modules/@anthropic-ai/claude-code/cli.js"
    cmd = ("node", *flags, script, "-r", "actual")
    _fake_process(proc, 309, 310, cwd=tmp_path, cmdline=cmd)
    paths = {"actual": "a.jsonl", "preload": "b.jsonl"}
    scan = claude_session_holders(paths, {}, wrapper_pid=900, proc_root=str(proc))
    assert scan.complete
    assert scan.holders == {"actual": {ProcessIdentity(309, 310)}, "preload": set()}
    module = claude_external_module
    monkeypatch.setattr(module.sys, "platform", "linux")
    monkeypatch.setattr(module, "process_command", lambda _: tuple(map(os.fsencode, cmd)))
    monkeypatch.setattr(module.os, "readlink", lambda _: "/usr/bin/node")
    assert module.can_terminate_claude(ProcessIdentity(309, 310))


def test_unknown_node_option_limits_uncertainty_to_its_profile(tmp_path, monkeypatch):
    module = claude_external_module
    proc = tmp_path / "proc"
    config = tmp_path / "work"
    cmd = ("node", "--future-option", "value", "/opt/@anthropic-ai/claude-code/cli.js")
    _fake_process(proc, 310, 311, cwd=tmp_path, cmdline=cmd,
                  environ=(f"CLAUDE_CONFIG_DIR={config}",))
    scan = claude_session_holders(
        {"personal": "a.jsonl", "work": "b.jsonl"}, {}, wrapper_pid=900, proc_root=str(proc),
        config_dirs={"personal": str(tmp_path / "personal"), "work": str(config)})
    assert not scan.complete and scan.incomplete_sids == {"work"}
    assert not any(scan.holders.values())
    monkeypatch.setattr(module, "process_command", lambda _: tuple(map(os.fsencode, cmd)))
    monkeypatch.setattr(module, "darwin_process_executable", lambda _: Path("/usr/bin/node"))
    monkeypatch.setattr(module.os, "readlink", lambda _: "/usr/bin/node")
    assert not module.can_terminate_claude(ProcessIdentity(310, 311))


def test_claude_takeover_revalidates_image_before_signalling(monkeypatch):
    identity = ProcessIdentity(240, 2040)
    module = claude_external_module
    monkeypatch.setattr(module.sys, "platform", "linux")
    monkeypatch.setattr(module, "process_command", lambda _: (b"claude",))
    monkeypatch.setattr(module.os, "readlink", lambda _: "/usr/bin/tail")
    assert not module.can_terminate_claude(identity)
    monkeypatch.setattr(module.os, "readlink", lambda _: "/home/me/.local/share/claude/versions/2.1.311")
    assert module.can_terminate_claude(identity)
    monkeypatch.setattr(module, "process_command", lambda _: (b"tail", b"-f", b"claude"))
    assert not module.can_terminate_claude(identity)


@pytest.mark.parametrize("argv0,image,allowed", [
    ("node", "node22", True), ("node-20", "node-20", True), ("nodejs", "nodejs.20.1", True),
    ("node22", "node", True), ("node", "node22-helper", False),
    ("node-wrapper", "node", False), ("node", "tail", False), ("node", "node..22", False),
])
def test_linux_claude_node_binary_names(tmp_path, monkeypatch, argv0, image, allowed):
    identity = ProcessIdentity(240, 2040)
    module = claude_external_module
    script = tmp_path / "@anthropic-ai/claude-code/cli.js"
    script.parent.mkdir(parents=True)
    script.touch()
    monkeypatch.setattr(module.sys, "platform", "linux")
    monkeypatch.setattr(module, "process_command", lambda _: (argv0.encode(), os.fsencode(script)))
    monkeypatch.setattr(module.os, "readlink", lambda _: "/usr/bin/" + image)
    assert module.can_terminate_claude(identity) is allowed
    monkeypatch.setattr(module, "process_command", lambda _: (argv0.encode(), os.fsencode(script), b"daemon"))
    assert not module.can_terminate_claude(identity)


@pytest.mark.parametrize("launcher", ["node_modules/.bin/claude", "local/claude"])
def test_node_claude_launcher_ownership_and_takeover(tmp_path, monkeypatch, launcher):
    module = claude_external_module
    proc = tmp_path / "proc"
    script = tmp_path / "node_modules/@anthropic-ai/claude-code/cli.js"
    script.parent.mkdir(parents=True)
    script.touch()
    shim = tmp_path / launcher
    shim.parent.mkdir()
    shim.symlink_to(os.path.relpath(script, shim.parent))
    cmd = ("node", "--no-deprecation", str(shim), "--resume", "target")
    _fake_process(proc, 405, 406, cwd=tmp_path, cmdline=cmd)
    scan = claude_session_holders(
        {"target": "a.jsonl"}, {}, wrapper_pid=900, proc_root=str(proc))
    identity = ProcessIdentity(405, 406)
    assert scan.complete and scan.holders["target"] == {identity}
    monkeypatch.setattr(module.sys, "platform", "darwin")
    monkeypatch.setattr(module, "darwin_process_executable", lambda _: Path("/usr/bin/node"))
    monkeypatch.setattr(module, "process_command", lambda _: tuple(map(os.fsencode, cmd)))
    assert module.can_terminate_claude(identity)
    shim.unlink()
    other = tmp_path / "app.js"
    other.touch()
    shim.symlink_to(other)
    assert not module.can_terminate_claude(identity)
    assert not module._is_claude_cli(tuple(map(os.fsencode, cmd)))


def test_relative_npm_launcher_cannot_authorize_takeover(monkeypatch):
    module = claude_external_module
    args = (b"node", b"node_modules/.bin/claude", b"--resume", b"target")
    assert module._is_claude_cli(args)
    monkeypatch.setattr(module.sys, "platform", "darwin")
    monkeypatch.setattr(module, "darwin_process_executable", lambda _: Path("/usr/bin/node"))
    monkeypatch.setattr(module, "process_command", lambda _: args)
    assert not module.can_terminate_claude(ProcessIdentity(405, 406))


def test_node_takeover_requires_an_installed_claude_entrypoint(tmp_path, monkeypatch):
    identity = ProcessIdentity(240, 2040)
    module = claude_external_module
    monkeypatch.setattr(module.sys, "platform", "darwin")
    monkeypatch.setattr(module, "darwin_process_executable", lambda _: Path("/usr/bin/node"))
    shim = tmp_path / "bin/claude"
    shim.parent.mkdir()
    shim.write_text("// unrelated")
    monkeypatch.setattr(module, "process_command", lambda _: (b"node", os.fsencode(shim)))
    assert not module.can_terminate_claude(identity)
    script = tmp_path / "node_modules/@anthropic-ai/claude-code/cli.js"
    script.parent.mkdir(parents=True)
    script.touch()
    shim.unlink()
    shim.symlink_to(script)
    assert module.can_terminate_claude(identity)
    monkeypatch.setattr(module, "darwin_process_executable", lambda _: Path("/usr/bin/Node"))
    assert module.can_terminate_claude(identity)
    monkeypatch.setattr(module, "process_command", lambda _: (b"Claude",))
    monkeypatch.setattr(module, "darwin_process_executable", lambda _: Path("/opt/bin/Claude"))
    assert module.can_terminate_claude(identity)
    monkeypatch.setattr(module, "darwin_process_executable", lambda _: None)
    assert not module.can_terminate_claude(identity)


def test_claude_process_scan_recognizes_native_installer_and_ignores_daemon(
    tmp_path,
):
    sid = "11111111-1111-4111-8111-111111111111"
    project = tmp_path / "project"
    project.mkdir()
    proc_root = tmp_path / "proc"
    native = "/home/nancy/.local/share/claude/versions/2.1.205"
    _fake_process(
        proc_root, 201, 2001, cwd=project, cmdline=(native,),
    )
    _fake_process(
        proc_root, 202, 2002, cwd=project,
        cmdline=("/home/nancy/.local/bin/claude", "daemon", "run"),
    )
    _fake_process(
        proc_root, 203, 2003, cwd=project,
        cmdline=(native, "--bg-spare", "/tmp/spare.claim.sock"),
    )

    scan = claude_session_holders(
        {sid: "transcript"}, {sid: str(project)}, wrapper_pid=900,
        proc_root=str(proc_root),
    )

    assert scan.complete is True
    assert scan.holders[sid] == {ProcessIdentity(201, 2001)}


def test_claude_process_scan_fails_closed_without_proc(tmp_path):
    scan = claude_session_holders(
        {"sid": "unused"}, {"sid": str(tmp_path)}, wrapper_pid=900,
        proc_root=str(tmp_path / "missing-proc"),
    )
    assert scan.complete is False and scan.holders == {"sid": set()}


def _darwin_scan(monkeypatch, processes, cwds, identities=None,
                 cwd_complete=True):
    monkeypatch.setattr(claude_external_module.sys, "platform", "darwin")
    monkeypatch.setattr(
        claude_external_module, "darwin_process_snapshot",
        lambda: (processes, True),
    )
    monkeypatch.setattr(
        claude_external_module, "darwin_process_cwd",
        lambda identity: cwds.get(identity.pid) if cwd_complete else None,
    )
    stable = identities or {info[0].pid: info[0] for info in processes}
    monkeypatch.setattr(
        claude_external_module, "process_identity",
        lambda pid: stable.get(pid),
    )


def test_darwin_node_flags_respect_the_script_boundary(monkeypatch):
    identity = ProcessIdentity(205, 2005)
    script = b"/opt/@anthropic-ai/claude-code/cli.js"
    paths = {"preload": "a", "actual": "b"}
    args = (b"node", b"--no-deprecation", b"-r", b"preload", script, b"--resume", b"actual")
    _darwin_scan(monkeypatch, [(identity, 1, 1, args)], {})
    scan = claude_session_holders(paths, {}, wrapper_pid=900)
    assert scan.complete and scan.holders == {"actual": {identity}, "preload": set()}
    _darwin_scan(monkeypatch, [(identity, 1, 1, (b"node", b"--future-flag", script))], {})
    scan = claude_session_holders(paths, {}, wrapper_pid=900)
    assert not scan.complete and not any(scan.holders.values())


def test_claude_scan_on_darwin_binds_explicit_session_before_growth(
        monkeypatch):
    identity = ProcessIdentity(201, 2001)
    sid = "session-explicit"
    _darwin_scan(monkeypatch, [
        (identity, 1, 1, (b"/Applications/Claude.app/Contents/MacOS/claude",
                          b"--resume", sid.encode())),
    ], {}, cwd_complete=False)
    scan = claude_session_holders(
        {sid: "unused"}, {sid: "/tmp/project"},
        wrapper_pid=900, proc_root="/proc",
    )
    assert scan.complete is True
    assert scan.holders[sid] == {identity}


def test_claude_scan_on_darwin_unknown_explicit_sid_never_uses_cwd(
        monkeypatch):
    identity = ProcessIdentity(202, 2002)
    _darwin_scan(monkeypatch, [
        (identity, 1, 1, (b"claude", b"--resume", b"not-watched")),
    ], {202: "/tmp/project"})
    scan = claude_session_holders(
        {"watched": "unused"}, {"watched": "/tmp/project"},
        wrapper_pid=900, proc_root="/proc",
    )
    assert scan.complete is True
    assert scan.holders == {"watched": set()}


def test_claude_scan_on_darwin_does_not_guess_same_cwd_siblings(monkeypatch):
    identity = ProcessIdentity(203, 2003)
    _darwin_scan(monkeypatch, [
        (identity, 1, 1, (b"claude",)),
    ], {203: "/tmp/project"})
    scan = claude_session_holders(
        {"first": "a", "second": "b"},
        {"first": "/tmp/project", "second": "/tmp/project"},
        wrapper_pid=900, proc_root="/proc",
    )
    assert scan.complete is True
    assert scan.holders == {"first": set(), "second": set()}


def test_claude_scan_on_darwin_excludes_sdk_grandchild_and_background_role(
        monkeypatch):
    child = ProcessIdentity(210, 2010)
    grandchild = ProcessIdentity(211, 2011)
    background = ProcessIdentity(212, 2012)
    sid = "owned-by-wrapper"
    _darwin_scan(monkeypatch, [
        (child, 900, 0, (b"python", b"sdk-host")),
        (grandchild, 210, 1, (b"claude", b"--resume", sid.encode())),
        (background, 1, 0, (b"claude", b"daemon", b"run")),
    ], {211: "/tmp/project", 212: "/tmp/project"})
    scan = claude_session_holders(
        {sid: "unused"}, {sid: "/tmp/project"},
        wrapper_pid=900, proc_root="/proc",
    )
    assert scan.complete is True
    assert scan.holders == {sid: set()}


def test_claude_scan_on_darwin_fails_closed_when_snapshot_or_cwd_is_unavailable(
        monkeypatch):
    monkeypatch.setattr(claude_external_module.sys, "platform", "darwin")
    monkeypatch.setattr(
        claude_external_module, "darwin_process_snapshot",
        lambda: ([], False),
    )
    unavailable_ps = claude_session_holders(
        {"sid": "unused"}, {"sid": "/tmp/project"},
        wrapper_pid=900, proc_root="/proc",
    )
    assert unavailable_ps.complete is False

    identity = ProcessIdentity(220, 2020)
    _darwin_scan(monkeypatch, [
        (identity, 1, 1, (b"claude",)),
    ], {}, cwd_complete=False)
    unavailable_cwd = claude_session_holders(
        {"sid": "unused"}, {"sid": "/tmp/project"},
        wrapper_pid=900, proc_root="/proc",
    )
    assert unavailable_cwd.complete is False


def test_claude_scan_on_darwin_rejects_reused_pid(monkeypatch):
    identity = ProcessIdentity(230, 2030)
    replacement = ProcessIdentity(230, 9999)
    _darwin_scan(monkeypatch, [
        (identity, 1, 1, (b"claude", b"--resume", b"sid")),
    ], {}, identities={230: replacement})
    scan = claude_session_holders(
        {"sid": "unused"}, {"sid": "/tmp/project"},
        wrapper_pid=900, proc_root="/proc",
    )
    assert scan.complete is False
    assert scan.holders == {"sid": set()}


def test_unresolved_claude_cwd_only_blocks_the_owning_profile(monkeypatch):
    identity = ProcessIdentity(220, 2020)
    _darwin_scan(monkeypatch, [(identity, 1, 1, (b"claude",))], {}, cwd_complete=False)
    monkeypatch.setattr(claude_external_module, "process_command_environment_value",
                        lambda *args, **kwargs: (True, (b"claude",), "/profile-a"))
    monkeypatch.setattr(claude_external_module, "registered_session",
                        lambda *_args: (True, None))
    scan = claude_session_holders(
        {"a": "one", "b": "two"}, {"a": "/work", "b": "/work"},
        wrapper_pid=900, config_dirs={"a": "/profile-a", "b": "/profile-b"},
        native_session_ids={"a": "same-id", "b": "same-id"},
    )
    assert not scan.complete
    assert scan.incomplete_sids == {"a"}


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS proc_pidinfo")
def test_native_claude_cwd_respects_pid_reuse_and_path_boundaries(tmp_path, monkeypatch):
    cwd = tmp_path / "working dir 中文"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    identity = claude_external_module.process_identity(os.getpid())
    assert identity is not None
    assert claude_external_module.darwin_process_cwd(identity) == os.path.realpath(cwd)
    reused = ProcessIdentity(identity.pid, identity.start_ticks - 1)
    assert claude_external_module.darwin_process_cwd(reused) is None


def test_claude_takeover_signals_only_same_identity_and_uid(monkeypatch):
    async def run():
        machine, _ = _mk_machine()
        identity = ProcessIdentity(240, 2040)
        calls = 0

        def current(_pid):
            nonlocal calls
            calls += 1
            return identity if calls <= 2 else None

        signals = []
        monkeypatch.setattr(machine_module, "process_identity", current)
        monkeypatch.setattr(machine_module, "can_terminate_claude", lambda item: item == identity)
        monkeypatch.setattr(
            machine_module, "process_owner_uid", lambda _pid: machine_module.os.getuid())
        monkeypatch.setattr(
            machine_module.os, "kill", lambda pid, sig: signals.append((pid, sig)))

        remaining = await machine._terminate_external_claude_holders(
            {identity}, timeout=0.1)
        assert remaining == set()
        assert signals == [(identity.pid, machine_module.signal.SIGTERM)]

    asyncio.run(run())


def test_claude_takeover_rejects_pid_reuse_and_unknown_uid(monkeypatch):
    async def run():
        machine, _ = _mk_machine()
        identity = ProcessIdentity(241, 2041)
        replacement = ProcessIdentity(241, 9999)
        signals = []
        monkeypatch.setattr(
            machine_module.os, "kill", lambda pid, sig: signals.append((pid, sig)))

        monkeypatch.setattr(
            machine_module, "process_identity", lambda _pid: replacement)
        reused = await machine._terminate_external_claude_holders(
            {identity}, timeout=0.1)
        assert reused == set()

        monkeypatch.setattr(
            machine_module, "process_identity", lambda _pid: identity)
        monkeypatch.setattr(
            machine_module, "process_owner_uid", lambda _pid: None)
        unknown_uid = await machine._terminate_external_claude_holders(
            {identity}, timeout=0.1)
        assert unknown_uid == {identity}
        assert signals == []

    asyncio.run(run())


class _ClaudeRunSdk:
    effort = "max"
    applied_effort = "max"
    model = "claude-mythos-5"
    permission_mode = "bypassPermissions"
    next_turn_id = None

    def __init__(self):
        self.queries = 0
        self.reconnects = 0
        self.reconnect_args = []
        self.auto_compact_mode = "custom"
        self.auto_compact_threshold_tokens = 500_000
        self.applied_auto_compact_mode = "custom"
        self.applied_auto_compact_threshold_tokens = 500_000

    async def query(self, _prompt):
        self.queries += 1

    async def receive_response(self):
        yield ResultMessage(
            subtype="success",
            duration_ms=1,
            duration_api_ms=1,
            is_error=False,
            num_turns=1,
            session_id="sid",
        )

    async def force_reconnect(self, **kwargs):
        self.reconnects += 1
        self.reconnect_args.append(kwargs)
        self.applied_effort = self.effort

    async def refresh_goal(self, _sid):
        return None

    def observe_goal_message(self, _message, _sid):
        return False, None

    def release_background_messages(self):
        return None


class _RejectAfterWriteSdk(_ClaudeRunSdk):
    def __init__(self, path: Path):
        super().__init__()
        self.path = path

    async def query(self, _prompt):
        self.queries += 1
        self.path.write_bytes(b'{"type":"ambiguous-write"}\n')
        raise RuntimeError("query rejected after a possible partial send")


class _FailedMessagePumpSdk(_ClaudeRunSdk):
    def __init__(self):
        super().__init__()
        self.message_pump_failed = False
        self.fail_response = True

    async def receive_response(self):
        if self.fail_response:
            self.message_pump_failed = True
            raise RuntimeError("Claude SDK message pump stopped")
        yield ResultMessage(
            subtype="success",
            duration_ms=1,
            duration_api_ms=1,
            is_error=False,
            num_turns=1,
            session_id="sid",
        )

    async def force_reconnect(self, **kwargs):
        await super().force_reconnect(**kwargs)
        self.message_pump_failed = False


class _FailedControlPlaneSdk(_ClaudeRunSdk):
    def __init__(self):
        super().__init__()
        self.control_plane_failed = True

    async def force_reconnect(self, **kwargs):
        await super().force_reconnect(**kwargs)
        self.control_plane_failed = False


def test_claude_init_upstream_model_never_overwrites_selected_alias():
    class GatewaySdk(_ClaudeRunSdk):
        model = "claude-mythos-5[1m]"

        async def receive_response(self):
            yield SystemMessage(subtype="init", data={
                "session_id": "sid",
                "model": "claude-opus-4-8",
            })
            yield ResultMessage(
                subtype="success", duration_ms=1, duration_api_ms=1,
                is_error=False, num_turns=1, session_id="sid")

    async def go():
        machine, transport = _mk_machine()
        ctx = _mk_ctx("sid", "sid")
        ctx.sdk = GatewaySdk()
        ctx.state = "running"
        ctx.active_msg_id = "message-1"
        ctx.announced_model = ctx.sdk.model
        machine.sessions[ctx.key] = ctx

        await machine._run_turn(ctx, "hello")

        assert ctx.sdk.model == "claude-mythos-5[1m]"
        assert all(getattr(event, "model", None) != "claude-opus-4-8"
                   for event in transport.sent)

    asyncio.run(go())


def test_claude_owner_does_not_expire_on_an_activity_ttl(tmp_path):
    machine, _ = _mk_machine()
    path = tmp_path / "session.jsonl"
    path.write_bytes(b"")
    watch = _watch(path)
    watch["external"] = True
    watch["holders"] = {ProcessIdentity(101, 1001)}
    machine._watch["sid"] = watch

    machine.EXTERNAL_TTL = 0

    assert machine._is_external("sid") is True


def test_external_holder_wins_over_running_wrapper_write_heuristic(tmp_path):
    async def go():
        machine, _ = _mk_machine()
        path = tmp_path / "session.jsonl"
        path.write_bytes(b"")
        ctx = _mk_ctx("sid", "sid")
        ctx.state = "running"
        machine.sessions["sid"] = ctx
        watch = _watch(path)
        machine._watch["sid"] = watch
        machine._push_mirrored_history = lambda _sid: asyncio.sleep(0)

        holder = ProcessIdentity(102, 1002)
        path.write_bytes(b'{"type":"user"}\n')
        await machine._poll_claude_watch(
            "sid", watch, {holder}, 1000.0,
            ownership_scan_complete=True,
        )

        assert machine._is_external("sid") is True
        assert watch["holders"] == {holder}
        assert ctx.needs_reload is True

    asyncio.run(go())


def test_only_an_active_wrapper_query_can_attribute_growth_as_own(tmp_path):
    async def go():
        machine, _ = _mk_machine()
        path = tmp_path / "session.jsonl"
        path.write_bytes(b"")
        ctx = _mk_ctx("sid", "sid")
        ctx.state = "running"
        ctx.claude_write_active = True
        machine.sessions["sid"] = ctx
        watch = _watch(path)
        machine._watch["sid"] = watch
        mirrored = []

        async def mirror(sid):
            mirrored.append(sid)

        machine._push_mirrored_history = mirror
        path.write_bytes(b'{"type":"user"}\n')
        await machine._poll_claude_watch(
            "sid", watch, set(), 1000.0,
            ownership_scan_complete=True,
        )

        assert machine._is_external("sid") is False
        assert ctx.needs_reload is False
        assert mirrored == []

    asyncio.run(go())


@pytest.mark.parametrize("separate_dequeue", [False, True])
def test_task_notification_writes_allow_new_query_with_background_work(
    tmp_path, task_notification_rows, separate_dequeue,
):
    async def go():
        machine, transport = _mk_machine()
        path = tmp_path / "session.jsonl"
        path.touch()
        ctx = _mk_ctx("sid", "sid")
        ctx.cwd = str(tmp_path.resolve())
        ctx.sdk = sdk = _ClaudeRunSdk()
        machine.sessions[ctx.key] = ctx
        watch = _watch(path)
        machine._watch[ctx.key] = watch
        machine._push_mirrored_history = AsyncMock()
        machine._watch_session = AsyncMock()
        machine._adopt_claude_broker_handle = AsyncMock()
        machine._prime_claude_ownership = AsyncMock(return_value=False)
        machine._prepare_claude_context_before_query = AsyncMock(return_value=None)

        enqueue, dequeue, native_user = task_notification_rows
        batches = ((enqueue, dequeue, native_user) if separate_dequeue
                   else (enqueue + dequeue, native_user))
        for batch in batches:
            with path.open("ab") as stream:
                stream.write(batch)
            await machine._poll_claude_watch(
                ctx.key, watch, set(), 1000.0, ownership_scan_complete=True)

        # Another task is now running while the foreground remains idle.
        ctx.claude_active_tasks.add("still-running")
        await machine._handle_query(Query(
            sid=ctx.key, prompt="new question", msg_id="new-human",
            client_id="browser", cmd_id="send-new-human"))
        if ctx.turn_task is not None:
            await asyncio.wait_for(ctx.turn_task, 3)

        assert sdk.queries == 1 and sdk.reconnects == 0
        assert not ctx.needs_reload
        assert ctx.claude_active_tasks == {"still-running"}
        assert not [event for event in transport.sent if event.type == "error"]
        machine._push_mirrored_history.assert_not_awaited()

    asyncio.run(go())


@pytest.mark.parametrize(("prompt_source", "as_block"), [(None, False), ("system", True)])
def test_repeated_fork_copy_notices_allow_queued_query(
    tmp_path, fork_copy_notice, prompt_source, as_block,
):
    async def go():
        machine, transport = _mk_machine()
        path = tmp_path / "fork.jsonl"
        path.touch()
        ctx = _mk_ctx("fork", "fork")
        ctx.cwd = str(tmp_path.resolve())
        ctx.sdk = sdk = _ClaudeRunSdk()
        machine.sessions[ctx.key] = ctx
        watch = _watch(path)
        machine._watch[ctx.key] = watch
        machine._push_mirrored_history = AsyncMock()

        content = fork_copy_notice["message"]["content"]
        if prompt_source is not None:
            fork_copy_notice["promptSource"] = prompt_source
        if as_block:
            fork_copy_notice["message"]["content"] = [{"type": "text", "text": content}]

        next_notice_id = 0

        def append_notice():
            nonlocal next_notice_id
            next_notice_id += 1
            with path.open("a", encoding="utf-8") as stream:
                for row in (
                    {"type": "queue-operation", "operation": "enqueue", "content": content},
                    {"type": "queue-operation", "operation": "dequeue"},
                    {**fork_copy_notice, "uuid": f"notice-{next_notice_id}"},
                ):
                    stream.write(json.dumps(row) + "\n")

        async def scan(_paths, _cwds):
            # Claude keeps delivering the same placeholder during send preflight.
            append_notice()
            return HolderScan({ctx.key: set()}, True)

        machine._probe_claude_holders = scan
        for _ in range(160):
            append_notice()
            await machine._poll_claude_watch(
                ctx.key, watch, set(), 1000.0, ownership_scan_complete=True)

        queued = Query(
            sid=ctx.key, msg_id="next", prompt="continue the fork",
            delivery="queue", client_id="browser", cmd_id="enqueue-next",
        )
        try:
            assert await machine._handle_query(queued) is None
            await asyncio.wait_for(ctx.queued_query_drain_task, timeout=3)
            assert next_notice_id > 160
            assert sdk.reconnects == 0
            assert sdk.queries == 1
            assert not ctx.needs_reload
            assert not ctx.queued_queries and not ctx.queued_query_errors
            assert not ctx.claude_active_tasks and not ctx.claude_background_followups
            assert [msg.msg_id for msg in transport.sent if isinstance(msg, UserMsg)] == ["next"]
            machine._push_mirrored_history.assert_not_awaited()
        finally:
            await machine._discard_query_queue(ctx)

    asyncio.run(go())


@pytest.mark.parametrize("source", ["cli", "holder", "replacement"])
def test_background_tasks_do_not_hide_external_transcript_changes(tmp_path, source):
    async def go():
        machine, _ = _mk_machine()
        path = tmp_path / "session.jsonl"
        path.write_bytes(b"")
        ctx = _mk_ctx("sid", "sid")
        ctx.claude_active_tasks.add("still-running")
        machine.sessions[ctx.key] = ctx
        watch = _watch(path)
        machine._watch[ctx.key] = watch
        machine._push_mirrored_history = AsyncMock()
        data = b'{"type":"assistant","entrypoint":"cli"}\n'
        holders = set()
        if source == "holder":
            holders.add(ProcessIdentity(102, 1002))
            data = b'{"type":"queue-operation","operation":"enqueue"}\n'
        if source == "replacement":
            replacement = tmp_path / "replacement.jsonl"
            replacement.write_bytes(b'{"type":"cost-state"}\n')
            replacement.replace(path)
        else:
            path.write_bytes(data)

        await machine._poll_claude_watch(
            ctx.key, watch, holders, 1000.0, ownership_scan_complete=True)

        assert ctx.needs_reload
        assert ctx.claude_active_tasks == {"still-running"}
        assert machine._is_external(ctx.key) is (source == "holder")

    asyncio.run(go())


@pytest.mark.parametrize("reason", ["pending", "final-preflight", "effort", "during-read"])
def test_next_query_does_not_reconnect_over_live_background_tasks(
    tmp_path, monkeypatch, reason,
):
    async def go():
        machine, transport = _mk_machine()
        path = tmp_path / "session.jsonl"
        path.write_bytes(b"")
        ctx = _mk_ctx("sid", "sid")
        ctx.state = "running"
        ctx.active_msg_id = "next-human"
        ctx.sdk = _ClaudeRunSdk()
        if reason != "during-read":
            ctx.claude_active_tasks.add("still-running")
        ctx.needs_reload = reason in {"pending", "during-read"}
        machine.sessions[ctx.key] = ctx
        watch = _watch(path)
        machine._watch[ctx.key] = watch
        machine._push_mirrored_history = AsyncMock()

        async def probe(_paths, _cwds):
            return HolderScan({ctx.key: set()}, True)

        monkeypatch.setattr(machine, "_probe_claude_holders", probe)
        if reason == "final-preflight":
            path.write_bytes(b'{"type":"assistant","entrypoint":"cli"}\n')
        if reason == "effort":
            ctx.sdk.effort = "high"
        if reason == "during-read":
            stage = machine._stage_claude_handoff_controls

            async def stage_with_new_task(*args, **kwargs):
                controls = await stage(*args, **kwargs)
                ctx.claude_active_tasks.add("still-running")
                return controls

            monkeypatch.setattr(machine, "_stage_claude_handoff_controls", stage_with_new_task)

        await machine._run_turn(ctx, "new question")

        assert ctx.sdk.queries == ctx.sdk.reconnects == 0
        assert ctx.claude_active_tasks == {"still-running"}
        assert ctx.needs_reload is (reason != "effort")
        assert ctx.state == "idle"
        errors = [e for e in transport.sent if e.type == "error"]
        assert len(errors) == 1 and errors[0].code == "busy"
        assert errors[0].msg_id == "next-human"
        assert not [e for e in transport.sent if e.type == "user"]

        # A later explicit send can safely apply the still-pending reload or
        # option once the task ends; the rejected prompt was never replayed.
        ctx.claude_active_tasks.clear()
        ctx.state = "running"
        ctx.active_msg_id = "retry-human"
        if reason == "during-read":
            monkeypatch.setattr(machine, "_stage_claude_handoff_controls", stage)
        await machine._run_turn(ctx, "retry question")
        assert ctx.sdk.queries == ctx.sdk.reconnects == 1
        assert not ctx.needs_reload

    asyncio.run(go())


@pytest.mark.parametrize("flag", [
    "message_pump_failed", "control_plane_failed", "service_restart_required",
])
def test_stale_background_projection_does_not_block_failed_child_recovery(flag):
    async def go():
        machine, transport = _mk_machine()
        ctx = _mk_ctx("sid", "sid")
        ctx.state = "running"
        ctx.active_msg_id = "retry-human"
        ctx.needs_reload = True
        ctx.claude_active_tasks.add("stale-task")
        ctx.sdk = _ClaudeRunSdk()
        setattr(ctx.sdk, flag, True)
        reconnect = ctx.sdk.force_reconnect

        async def recover(**kwargs):
            await reconnect(**kwargs)
            setattr(ctx.sdk, flag, False)

        ctx.sdk.force_reconnect = recover
        machine.sessions[ctx.key] = ctx
        machine._prime_claude_ownership = AsyncMock(return_value=False)
        await machine._run_turn(ctx, "new question")
        assert ctx.sdk.reconnects == ctx.sdk.queries == 1
        assert not ctx.needs_reload
        assert not [e for e in transport.sent if e.type == "error"]

    asyncio.run(go())


def test_initial_claude_owner_scan_does_not_mirror_active_managed_turn(
    tmp_path,
):
    """The first fail-closed scan may unlock control, not replay partial history."""
    async def go():
        machine, _ = _mk_machine()
        path = tmp_path / "session.jsonl"
        path.write_bytes(b"")
        ctx = _mk_ctx("sid", "sid")
        ctx.state = "running"
        ctx.claude_write_active = True
        machine.sessions["sid"] = ctx
        watch = _watch(path)
        watch["scan_complete"] = False
        machine._watch["sid"] = watch
        mirrored = []

        async def mirror(sid):
            mirrored.append(sid)

        machine._push_mirrored_history = mirror
        await machine._poll_claude_watch(
            "sid", watch, set(), 1000.0,
            ownership_scan_complete=True,
        )

        assert watch["scan_complete"] is True
        assert machine._is_external("sid") is False
        assert mirrored == []

    asyncio.run(go())


def test_initial_claude_owner_scan_still_mirrors_idle_unlock(tmp_path):
    """An idle browser must still receive the ownership transition promptly."""
    async def go():
        machine, _ = _mk_machine()
        path = tmp_path / "session.jsonl"
        path.write_bytes(b"")
        ctx = _mk_ctx("sid", "sid")
        machine.sessions["sid"] = ctx
        watch = _watch(path)
        watch["scan_complete"] = False
        machine._watch["sid"] = watch
        mirrored = []

        async def mirror(sid):
            mirrored.append(sid)

        machine._push_mirrored_history = mirror
        await machine._poll_claude_watch(
            "sid", watch, set(), 1000.0,
            ownership_scan_complete=True,
        )

        assert machine._is_external("sid") is False
        assert mirrored == ["sid"]

    asyncio.run(go())


def test_delayed_sdk_rows_remain_owned_after_result(tmp_path):
    async def go():
        machine, _ = _mk_machine()
        path = tmp_path / "session.jsonl"
        path.write_bytes(b"")
        ctx = _mk_ctx("sid", "sid")
        machine.sessions["sid"] = ctx
        watch = _watch(path)
        machine._watch["sid"] = watch
        mirrored = []

        async def mirror(sid):
            mirrored.append(sid)

        machine._push_mirrored_history = mirror
        assistant_id = "11111111-1111-4111-8111-111111111111"
        with path.open("ab") as stream:
            stream.write(
                ("{\"type\":\"assistant\",\"entrypoint\":\"sdk-py\","
                 f"\"uuid\":\"{assistant_id}\"}}\n").encode()
            )
        await machine._poll_claude_watch(
            "sid", watch, set(), 1000.0,
            ownership_scan_complete=True,
        )

        # Claude flushes these after ResultMessage and after the wrapper has
        # already cleared claude_write_active. The leaf UUID still proves that
        # the metadata belongs to the SDK-authored assistant row above.
        with path.open("ab") as stream:
            stream.write(
                (
                    "{\"type\":\"last-prompt\","
                    f"\"leafUuid\":\"{assistant_id}\"}}\n"
                    "{\"type\":\"ai-title\","
                    "\"aiTitle\":\"Owned title\"}\n"
                    "{\"type\":\"mode\",\"mode\":\"normal\"}\n"
                ).encode()
            )
        await machine._poll_claude_watch(
            "sid", watch, set(), 1001.0,
            ownership_scan_complete=True,
        )

        assert ctx.claude_write_active is False
        assert ctx.needs_reload is False
        assert machine._is_external("sid") is False
        assert mirrored == []

    asyncio.run(go())


def test_explicit_cli_row_wins_during_wrapper_write(tmp_path):
    async def go():
        machine, _ = _mk_machine()
        path = tmp_path / "session.jsonl"
        path.write_bytes(b"")
        ctx = _mk_ctx("sid", "sid")
        ctx.claude_write_active = True
        machine.sessions["sid"] = ctx
        watch = _watch(path)
        machine._watch["sid"] = watch
        machine._push_mirrored_history = lambda _sid: asyncio.sleep(0)

        path.write_bytes(
            b'{"type":"user","entrypoint":"cli","uuid":"external"}\n')
        await machine._poll_claude_watch(
            "sid", watch, set(), 1000.0,
            ownership_scan_complete=True,
        )

        assert ctx.needs_reload is True

    asyncio.run(go())


def test_managed_claude_transcript_user_binds_before_sdk_replay(
    monkeypatch, tmp_path,
):
    async def go():
        session_id = "f6cd73f7-86d7-4115-8512-3cf357fbd542"
        native_id = "759d1121-1009-4882-8218-b31296d7e20b"
        client_id = "6b09ee37-f861-4422-b98a-21f509c951b0"
        path = tmp_path / f"{session_id}.jsonl"
        path.write_bytes(b"")
        machine, transport = _mk_machine()
        ctx = _mk_ctx(session_id, session_id)
        ctx.state = "running"
        ctx.active_msg_id = client_id
        ctx.claude_write_active = True
        machine.sessions[ctx.key] = ctx
        watch = _watch(path)
        machine._watch[session_id] = watch
        monkeypatch.setattr(
            machine_module, "transcript_path", lambda _sid: str(path))
        machine._start_claude_client_alias_probe(ctx)

        rows = [
            {
                "type": "queue-operation",
                "operation": "enqueue",
                "content": "same prompt",
                "sessionId": session_id,
            },
            {
                "type": "user",
                "uuid": native_id,
                "sessionId": session_id,
                "entrypoint": "sdk-py",
                "promptSource": "sdk",
                "isSidechain": False,
                "message": {"role": "user", "content": "same prompt"},
            },
        ]
        path.write_text(
            "".join(json.dumps(row) + "\n" for row in rows),
            encoding="utf-8",
        )
        await machine._poll_claude_watch(
            session_id,
            watch,
            set(),
            1000.0,
            ownership_scan_complete=True,
        )

        assert machine._claude_client_messages.get(
            session_id, path) == {native_id: client_id}
        bindings = [
            message for message in transport.sent
            if isinstance(message, TurnBinding)
        ]
        assert [(item.msg_id, item.turn_id) for item in bindings] == [
            (client_id, native_id)
        ]
        assert ctx.state == "running"

    asyncio.run(go())


def test_managed_claude_alias_probe_waits_for_complete_jsonl_row(
    monkeypatch, tmp_path,
):
    async def go():
        session_id = "f6cd73f7-86d7-4115-8123-111111111111"
        native_id = "759d1121-1009-4882-8218-222222222222"
        client_id = "6b09ee37-f861-4422-b98a-333333333333"
        path = tmp_path / f"{session_id}.jsonl"
        path.write_bytes(b"")
        machine, transport = _mk_machine()
        ctx = _mk_ctx(session_id, session_id)
        ctx.state = "running"
        ctx.active_msg_id = client_id
        ctx.claude_write_active = True
        machine.sessions[ctx.key] = ctx
        watch = _watch(path)
        machine._watch[session_id] = watch
        monkeypatch.setattr(
            machine_module, "transcript_path", lambda _sid: str(path))
        machine._start_claude_client_alias_probe(ctx)

        row = (json.dumps({
            "type": "user",
            "uuid": native_id,
            "sessionId": session_id,
            "entrypoint": "sdk-py",
            "message": {"role": "user", "content": "hello"},
        }) + "\n").encode()
        split = len(row) // 2
        path.write_bytes(row[:split])
        await machine._poll_claude_watch(
            session_id, watch, set(), 1000.0,
            ownership_scan_complete=True,
        )
        assert machine._claude_client_messages.get(session_id, path) == {}
        assert not [
            message for message in transport.sent
            if isinstance(message, TurnBinding)
        ]

        with path.open("ab") as stream:
            stream.write(row[split:])
        await machine._poll_claude_watch(
            session_id, watch, set(), 1001.0,
            ownership_scan_complete=True,
        )
        assert machine._claude_client_messages.get(
            session_id, path) == {native_id: client_id}
        assert [
            (message.msg_id, message.turn_id)
            for message in transport.sent
            if isinstance(message, TurnBinding)
        ] == [(client_id, native_id)]

    asyncio.run(go())


def test_managed_claude_alias_probe_skips_tool_result_user_envelope(
    monkeypatch, tmp_path,
):
    async def go():
        session_id = "f6cd73f7-86d7-4115-8123-444444444444"
        native_id = "759d1121-1009-4882-8218-555555555555"
        client_id = "6b09ee37-f861-4422-b98a-666666666666"
        path = tmp_path / f"{session_id}.jsonl"
        path.write_bytes(b"")
        machine, transport = _mk_machine()
        ctx = _mk_ctx(session_id, session_id)
        ctx.state = "running"
        ctx.active_msg_id = client_id
        ctx.claude_write_active = True
        machine.sessions[ctx.key] = ctx
        watch = _watch(path)
        machine._watch[session_id] = watch
        monkeypatch.setattr(
            machine_module, "transcript_path", lambda _sid: str(path))
        machine._start_claude_client_alias_probe(ctx)

        tool_result = {
            "type": "user",
            "uuid": "tool-result-envelope",
            "entrypoint": "sdk-py",
            "message": {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "tool-1"}],
            },
        }
        path.write_text(json.dumps(tool_result) + "\n", encoding="utf-8")
        await machine._poll_claude_watch(
            session_id, watch, set(), 1000.0,
            ownership_scan_complete=True,
        )
        assert ctx.claude_client_alias_probe is not None
        assert not [
            message for message in transport.sent
            if isinstance(message, TurnBinding)
        ]

        real_user = {
            "type": "user",
            "uuid": native_id,
            "promptSource": "sdk",
            "message": {"role": "user", "content": "hello"},
        }
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(real_user) + "\n")
        await machine._poll_claude_watch(
            session_id, watch, set(), 1001.0,
            ownership_scan_complete=True,
        )
        assert machine._claude_client_messages.get(
            session_id, path) == {native_id: client_id}
        assert [
            (message.msg_id, message.turn_id)
            for message in transport.sent
            if isinstance(message, TurnBinding)
        ] == [(client_id, native_id)]

    asyncio.run(go())


def test_managed_claude_alias_probe_rejects_transcript_inode_replacement(
    monkeypatch, tmp_path,
):
    async def go():
        session_id = "f6cd73f7-86d7-4115-8123-777777777777"
        native_id = "759d1121-1009-4882-8218-888888888888"
        client_id = "6b09ee37-f861-4422-b98a-999999999999"
        path = tmp_path / f"{session_id}.jsonl"
        path.write_bytes(b"")
        machine, transport = _mk_machine()
        ctx = _mk_ctx(session_id, session_id)
        ctx.state = "running"
        ctx.active_msg_id = client_id
        ctx.claude_write_active = True
        machine.sessions[ctx.key] = ctx
        watch = _watch(path)
        machine._watch[session_id] = watch
        machine._push_mirrored_history = lambda _sid: asyncio.sleep(0)
        monkeypatch.setattr(
            machine_module, "transcript_path", lambda _sid: str(path))
        machine._start_claude_client_alias_probe(ctx)

        replacement = tmp_path / "replacement.jsonl"
        replacement.write_text(json.dumps({
            "type": "user",
            "uuid": native_id,
            "entrypoint": "sdk-py",
            "message": {"role": "user", "content": "hello"},
        }) + "\n", encoding="utf-8")
        replacement.replace(path)
        await machine._poll_claude_watch(
            session_id, watch, set(), 1000.0,
            ownership_scan_complete=True,
        )

        assert ctx.claude_client_alias_probe is None
        assert machine._claude_client_messages.get(session_id, path) == {}
        assert not [
            message for message in transport.sent
            if isinstance(message, TurnBinding)
        ]

    asyncio.run(go())


def test_claude_growth_classifier_rejects_partial_jsonl():
    assert classify_claude_growth(
        b'{"type":"assistant","entrypoint":"sdk-py"'
    ) == ("unknown", ())


@pytest.mark.parametrize("count", [1, 3])
def test_cost_state_only_growth_is_metadata(cost_state_row, count):
    assert classify_claude_growth(cost_state_row * count) == ("metadata", ())


@pytest.mark.parametrize("row, expected", [
    ({"type": "assistant", "entrypoint": "sdk-py", "uuid": "sdk-msg"},
     ("sdk", ("sdk-msg",))),
    ({"type": "user", "entrypoint": "cli"}, ("external", ())),
    ({"type": "cost-state", "entrypoint": "cli"}, ("external", ())),
    ({"type": "cost-state", "promptSource": "cli"}, ("external", ())),
    ({"type": "user"}, ("unknown", ())),
    ({"type": "future-metadata"}, ("unknown", ())),
    ({"type": "ai-title"}, ("unknown", ())),
    ({"type": "mode"}, ("unknown", ())),
    ({"type": "permission-mode"}, ("unknown", ())),
    ({"type": "queue-operation"}, ("unknown", ())),
    ({"type": "queue-operation", "operation": "enqueue", "content": "human input"}, ("unknown", ())),
    ({"type": "queue-operation", "operation": "dequeue", "content": "human input"}, ("unknown", ())),
])
def test_cost_state_does_not_hide_other_growth(cost_state_row, row, expected):
    data = cost_state_row + (json.dumps(row) + "\n").encode() + cost_state_row
    assert classify_claude_growth(data) == expected


@pytest.mark.parametrize("suffix", [b'{"type":"assistant"', b"not-json\n"])
def test_cost_state_does_not_hide_incomplete_growth(cost_state_row, suffix):
    assert classify_claude_growth(cost_state_row + suffix) == ("unknown", ())
    assert classify_claude_growth(cost_state_row[:-1]) == ("unknown", ())


def test_task_notification_bookkeeping_keeps_explicit_cli_provenance(task_notification_rows):
    enqueue, dequeue, _ = task_notification_rows
    cli = b'{"type":"user","entrypoint":"cli"}\n'
    assert classify_claude_growth(enqueue + dequeue + cli) == ("external", ())
    explicit_dequeue = (json.dumps({**json.loads(dequeue), "entrypoint": "cli"}) + "\n").encode()
    assert classify_claude_growth(explicit_dequeue) == ("external", ())


def test_fork_copy_notice_does_not_mask_other_writers(fork_copy_notice, task_notification_rows):
    def encode(row):
        return (json.dumps(row) + "\n").encode()

    notice = encode({**fork_copy_notice, "entrypoint": "sdk-py", "uuid": "copy-notice"})
    assert classify_claude_growth(notice) == ("metadata", ())
    assert classify_claude_growth(notice + task_notification_rows[-1]) == (
        "sdk", ("notification-user",),
    )
    assert classify_claude_growth(notice + b'{"type":"user"}\n') == ("unknown", ())
    assert classify_claude_growth(encode({**fork_copy_notice, "entrypoint": "cli"})) == (
        "external", (),
    )
    assert classify_claude_growth(encode({**fork_copy_notice, "promptSource": "cli"})) == (
        "external", (),
    )

    # An ordinary task result or a human pasting the same string is distinct.
    result = json.loads(task_notification_rows[-1])
    result.pop("entrypoint")
    result.pop("promptSource")
    assert classify_claude_growth(encode({**result, "isMeta": True})) == ("unknown", ())
    assert classify_claude_growth(encode({**fork_copy_notice, "isMeta": False})) == ("unknown", ())


def test_fork_resume_records_preserve_live_writer_attribution(resume_bookkeeping):
    reminder = {
        "type": "user", "uuid": "fork-reminder", "entrypoint": "sdk-py",
        "isMeta": True, "origin": {"kind": "task-notification"},
        "message": {"role": "user", "content": "This conversation is a copy."},
    }
    batch = resume_bookkeeping + (json.dumps(reminder) + "\n").encode()
    assert classify_claude_growth(batch) == ("sdk", ("fork-reminder",))
    assert classify_claude_growth(batch + b'{"type":"user"}\n') == ("unknown", ())
    assert classify_claude_growth(
        batch + b'{"type":"user","entrypoint":"cli"}\n',
    ) == ("external", ())
    assert classify_claude_growth(
        batch + b'{"type":"api-request-route","entrypoint":"cli"}\n',
    ) == ("external", ())
    rewind = b'{"type":"last-prompt","leafUuid":"cached-leaf","explicit":true,"rewound":true}\n'
    assert classify_claude_growth(batch + rewind, {"cached-leaf"}) == ("unknown", ())


@pytest.mark.parametrize("growth_kind", ["cost-state", "task-notification", "resume"])
@pytest.mark.parametrize("foreign_owner, scan_complete, pending_reload", [
    (False, True, False),
    (True, True, False),
    (False, False, False),
    (False, True, True),
])
def test_metadata_watch_preserves_ownership_protection(
    tmp_path, cost_state_row, task_notification_rows, resume_bookkeeping, growth_kind,
    foreign_owner, scan_complete, pending_reload,
):
    async def go():
        machine, _ = _mk_machine()
        path = tmp_path / "session.jsonl"
        path.write_bytes(b"")
        ctx = _mk_ctx("sid", "sid")
        ctx.needs_reload = pending_reload
        invalidations = []
        ctx.sdk = SimpleNamespace(
            invalidate_context_usage_cache=lambda: invalidations.append(True))
        machine.sessions["sid"] = ctx
        watch = _watch(path)
        machine._watch["sid"] = watch
        mirrored = []

        async def mirror(sid):
            mirrored.append(sid)

        machine._push_mirrored_history = mirror
        batch = {
            "cost-state": cost_state_row * 3,
            "task-notification": b"".join(task_notification_rows[:2]),
            "resume": resume_bookkeeping,
        }
        path.write_bytes(batch[growth_kind])
        holders = {ProcessIdentity(102, 1002)} if foreign_owner else set()
        await machine._poll_claude_watch(
            "sid", watch, holders, 1000.0,
            ownership_scan_complete=scan_complete,
        )

        assert watch["size"] == path.stat().st_size
        assert ctx.needs_reload is (foreign_owner or pending_reload)
        assert machine._is_external("sid") is (foreign_owner or not scan_complete)
        assert bool(invalidations) is foreign_owner
        assert bool(mirrored) is (foreign_owner or not scan_complete)
        assert ctx.external_ts == (1000.0 if foreign_owner else 0.0)

    asyncio.run(go())


@pytest.mark.parametrize("replace_file", [False, True])
def test_cost_state_does_not_hide_transcript_replacement(
    tmp_path, cost_state_row, replace_file,
):
    async def go():
        machine, _ = _mk_machine()
        path = tmp_path / "session.jsonl"
        path.write_bytes(cost_state_row * 3)
        ctx = _mk_ctx("sid", "sid")
        machine.sessions["sid"] = ctx
        watch = _watch(path)
        machine._watch["sid"] = watch
        machine._push_mirrored_history = lambda _sid: asyncio.sleep(0)

        if replace_file:
            replacement = tmp_path / "replacement.jsonl"
            replacement.write_bytes(cost_state_row * 3)
            replacement.replace(path)
        else:
            path.write_bytes(cost_state_row)
        await machine._poll_claude_watch(
            "sid", watch, set(), 1000.0,
            ownership_scan_complete=True,
        )

        assert ctx.needs_reload is True
        assert ctx.claude_native_controls_dirty is True

    asyncio.run(go())


@pytest.mark.parametrize("entrypoint, expected", [("sdk-py", "sdk"), ("cli", "external"), (None, "external")])
def test_injected_system_prompt_keeps_its_native_process_provenance(entrypoint, expected):
    row = {"type": "user", "uuid": "injected", "entrypoint": entrypoint,
           "promptSource": "system", "origin": {"kind": "task-notification"}}
    origin, owned = classify_claude_growth((json.dumps(row) + "\n").encode())
    assert origin == expected
    assert owned == (("injected",) if expected == "sdk" else ())


def test_idle_checkpoint_metadata_requires_the_same_native_session_and_no_other_writes():
    prompt = b'{"type":"last-prompt","lastPrompt":"hello","leafUuid":"leaf","sessionId":"s"}\n'
    mode = b'{"type":"mode","mode":"normal","sessionId":"s"}\n'
    latch = b'{"type":"atis-latch","atis":"","sessionId":"s"}\n'
    data = prompt + mode + latch + b'{"type":"cost-state","sessionId":"s"}\n'
    assert classify_claude_growth(data) == ("unknown", ())
    assert classify_claude_growth(data, idle_checkpoint_sid="s") == ("metadata", ())
    assert classify_claude_growth(data, idle_checkpoint_sid="other") == ("unknown", ())
    for other in (
        mode + latch, data[:-1], data.replace(b'normal', b'plan'),
        data.replace(b'"atis":""', b'"atis":"custom"'),
        data.replace(b'"mode":"normal"', b'"mode":"normal","message":"new"'),
        data.replace(b'"lastPrompt":', b'"rewound":true,"lastPrompt":'),
        data + b'{"type":"user","sessionId":"s"}\n',
    ):
        assert classify_claude_growth(other, idle_checkpoint_sid="s") == ("unknown", ())
    assert classify_claude_growth(
        data + b'{"type":"user","entrypoint":"cli"}\n', idle_checkpoint_sid="s",
    ) == ("external", ())


def test_claude_growth_classifier_treats_atis_latch_as_neutral_metadata():
    assistant_id = "11111111-1111-4111-8111-111111111111"
    origin, owned = classify_claude_growth(
        (
            '{"type":"assistant","entrypoint":"sdk-py",'
            f'"uuid":"{assistant_id}"}}\n'
            '{"type":"atis-latch","atis":"","sessionId":"sid"}\n'
        ).encode()
    )

    assert origin == "sdk"
    assert owned == (assistant_id,)


def test_claude_growth_classifier_treats_ai_title_as_neutral_metadata():
    assistant_id = "11111111-1111-4111-8111-111111111111"
    origin, owned = classify_claude_growth(
        (
            '{"type":"assistant","entrypoint":"sdk-py",'
            f'"uuid":"{assistant_id}"}}\n'
            '{"type":"ai-title","aiTitle":"Generated title",'
            '"sessionId":"sid"}\n'
        ).encode()
    )

    assert origin == "sdk"
    assert owned == (assistant_id,)
    assert classify_claude_growth(
        b'{"type":"ai-title","aiTitle":"Unattributed"}\n'
    ) == ("unknown", ())


def test_growth_after_a_finished_wrapper_turn_is_never_hidden_by_a_ttl(
    tmp_path,
):
    async def go():
        machine, _ = _mk_machine()
        path = tmp_path / "session.jsonl"
        path.write_bytes(b"")
        ctx = _mk_ctx("sid", "sid")
        invalidations = 0

        def invalidate_context_usage_cache():
            nonlocal invalidations
            invalidations += 1

        ctx.sdk = SimpleNamespace(
            invalidate_context_usage_cache=invalidate_context_usage_cache)
        # Recreate the removed legacy grace marker: even if a future change
        # restores it, recent turn completion must not hide unknown growth.
        ctx.last_turn_end = time.time()
        machine.sessions["sid"] = ctx
        watch = _watch(path)
        machine._watch["sid"] = watch
        machine._push_mirrored_history = lambda _sid: asyncio.sleep(0)

        path.write_bytes(b'{"type":"external-user"}\n')
        await machine._poll_claude_watch(
            "sid", watch, set(), 1000.0,
            ownership_scan_complete=True,
        )

        # The short-lived terminal has already exited, so Remote need not stay
        # read-only; it must still reload the externally-advanced transcript.
        assert machine._is_external("sid") is False
        assert ctx.needs_reload is True
        assert invalidations == 1

    asyncio.run(go())


def test_incomplete_claude_scan_is_fail_closed(tmp_path, monkeypatch):
    async def go():
        machine, _ = _mk_machine()
        path = tmp_path / "session.jsonl"
        path.write_bytes(b"")
        machine._watch["sid"] = _watch(path)

        async def probe(_paths, _cwds):
            return HolderScan({"sid": set()}, False)

        monkeypatch.setattr(
            machine, "_probe_claude_holders", probe, raising=False)

        assert await machine._prime_claude_ownership("sid") is True
        assert machine._watch["sid"]["scan_complete"] is False

    asyncio.run(go())


@pytest.mark.asyncio
async def test_claude_partial_scan_is_not_a_cli_and_does_not_lock_siblings(
    tmp_path, monkeypatch,
):
    machine, _ = _mk_machine()
    for sid in ("a", "b"):
        ctx = _mk_ctx(sid, sid)
        ctx.engine = "claude"
        machine.sessions[sid] = ctx
        path = tmp_path / f"{sid}.jsonl"
        path.touch()
        machine._watch[sid] = _watch(path)
    scan = HolderScan({"a": set(), "b": set()}, False, incomplete_sids={"a"})
    monkeypatch.setattr(machine, "_probe_claude_holders", AsyncMock(return_value=scan))
    monkeypatch.setattr(machine, "_push_mirrored_history", AsyncMock())
    await machine._poll_watches_once()
    a, b = machine.sessions["a"], machine.sessions["b"]
    assert not await machine._prime_claude_ownership("b")
    assert b.write_state == "writable"
    assert await machine._prime_claude_ownership("a")
    assert a.control_mode == "remote" and a.write_state == "read_only"
    assert not a.terminal_attached and not a.control_can_takeover
    assert "正在确认会话状态" in a.control_reason
    error = await machine._handle_query(Query(sid="a", prompt="hi", msg_id="q"))
    assert "未发送" in error.message and "接管" not in error.message
    assert a.turn_task is None
    monkeypatch.setattr(machine, "_probe_claude_holders", AsyncMock(
        return_value=HolderScan({"a": set(), "b": set()}, True)))
    await machine._poll_watches_once()
    assert a.write_state == "writable" and a.turn_task is None
    machine._push_mirrored_history.assert_not_awaited()


def test_missing_claude_transcript_is_fail_closed(tmp_path, monkeypatch):
    async def go():
        machine, _ = _mk_machine()
        path = tmp_path / "session.jsonl"
        path.write_bytes(b"")
        watch = _watch(path)
        machine._watch["sid"] = watch
        path.unlink()

        async def probe(_paths, _cwds):
            return HolderScan({"sid": set()}, True)

        monkeypatch.setattr(
            machine, "_probe_claude_holders", probe, raising=False)

        assert await machine._prime_claude_ownership("sid") is True
        assert watch["file_available"] is False

    asyncio.run(go())


def test_query_is_rejected_before_state_claim_when_claude_is_external(monkeypatch):
    async def go():
        machine, transport = _mk_machine()
        ctx = _mk_ctx("sid", "sid")
        ctx.sdk = _ClaudeRunSdk()
        machine.sessions["sid"] = ctx
        monkeypatch.setattr(machine, "_watch_session", AsyncMock(side_effect=lambda _sid: None))

        async def occupied(_sid):
            return True

        monkeypatch.setattr(
            machine, "_prime_claude_ownership", occupied, raising=False)
        result = await machine._handle_query(Query(
            sid="sid", prompt="hello", msg_id="msg-1"))
        if ctx.turn_task is not None:
            ctx.turn_task.cancel()
            await asyncio.gather(ctx.turn_task, return_exceptions=True)

        assert result.code == "busy" and result.msg_id == "msg-1"
        assert ctx.state == "idle" and ctx.turn_task is None
        assert transport.sent[-1] is result

    asyncio.run(go())


def test_final_preflight_closes_the_watcher_poll_window(monkeypatch):
    async def go():
        machine, transport = _mk_machine()
        ctx = _mk_ctx("sid", "sid")
        ctx.state = "running"
        ctx.active_msg_id = "msg-final"
        sdk = _ClaudeRunSdk()
        ctx.sdk = sdk
        machine.sessions["sid"] = ctx

        async def occupied(_sid):
            return True

        monkeypatch.setattr(
            machine, "_prime_claude_ownership", occupied, raising=False)
        await machine._run_turn(ctx, "hello")

        assert sdk.queries == 0 and ctx.state == "idle"
        assert any(getattr(event, "code", None) == "busy"
                   and event.msg_id == "msg-final" for event in transport.sent)

    asyncio.run(go())


def test_claude_takeover_explicitly_migrates_the_terminal_process(
    tmp_path, monkeypatch,
):
    async def go():
        machine, transport = _mk_machine()
        path = tmp_path / "session.jsonl"
        path.write_bytes(b"")
        ctx = _mk_ctx("sid", "sid")
        ctx.sdk = _ClaudeRunSdk()
        machine.sessions["sid"] = ctx
        holder = ProcessIdentity(103, 1003)
        watch = _watch(path)
        watch.update({"external": True, "holders": {holder}})
        machine._watch["sid"] = watch

        async def probe(_paths, _cwds):
            return HolderScan({"sid": {holder}}, True)

        async def terminate(holders):
            assert holders == {holder}
            return set()

        monkeypatch.setattr(
            machine, "_probe_claude_holders", probe, raising=False)
        monkeypatch.setattr(
            machine, "_terminate_external_claude_holders", terminate,
            raising=False)
        result = await machine._handle_takeover(Takeover(
            sid="sid", cmd_id="takeover-1"))

        assert result is None
        assert watch["takeover_pending"] is False
        assert machine._is_external("sid") is False
        assert ctx.needs_reload is False
        assert ctx.sdk.reconnects == 1
        pending = [event for event in transport.sent
                   if getattr(event, "type", None) == "takeover_state"]
        assert [event.pending for event in pending[-2:]] == [True, False]

    asyncio.run(go())


def test_claude_takeover_adopts_only_completed_native_controls(
    tmp_path, monkeypatch,
):
    class UpstreamReportingSdk(_ClaudeRunSdk):
        async def force_reconnect(self, **kwargs):
            await super().force_reconnect(**kwargs)
            self.model = "glm-5.2"
            self.display_effort = "model-default"

    async def go():
        machine, transport = _mk_machine()
        session_id = "11111111-1111-4111-8111-111111111111"
        path = tmp_path / "session.jsonl"
        path.write_bytes(b"")
        ctx = _mk_ctx(session_id, session_id)
        ctx.cwd = str(tmp_path)
        ctx.sdk = UpstreamReportingSdk()
        ctx.announced_model = ctx.sdk.model
        ctx.announced_effort = ctx.sdk.effort
        machine.sessions[session_id] = ctx
        holder = ProcessIdentity(203, 2003)
        watch = _watch(path)
        watch.update({"external": True, "holders": {holder}})
        machine._watch[session_id] = watch

        async def probe(_paths, _cwds):
            return HolderScan({session_id: {holder}}, True)

        async def terminate(_holders):
            return set()

        async def controls(_ctx):
            return ClaudeControls(
                model="claude-opus-4-6[1m]", effort="high")

        monkeypatch.setattr(machine, "_probe_claude_holders", probe)
        monkeypatch.setattr(
            machine, "_terminate_external_claude_holders", terminate)
        monkeypatch.setattr(
            machine, "_read_claude_handoff_controls", controls)

        result = await machine._handle_takeover(Takeover(
            sid=session_id, cmd_id="takeover-controls"))

        assert result is None
        assert ctx.sdk.model == "claude-opus-4-6[1m]"
        assert ctx.sdk.effort is None
        assert ctx.sdk.reconnect_args[-1]["preserve_model"] is True
        assert ctx.needs_reload is False
        assert machine._claude_controls.get(session_id) == ClaudeControls(
            model="claude-opus-4-6[1m]",
            effort=None,
            permission_mode="bypassPermissions",
            auto_compact_mode="custom",
            auto_compact_threshold_tokens=500_000,
            applied_auto_compact_mode="custom",
            applied_auto_compact_threshold_tokens=500_000,
        )
        assert any(getattr(event, "type", None) == "model"
                   and event.model == "claude-opus-4-6[1m]"
                   for event in transport.sent)
        assert any(getattr(event, "type", None) == "effort"
                   and event.effort == "model-default" for event in transport.sent)

    asyncio.run(go())


def test_claude_takeover_reload_failure_never_opens_remote_writes(
    tmp_path, monkeypatch,
):
    class FailingSdk(_ClaudeRunSdk):
        async def force_reconnect(self, **kwargs):
            self.reconnect_args.append(kwargs)
            raise RuntimeError("resume failed")

    async def go():
        machine, transport = _mk_machine()
        session_id = "22222222-2222-4222-8222-222222222222"
        path = tmp_path / "session.jsonl"
        path.write_bytes(b"")
        ctx = _mk_ctx(session_id, session_id)
        ctx.cwd = str(tmp_path)
        ctx.sdk = FailingSdk()
        machine.sessions[session_id] = ctx
        holder = ProcessIdentity(204, 2004)
        watch = _watch(path)
        watch.update({"external": True, "holders": {holder}})
        machine._watch[session_id] = watch

        async def probe(_paths, _cwds):
            return HolderScan({session_id: {holder}}, True)

        async def terminate(_holders):
            return set()

        monkeypatch.setattr(machine, "_probe_claude_holders", probe)
        monkeypatch.setattr(
            machine, "_terminate_external_claude_holders", terminate)
        result = await machine._handle_takeover(Takeover(
            sid=session_id, cmd_id="takeover-failed-reload"))

        assert result is not None and result.code == "cc_crash"
        assert ctx.needs_reload is True
        assert ctx.write_state == "read_only"
        assert ctx.control_can_takeover is False
        assert not any(getattr(event, "type", None) == "history"
                       for event in transport.sent)

    asyncio.run(go())


def test_claude_takeover_never_force_kills_a_process_that_does_not_exit(
    tmp_path, monkeypatch,
):
    async def go():
        machine, transport = _mk_machine()
        path = tmp_path / "session.jsonl"
        path.write_bytes(b"")
        ctx = _mk_ctx("sid", "sid")
        ctx.sdk = _ClaudeRunSdk()
        machine.sessions["sid"] = ctx
        holder = ProcessIdentity(104, 1004)
        watch = _watch(path)
        watch.update({"external": True, "holders": {holder}})
        machine._watch["sid"] = watch

        async def probe(_paths, _cwds):
            return HolderScan({"sid": {holder}}, True)

        async def terminate(holders):
            assert holders == {holder}
            return {holder}

        monkeypatch.setattr(
            machine, "_probe_claude_holders", probe, raising=False)
        monkeypatch.setattr(
            machine, "_terminate_external_claude_holders", terminate,
            raising=False)

        result = await machine._handle_takeover(Takeover(
            sid="sid", cmd_id="takeover-refused"))

        assert result is not None and result.code == "busy"
        assert watch["takeover_pending"] is False
        assert machine._is_external("sid") is True
        assert ctx.needs_reload is False
        assert not any(getattr(event, "type", None) == "history"
                       for event in transport.sent)

    asyncio.run(go())


def test_claude_takeover_stays_locked_when_owner_scan_is_incomplete(
    tmp_path, monkeypatch,
):
    async def go():
        machine, _ = _mk_machine()
        path = tmp_path / "session.jsonl"
        path.write_bytes(b"")
        ctx = _mk_ctx("sid", "sid")
        ctx.sdk = _ClaudeRunSdk()
        machine.sessions["sid"] = ctx
        watch = _watch(path)
        watch["external"] = True
        machine._watch["sid"] = watch

        async def probe(_paths, _cwds):
            return HolderScan({"sid": set()}, False)

        monkeypatch.setattr(
            machine, "_probe_claude_holders", probe, raising=False)
        result = await machine._handle_takeover(Takeover(
            sid="sid", cmd_id="takeover-incomplete"))

        assert result.code == "busy"
        assert machine._is_external("sid") is True
        assert watch["takeover_pending"] is False

    asyncio.run(go())


def test_native_claude_owner_blocks_remote_control_mutations(monkeypatch):
    async def go():
        machine, transport = _mk_machine()
        session_id = "33333333-3333-4333-8333-333333333333"
        ctx = _mk_ctx(session_id, session_id)
        ctx.sdk = _ClaudeRunSdk()
        machine.sessions[session_id] = ctx

        async def external(_sid):
            return True

        monkeypatch.setattr(
            machine, "_prime_claude_ownership", external)
        result = await machine._handle_set_effort(SimpleNamespace(
            sid=session_id, effort="low"))

        assert result.code == "busy"
        assert ctx.sdk.effort == "max"
        assert "点击『接管』" in result.message
        assert "claude-remote" not in result.message
        assert any(getattr(event, "code", None) == "busy"
                   for event in transport.sent)

    asyncio.run(go())


def test_queued_claude_takeover_unlocks_only_after_exact_owner_exits(
    tmp_path,
):
    async def go():
        machine, transport = _mk_machine()
        path = tmp_path / "session.jsonl"
        path.write_bytes(b"")
        ctx = _mk_ctx("sid", "sid")
        machine.sessions["sid"] = ctx
        holder = ProcessIdentity(103, 1003)
        watch = _watch(path)
        watch.update({
            "external": True,
            "holders": {holder},
            "takeover_pending": True,
        })
        machine._watch["sid"] = watch
        machine._push_mirrored_history = lambda _sid: asyncio.sleep(0)

        await machine._poll_claude_watch(
            "sid", watch, set(), 1000.0,
            ownership_scan_complete=True,
        )

        assert watch["takeover_pending"] is False
        assert machine._is_external("sid") is False
        states = [event for event in transport.sent
                  if getattr(event, "type", None) == "takeover_state"]
        assert states and states[-1].pending is False

    asyncio.run(go())


@pytest.mark.parametrize("poll_during_reconnect", [False, True])
def test_cost_state_during_effort_reconnect_does_not_cancel_query(
    tmp_path, monkeypatch, cost_state_row, poll_during_reconnect,
):
    async def go():
        machine, transport = _mk_machine()
        path = tmp_path / "session.jsonl"
        path.write_bytes(b"")
        ctx = _mk_ctx("sid", "sid")
        ctx.state = "running"
        ctx.active_msg_id = "msg-effort"
        sdk = _ClaudeRunSdk()
        sdk.effort = "high"
        ctx.sdk = sdk
        machine.sessions["sid"] = ctx
        watch = _watch(path)
        machine._watch["sid"] = watch
        mirrored = []

        async def mirror(sid):
            mirrored.append(sid)

        machine._push_mirrored_history = mirror

        async def probe(_paths, _cwds):
            return HolderScan({"sid": set()}, True)

        monkeypatch.setattr(machine, "_probe_claude_holders", probe)
        reconnect = sdk.force_reconnect

        async def reconnect_with_cost_state(**kwargs):
            await reconnect(**kwargs)
            with path.open("ab") as stream:
                stream.write(cost_state_row)
            if poll_during_reconnect:
                await machine._poll_claude_watch(
                    "sid", watch, set(), 1000.0,
                    ownership_scan_complete=True,
                )

        monkeypatch.setattr(sdk, "force_reconnect", reconnect_with_cost_state)
        await machine._run_turn(ctx, "hello")

        assert sdk.reconnects == 1
        assert sdk.reconnect_args[0]["reason"] == "effort change"
        assert sdk.applied_effort == "high"
        assert sdk.queries == 1
        assert ctx.state == "idle"
        assert ctx.needs_reload is False
        assert watch["size"] == path.stat().st_size
        assert mirrored == []
        assert not [event for event in transport.sent if event.type == "error"]

    asyncio.run(go())


def test_short_external_append_is_reloaded_before_claude_query(
    tmp_path, monkeypatch,
):
    async def go():
        machine, _ = _mk_machine()
        path = tmp_path / "session.jsonl"
        path.write_bytes(b"")
        ctx = _mk_ctx("sid", "sid")
        ctx.state = "running"
        ctx.active_msg_id = "msg-reload"
        sdk = _ClaudeRunSdk()
        ctx.sdk = sdk
        machine.sessions["sid"] = ctx
        watch = _watch(path)
        machine._watch["sid"] = watch
        machine._push_mirrored_history = lambda _sid: asyncio.sleep(0)

        async def probe(_paths, _cwds):
            return HolderScan({"sid": set()}, True)

        monkeypatch.setattr(
            machine, "_probe_claude_holders", probe, raising=False)

        async def completed_controls(_ctx):
            return ClaudeControls(
                model="claude-fable-5-1", effort="high")

        monkeypatch.setattr(
            machine, "_read_claude_handoff_controls", completed_controls)
        path.write_bytes(
            b'{"type":"assistant","entrypoint":"cli"}\n')

        await machine._run_turn(ctx, "hello")

        assert sdk.reconnects == 1
        assert sdk.reconnect_args == [{
            "resume_id": "sid",
            "cwd": ctx.cwd,
            "reason": "external transcript change at final preflight",
            "preserve_model": True,
        }]
        assert sdk.model == "claude-fable-5-1[1m]"
        assert sdk.effort is None
        assert sdk.queries == 1
        assert ctx.state == "idle"
        assert ctx.needs_reload is False

    asyncio.run(go())


@pytest.mark.parametrize("external_holder", [True, False])
def test_claude_final_preflight_failure_retains_queued_query(tmp_path, external_holder):
    async def go():
        machine, transport = _mk_machine()
        path = tmp_path / "session.jsonl"
        path.touch()
        ctx = _mk_ctx("sid", "sid")
        ctx.cwd = str(tmp_path)
        sdk = _ClaudeRunSdk()
        ctx.sdk = sdk
        machine.sessions[ctx.key] = ctx
        machine._watch[ctx.key] = _watch(path)
        machine._push_mirrored_history = lambda _sid: asyncio.sleep(0)
        reject = True

        async def scan(_paths, _cwds):
            if reject and ctx.turn_task is asyncio.current_task():
                if external_holder:
                    return HolderScan({ctx.key: {ProcessIdentity(102, 1002)}}, True)
                # First seen just before launch, then again during reconnect.
                with path.open("ab") as stream:
                    stream.write(b'{"type":"assistant"}\n')
            return HolderScan({ctx.key: set()}, True)

        machine._probe_claude_holders = scan
        error_visible = asyncio.Event()
        send = transport.send

        async def observe(message):
            await send(message)
            if isinstance(message, QueryQueueState) and any(item.error for item in message.items):
                error_visible.set()

        transport.send = observe
        queued = Query(
            sid=ctx.key, msg_id="queued", prompt="send after reconnect",
            files=[{"filename": "notes.txt", "data": "Zml4dHVyZQ=="}],
            delivery="queue", client_id="browser", cmd_id="enqueue",
        )
        try:
            assert await machine._handle_query(queued) is None
            await asyncio.wait_for(error_visible.wait(), timeout=3)

            assert ctx.queued_queries == [queued]
            assert ctx.queued_query_bytes == machine._queued_query_size(queued)
            assert machine._queued_query_count == 1
            assert ctx.queued_query_starting_msg_id is None
            assert "消息仍在队列中" in ctx.queued_query_errors[queued.msg_id]
            assert sdk.queries == 0
            assert sdk.reconnects == (0 if external_holder else 1)
            assert not ctx.queued_query_wakeup.is_set()
            assert not any(isinstance(event, UserMsg) for event in transport.sent)

            # The existing retry button updates the same queued command in place.
            reject = False
            assert (await machine._handle_update_queued_query(UpdateQueuedQuery(
                sid=ctx.key, msg_id=queued.msg_id, prompt=queued.prompt,
                client_id="browser", cmd_id="retry",
            ))).updated
            await asyncio.wait_for(ctx.queued_query_drain_task, timeout=3)

            assert not ctx.queued_queries and not ctx.queued_query_errors
            assert ctx.queued_query_bytes == machine._queued_query_bytes == 0
            assert machine._queued_query_count == 0
            assert sdk.queries == 1
            echoes = [event for event in transport.sent if isinstance(event, UserMsg)]
            assert [(event.msg_id, event.files) for event in echoes] == [
                (queued.msg_id, [{"filename": "notes.txt"}]),
            ]
        finally:
            await machine._discard_query_queue(ctx)

    asyncio.run(go())


def test_unknown_growth_does_not_restore_stale_native_controls(
    tmp_path, monkeypatch,
):
    async def go():
        machine, _ = _mk_machine()
        path = tmp_path / "session.jsonl"
        path.write_bytes(b"")
        ctx = _mk_ctx("sid", "sid")
        ctx.state = "running"
        ctx.active_msg_id = "msg-metadata"
        sdk = _ClaudeRunSdk()
        sdk.model = "claude-mythos-5-1[1m]"
        ctx.sdk = sdk
        machine.sessions["sid"] = ctx
        watch = _watch(path)
        machine._watch["sid"] = watch
        machine._push_mirrored_history = lambda _sid: asyncio.sleep(0)

        async def probe(_paths, _cwds):
            return HolderScan({"sid": set()}, True)

        stale_control_reads = 0

        async def stale_completed_controls(_ctx):
            nonlocal stale_control_reads
            stale_control_reads += 1
            return ClaudeControls(model="claude-fable-5-1")

        monkeypatch.setattr(
            machine, "_probe_claude_holders", probe, raising=False)
        monkeypatch.setattr(
            machine,
            "_read_claude_handoff_controls",
            stale_completed_controls,
        )
        path.write_bytes(b'{"type":"future-metadata"}\n')

        await machine._run_turn(ctx, "hello")

        assert sdk.reconnects == 1
        assert sdk.reconnect_args[0]["preserve_model"] is True
        assert sdk.model == "claude-mythos-5-1[1m]"
        assert stale_control_reads == 0
        assert ctx.claude_native_controls_dirty is False
        assert sdk.queries == 1

    asyncio.run(go())


def test_work_handoff_does_not_promote_native_base_model(monkeypatch):
    async def go():
        machine, _ = _mk_machine()
        ctx = _mk_ctx("sid", "sid")
        ctx.space = "work"
        sdk = _ClaudeRunSdk()
        sdk.model = "claude-fable-5-1"
        ctx.sdk = sdk
        ctx.claude_native_controls_dirty = True

        async def completed_controls(_ctx):
            return ClaudeControls(model="claude-fable-5-1")

        monkeypatch.setattr(
            machine, "_read_claude_handoff_controls", completed_controls)

        model, _effort = await machine._stage_claude_handoff_controls(ctx)

        assert model == "claude-fable-5-1"
        assert sdk.model == "claude-fable-5-1"
        assert ctx.claude_native_controls_dirty is False

    asyncio.run(go())


def test_second_external_append_cancels_query_after_reload(monkeypatch):
    async def go():
        machine, transport = _mk_machine()
        ctx = _mk_ctx("sid", "sid")
        ctx.state = "running"
        ctx.active_msg_id = "msg-raced"
        sdk = _ClaudeRunSdk()
        ctx.sdk = sdk
        machine.sessions["sid"] = ctx
        probes = 0

        async def changed_again(_sid):
            nonlocal probes
            probes += 1
            ctx.needs_reload = True
            return False

        monkeypatch.setattr(
            machine, "_prime_claude_ownership", changed_again, raising=False)
        await machine._run_turn(ctx, "hello")

        assert probes == 2
        assert sdk.reconnects == 1
        assert sdk.queries == 0
        assert any(getattr(event, "code", None) == "busy"
                   and event.msg_id == "msg-raced" for event in transport.sent)

    asyncio.run(go())


def test_failed_claude_query_never_rebaselines_an_ambiguous_append(
    tmp_path, monkeypatch,
):
    async def go():
        machine, _ = _mk_machine()
        path = tmp_path / "session.jsonl"
        path.write_bytes(b"")
        ctx = _mk_ctx("sid", "sid")
        ctx.state = "running"
        ctx.active_msg_id = "msg-failed"
        ctx.sdk = _RejectAfterWriteSdk(path)
        machine.sessions["sid"] = ctx
        watch = _watch(path)
        machine._watch["sid"] = watch
        machine._push_mirrored_history = lambda _sid: asyncio.sleep(0)

        async def probe(_paths, _cwds):
            return HolderScan({"sid": set()}, True)

        monkeypatch.setattr(
            machine, "_probe_claude_holders", probe, raising=False)
        await machine._run_turn(ctx, "hello")

        assert watch["size"] == 0
        assert path.stat().st_size > 0
        assert await machine._prime_claude_ownership("sid") is False
        assert ctx.needs_reload is True

    asyncio.run(go())


def test_failed_claude_message_pump_forces_resume_before_next_query(monkeypatch):
    async def go():
        machine, transport = _mk_machine()
        ctx = _mk_ctx("sid", "sid")
        ctx.state = "running"
        ctx.active_msg_id = "msg-pump-failed"
        sdk = _FailedMessagePumpSdk()
        ctx.sdk = sdk
        machine.sessions["sid"] = ctx

        async def no_external_owner(_sid):
            return False

        monkeypatch.setattr(
            machine, "_prime_claude_ownership", no_external_owner,
            raising=False,
        )

        await machine._run_turn(ctx, "first")

        assert ctx.needs_reload is False
        assert sdk.reconnects == 0
        assert any(
            getattr(event, "code", None) == "cc_crash"
            and event.msg_id == "msg-pump-failed"
            for event in transport.sent
        )

        sdk.fail_response = False
        ctx.state = "running"
        ctx.active_msg_id = "msg-after-recovery"
        await machine._run_turn(ctx, "second")

        assert sdk.reconnects == 1
        assert sdk.reconnect_args == [{
            "resume_id": "sid",
            "cwd": ctx.cwd,
            "reason": "message pump failure",
            "preserve_model": True,
        }]
        assert sdk.queries == 2
        assert sdk.message_pump_failed is False
        assert ctx.needs_reload is False
        assert ctx.state == "idle"

    asyncio.run(go())


def test_failed_claude_control_plane_forces_resume_before_next_query(
    monkeypatch,
):
    async def go():
        machine, _ = _mk_machine()
        ctx = _mk_ctx("sid", "sid")
        ctx.state = "running"
        ctx.active_msg_id = "msg-control-failed"
        sdk = _FailedControlPlaneSdk()
        ctx.sdk = sdk
        machine.sessions["sid"] = ctx

        async def no_external_owner(_sid):
            return False

        monkeypatch.setattr(
            machine, "_prime_claude_ownership", no_external_owner,
            raising=False,
        )

        await machine._run_turn(ctx, "继续")

        assert sdk.reconnects == 1
        assert sdk.reconnect_args == [{
            "resume_id": "sid",
            "cwd": ctx.cwd,
            "reason": "control plane failure",
            "preserve_model": True,
        }]
        assert sdk.queries == 1
        assert ctx.state == "idle"

    asyncio.run(go())


def test_first_claude_session_id_capture_starts_owner_watch(monkeypatch):
    async def go():
        machine, _ = _mk_machine()
        ctx = _mk_ctx("tmp-first", None)
        ctx.sdk = _ClaudeRunSdk()
        machine.sessions[ctx.key] = ctx
        watched = []
        monkeypatch.setattr(machine, "_watch_session", AsyncMock(side_effect=watched.append))

        await machine._capture_session_id(
            ctx, "11111111-1111-4111-8111-111111111111")

        assert watched == ["11111111-1111-4111-8111-111111111111"]

    asyncio.run(go())
