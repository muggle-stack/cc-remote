"""Cold /btw integration through the real command, native catalog and Work registry."""
from __future__ import annotations

from contextlib import closing
import json
import sqlite3
from unittest.mock import AsyncMock, Mock

import pytest

from cc_remote.protocol import Error, OpenBtw
from cc_remote.wrapper import codex_handle, codex_models, machine as runtime
from tests.test_codex_profiles import _machine
from tests.test_multisession import _mk_ctx


SID = "stack@cold-thread"


def _catalog(home, cwd, *, archived=False):
    rollout = home / "sessions" / "rollout-cold-thread.jsonl"
    rollout.parent.mkdir(parents=True, exist_ok=True)
    rollout.write_text(json.dumps({
        "type": "session_meta", "payload": {"id": "cold-thread", "cwd": str(cwd)},
    }) + "\n")
    with closing(sqlite3.connect(home / "state_5.sqlite")) as db, db:
        db.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, cwd TEXT, archived INTEGER, rollout_path TEXT)")
        db.execute("INSERT INTO threads VALUES (?, ?, ?, ?)", ("cold-thread", str(cwd), archived, str(rollout)))
    return rollout


def _open(sid=SID):
    return OpenBtw(sid=sid, request_id="open-1", cmd_id="cmd-1",
                   client_id="tab", owner_id="owner")


@pytest.fixture
def device(tmp_path, monkeypatch):
    machine, transport = _machine(tmp_path)
    machine.cfg.max_concurrent_sessions = 4
    machine.cfg.codex_daemon_mode = "off"
    calls = []

    async def request(handle, method, params=None, **kwargs):
        if method == "initialize":
            return {"userAgent": "codex_cli_rs/0.177.3 (fixture)"}
        if method == "skills/list":
            return {"data": [{"cwd": handle._cwd, "skills": []}]}
        if method == "config/read":
            return {"config": {"mcp_servers": {}}}
        calls.append((method, params, handle.codex_home))
        if method == "thread/resume":
            return {"thread": {"id": params["threadId"]}}
        if method == "thread/fork":
            return {"thread": {"id": "ephemeral"}}
        raise AssertionError(method)

    # Exercise CodexHandle down to the RPC boundary without launching a CLI.
    monkeypatch.setattr(codex_handle, "_resolve_codex_bin", lambda: "/unused/codex")
    monkeypatch.setattr(codex_models, "codex_catalog", AsyncMock(return_value=[]))
    monkeypatch.setattr(codex_handle, "_newer_private_core_for_oversized_resume", lambda *_: None)
    monkeypatch.setattr(runtime.CodexHandle, "_request", request)
    monkeypatch.setattr(runtime.CodexHandle, "_open_process", AsyncMock())
    monkeypatch.setattr(runtime.CodexHandle, "_notify", AsyncMock())
    for method in ("_watch_session", "_prime_codex_ownership", "_recover_codex_owned_turn",
                   "_resolve_codex_session_effort", "_stamp_codex_daemon_epoch"):
        monkeypatch.setattr(machine, method, AsyncMock())
    return machine, transport, calls


@pytest.mark.asyncio
@pytest.mark.parametrize("work", [False, True])
async def test_open_btw_resumes_only_the_addressed_parent_then_forks_once(device, tmp_path, work):
    m, tr, calls = device
    other = _mk_ctx("primary@cold-thread", "cold-thread")
    other.engine, other.codex_profile_id = "codex", "primary"
    m.sessions[other.key] = other
    m.focused_sid = other.key
    cwd = str(tmp_path)
    if work:
        store = m._work.for_engine("codex")
        record = store.create_session(codex_profile_id="stack")
        store.bind_session(record.work_id, "cold-thread", codex_profile_id="stack")
        cwd = record.cwd
    _catalog(tmp_path / "stack", cwd)
    command = _open()
    await m._process_command(command)
    await m._process_command(command)  # lost ACK
    assert [c[0] for c in calls] == ["thread/resume", "thread/fork"]
    for _, params, home in calls:
        assert home == str(tmp_path / "stack")
        assert params["threadId"] == "cold-thread" and params["cwd"] == cwd
        assert (params.get("permissions") == "cc_remote_work") is work
    assert calls[1][1]["ephemeral"] is True
    opened = [event for event in tr.sent if event.type == "btw_opened"]
    assert len(opened) == 2 and opened[0].btw_sid == opened[1].btw_sid
    assert opened[0].parent_sid == SID and opened[0].to == "tab"
    child = m.sessions[opened[0].btw_sid]
    assert child.owner_client_id == "owner" and child.codex_profile_id == "stack"
    assert child.space == m.sessions[SID].space == ("work" if work else "code")
    assert m.sessions[SID].sdk._runtime_events_active
    if work:
        assert child.work_id == record.work_id
        assert child.sdk.daemon_mode == "off"
    assert m._ctx_for(None) is other
    assert not any(msg.type in {"session_focus", "error"} for msg in tr.sent)


@pytest.mark.asyncio
@pytest.mark.parametrize(("failure", "code"), [
    ("missing_directory", "invalid_cwd"),
    ("saturated", "busy"),
    ("one_slot", "busy"),
    ("archived", "auth"),
    ("unassigned", "auth"),
    ("legacy_work", "auth"),
    ("archived_work", "auth"),
    ("wrong_workspace", "auth"),
    ("missing_work_with_override", "auth"),
    ("different_work_with_override", "auth"),
    ("wrong_rollout", "not_running"),
    ("private", "auth"),
])
async def test_cold_btw_rejection_is_targeted_and_never_forks(device, tmp_path, failure, code):
    m, tr, calls = device
    cwd = tmp_path / "gone" if failure == "missing_directory" else tmp_path
    if failure == "saturated":
        m.cfg.max_concurrent_sessions = 2
        for key in ("a", "b"):
            m.sessions[key] = _mk_ctx(key, key)
            m.sessions[key].state = "running"
    if failure == "one_slot":
        m.cfg.max_concurrent_sessions = 2
        m.sessions["viewed"] = _mk_ctx("viewed", "viewed")
        m.focused_sid = "viewed"
    if failure in {"unassigned", "legacy_work"}:
        store = m._work.for_engine("codex")
        record = store.create_session()
        store.bind_session(record.work_id, "cold-thread")
        if failure == "unassigned":
            m._codex_work_profile_migration_ok = False
    if failure == "archived_work":
        store = m._work.for_engine("codex")
        record = store.create_session(codex_profile_id="stack")
        store.bind_session(record.work_id, "cold-thread", codex_profile_id="stack")
        store.update_archived("cold-thread", True, codex_profile_id="stack")
        cwd = record.cwd
    if failure in {"missing_work_with_override", "different_work_with_override"}:
        store = m._work.for_engine("codex")
        cwd = store.create_session(codex_profile_id="stack").cwd
        override = str(tmp_path)
        if failure == "different_work_with_override":
            record = store.create_session(codex_profile_id="stack")
            store.bind_session(record.work_id, "cold-thread", codex_profile_id="stack")
            override = record.cwd
        m._codex_controls.set_cwd_override(SID, override)
    if failure == "wrong_workspace":
        store = m._work.for_engine("codex")
        record = store.create_session(codex_profile_id="primary")
        store.bind_session(record.work_id, "cold-thread", codex_profile_id="primary")
        cwd = record.cwd
    if failure == "private":
        m._private_codex_btw_threads[("stack", "cold-thread")] = None
    rollout = _catalog(tmp_path / "stack", cwd, archived=failure == "archived")
    if failure == "wrong_rollout":
        rollout.write_text(json.dumps({"type": "session_meta", "payload": {"id": "different"}}) + "\n")
    cmd = _open()
    await m._process_command(cmd)
    await m._process_command(cmd)
    errors = [event for event in tr.sent if isinstance(event, Error)]
    assert len(errors) == 2
    assert all((e.code, e.sid, e.request_id, e.to, e.owner_id)
               == (code, SID, "open-1", "tab", "owner") for e in errors)
    assert not calls and SID not in m.sessions
    if failure == "archived":
        assert "已归档" in errors[0].message
    if failure == "missing_directory":
        assert "工作目录不可用" in errors[0].message


@pytest.mark.asyncio
@pytest.mark.parametrize("unreadable", [False, True])
async def test_cold_btw_never_falls_back_to_default_permissions(device, tmp_path, monkeypatch, unreadable):
    m, tr, calls = device
    _catalog(tmp_path / "stack", tmp_path)
    if unreadable:
        monkeypatch.setattr(m._codex_controls, "get", Mock(side_effect=OSError("private-path")))
    else:
        m._codex_controls.update(
            SID, permission_profile=":removed-profile", approval_policy=None, web_search=None)
        monkeypatch.setattr(runtime, "codex_permission_profiles", AsyncMock(return_value=[]))
    await m._process_command(_open())
    error, = [msg for msg in tr.sent if isinstance(msg, Error)]
    assert error.code == ("internal" if unreadable else "auth")
    assert ("恢复失败" if unreadable else "执行权限") in error.message
    assert "private-path" not in str(tr.sent) and ":removed-profile" not in str(tr.sent)
    assert not calls and not m.sessions


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [SID, "cold-thread", "unknown@cold-thread"])
async def test_missing_parent_never_falls_back_to_another_account(device, tmp_path, target):
    m, tr, calls = device
    _catalog(tmp_path / "primary", tmp_path)
    await m._process_command(_open(target))
    errors = [e for e in tr.sent if isinstance(e, Error)]
    assert [e.code for e in errors] == ["not_running"]
    assert not m.sessions and not calls


@pytest.mark.asyncio
async def test_cold_btw_alias_honors_migrated_cwd(device, tmp_path):
    m, _, calls = device
    _catalog(tmp_path / "stack", tmp_path / "old-path")
    m._codex_controls.set_cwd_override(SID, str(tmp_path))
    alias = "tmp-" + "a" * 32
    m._remember_session_alias(alias, SID, str(tmp_path), engine="codex")
    await m._process_command(_open(alias))
    assert [(method, p["cwd"]) for method, p, _ in calls] == [
        ("thread/resume", str(tmp_path)), ("thread/fork", str(tmp_path))]


@pytest.mark.asyncio
async def test_fork_failure_keeps_focus_and_reports_the_fork_stage(device, tmp_path, monkeypatch):
    m, tr, calls = device
    _catalog(tmp_path / "stack", tmp_path)
    m.sessions["viewed"] = _mk_ctx("viewed", "viewed")
    m.focused_sid = "viewed"
    request = runtime.CodexHandle._request
    log = Mock()
    monkeypatch.setattr(runtime, "log", log)

    async def fail_fork(handle, method, *args, **kwargs):
        if method == "thread/fork":
            raise RuntimeError("private-fork-diagnostic")
        return await request(handle, method, *args, **kwargs)

    monkeypatch.setattr(runtime.CodexHandle, "_request", fail_fork)
    await m._process_command(_open())
    assert [c[0] for c in calls] == ["thread/resume"]
    assert set(m.sessions) == {"viewed", SID} and m.focused_sid == "viewed"
    assert [e.code for e in tr.sent if isinstance(e, Error)] == ["cc_crash"]
    assert "private-fork-diagnostic" not in str(log.mock_calls) + str(tr.sent)
    assert "cold-thread" not in str(log.mock_calls)
    log.warning.assert_called_once_with(
        "side chat open failed", engine="codex", stage="fork", reason="connect_failed")


@pytest.mark.asyncio
@pytest.mark.parametrize("mismatch", [False, True])
async def test_resume_failure_does_not_expose_native_diagnostics(device, tmp_path, monkeypatch, mismatch):
    m, tr, calls = device
    _catalog(tmp_path / "stack", tmp_path)
    log = Mock()
    monkeypatch.setattr(runtime, "log", log)
    failure = runtime.CodexAppServerError({
        "code": -32600, "data": {"type": "modelProviderMismatch"}, "message": "private-provider-diagnostic",
    }) if mismatch else RuntimeError("private-provider-diagnostic")
    connect = AsyncMock(side_effect=failure)
    monkeypatch.setattr(runtime.CodexHandle, "connect", connect)
    await m._process_command(_open())
    assert connect.await_count == 1
    errors = [msg for msg in tr.sent if isinstance(msg, Error)]
    assert len(errors) == 1 and errors[0].code == "cc_crash"
    if mismatch:
        assert errors[0].message == runtime.PROVIDER_MISMATCH_MESSAGE
    else:
        assert "Codex 服务" in errors[0].message
    assert "private-provider-diagnostic" not in str(log.mock_calls) + str(tr.sent)
    assert "cold-thread" not in str(log.mock_calls)
    log.warning.assert_any_call("side chat open failed", engine="codex", stage="resume",
                                reason="provider_mismatch" if mismatch else "parent_unavailable")
