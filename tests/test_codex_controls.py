"""Zero-token regressions for Codex approvals and cross-engine controls."""
from __future__ import annotations
from unittest.mock import AsyncMock

import asyncio
import json
import os
import time
from types import SimpleNamespace

import pytest
from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny
from pydantic import ValidationError

from cc_remote import __version__
from cc_remote.protocol import (
    ERR_NOT_STEERABLE, ERR_STEER_UNKNOWN,
    AnswerQuestion, AskUser, AskUserClosed, CollaborationMode, CommandAck,
    Delta, Effort, Error, GoalState, Hello, Interrupt, Model,
    NewSession, PinSession, StateEvent, Steer, ThreadGoal, TurnBinding, TurnEnd,
    TurnSteered, UserMsg, PermissionProfile, PermissionProfiles,
    SetPermissionProfile, SetWebSearch, WebSearch,
)
from cc_remote.wrapper import codex_handle as codex_handle_module
from cc_remote.wrapper import codex_models as codex_models_module
from cc_remote.wrapper import codex_runtime as codex_runtime_module
from cc_remote.wrapper import codex_permissions as codex_permissions_module
from cc_remote.wrapper import codex_sessions as codex_sessions_module
from cc_remote.wrapper import machine as machine_module
from cc_remote.wrapper.codex_handle import (
    CodexHandle,
    CodexManagedOverflow,
    _provider_error_diagnostic,
)
from cc_remote.wrapper.claude_runtime import UnsupportedClaudeCliVersion
from cc_remote.wrapper.sdk import SdkHandle
from cc_remote.wrapper.session_ctx import CodexGoalMutation
from cc_remote.wrapper.work_prompt import (
    WORK_BASE_INSTRUCTIONS,
    WORK_DEVELOPER_INSTRUCTIONS,
)
from cc_remote.workspaces import WorkStores
from tests.test_multisession import _mk_ctx, _mk_machine


class _Cfg:
    cc_cwd = "/tmp"
    tool_result_max = 8000


def test_codex_work_btw_uses_private_profile_bound_runtime(
    monkeypatch, tmp_path,
):
    created = []

    class FakeCodexHandle:
        def __init__(self, _cfg, **kwargs):
            self.init = kwargs
            self.thread_id = None
            self.model = "gpt-work"
            self.effort = None
            self.applied_effort = None
            self.display_effort = None
            self.display_effort_model = None
            self.display_effort_cwd = None
            self.display_effort_generation = None
            self._display_effort_retry_at = None
            self._cwd = kwargs["cwd"]
            self._generation = 1
            self._thread_settings_revision = 0
            self._approval = "on-request"
            self.approval_policy = "on-request"
            self.permission_profile = ":workspace"
            self.web_search_override = "live"
            self.web_search = "live"
            self.service_tier = None
            self.shared_daemon_affinity = False
            self.using_daemon_proxy = False
            self.connect_call = None
            self.disconnected = False
            created.append(self)

        @property
        def approval(self):
            return self._approval

        @approval.setter
        def approval(self, value):
            self._approval = value
            self.approval_policy = value

        async def connect(self, **kwargs):
            self.connect_call = kwargs
            self.thread_id = "forked-work"
            self.effort = self.applied_effort = "adaptive"
            # Model the app-server echoing controls from the parent rollout.
            self.approval = "on-request"
            self.approval_policy = "on-request"
            self.permission_profile = ":workspace"

        async def disconnect(self):
            self.disconnected = True

    async def run():
        profiles = {
            "primary": {
                "label": "Primary",
                "home": str(tmp_path / "primary-home"),
                "default": True,
            },
            "secondary": {
                "label": "Secondary",
                "home": str(tmp_path / "secondary-home"),
            },
        }
        machine, _ = _mk_machine()
        machine.cfg.codex_profiles_json = json.dumps(profiles)
        machine.cfg.state_dir = tmp_path / "state"
        machine.cfg.codex_work_root = tmp_path / "work" / "codex"
        machine.cfg.claude_work_root = tmp_path / "work" / "claude"
        # Rebuild so profile daemons and Work roots match the explicit config.
        machine = machine_module.WrapperMachine(machine.cfg, machine.transport)
        machine._work = WorkStores(
            machine.cfg.claude_work_root, machine.cfg.codex_work_root)
        monkeypatch.setattr(machine_module, "CodexHandle", FakeCodexHandle)

        async def keep_effort(_model, effort, **_kwargs):
            return effort

        monkeypatch.setattr(machine_module, "clamp_effort", keep_effort)

        store = machine._work.for_engine("codex")
        record = store.create_session(codex_profile_id="secondary")
        store.bind_session(
            record.work_id, "parent-work", codex_profile_id="secondary")
        parent = _mk_ctx("secondary@parent-work", "parent-work")
        parent.engine = "codex"
        parent.cwd = record.cwd
        parent.space = "work"
        parent.work_id = record.work_id
        parent.codex_profile_id = "secondary"
        parent.sdk = SimpleNamespace(
            approval="on-request", approval_policy="on-request",
            permission_profile=":workspace", web_search_override="live",
            web_search="live")
        machine.sessions[parent.key] = parent

        fork = await machine._spawn_btw(
            parent, owner_client_id="client-1")

        handle = created[-1]
        assert handle.init["cwd"] == record.cwd
        assert handle.init["daemon_mode"] == "off"
        assert handle.init["work_mode"] is True
        assert handle.init["codex_home"] == str(tmp_path / "secondary-home")
        assert handle.connect_call == {
            "resume_id": "parent-work", "cwd": record.cwd, "fork": True,
        }
        assert fork.space == "work"
        assert fork.work_id == record.work_id
        assert fork.codex_profile_id == "secondary"
        assert handle.approval == handle.approval_policy == "on-request"
        assert handle.permission_profile == ":workspace"
        assert handle.web_search_override == "live"
        assert handle.web_search == "live"
        assert handle.effort == handle.applied_effort == "adaptive"
        assert handle.display_effort == "adaptive"

    asyncio.run(run())


def test_codex_code_btw_keeps_parent_controls_and_shared_mode(monkeypatch):
    created = []

    class FakeCodexHandle:
        def __init__(self, _cfg, **kwargs):
            self.init = kwargs
            self.thread_id = None
            self.model = "gpt-code"
            self.effort = None
            self.applied_effort = None
            self.display_effort = None
            self.display_effort_model = None
            self.display_effort_cwd = None
            self.display_effort_generation = None
            self._display_effort_retry_at = None
            self._cwd = kwargs["cwd"]
            self._generation = 1
            self._thread_settings_revision = 0
            self.approval = "never"
            self.approval_policy = "never"
            self.permission_profile = None
            self.web_search_override = None
            self.web_search = "cached"
            self.service_tier = None
            self.shared_daemon_affinity = False
            self.using_daemon_proxy = False
            created.append(self)

        async def connect(self, **_kwargs):
            self.thread_id = "forked-code"
            self.thread_started_callback(self.thread_id)

        async def disconnect(self):
            return None

    async def run():
        monkeypatch.setattr(machine_module, "CodexHandle", FakeCodexHandle)
        monkeypatch.setattr(machine_module, "default_effort_for", AsyncMock(return_value="balanced"))
        machine, _ = _mk_machine()
        parent = _mk_ctx("parent-code", "parent-code")
        parent.engine = "codex"
        parent.space = "code"
        parent.sdk = SimpleNamespace(
            approval="on-request",
            approval_policy="on-request",
            permission_profile=":read-only",
            web_search_override="live",
            web_search="live",
        )
        machine.sessions[parent.key] = parent

        fork = await machine._spawn_btw(
            parent, owner_client_id="client-1")

        handle = created[-1]
        assert handle.init["daemon_mode"] == machine.cfg.codex_daemon_mode
        assert "work_mode" not in handle.init
        assert "codex_home" not in handle.init
        assert fork.space == "code" and fork.work_id is None
        assert fork.btw_real_id == "forked-code"
        assert ("primary", "forked-code") in (
            machine._private_codex_btw_threads)
        assert ("primary", "forked-code") not in (
            machine._codex_thread_started_hints)
        assert handle.approval == handle.approval_policy == "on-request"
        assert handle.permission_profile == ":read-only"
        assert handle.web_search_override == handle.web_search == "live"
        assert handle.effort is None
        assert handle.applied_effort is None
        assert handle.display_effort == "balanced"

    asyncio.run(run())


def test_btw_post_connect_failure_disconnects_partial_handle(monkeypatch):
    created = []

    class FakeCodexHandle:
        def __init__(self, _cfg, **kwargs):
            self.init = kwargs
            self.thread_id = None
            self.model = "gpt-code"
            self.effort = None
            self.applied_effort = None
            self.display_effort = None
            self.display_effort_model = None
            self.display_effort_cwd = None
            self.display_effort_generation = None
            self._display_effort_retry_at = None
            self._cwd = kwargs["cwd"]
            self._generation = 1
            self._thread_settings_revision = 0
            self.approval = "never"
            self.approval_policy = "never"
            self.permission_profile = None
            self.web_search_override = None
            self.web_search = "cached"
            self.service_tier = None
            self.shared_daemon_affinity = False
            self.using_daemon_proxy = False
            self.disconnected = False
            created.append(self)

        async def connect(self, **_kwargs):
            self.thread_id = "partial-fork"
            self.thread_started_callback(self.thread_id)

        async def disconnect(self):
            self.disconnected = True

    async def run():
        monkeypatch.setattr(machine_module, "CodexHandle", FakeCodexHandle)
        machine, _ = _mk_machine()
        parent = _mk_ctx("parent-code", "parent-code")
        parent.engine = "codex"
        parent.sdk = SimpleNamespace(
            approval="never", approval_policy="never",
            permission_profile=None, web_search_override=None,
            web_search="cached",
        )
        machine.sessions[parent.key] = parent

        async def fail_effort(*_args, **_kwargs):
            raise RuntimeError("effort probe failed")

        machine._resolve_codex_session_effort = fail_effort
        with pytest.raises(
            machine_module._BtwSpawnFailure,
            match="临时侧边会话暂时无法打开",
        ):
            await machine._spawn_btw(parent, owner_client_id="client-1")

        assert created[-1].disconnected is True
        assert list(machine.sessions) == ["parent-code"]
        assert ("primary", "partial-fork") in (
            machine._private_codex_btw_threads)
        assert ("primary", "partial-fork") not in (
            machine._codex_thread_started_hints)

    asyncio.run(run())


def test_spawn_post_connect_failure_disconnects_partial_handle(
        monkeypatch, tmp_path,
):
    created = []

    class FakeCodexHandle:
        def __init__(self, _cfg, **kwargs):
            self.thread_id = None
            self.model = "gpt-code"
            self.effort = None
            self.applied_effort = None
            self.display_effort = None
            self.display_effort_model = None
            self.display_effort_cwd = None
            self.display_effort_generation = None
            self._display_effort_retry_at = None
            self._cwd = kwargs["cwd"]
            self._generation = 1
            self._thread_settings_revision = 0
            self.approval = "never"
            self.approval_policy = "never"
            self.permission_profile = None
            self.web_search_override = None
            self.web_search = "cached"
            self.collaboration_mode = "default"
            self.service_tier = None
            self.shared_daemon_affinity = False
            self.using_daemon_proxy = False
            self.disconnected = False
            created.append(self)

        async def connect(self, **_kwargs):
            self.thread_id = "partial-session"

        async def disconnect(self):
            self.disconnected = True

    async def run():
        monkeypatch.setattr(machine_module, "CodexHandle", FakeCodexHandle)
        machine, transport = _mk_machine()
        machine.cfg.cc_cwd = str(tmp_path)

        async def fail_effort(*_args, **_kwargs):
            raise RuntimeError("effort probe failed")

        machine._resolve_codex_session_effort = fail_effort
        ctx = await machine._spawn(
            resume_id=None,
            cwd=str(tmp_path),
            engine="codex",
            space="code",
        )

        assert ctx is None
        assert created[-1].disconnected is True
        assert machine.sessions == {}
        assert any(message.type == "error" for message in transport.sent)

    asyncio.run(run())


def test_provider_error_diagnostic_keeps_only_safe_classification():
    diagnostic = _provider_error_diagnostic({
        "willRetry": True,
        "error": {
            "message": "connection failed for SECRET_ENDPOINT",
            "additionalDetails": "token=SECRET_TOKEN",
            "codexErrorInfo": {
                "responseStreamDisconnected": {"httpStatusCode": 503},
            },
        },
    })

    assert diagnostic == {
        "will_retry": True,
        "category": "upstream_server",
        "http_status": 503,
    }
    assert "SECRET" not in repr(diagnostic)


def test_codex_json_rpc_error_preserves_typed_no_active_turn_signal():
    async def run():
        handle = CodexHandle(_Cfg())

        async def send(request):
            await handle._dispatch({
                "jsonrpc": "2.0",
                "id": request["id"],
                "error": {
                    "code": -32600,
                    "message": "invalid request",
                    "data": "no active turn to interrupt",
                },
            })

        handle._send = send
        with pytest.raises(
            codex_handle_module.CodexAppServerError,
        ) as caught:
            await handle._request("turn/interrupt", {})
        assert caught.value.code == -32600
        assert caught.value.no_active_turn is True

    asyncio.run(run())


def test_codex_delete_thread_uses_loaded_app_server_connection():
    async def run():
        handle = CodexHandle(_Cfg())
        handle.thread_id = "thread-1"
        requests = []

        async def request(method, params):
            requests.append((method, params))
            return {}

        handle._request = request

        deleted = await handle.delete_thread("thread-1")

        assert requests == [(
            "thread/delete",
            {"threadId": "thread-1"},
        )]
        assert deleted == ("thread-1",)
        assert handle.thread_id is None

    asyncio.run(run())


def test_codex_archive_thread_uses_loaded_owner_and_collects_descendants():
    async def run():
        handle = CodexHandle(_Cfg())
        handle.thread_id = "thread-1"
        requests = []

        async def request(method, params):
            requests.append((method, params))
            await handle._dispatch({
                "method": "thread/archived",
                "params": {"threadId": "child-1"},
            })
            await handle._dispatch({
                "method": "thread/archived",
                "params": {"threadId": "thread-1"},
            })
            return {}

        handle._request = request

        archived = await handle.archive_thread("thread-1")

        assert requests == [(
            "thread/archive",
            {"threadId": "thread-1"},
        )]
        assert archived == ("child-1", "thread-1")
        assert handle.thread_id is None
        assert handle._capture_thread_archived_notification({
            "method": "thread/archived",
            "params": {"threadId": "unrelated"},
        }) is False

    asyncio.run(run())


def test_codex_archive_thread_rejects_wrong_or_active_thread():
    async def run():
        handle = CodexHandle(_Cfg())
        handle.thread_id = "thread-1"

        async def forbidden_request(*_args):
            raise AssertionError("invalid archive must not reach app-server")

        handle._request = forbidden_request

        with pytest.raises(ValueError, match="does not match"):
            await handle.archive_thread("thread-2")

        handle.turn_active = True
        with pytest.raises(RuntimeError, match="turn is active"):
            await handle.archive_thread("thread-1")

    asyncio.run(run())


def test_codex_control_connection_unarchives_and_renames_without_resume():
    async def run():
        handle = CodexHandle(_Cfg())
        handle._control_only_connection = True
        handle._using_daemon_proxy = True
        handle.proc = SimpleNamespace(returncode=None)
        handle._dead = False
        requests = []

        async def request(method, params):
            requests.append((method, params))
            if method == "thread/unarchive":
                return {"thread": {"id": params["threadId"], "name": "old"}}
            return {}

        handle._request = request

        await handle.set_thread_name("thread-1", "new")
        restored = await handle.unarchive_thread("thread-1")

        assert restored == {"id": "thread-1", "name": "old"}
        assert requests == [
            (
                "thread/name/set",
                {"threadId": "thread-1", "name": "new"},
            ),
            (
                "thread/unarchive",
                {"threadId": "thread-1"},
            ),
        ]
        assert handle.thread_id is None

    asyncio.run(run())


def test_codex_read_thread_parent_uses_exact_loaded_thread_metadata():
    async def run():
        handle = CodexHandle(_Cfg())
        requests = []

        async def request(method, params):
            requests.append((method, params))
            thread_id = params["threadId"]
            return {"thread": {
                "id": thread_id,
                "forkedFromId": (
                    "thread-1" if thread_id == "thread-2" else None
                ),
            }}

        handle._request = request

        assert await handle.read_thread_parent("thread-2") == "thread-1"
        assert await handle.read_thread_parent("thread-1") is None
        assert requests == [
            (
                "thread/read",
                {"threadId": "thread-2", "includeTurns": False},
            ),
            (
                "thread/read",
                {"threadId": "thread-1", "includeTurns": False},
            ),
        ]

    asyncio.run(run())


def test_codex_delete_catalog_pages_active_and_archived_threads():
    async def run():
        handle = CodexHandle(_Cfg())
        requests = []

        async def request(method, params):
            requests.append((method, params))
            key = (params["archived"], params.get("cursor"))
            pages = {
                (False, None): {
                    "data": [{
                        "id": "thread-root",
                        "status": {"type": "idle"},
                    }],
                    "nextCursor": "active-next",
                },
                (False, "active-next"): {
                    "data": [{
                        "id": "thread-child",
                        "status": {"type": "active"},
                    }],
                    "nextCursor": None,
                },
                (True, None): {
                    "data": [{
                        "id": "thread-archived",
                        "status": {"type": "notLoaded"},
                    }],
                    "nextCursor": None,
                },
            }
            assert method == "thread/list"
            return pages[key]

        handle._request = request

        assert await handle.list_thread_delete_candidates() == (
            ("thread-root", False),
            ("thread-child", True),
            ("thread-archived", False),
        )
        assert [params for _method, params in requests] == [
            {
                "archived": False,
                "limit": 100,
                "sortKey": "updated_at",
                "sortDirection": "desc",
            },
            {
                "archived": False,
                "limit": 100,
                "sortKey": "updated_at",
                "sortDirection": "desc",
                "cursor": "active-next",
            },
            {
                "archived": True,
                "limit": 100,
                "sortKey": "updated_at",
                "sortDirection": "desc",
            },
        ]

    asyncio.run(run())


def test_codex_loaded_thread_catalog_is_bounded_and_paginated():
    async def run():
        handle = CodexHandle(_Cfg())
        requests = []

        async def request(method, params):
            requests.append((method, params))
            if params.get("cursor") == "next":
                return {"data": ["thread-2"], "nextCursor": None}
            return {"data": ["thread-1"], "nextCursor": "next"}

        handle._request = request

        assert await handle.list_loaded_thread_ids() == (
            "thread-1",
            "thread-2",
        )
        assert requests == [
            ("thread/loaded/list", {"limit": 100}),
            ("thread/loaded/list", {"limit": 100, "cursor": "next"}),
        ]

    asyncio.run(run())


def test_codex_unloaded_delete_requires_control_connection():
    async def run():
        handle = CodexHandle(_Cfg())

        async def forbidden_request(*_args):
            raise AssertionError("invalid delete must not reach app-server")

        handle._request = forbidden_request

        with pytest.raises(RuntimeError, match="live control connection"):
            await handle.delete_thread("thread-1")

    asyncio.run(run())


@pytest.mark.parametrize(
    ("work_mode", "connect_kwargs"),
    [
        (False, {"resume_id": "thread-1"}),
        (False, {"fork": True}),
        (True, {}),
    ],
)
def test_codex_control_connection_rejects_thread_binding(
    work_mode,
    connect_kwargs,
):
    async def run():
        handle = CodexHandle(_Cfg(), work_mode=work_mode)

        with pytest.raises(ValueError, match="cannot bind a thread"):
            await handle.connect(control_only=True, **connect_kwargs)

    asyncio.run(run())


def test_codex_delete_thread_rejects_wrong_or_active_thread():
    async def run():
        handle = CodexHandle(_Cfg())
        handle.thread_id = "thread-1"

        async def forbidden_request(*_args):
            raise AssertionError("invalid delete must not reach app-server")

        handle._request = forbidden_request

        with pytest.raises(ValueError, match="does not match"):
            await handle.delete_thread("thread-2")

        handle.turn_active = True
        with pytest.raises(RuntimeError, match="turn is active"):
            await handle.delete_thread("thread-1")

    asyncio.run(run())


def test_codex_control_only_connect_skips_thread_binding(monkeypatch):
    class Manager:
        mode = "auto"
        strict_shared_affinity = True

        async def proxy_args(self, _bin, _env):
            return ["/usr/bin/codex", "app-server", "proxy"]

        def invalidate(self):
            pass

    async def run():
        monkeypatch.setattr(
            codex_handle_module,
            "_resolve_codex_bin",
            lambda: "/usr/bin/codex",
        )
        monkeypatch.setattr(
            codex_handle_module,
            "_newer_private_core_for_oversized_resume",
            lambda _bin, _sid: None,
        )
        monkeypatch.setattr(
            codex_handle_module,
            "_oversized_desktop_openai_resume_requires_http",
            lambda _sid: False,
        )
        handle = CodexHandle(
            _Cfg(),
            daemon_mode="auto",
            daemon_manager=Manager(),
        )
        requests = []
        server_requests = []

        async def handle_server_request(message):
            server_requests.append(message)

        handle._handle_server_request = handle_server_request

        async def open_process(_argv, _bin, *, daemon_proxy):
            assert daemon_proxy is True
            handle.proc = SimpleNamespace(returncode=None)
            handle._using_daemon_proxy = True
            handle._dead = False

        async def request(method, params=None):
            requests.append((method, params))
            if method == "initialize":
                await handle._dispatch({
                    "method": "thread/started",
                    "params": {"thread": {
                        "id": "initializing-sibling-thread",
                        "source": "cli",
                    }},
                })
                await handle._dispatch({
                    "id": "initializing-approval",
                    "method": "item/commandExecution/requestApproval",
                    "params": {"threadId": "initializing-sibling-thread"},
                })
                return {"userAgent": "codex_cli_rs/0.147.0 (test)"}
            assert method == "thread/delete"
            return {}

        handle._open_process = open_process
        handle._request = request
        handle._notify = lambda *_args, **_kwargs: asyncio.sleep(0)

        await handle.connect(cwd="/tmp", control_only=True)

        assert requests == [(
            "initialize",
            codex_handle_module._initialize_params(),
        )]
        await handle._dispatch({
            "method": "thread/started",
            "params": {"thread": {
                "id": "sibling-thread",
                "source": "cli",
            }},
        })
        await handle._dispatch({
            "id": "approval",
            "method": "item/commandExecution/requestApproval",
            "params": {"threadId": "sibling-thread"},
        })
        await asyncio.sleep(0)
        assert handle.thread_id is None
        assert server_requests == []
        assert handle._pending_server_request_ids == set()
        assert handle.using_daemon_proxy is True
        assert await handle.delete_thread("thread-1") == ("thread-1",)
        assert requests[-1] == (
            "thread/delete",
            {"threadId": "thread-1"},
        )
        handle.proc = None

    asyncio.run(run())


def test_codex_delete_thread_collects_descendant_notifications():
    async def run():
        handle = CodexHandle(_Cfg())
        handle.thread_id = "thread-1"

        async def request(method, params):
            assert method == "thread/delete"
            assert params == {"threadId": "thread-1"}
            await handle._dispatch({
                "method": "thread/deleted",
                "params": {"threadId": "child-1"},
            })
            await handle._dispatch({
                "method": "thread/deleted",
                "params": {"threadId": "thread-1"},
            })
            return {}

        handle._request = request

        deleted = await handle.delete_thread("thread-1")

        assert deleted == ("child-1", "thread-1")
        assert handle._capture_thread_deleted_notification({
            "method": "thread/deleted",
            "params": {"threadId": "unrelated"},
        }) is False

    asyncio.run(run())


def test_codex_delete_thread_marks_notification_overflow(monkeypatch):
    async def run():
        monkeypatch.setattr(
            codex_handle_module,
            "_THREAD_DELETE_NOTIFY_MAX",
            2,
        )
        handle = CodexHandle(_Cfg())
        handle.thread_id = "thread-1"

        async def request(_method, _params):
            for thread_id in ("child-1", "child-2", "child-3", "thread-1"):
                await handle._dispatch({
                    "method": "thread/deleted",
                    "params": {"threadId": thread_id},
                })
            return {}

        handle._request = request

        deleted = await handle.delete_thread("thread-1")

        assert deleted == ("child-1", "child-2", "thread-1")
        assert handle.thread_delete_notifications_overflowed is True

    asyncio.run(run())


def test_codex_delete_thread_collects_notifications_after_root(
    monkeypatch,
):
    async def run():
        monkeypatch.setattr(
            codex_handle_module,
            "_THREAD_DELETE_NOTIFY_TIMEOUT",
            0.05,
        )
        handle = CodexHandle(_Cfg())
        handle.thread_id = "thread-1"
        reader_release = asyncio.Event()
        handle._reader = asyncio.create_task(reader_release.wait())
        notification_task = None

        async def notify_after_response():
            await asyncio.sleep(0)
            await handle._dispatch({
                "method": "thread/deleted",
                "params": {"threadId": "thread-1"},
            })
            await asyncio.sleep(0.01)
            await handle._dispatch({
                "method": "thread/deleted",
                "params": {"threadId": "child-1"},
            })

        async def request(method, params):
            nonlocal notification_task
            assert method == "thread/delete"
            assert params == {"threadId": "thread-1"}
            notification_task = asyncio.create_task(
                notify_after_response()
            )
            return {}

        handle._request = request
        try:
            deleted = await handle.delete_thread("thread-1")
            assert notification_task is not None
            await notification_task
        finally:
            reader_release.set()
            await handle._reader

        assert deleted == ("thread-1", "child-1")

    asyncio.run(run())


def test_codex_initialize_declares_experimental_api_for_collaboration_mode():
    assert codex_handle_module._initialize_params() == {
        "clientInfo": {"name": "cc-remote", "version": __version__},
        "capabilities": {"experimentalApi": True},
    }


@pytest.mark.parametrize("version, expected", [
    ("0.144.5", False),
    ("0.144.6", True),
    ("0.145.0-alpha.1", True),
    (None, False),
    ("invalid", False),
])
def test_codex_lightweight_resume_version_gate(version, expected):
    assert codex_handle_module._supports_lightweight_resume(version) is expected


_WORK_SKILLS_RESPONSE = {
    "data": [{
        "cwd": "/tmp",
        "skills": [
            {"path": "/home/test/.codex/skills/private/SKILL.md", "enabled": True},
            {"path": "/system/skills/official/SKILL.md", "enabled": True},
            {"path": "/disabled/SKILL.md", "enabled": False},
        ],
    }],
}
_WORK_CONFIG_RESPONSE = {
    "config": {
        "model": "gpt-configured",
        "model_provider": "openai",
        "mcp_servers": {
            "private": {"command": "private-mcp"},
            "already-off": {"command": "unused", "enabled": False},
        },
    },
}


def _expected_work_config():
    return codex_handle_module._work_thread_config(
        _WORK_SKILLS_RESPONSE, _WORK_CONFIG_RESPONSE)


def test_codex_work_thread_config_disables_context_without_model_or_auth_override():
    config = _expected_work_config()

    assert config["features"] == {
        name: False for name in codex_handle_module._WORK_DISABLED_FEATURES
    }
    assert config["features"]["multi_agent"] is False
    assert config["features"]["multi_agent_v2"] is False
    assert config["agents"] == {"enabled": False}
    assert config["skills"]["config"] == [
        {"path": "/home/test/.codex/skills/private/SKILL.md", "enabled": False},
        {"path": "/system/skills/official/SKILL.md", "enabled": False},
    ]
    assert config["mcp_servers"] == {
        "private": {"enabled": False},
        "already-off": {"enabled": False},
    }
    assert config["project_doc_max_bytes"] == 0
    assert config["web_search"] == "cached"
    assert "goals" not in config["features"]
    assert not ({"model", "model_provider", "auth"} & config.keys())


@pytest.mark.parametrize("bad", [None, {}, {"data": None}, {"data": [{}]}])
def test_codex_work_thread_config_fails_closed_on_invalid_skill_inventory(bad):
    with pytest.raises(RuntimeError, match="skills/list"):
        codex_handle_module._work_thread_config(bad, _WORK_CONFIG_RESPONSE)


def test_codex_sessions_toml_loader_falls_back_on_python_310(monkeypatch):
    fallback = object()
    imports: list[str] = []

    def fake_import(name: str):
        imports.append(name)
        if name == "tomllib":
            raise ModuleNotFoundError("No module named 'tomllib'", name=name)
        assert name == "tomli"
        return fallback

    monkeypatch.setattr(codex_sessions_module, "import_module", fake_import)

    assert codex_sessions_module._load_tomllib() is fallback
    assert imports == ["tomllib", "tomli"]


def test_codex_session_list_cold_reads_are_singleflight(monkeypatch):
    async def run():
        machine, transport = _mk_machine()
        calls = {True: 0, False: 0}

        async def fake_list(_limit):
            calls[codex_sessions_module.catalog_index_only()] += 1
            await asyncio.sleep(0.01)
            return [{
                "session_id": "catalog-session", "summary": "catalog",
                "cwd": "/tmp", "status": "idle",
            }]

        monkeypatch.setattr(machine_module, "list_codex_sessions", fake_list)
        await asyncio.gather(*[
            machine._handle_list_sessions(SimpleNamespace(
                engine="codex", space="code", client_id=client))
            for client in ("client-a", "client-b")
        ])

        await machine._codex_catalog_reconcile_task
        assert calls == {True: 1, False: 1}
        lists = [event for event in transport.sent if event.type == "session_list"]
        assert len(lists) == 2
        assert {event.to for event in lists} == {"client-a", "client-b"}

    asyncio.run(run())


def test_stale_codex_session_list_paints_before_refresh_finishes(monkeypatch):
    async def run():
        machine, transport = _mk_machine()
        machine._codex_session_list_cache = (time.monotonic() - 60, [{
            "session_id": "stale-session", "summary": "stale",
            "cwd": "/tmp", "status": "idle",
        }])
        release = asyncio.Event()

        async def fake_list(_limit):
            await release.wait()
            return [{
                "session_id": "fresh-session", "summary": "fresh",
                "cwd": "/tmp", "status": "idle",
            }]

        monkeypatch.setattr(machine_module, "list_codex_sessions", fake_list)
        task = asyncio.create_task(machine._handle_list_sessions(
            SimpleNamespace(engine="codex", space="code", client_id="client")))
        for _ in range(100):
            if any(event.type == "session_list" for event in transport.sent):
                break
            await asyncio.sleep(0.001)
        assert [event.sessions[0].session_id for event in transport.sent
                if event.type == "session_list"] == ["stale-session"]
        release.set()
        await task
        assert [event.sessions[0].session_id for event in transport.sent
                if event.type == "session_list"] == [
                    "stale-session", "fresh-session"]

    asyncio.run(run())


@pytest.mark.parametrize("model", ["gpt-5.6-terra", "gpt-5.6-luna"])
def test_codex_model_id_is_exact_through_wrapper_and_turn_start(model, tmp_path):
    async def run():
        machine, transport = _mk_machine()
        ctx = _mk_ctx("codex-model", "codex-model")
        handle = CodexHandle(_Cfg(), codex_home=str(tmp_path))
        handle.proc = SimpleNamespace(returncode=None)
        handle.thread_id = "codex-model"
        ctx.sdk = handle
        ctx.engine = "codex"
        machine.sessions[ctx.key] = ctx
        requests = []

        async def request(method, params=None):
            requests.append((method, params))
            return {"turn": {"id": "turn-model"}}

        handle._request = request
        await machine._handle_set_model(SimpleNamespace(
            sid=ctx.key, model=model))

        assert handle.model == model
        assert ctx.announced_model == model
        model_event = next(event for event in transport.sent
                           if isinstance(event, Model))
        assert model_event.model == model
        assert requests == [("thread/settings/update", {
            "threadId": "codex-model", "model": model,
        })]
        requests.clear()
        await handle.query("which model")
        assert requests[-1][0] == "turn/start"
        assert requests[-1][1]["model"] == model
        assert handle.owned_turn_ids == {"turn-model"}
        assert handle.turn_active is True and handle.turn_start_pending is False
        await handle._dispatch({
            "method": "turn/completed",
            "params": {"turn": {"id": "turn-model", "status": "completed"}},
        })
        assert handle.turn_active is False

    asyncio.run(run())


def test_codex_collaboration_mode_is_dynamic_and_separate_from_approval():
    async def run():
        handle = CodexHandle(_Cfg())
        handle.proc = SimpleNamespace(returncode=None)
        handle.thread_id = "codex-plan"
        handle.model = "gpt-plan"
        handle.effort = "xhigh"
        handle.approval = "on-request"
        requests = []

        async def request(method, params=None):
            requests.append((method, params))
            return {"turn": {"id": f"turn-{len(requests)}"}}

        handle._request = request
        await handle.set_collaboration_mode("plan")
        await handle.query("make a plan")
        plan = requests[-1][1]
        assert plan["approvalPolicy"] == "on-request"
        assert plan["collaborationMode"] == {
            "mode": "plan",
            "settings": {
                "model": "gpt-plan",
                "reasoning_effort": "xhigh",
                "developer_instructions": None,
            },
        }

        await handle._dispatch({
            "method": "turn/completed",
            "params": {"turn": {"id": "turn-1", "status": "completed"}},
        })
        handle.model = "gpt-next"
        handle.effort = "high"
        await handle.set_collaboration_mode("default")
        await handle.query("implement")
        normal = requests[-1][1]
        assert normal["approvalPolicy"] == "on-request"
        assert normal["collaborationMode"] == {
            "mode": "default",
            "settings": {
                "model": "gpt-next",
                "reasoning_effort": "high",
                "developer_instructions": None,
            },
        }

    asyncio.run(run())


def test_codex_app_server_uses_and_cleans_its_own_process_group(monkeypatch):
    if codex_handle_module.os.name != "posix":
        pytest.skip("POSIX process groups only")

    async def run():
        spawn_kwargs = {}

        async def fail_after_capture(*_args, **kwargs):
            spawn_kwargs.update(kwargs)
            raise RuntimeError("capture spawn options")

        monkeypatch.setattr(
            codex_handle_module, "_resolve_codex_bin", lambda: "/usr/bin/codex")
        monkeypatch.setattr(
            codex_handle_module.asyncio, "create_subprocess_exec", fail_after_capture)
        with pytest.raises(RuntimeError, match="capture spawn options"):
            await CodexHandle(_Cfg()).connect()
        assert spawn_kwargs["start_new_session"] is True

        class FakeProcess:
            pid = 424242
            returncode = None

            async def wait(self):
                self.returncode = 0
                return 0

            def terminate(self):
                raise AssertionError("POSIX cleanup must signal the process group")

            def kill(self):
                raise AssertionError("POSIX cleanup must signal the process group")

        signals = []
        monkeypatch.setattr(
            codex_handle_module.os, "killpg",
            lambda pgid, sig: signals.append((pgid, sig)),
        )
        handle = CodexHandle(_Cfg())
        handle.proc = FakeProcess()
        handle._process_group = handle.proc.pid
        await handle.disconnect()

        assert signals == [
            (424242, codex_handle_module.signal.SIGTERM),
            (424242, codex_handle_module.signal.SIGKILL),
        ]

    asyncio.run(run())


def test_codex_turn_completion_before_start_waiter_does_not_resurrect_active():
    async def run():
        handle = CodexHandle(_Cfg())
        handle.proc = SimpleNamespace(returncode=None)
        handle.thread_id = "codex-fast-turn"

        async def request(method, _params=None):
            assert method == "turn/start"
            await handle._dispatch({
                "method": "turn/completed",
                "params": {"turn": {"id": "fast", "status": "completed"}},
            })
            return {"turn": {"id": "fast"}}

        handle._request = request
        await handle.query("fast")
        assert handle.turn_start_pending is False
        assert handle.turn_active is False
        assert handle.owned_turn_ids == {"fast"}

    asyncio.run(run())


def test_codex_review_owns_outer_lifecycle_and_nested_execution_turn():
    async def run():
        handle = CodexHandle(_Cfg())
        handle.proc = SimpleNamespace(returncode=None)
        handle.thread_id = "review-thread"

        async def request(method, params=None):
            assert method == "review/start"
            assert params == {
                "threadId": "review-thread",
                "target": {"type": "uncommittedChanges"},
                "delivery": "inline",
            }
            # The outer Review item can precede the RPC response. It owns the
            # visible lifecycle, while the nested reviewer is still our actual
            # execution/rollout turn and must not be classified as a terminal.
            await handle._dispatch({
                "method": "item/started",
                "params": {
                    "threadId": "review-thread", "turnId": "review-outer",
                    "item": {"id": "entered", "type": "enteredReviewMode"},
                },
            })
            await handle._dispatch({
                "method": "turn/started",
                "params": {
                    "threadId": "review-thread",
                    "turn": {"id": "review-inner"},
                },
            })
            await handle._dispatch({
                "method": "turn/completed",
                "params": {
                    "threadId": "review-thread",
                    "turn": {"id": "review-outer", "status": "completed"},
                },
            })
            return {
                "reviewThreadId": "review-thread",
                "turn": {"id": "review-outer"},
            }

        handle._request = request
        result = await handle.start_review({"type": "uncommittedChanges"})
        frames = [frame async for frame in handle.receive_response()]

        assert result == {
            "thread_id": "review-thread", "turn_id": "review-outer"}
        assert [frame["method"] for frame in frames] == [
            "item/started", "turn/started", "turn/completed"]
        assert handle.owned_turn_ids == {"review-outer", "review-inner"}
        assert handle.turn_active is False
        assert handle.turn_start_pending is False
        assert handle.turn_attribution_pending is False
        assert handle._review_active is False

    asyncio.run(run())


def test_codex_review_interrupt_retries_nested_turn_after_response_race():
    async def run():
        handle = CodexHandle(_Cfg())
        handle.proc = SimpleNamespace(returncode=None)
        handle.thread_id = "review-race"
        interrupt_targets = []

        async def request(method, params=None):
            if method == "review/start":
                return {
                    "reviewThreadId": "review-race",
                    "turn": {"id": "review-outer"},
                }
            assert method == "turn/interrupt"
            interrupt_targets.append(params["turnId"])
            if params["turnId"] == "review-outer":
                # Official app-server ordering can answer review/start before it
                # emits the nested turn/started frame. The first strict interrupt
                # is rejected, then the newly attributed executor must be retried.
                await handle._dispatch({
                    "method": "turn/started",
                    "params": {
                        "threadId": "review-race",
                        "turn": {"id": "review-inner"},
                    },
                })
                raise RuntimeError("active turn id is review-inner")
            return {}

        handle._request = request
        await handle.start_review({"type": "uncommittedChanges"})
        assert handle.turn_attribution_pending is True
        await handle.interrupt()

        assert interrupt_targets == ["review-outer", "review-inner"]
        assert handle.owned_turn_ids == {"review-outer", "review-inner"}
        assert handle.turn_attribution_pending is False
        await handle._dispatch({
            "method": "turn/completed",
            "params": {
                "threadId": "review-race",
                "turn": {"id": "review-outer", "status": "interrupted"},
            },
        })
        assert handle._review_active is False

    asyncio.run(run())


def test_codex_review_pre_response_burst_never_blocks_rpc_reader():
    class BurstCfg(_Cfg):
        turn_reader_queue_cap = 1
        ws_max_size_bytes = 1024 * 1024

    async def run():
        handle = CodexHandle(BurstCfg())
        handle.proc = SimpleNamespace(returncode=None)
        handle.thread_id = "review-burst"

        async def request(method, _params=None):
            assert method == "review/start"
            # More events than the configured managed bridge can retain arrive
            # before the response. The sole stdout reader must never await a
            # consumer which cannot start until this RPC returns.
            assert handle._turn_q is not None
            for index in range(handle._turn_q.max_items + 1):
                await handle._dispatch({
                    "method": "item/started",
                    "params": {
                        "threadId": "review-burst", "turnId": "review-outer",
                        "item": {
                            "id": f"early-{index}",
                            "type": "enteredReviewMode",
                        },
                    },
                })
            return {
                "reviewThreadId": "review-burst",
                "turn": {"id": "review-outer"},
            }

        handle._request = request
        result = await asyncio.wait_for(
            handle.start_review({"type": "uncommittedChanges"}),
            timeout=0.2,
        )
        assert result["turn_id"] == "review-outer"
        await handle._dispatch({
            "method": "turn/completed",
            "params": {
                "threadId": "review-burst",
                "turn": {"id": "review-outer", "status": "completed"},
            },
        })
        queue_cap = handle._turn_q.max_items
        # EOF/disconnect racing the consumer must not replace the already
        # retained authoritative terminal with a bare sentinel.
        handle._force_turn_sentinel(handle._turn_q)
        frames = [frame async for frame in handle.receive_response()]
        assert len(frames) == 4
        assert isinstance(frames[0], CodexManagedOverflow)
        assert [
            frame["params"]["item"]["id"] for frame in frames[1:-1]
        ] == [
            f"early-{queue_cap - 1}",
            f"early-{queue_cap}",
        ]
        assert frames[-1]["method"] == "turn/completed"

    asyncio.run(run())


def test_codex_managed_bridge_recovers_after_consumed_gap_at_item_boundary():
    async def run():
        handle = CodexHandle(_Cfg())
        handle.thread_id = "managed-gap"
        handle.turn_id = "managed-gap-turn"
        handle.turn_active = True
        handle._open_managed_stream()
        queue = handle._turn_q

        # One pathological frame creates a loss epoch without blocking the sole
        # app-server reader.  Machine consumes this marker and keeps its sticky
        # overflow flag solely for the terminal history repair.
        await asyncio.wait_for(handle._dispatch({
            "method": "item/agentMessage/delta",
            "params": {
                "threadId": "managed-gap",
                "turnId": "managed-gap-turn",
                "itemId": "lost-answer",
                "delta": "lost",
            },
        }, raw_size=queue.max_bytes + 1), timeout=0.1)
        marker = await asyncio.wait_for(queue.get(), timeout=0.1)
        assert isinstance(marker, CodexManagedOverflow)

        # A delta whose start was lost must not be resurrected after the gap.
        # Its later complete snapshot is authoritative and independently safe.
        await handle._dispatch({
            "method": "item/agentMessage/delta",
            "params": {
                "threadId": "managed-gap",
                "turnId": "managed-gap-turn",
                "itemId": "lost-answer",
                "delta": "orphan",
            },
        })
        recovered = {
            "method": "item/completed",
            "params": {
                "threadId": "managed-gap",
                "turnId": "managed-gap-turn",
                "item": {
                    "id": "lost-answer",
                    "type": "agentMessage",
                    "text": "orphan result",
                },
            },
        }
        await handle._dispatch(recovered)
        fresh = [
            {
                "method": "item/started",
                "params": {
                    "threadId": "managed-gap",
                    "turnId": "managed-gap-turn",
                    "item": {
                        "id": "fresh-answer",
                        "type": "agentMessage",
                    },
                },
            },
            {
                "method": "item/agentMessage/delta",
                "params": {
                    "threadId": "managed-gap",
                    "turnId": "managed-gap-turn",
                    "itemId": "fresh-answer",
                    "delta": "still live",
                },
            },
            {
                "method": "item/completed",
                "params": {
                    "threadId": "managed-gap",
                    "turnId": "managed-gap-turn",
                    "item": {
                        "id": "fresh-answer",
                        "type": "agentMessage",
                        "text": "still live",
                    },
                },
            },
        ]
        for message in fresh:
            await handle._dispatch(message)
        await handle._dispatch({
            "method": "turn/completed",
            "params": {
                "threadId": "managed-gap",
                "turn": {
                    "id": "managed-gap-turn",
                    "status": "completed",
                },
            },
        })

        frames = [frame async for frame in handle.receive_response()]
        assert frames[:-1] == [recovered, *fresh]
        assert frames[-1]["method"] == "turn/completed"
        assert all(
            (frame.get("params") or {}).get("delta") != "orphan"
            for frame in frames
            if isinstance(frame, dict)
        )

    asyncio.run(run())


def test_codex_managed_bridge_keeps_complete_snapshots_across_gap():
    async def run():
        handle = CodexHandle(_Cfg())
        handle.thread_id = "managed-completions"
        handle.turn_id = "managed-completions-turn"
        handle.turn_active = True
        handle._open_managed_stream()
        queue = handle._turn_q

        # The consumer already rendered this start before a later frame opened
        # the loss epoch. Its authoritative completion must still close the item.
        before_gap_start = {
            "method": "item/started",
            "params": {
                "threadId": "managed-completions",
                "turnId": "managed-completions-turn",
                "item": {
                    "id": "started-before-gap",
                    "type": "commandExecution",
                    "command": "true",
                    "status": "inProgress",
                },
            },
        }
        await handle._dispatch(before_gap_start)
        assert await queue.get() == before_gap_start

        await handle._dispatch({
            "method": "item/agentMessage/delta",
            "params": {
                "threadId": "managed-completions",
                "turnId": "managed-completions-turn",
                "itemId": "lost-delta",
                "delta": "must stay dropped",
            },
        }, raw_size=queue.max_bytes + 1)
        assert isinstance(await queue.get(), CodexManagedOverflow)

        malformed = [
            {
                "method": "item/completed",
                "params": {
                    "threadId": "managed-completions",
                    "turnId": "managed-completions-turn",
                    "item": {"id": "missing-type"},
                },
            },
            {
                "method": "item/completed",
                "params": {
                    "threadId": "managed-completions",
                    "turnId": "managed-completions-turn",
                    "item": {"type": "agentMessage", "text": "missing id"},
                },
            },
            {
                "method": "hook/completed",
                "params": {
                    "threadId": "managed-completions",
                    "turnId": "managed-completions-turn",
                    "run": {"eventName": "postToolUse"},
                },
            },
            {
                "method": "item/autoApprovalReview/completed",
                "params": {
                    "threadId": "managed-completions",
                    "turnId": "managed-completions-turn",
                    "reviewId": "missing-review-snapshot",
                },
            },
            {
                "method": "item/completed",
                "params": {
                    "threadId": "managed-completions",
                    "turnId": "managed-completions-turn",
                    "item": {
                        "id": "x" * 4097,
                        "type": "agentMessage",
                        "text": "oversized id",
                    },
                },
            },
        ]
        for message in malformed:
            await handle._dispatch(message)

        snapshots = [
            {
                "method": "item/completed",
                "params": {
                    "threadId": "managed-completions",
                    "turnId": "managed-completions-turn",
                    "item": {
                        "id": "started-before-gap",
                        "type": "commandExecution",
                        "command": "true",
                        "status": "completed",
                        "aggregatedOutput": "",
                        "exitCode": 0,
                    },
                },
            },
            {
                "method": "item/completed",
                "params": {
                    "threadId": "managed-completions",
                    "turnId": "managed-completions-turn",
                    "item": {
                        "id": "completion-only-answer",
                        "type": "agentMessage",
                        "text": "authoritative answer",
                    },
                },
            },
            {
                "method": "item/completed",
                "params": {
                    "threadId": "managed-completions",
                    "turnId": "managed-completions-turn",
                    "item": {
                        "id": "completion-only-image",
                        "type": "imageGeneration",
                        "status": "completed",
                        "savedPath": "/tmp/generated.png",
                    },
                },
            },
            {
                "method": "hook/completed",
                "params": {
                    "threadId": "managed-completions",
                    "turnId": "managed-completions-turn",
                    "run": {
                        "id": "completion-only-hook",
                        "eventName": "postToolUse",
                        "status": "completed",
                    },
                },
            },
            {
                "method": "item/autoApprovalReview/completed",
                "params": {
                    "threadId": "managed-completions",
                    "turnId": "managed-completions-turn",
                    "reviewId": "completion-only-review",
                    "review": {"status": "approved"},
                },
            },
        ]
        # Fill the post-gap live reservation so the first completion itself is
        # the frame that opens a second gap. The bridge must retry and retain
        # that current self-contained snapshot after installing the marker.
        for index in range(queue.max_items - 1):
            await handle._dispatch({
                "method": "item/started",
                "params": {
                    "threadId": "managed-completions",
                    "turnId": "managed-completions-turn",
                    "item": {
                        "id": f"filler-{index}",
                        "type": "reasoning",
                    },
                },
            })
        assert queue.qsize() == queue.max_items - 1
        await handle._dispatch(snapshots[0])
        assert isinstance(await queue.get(), CodexManagedOverflow)

        for message in snapshots[1:]:
            await handle._dispatch(message)
        terminal = {
            "method": "turn/completed",
            "params": {
                "threadId": "managed-completions",
                "turn": {
                    "id": "managed-completions-turn",
                    "status": "completed",
                },
            },
        }
        await handle._dispatch(terminal)

        frames = [frame async for frame in handle.receive_response()]
        assert frames == [*snapshots, terminal]

    asyncio.run(run())


def test_codex_overflow_does_not_block_approval_or_interaction_requests():
    async def run():
        approvals = []
        interactions = []
        sent = []

        async def approve(method, params):
            approvals.append((method, params))
            return "accept"

        async def interact(method, params):
            interactions.append((method, params))
            return {"answers": {"choice": {"answers": ["yes"]}}}

        handle = CodexHandle(
            _Cfg(),
            approval_callback=approve,
            interaction_callback=interact,
        )
        handle.approval = "on-request"
        handle.thread_id = "overflow-requests"
        handle.turn_id = "overflow-requests-turn"
        handle.turn_active = True
        handle._open_managed_stream()
        queue = handle._turn_q

        async def send(message):
            sent.append(message)

        handle._send = send
        await handle._dispatch({
            "method": "item/agentMessage/delta",
            "params": {
                "threadId": "overflow-requests",
                "turnId": "overflow-requests-turn",
                "itemId": "lost",
                "delta": "lost",
            },
        }, raw_size=queue.max_bytes + 1)
        assert isinstance(await queue.get(), CodexManagedOverflow)

        await handle._dispatch({
            "jsonrpc": "2.0",
            "id": 41,
            "method": "item/commandExecution/requestApproval",
            "params": {
                "threadId": "overflow-requests",
                "turnId": "overflow-requests-turn",
                "itemId": "command",
                "command": "true",
            },
        })
        await handle._dispatch({
            "jsonrpc": "2.0",
            "id": 42,
            "method": "item/tool/requestUserInput",
            "params": {
                "threadId": "overflow-requests",
                "turnId": "overflow-requests-turn",
                "itemId": "question",
                "questions": [],
            },
        })
        await asyncio.gather(*list(handle._server_request_tasks))

        assert [message["id"] for message in sent] == [41, 42]
        assert sent[0]["result"] == {"decision": "accept"}
        assert sent[1]["result"] == {
            "answers": {"choice": {"answers": ["yes"]}},
        }
        assert len(approvals) == len(interactions) == 1
        assert queue.qsize() == 0
        assert queue.byte_size == 0

    asyncio.run(run())


def test_codex_managed_bridge_repeated_overflow_is_bounded_and_terminal_unique():
    async def run():
        handle = CodexHandle(_Cfg())
        handle.thread_id = "managed-repeat"
        handle.turn_id = "managed-repeat-turn"
        handle.turn_active = True
        handle._open_managed_stream()
        queue = handle._turn_q

        markers = []
        for epoch in range(8):
            # Each consumed gap opens a new loss epoch. Fill the complete live
            # reservation again so this is eight real overflows, not one sticky
            # flag suppressing seven later bursts.
            for index in range(queue.max_items):
                await asyncio.wait_for(handle._dispatch({
                    "method": "item/started",
                    "params": {
                        "threadId": "managed-repeat",
                        "turnId": "managed-repeat-turn",
                        "item": {
                            "id": f"epoch-{epoch}-item-{index}",
                            "type": "reasoning",
                        },
                    },
                }), timeout=0.1)
                assert queue.qsize() <= queue.max_items
                assert queue.byte_size <= queue.max_bytes
            if epoch == 0:
                # Overflow again before the first marker is consumed. The stale
                # post-gap tail is replaced. Exactly one marker remains before
                # the two newest complete starts retained around that gap.
                for index in range(queue.max_items - 1):
                    await asyncio.wait_for(handle._dispatch({
                        "method": "item/started",
                        "params": {
                            "threadId": "managed-repeat",
                            "turnId": "managed-repeat-turn",
                            "item": {
                                "id": f"merged-gap-item-{index}",
                                "type": "reasoning",
                            },
                        },
                    }), timeout=0.1)
                    assert queue.qsize() <= queue.max_items
                    assert queue.byte_size <= queue.max_bytes
                assert queue.qsize() == 3
            marker = await asyncio.wait_for(queue.get(), timeout=0.1)
            assert isinstance(marker, CodexManagedOverflow)
            markers.append(marker)

        terminal = {
            "method": "turn/completed",
            "params": {
                "threadId": "managed-repeat",
                "turn": {
                    "id": "managed-repeat-turn",
                    "status": "completed",
                },
            },
        }
        # The bridge itself owns terminal de-duplication. This also covers an
        # EOF/dispatch race before receive_response() has detached the queue.
        assert handle._queue_managed_notification(
            terminal, raw_size=queue.max_bytes + 1)
        assert handle._queue_managed_notification(
            terminal, raw_size=queue.max_bytes + 1)
        assert len(markers) == 8
        assert queue.qsize() <= queue.max_items
        assert queue.byte_size <= queue.max_bytes
        assert queue.has_turn_completed()

        frames = [frame async for frame in handle.receive_response()]
        assert sum(
            isinstance(frame, dict)
            and frame.get("method") == "turn/completed"
            for frame in frames
        ) == 1

    asyncio.run(run())


def test_codex_managed_bridge_absorbs_normal_burst_before_consumer_runs():
    class BurstCfg(_Cfg):
        turn_reader_queue_cap = 4
        ws_max_size_bytes = 1024 * 1024

    async def run():
        handle = CodexHandle(BurstCfg())
        handle.thread_id = "normal-burst"
        handle.turn_id = "normal-burst-turn"
        handle.turn_active = True
        handle._open_managed_stream()

        # A tool/reasoning burst can outrun the relay-facing consumer for a few
        # event-loop turns. Four frames is a backpressure setting for Machine's
        # reader, not a safe app-server notification window.
        for index in range(32):
            await handle._dispatch({
                "method": "item/started",
                "params": {
                    "threadId": "normal-burst",
                    "turnId": "normal-burst-turn",
                    "item": {
                        "id": f"burst-{index}",
                        "type": "reasoning",
                    },
                },
            })
        await handle._dispatch({
            "method": "turn/completed",
            "params": {
                "threadId": "normal-burst",
                "turn": {
                    "id": "normal-burst-turn",
                    "status": "completed",
                },
            },
        })

        frames = [frame async for frame in handle.receive_response()]
        assert len(frames) == 33
        assert not any(
            isinstance(frame, CodexManagedOverflow) for frame in frames)
        assert frames[-1]["method"] == "turn/completed"

    asyncio.run(run())


def test_codex_buffered_stdout_yields_to_managed_consumer_without_false_overflow():
    class FairCfg(_Cfg):
        turn_reader_queue_cap = 4
        ws_max_size_bytes = 1024 * 1024

    class BufferedStdout:
        def __init__(self, messages):
            self.lines = [
                (json.dumps(message) + "\n").encode() for message in messages
            ]

        async def readline(self):
            return self.lines.pop(0) if self.lines else b""

    async def run():
        handle = CodexHandle(FairCfg())
        handle.thread_id = "fair-thread"
        handle.turn_id = "fair-turn"
        handle.turn_active = True
        handle._open_managed_stream()
        messages = [
            {
                "method": "item/started",
                "params": {
                    "threadId": "fair-thread", "turnId": "fair-turn",
                    "item": {"id": f"item-{index}", "type": "reasoning"},
                },
            }
            for index in range(5)
        ]
        messages.append({
            "method": "turn/completed",
            "params": {
                "threadId": "fair-thread",
                "turn": {"id": "fair-turn", "status": "completed"},
            },
        })
        proc = SimpleNamespace(stdout=BufferedStdout(messages))
        consumer = asyncio.create_task(
            _collect_async(handle.receive_response()))
        await handle._read_loop(proc, handle._generation)
        frames = await consumer

        assert len(frames) == len(messages)
        assert not any(isinstance(frame, CodexManagedOverflow)
                       for frame in frames)
        assert frames[-1]["method"] == "turn/completed"

    async def _collect_async(stream):
        return [item async for item in stream]

    asyncio.run(run())


def test_codex_recover_owned_turn_arms_stream_before_status_read():
    async def run():
        lifecycle = []

        async def on_lifecycle(phase, turn_id):
            lifecycle.append((phase, turn_id))

        handle = CodexHandle(
            _Cfg(), turn_lifecycle_callback=on_lifecycle)
        handle.thread_id = "recovered-thread"

        requests = []

        async def request(method, params=None):
            requests.append((method, params))
            if method == "thread/read":
                return {
                    "thread": {
                        "status": {"type": "active", "activeFlags": []},
                    },
                }
            assert method == "thread/turns/list"
            return {
                "data": [{
                    "id": "recovered-turn",
                    "status": "inProgress",
                    "items": [],
                    "itemsView": "notLoaded",
                }],
                "nextCursor": None,
            }

        handle._request = request
        assert await handle.recover_owned_turn("recovered-turn") is True
        assert requests == [
            (
                "thread/read",
                {
                    "threadId": "recovered-thread",
                    "includeTurns": False,
                },
            ),
            (
                "thread/turns/list",
                {
                    "threadId": "recovered-thread",
                    "cursor": None,
                    "limit": 1,
                    "sortDirection": "desc",
                    "itemsView": "notLoaded",
                },
            ),
        ]
        assert lifecycle == [("started", "recovered-turn")]
        assert handle.turn_active is True
        assert handle.turn_id == "recovered-turn"

        await handle._dispatch({
            "method": "turn/completed",
            "params": {
                "threadId": "recovered-thread",
                "turn": {
                    "id": "recovered-turn",
                    "status": "completed",
                },
            },
        })
        frames = [
            frame async for frame in
            handle.receive_spontaneous_response("recovered-turn")
        ]
        assert [frame["method"] for frame in frames] == ["turn/completed"]
        assert lifecycle == [
            ("started", "recovered-turn"),
            ("completed", "recovered-turn"),
        ]
        assert handle.turn_active is False
        assert handle.turn_id is None

    asyncio.run(run())


def test_codex_owned_turn_probe_exposes_only_native_user_item_ids():
    async def run():
        handle = CodexHandle(_Cfg())
        handle.thread_id = "recovered-thread"

        async def request(method, params=None):
            if method == "thread/read":
                return {
                    "thread": {
                        "status": {"type": "active", "activeFlags": []},
                    },
                }
            assert method == "thread/turns/list"
            assert params["itemsView"] == "summary"
            return {
                "data": [{
                    "id": "control-turn",
                    "status": "inProgress",
                    "items": [
                        {
                            "id": "native-user-item",
                            "type": "userMessage",
                            "content": [{"type": "text", "text": "secret"}],
                        },
                        {
                            "id": "assistant-item",
                            "type": "agentMessage",
                            "text": "private answer",
                        },
                    ],
                }],
            }

        handle._request = request
        proof = await handle.probe_owned_turn("control-turn")
        assert proof is not None
        assert proof.turn_id == "control-turn"
        assert proof.native_user_message_ids == ("native-user-item",)
        assert handle.turn_id is None
        assert handle.turn_active is False

    asyncio.run(run())


def test_codex_recovered_control_turn_accepts_only_bound_stream_task():
    async def run():
        lifecycle = []

        async def on_lifecycle(phase, turn_id):
            lifecycle.append((phase, turn_id))

        handle = CodexHandle(
            _Cfg(), turn_lifecycle_callback=on_lifecycle)
        handle.thread_id = "recovered-thread"

        async def request(method, _params=None):
            if method == "thread/read":
                return {
                    "thread": {
                        "status": {"type": "active", "activeFlags": []},
                    },
                }
            assert method == "thread/turns/list"
            return {
                "data": [{
                    "id": "control-turn",
                    "status": "inProgress",
                    "items": [],
                    "itemsView": "notLoaded",
                }],
            }

        handle._request = request
        assert await handle.recover_owned_turn(
            "control-turn", stream_turn_ids=("rollout-task",),
        ) is True
        assert handle.owned_turn_ids.issuperset({
            "control-turn", "rollout-task",
        })
        assert handle.compaction_continuation_turn_ids == {
            "control-turn", "rollout-task",
        }

        await handle._dispatch({
            "method": "item/completed",
            "params": {
                "threadId": "recovered-thread",
                "turnId": "rollout-task",
                "item": {
                    "type": "agentMessage",
                    "id": "answer",
                    "text": "still running",
                },
            },
        })
        await handle._dispatch({
            "method": "turn/completed",
            "params": {
                "threadId": "recovered-thread",
                "turn": {
                    "id": "rollout-task",
                    "status": "completed",
                },
            },
        })
        frames = [
            frame async for frame in
            handle.receive_spontaneous_response("control-turn")
        ]
        assert [frame["method"] for frame in frames] == [
            "item/completed", "turn/completed",
        ]
        assert [
            frame["params"].get("turnId")
            or frame["params"].get("turn", {}).get("id")
            for frame in frames
        ] == ["control-turn", "control-turn"]
        assert lifecycle == [
            ("started", "control-turn"),
            ("completed", "control-turn"),
        ]
        assert handle.turn_active is False
        assert handle.turn_id is None
        assert handle.compaction_continuation_turn_ids == set()

    asyncio.run(run())


def test_codex_recover_owned_turn_rejects_a_different_active_turn():
    async def run():
        lifecycle = []

        async def on_lifecycle(phase, turn_id):
            lifecycle.append((phase, turn_id))

        handle = CodexHandle(
            _Cfg(), turn_lifecycle_callback=on_lifecycle)
        handle.thread_id = "recovered-thread"

        async def request(method, _params=None):
            if method == "thread/read":
                return {
                    "thread": {
                        "status": {"type": "active", "activeFlags": []},
                    },
                }
            assert method == "thread/turns/list"
            return {
                "data": [{
                    "id": "newer-turn",
                    "status": "inProgress",
                    "items": [],
                    "itemsView": "notLoaded",
                }],
                "nextCursor": None,
            }

        handle._request = request
        assert await handle.recover_owned_turn("leased-turn") is False
        assert lifecycle == []
        assert handle.turn_active is False
        assert handle.turn_id is None
        assert handle._spontaneous_q is None

    asyncio.run(run())


def test_codex_recover_owned_turn_rejects_terminal_status_race():
    async def run():
        lifecycle = []

        async def on_lifecycle(phase, turn_id):
            lifecycle.append((phase, turn_id))

        handle = CodexHandle(
            _Cfg(), turn_lifecycle_callback=on_lifecycle)
        handle.thread_id = "recovered-thread"

        async def request(method, _params=None):
            assert method == "thread/read"
            # The bridge is already armed, so this terminal is attributed even
            # though it wins the race against the active status response.
            await handle._dispatch({
                "method": "turn/completed",
                "params": {
                    "threadId": "recovered-thread",
                    "turn": {
                        "id": "recovered-turn",
                        "status": "completed",
                    },
                },
            })
            return {
                "thread": {
                    "status": {"type": "active", "activeFlags": []},
                },
            }

        handle._request = request
        assert await handle.recover_owned_turn("recovered-turn") is False
        assert lifecycle == [("completed", "recovered-turn")]
        assert handle.turn_active is False
        assert handle.turn_id is None
        assert handle._spontaneous_q is None

    asyncio.run(run())


def test_codex_review_response_turn_is_interruptible_and_streamed():
    async def run():
        machine, transport = _mk_machine()
        ctx = _mk_ctx("review-managed", "review-managed")
        ctx.engine = "codex"
        handle = CodexHandle(_Cfg())
        handle.proc = SimpleNamespace(returncode=None)
        handle.thread_id = ctx.session_id
        ctx.sdk = handle
        machine.sessions[ctx.key] = ctx

        async def no_external(_sid):
            return False

        machine._prime_codex_ownership = no_external
        review_entered = asyncio.Event()
        release_review = asyncio.Event()
        requests = []

        async def request(method, params=None):
            requests.append((method, params))
            if method == "review/start":
                review_entered.set()
                await release_review.wait()
                return {
                    "reviewThreadId": ctx.session_id,
                    "turn": {"id": "review-outer"},
                }
            if method == "turn/interrupt":
                return {}
            raise AssertionError(method)

        handle._request = request
        command = SimpleNamespace(
            session_id=ctx.session_id,
            engine="codex",
            space="code",
            target="uncommittedChanges",
            value=None,
            client_id="client-1",
        )
        start_task = asyncio.create_task(
            machine._handle_start_review(command))
        await review_entered.wait()

        # The RPC has not returned yet, but Review already owns the session.
        assert ctx.state == "running"
        duplicate = await machine._handle_query(SimpleNamespace(
            sid=ctx.key, prompt="must be busy", images=None, files=None,
            msg_id="review-race",
        ))
        assert isinstance(duplicate, Error) and duplicate.code == "busy"

        release_review.set()
        await start_task
        assert ctx.turn_task is not None
        # review/start's response names the outer UI lifecycle. The next
        # turn/started notification is the strict app-server interrupt target.
        await handle._dispatch({
            "method": "turn/started",
            "params": {
                "threadId": ctx.session_id,
                "turn": {"id": "review-inner"},
            },
        })
        assert handle.owned_turn_ids == {"review-outer", "review-inner"}
        await machine._handle_interrupt(SimpleNamespace(sid=ctx.key))
        assert ctx.state == "interrupting"
        # A repeated stop is idempotent and never produces not_running.
        errors_before = len([item for item in transport.sent
                             if isinstance(item, Error)])
        await machine._handle_interrupt(SimpleNamespace(sid=ctx.key))
        assert len([item for item in transport.sent
                    if isinstance(item, Error)]) == errors_before
        assert requests[-1] == (
            "turn/interrupt",
            {"threadId": ctx.session_id, "turnId": "review-inner"},
        )

        await handle._dispatch({
            "method": "turn/completed",
            "params": {
                "threadId": ctx.session_id,
                "turn": {"id": "review-outer", "status": "interrupted"},
            },
        })
        turn_task = ctx.turn_task
        assert turn_task is not None
        await turn_task

        assert ctx.state == "idle"
        assert [item.state for item in transport.sent
                if isinstance(item, StateEvent)][-3:] == [
                    "running", "interrupting", "idle"]
        anchors = [item for item in transport.sent
                   if isinstance(item, UserMsg)
                   and item.msg_id == "review-outer"]
        assert len(anchors) == 1 and anchors[0].prompt == ""
        terminal = [item for item in transport.sent
                    if isinstance(item, TurnEnd)][-1]
        assert terminal.turn_id == "review-outer"
        assert terminal.result.subtype == "error_during_execution"

    asyncio.run(run())


def test_codex_review_start_failure_clears_turn_ownership():
    async def run():
        handle = CodexHandle(_Cfg())
        handle.proc = SimpleNamespace(returncode=None)
        handle.thread_id = "review-failure"

        async def request(_method, _params=None):
            raise RuntimeError("review rejected")

        handle._request = request
        with pytest.raises(RuntimeError, match="review rejected"):
            await handle.start_review({"type": "uncommittedChanges"})
        assert handle.turn_active is False
        assert handle.turn_start_pending is False
        assert handle.turn_id is None
        assert handle._turn_q is None

        with pytest.raises(RuntimeError, match="not running"):
            await handle.interrupt()

    asyncio.run(run())


def test_codex_review_interrupt_timeout_reconnects_and_unlocks():
    async def run():
        machine, transport = _mk_machine()
        ctx = _mk_ctx("review-timeout", "review-timeout")
        ctx.engine = "codex"
        never = asyncio.Event()
        reconnects = []

        class StalledSdk:
            async def receive_response(self):
                await never.wait()
                if False:
                    yield None

            async def force_reconnect(self, session_id, cwd):
                reconnects.append((session_id, cwd))

        ctx.sdk = StalledSdk()
        ctx.state = "interrupting"
        ctx.active_msg_id = "review-timeout-turn"
        ctx.interrupt_event.set()
        ctx.interrupt_deadline = asyncio.get_running_loop().time() + 0.01
        ctx.turn_task = asyncio.current_task()

        await machine._run_codex_review_turn(ctx, "review-timeout-turn")

        assert reconnects == [(ctx.session_id, ctx.cwd)]
        assert ctx.state == "idle"
        assert ctx.turn_task is None
        timeout = [item for item in transport.sent
                   if isinstance(item, Error)
                   and item.code == "drain_timeout"]
        assert len(timeout) == 1
        terminal = [item for item in transport.sent
                    if isinstance(item, TurnEnd)][-1]
        assert terminal.result.subtype == "error_during_execution"

    asyncio.run(run())


def test_codex_review_overflow_preserves_authoritative_success_terminal():
    async def run():
        machine, transport = _mk_machine()
        ctx = _mk_ctx("review-overflow", "review-overflow")
        ctx.engine = "codex"
        ctx.state = "running"
        ctx.active_msg_id = "review-overflow-turn"
        ctx.turn_task = asyncio.current_task()

        class OverflowSdk:
            async def receive_response(self):
                yield CodexManagedOverflow("review-overflow-turn")
                yield {
                    "method": "turn/completed",
                    "params": {"turn": {
                        "id": "review-overflow-turn", "status": "completed",
                    }},
                }

        ctx.sdk = OverflowSdk()
        await machine._run_codex_review_turn(ctx, "review-overflow-turn")

        assert not [event for event in transport.sent
                    if isinstance(event, Error)]
        terminal = [event for event in transport.sent
                    if isinstance(event, TurnEnd)]
        assert len(terminal) == 1
        assert terminal[0].turn_id == "review-overflow-turn"
        assert terminal[0].result.subtype == "success"
        assert terminal[0].result.is_error is False

    asyncio.run(run())


def test_codex_review_coalesces_append_burst_before_terminal():
    async def run():
        machine, transport = _mk_machine()
        ctx = _mk_ctx("review-burst", "review-burst")
        ctx.engine = "codex"
        ctx.state = "running"
        ctx.active_msg_id = "review-burst-turn"
        ctx.turn_task = asyncio.current_task()

        class BurstSdk:
            async def receive_response(self):
                for delta in ("a", "b", "c"):
                    yield {
                        "method": "item/agentMessage/delta",
                        "params": {
                            "turnId": "review-burst-turn",
                            "itemId": "review-burst-message",
                            "delta": delta,
                        },
                    }
                yield {
                    "method": "turn/completed",
                    "params": {"turn": {
                        "id": "review-burst-turn", "status": "completed",
                    }},
                }

        ctx.sdk = BurstSdk()
        await machine._run_codex_review_turn(ctx, "review-burst-turn")

        deltas = [event.text for event in transport.sent
                  if isinstance(event, Delta)]
        assert deltas == ["a", "bc"]
        terminal = [event for event in transport.sent
                    if isinstance(event, TurnEnd)]
        assert len(terminal) == 1
        assert terminal[0].result.subtype == "success"

    asyncio.run(run())


def test_managed_codex_overflow_preserves_authoritative_success_terminal():
    async def run():
        machine, transport = _mk_machine()
        ctx = _mk_ctx("managed-overflow", "managed-overflow")
        ctx.engine = "codex"
        ctx.state = "running"
        ctx.active_msg_id = "browser-overflow-message"
        ctx.turn_task = asyncio.current_task()

        class OverflowSdk:
            tier_dirty = False
            model = None
            effort = None
            collaboration_mode = "default"
            service_tier = None

            async def query(
                self, _prompt, images=None, *, client_user_message_id=None,
            ):
                return "managed-overflow-turn"

            async def receive_response(self):
                yield CodexManagedOverflow("managed-overflow-turn")
                yield {
                    "method": "item/started",
                    "params": {
                        "turnId": "managed-overflow-turn",
                        "item": {
                            "id": "after-gap",
                            "type": "agentMessage",
                        },
                    },
                }
                yield {
                    "method": "item/agentMessage/delta",
                    "params": {
                        "turnId": "managed-overflow-turn",
                        "itemId": "after-gap",
                        "delta": "still streaming",
                    },
                }
                yield {
                    "method": "item/completed",
                    "params": {
                        "turnId": "managed-overflow-turn",
                        "item": {
                            "id": "after-gap",
                            "type": "agentMessage",
                            "text": "still streaming",
                        },
                    },
                }
                yield {
                    "method": "turn/completed",
                    "params": {"turn": {
                        "id": "managed-overflow-turn", "status": "completed",
                    }},
                }

        ctx.sdk = OverflowSdk()
        machine._begin_codex_checkpoint = lambda _ctx: asyncio.sleep(0)
        machine._accept_codex_checkpoint = lambda _ctx: asyncio.sleep(0)
        await machine._run_turn(ctx, "hello")

        assert not [event for event in transport.sent
                    if isinstance(event, Error)]
        assert any(
            isinstance(event, Delta) and event.text == "still streaming"
            for event in transport.sent
        )
        terminal = [event for event in transport.sent
                    if isinstance(event, TurnEnd)]
        assert len(terminal) == 1
        assert terminal[0].turn_id == "managed-overflow-turn"
        assert terminal[0].result.subtype == "success"
        assert terminal[0].result.is_error is False

    asyncio.run(run())


def test_managed_codex_overflow_reports_live_delay_without_idle_warning():
    async def run():
        machine, transport = _mk_machine()
        ctx = _mk_ctx("managed-overflow-wait", "managed-overflow-wait")
        ctx.engine = "codex"
        ctx.state = "running"
        ctx.active_msg_id = "browser-overflow-wait"
        overflow_seen = asyncio.Event()
        release = asyncio.Event()

        class OverflowSdk:
            tier_dirty = False
            model = None
            effort = None
            collaboration_mode = "default"
            service_tier = None

            async def query(
                self, _prompt, images=None, *, client_user_message_id=None,
            ):
                return "managed-overflow-wait-turn"

            async def receive_response(self):
                yield CodexManagedOverflow("managed-overflow-wait-turn")
                overflow_seen.set()
                await release.wait()
                yield {
                    "method": "turn/completed",
                    "params": {"turn": {
                        "id": "managed-overflow-wait-turn",
                        "status": "completed",
                    }},
                }

        ctx.sdk = OverflowSdk()
        machine._begin_codex_checkpoint = lambda _ctx: asyncio.sleep(0)
        machine._accept_codex_checkpoint = lambda _ctx: asyncio.sleep(0)
        turn = asyncio.create_task(machine._run_turn(ctx, "hello"))

        await asyncio.wait_for(overflow_seen.wait(), timeout=0.2)
        for _ in range(20):
            if any(
                isinstance(event, StateEvent)
                and event.msg_id == "browser-overflow-wait"
                and event.detail
                for event in transport.sent
            ):
                break
            await asyncio.sleep(0)
        await asyncio.sleep(0.04)

        notices = [
            event for event in transport.sent
            if isinstance(event, StateEvent)
            and event.msg_id == "browser-overflow-wait"
            and event.detail
        ]
        assert len(notices) == 1
        assert "实时过程暂时延迟" in notices[0].detail
        assert "没有收到新进展" not in notices[0].detail
        assert ctx.state == "running"

        release.set()
        await asyncio.wait_for(turn, timeout=0.5)

        assert ctx.state == "idle"
        assert any(
            isinstance(event, StateEvent)
            and event.msg_id == "browser-overflow-wait"
            and event.detail is None
            for event in transport.sent
        )

    asyncio.run(run())


def test_managed_codex_overflow_keeps_authoritative_failure_terminal():
    async def run():
        machine, transport = _mk_machine()
        ctx = _mk_ctx("managed-overflow-failed", "managed-overflow-failed")
        ctx.engine = "codex"
        ctx.state = "running"
        ctx.active_msg_id = "browser-overflow-failed"
        ctx.turn_task = asyncio.current_task()

        class OverflowSdk:
            tier_dirty = False
            model = None
            effort = None
            collaboration_mode = "default"
            service_tier = None

            async def query(
                self, _prompt, images=None, *, client_user_message_id=None,
            ):
                return "managed-overflow-failed-turn"

            async def receive_response(self):
                yield CodexManagedOverflow("managed-overflow-failed-turn")
                yield {
                    "method": "turn/completed",
                    "params": {"turn": {
                        "id": "managed-overflow-failed-turn",
                        "status": "failed",
                        "error": {"message": "PRIVATE_PROVIDER_DIAGNOSTIC"},
                    }},
                }

        ctx.sdk = OverflowSdk()
        machine._begin_codex_checkpoint = lambda _ctx: asyncio.sleep(0)
        machine._accept_codex_checkpoint = lambda _ctx: asyncio.sleep(0)
        await machine._run_turn(ctx, "hello")

        errors = [event for event in transport.sent if isinstance(event, Error)]
        assert len(errors) == 1
        assert errors[0].message == "Codex 本次回复未完成，请重试。"
        assert "PRIVATE_PROVIDER_DIAGNOSTIC" not in errors[0].message
        terminal = [event for event in transport.sent
                    if isinstance(event, TurnEnd)]
        assert len(terminal) == 1
        assert terminal[0].result.subtype == "error"
        assert terminal[0].result.is_error is True

    asyncio.run(run())


def test_codex_turn_started_notification_tracks_automatic_turn_id():
    async def run():
        handle = CodexHandle(_Cfg())
        await handle._dispatch({
            "method": "turn/started",
            "params": {"turn": {"id": "automatic"}},
        })
        assert handle.turn_id == "automatic"
        assert handle.turn_active is True
        assert handle.owned_turn_ids == {"automatic"}

    asyncio.run(run())


def test_shared_codex_drops_unattributed_provider_error_from_other_thread():
    async def run():
        handle = CodexHandle(_Cfg())
        handle._using_daemon_proxy = True
        handle.thread_id = "current-thread"
        handle.turn_id = "current-turn"
        handle.turn_active = True
        handle._turn_q = asyncio.Queue()

        await handle._dispatch({
            "method": "error",
            "params": {
                "willRetry": True,
                "error": {"message": "Reconnecting... 2/5"},
            },
        })

        assert handle._turn_q.empty()
        assert handle.turn_active is True

    asyncio.run(run())


def test_shared_codex_keeps_attributed_provider_error_for_current_turn():
    async def run():
        handle = CodexHandle(_Cfg())
        handle._using_daemon_proxy = True
        handle.thread_id = "current-thread"
        handle.turn_id = "current-turn"
        handle.turn_active = True
        handle._turn_q = asyncio.Queue()
        message = {
            "method": "error",
            "params": {
                "threadId": "current-thread",
                "turnId": "current-turn",
                "willRetry": True,
                "error": {"message": "Reconnecting... 2/5"},
            },
        }

        await handle._dispatch(message)

        assert await asyncio.wait_for(handle._turn_q.get(), timeout=0.1) == message

    asyncio.run(run())


def test_private_codex_keeps_legacy_unattributed_provider_error():
    async def run():
        handle = CodexHandle(_Cfg())
        handle.thread_id = "current-thread"
        handle.turn_active = True
        handle._turn_q = asyncio.Queue()
        message = {
            "method": "error",
            "params": {
                "willRetry": True,
                "error": {"message": "Reconnecting... 2/5"},
            },
        }

        await handle._dispatch(message)

        assert await asyncio.wait_for(handle._turn_q.get(), timeout=0.1) == message

    asyncio.run(run())


def test_shared_resume_prebinding_drops_foreign_turn_before_rpc_response(
        monkeypatch):
    class Manager:
        mode = "auto"
        strict_shared_affinity = True

        async def proxy_args(self, _bin, _env):
            return ["/usr/bin/codex", "app-server", "proxy"]

        def invalidate(self):
            pass

    async def run():
        monkeypatch.setattr(
            codex_handle_module, "_resolve_codex_bin",
            lambda: "/usr/bin/codex")
        monkeypatch.setattr(
            codex_handle_module,
            "_newer_private_core_for_oversized_resume",
            lambda _bin, _sid: None,
        )
        monkeypatch.setattr(
            codex_handle_module,
            "_oversized_desktop_openai_resume_requires_http",
            lambda _sid: False,
        )
        lifecycle = []
        handle = CodexHandle(
            _Cfg(),
            daemon_mode="auto",
            daemon_manager=Manager(),
            turn_lifecycle_callback=(
                lambda phase, turn_id: asyncio.sleep(
                    0, result=lifecycle.append((phase, turn_id)))),
        )

        async def open_process(_argv, _bin, *, daemon_proxy):
            assert daemon_proxy is True
            handle.proc = SimpleNamespace(returncode=None)
            handle._using_daemon_proxy = True
            handle._dead = False

        async def request(method, _params=None):
            if method == "initialize":
                return {"userAgent": "codex_cli_rs/0.145.0 (test)"}
            assert method == "thread/resume"
            # A shared app-server can publish another subscribed thread between
            # initialize and this resume response. It must not claim this handle.
            await handle._dispatch({
                "method": "turn/started",
                "params": {"turn": {"id": "unattributed-turn"}},
            })
            await handle._dispatch({
                "method": "turn/started",
                "params": {
                    "threadId": "foreign-thread",
                    "turn": {"id": "foreign-turn"},
                },
            })
            await handle._dispatch({
                "method": "turn/started",
                "params": {
                    "threadId": "resume-thread",
                    "turn": {"id": "current-turn"},
                },
            })
            return {"thread": {"id": "resume-thread"}}

        handle._open_process = open_process
        handle._request = request
        handle._notify = lambda *_args, **_kwargs: asyncio.sleep(0)
        await handle.connect(resume_id="resume-thread", cwd="/tmp")

        assert handle.thread_id == "resume-thread"
        assert handle.turn_id == "current-turn"
        assert handle.turn_active is True
        assert lifecycle == [("started", "current-turn")]
        handle.proc = None

    asyncio.run(run())


def test_shared_resume_postbinding_drops_unattributed_turn_from_other_thread():
    async def run():
        lifecycle = []
        handle = CodexHandle(
            _Cfg(),
            turn_lifecycle_callback=(
                lambda phase, turn_id: asyncio.sleep(
                    0, result=lifecycle.append((phase, turn_id)))),
        )
        handle._using_daemon_proxy = True
        handle.thread_id = "bound-thread"
        handle._shared_resume_binding_thread_id = None

        await handle._dispatch({
            "method": "turn/started",
            "params": {"turn": {"id": "unattributed-foreign-turn"}},
        })

        assert lifecycle == []
        assert handle.turn_id is None
        assert handle.turn_active is False
        assert handle._spontaneous_turn_id is None

    asyncio.run(run())


def test_codex_spontaneous_lifecycle_detaches_old_queue_and_filters_local_turn():
    async def run():
        seen = []

        async def on_lifecycle(phase, turn_id):
            seen.append((phase, turn_id))

        handle = CodexHandle(_Cfg(), turn_lifecycle_callback=on_lifecycle)
        old_queue = asyncio.Queue()
        handle._turn_q = old_queue
        handle.turn_active = False  # the old turn completed; consumer is unwinding
        await handle._dispatch({
            "method": "turn/started",
            "params": {"turn": {"id": "goal-auto"}},
        })
        assert handle._turn_q is None
        assert seen == [("started", "goal-auto")]
        await handle._dispatch({
            "method": "turn/completed",
            "params": {"turn": {"id": "goal-auto", "status": "completed"}},
        })
        assert seen[-1] == ("completed", "goal-auto")

        # query() marks turn_active before its turn/start RPC. Its notifications
        # remain on the managed response queue and never double-drive Machine.
        local_queue = asyncio.Queue()
        handle._turn_q = local_queue
        handle.turn_active = True
        await handle._dispatch({
            "method": "turn/started",
            "params": {"turn": {"id": "remote-local"}},
        })
        assert handle._turn_q is local_queue
        assert seen == [
            ("started", "goal-auto"), ("completed", "goal-auto"),
        ]
        await handle._dispatch({
            "method": "turn/completed",
            "params": {"turn": {"id": "remote-local", "status": "completed"}},
        })
        assert seen == [
            ("started", "goal-auto"), ("completed", "goal-auto"),
        ]

    asyncio.run(run())


def test_codex_stderr_drain_records_only_byte_count(monkeypatch):
    class NoDecode(bytes):
        def decode(self, *_args, **_kwargs):
            raise AssertionError("stderr content must not be decoded")

    class Stderr:
        def __init__(self):
            self.lines = [NoDecode(b"secret stderr payload\n"), b""]

        async def readline(self):
            return self.lines.pop(0)

    seen = []
    monkeypatch.setattr(
        codex_handle_module.log, "debug",
        lambda message, **fields: seen.append((message, fields)),
    )
    handle = CodexHandle(_Cfg())
    process = SimpleNamespace(stderr=Stderr())

    asyncio.run(handle._drain_stderr(process, handle._generation))

    assert seen == [("codex stderr", {"bytes": len(b"secret stderr payload\n")})]


def test_codex_catalog_normalization_is_structurally_bounded(monkeypatch):
    monkeypatch.setattr(codex_models_module, "_MAX_MODELS", 2)
    monkeypatch.setattr(codex_models_module, "_MAX_EFFORTS", 2)
    monkeypatch.setattr(codex_models_module, "_MAX_CATALOG_TEXT", 8)
    raw = [
        "not-a-model",
        {
            "id": "model-one",
            "displayName": "display-name-too-long",
            "description": "description-too-long",
            "supportedReasoningEfforts": [
                {"reasoningEffort": "low"},
                {"reasoningEffort": "high"},
                {"reasoningEffort": "ultra"},
                "bad",
            ],
        },
        {"id": "model-two"},
        {"id": "model-three"},
    ]

    normalized = codex_models_module._normalize(raw)

    assert [model["id"] for model in normalized] == ["model-one", "model-two"]
    assert normalized[0]["display_name"] == "display-"
    assert normalized[0]["description"] == "descript"
    assert normalized[0]["efforts"] == ["low", "high"]


def test_machine_resolves_nullable_codex_effort_without_loading_forever(
        monkeypatch):
    async def run():
        machine, _transport = _mk_machine()
        ctx = _mk_ctx("effort-session", "effort-session")
        ctx.engine = "codex"
        ctx.sdk = SimpleNamespace(
            model="gpt-default",
            effort=None,
            applied_effort=None,
            display_effort=None,
            display_effort_model=None,
            _cwd="/tmp/effort-one",
            _generation=1,
        )

        async def configured_default():
            return "medium"

        async def unexpected_model_default(*_args, **_kwargs):
            raise AssertionError("configured default must win")

        monkeypatch.setattr(
            machine_module, "default_effort_for", unexpected_model_default)
        ctx.sdk.configured_default_effort = configured_default
        assert await machine._resolve_codex_session_effort(ctx) == "medium"
        assert ctx.sdk.effort is None
        assert ctx.sdk.applied_effort is None
        assert ctx.sdk.display_effort == "medium"
        assert ctx.sdk.display_effort_model == "gpt-default"

        ctx.sdk.effort = None
        ctx.sdk.applied_effort = None
        ctx.sdk.display_effort = None
        ctx.sdk.display_effort_model = None

        async def unavailable_default():
            return None

        ctx.sdk.configured_default_effort = unavailable_default

        async def model_default(model, *, codex_home=None):
            assert model == "gpt-default"
            assert codex_home is None
            return "low"

        monkeypatch.setattr(
            machine_module, "default_effort_for", model_default)
        assert await machine._resolve_codex_session_effort(ctx) == "low"
        assert ctx.sdk.effort is None
        assert ctx.sdk.display_effort == "low"

        ctx.sdk.display_effort = None
        ctx.sdk.display_effort_model = None

        unknown_default_calls = 0

        async def unknown_model_default(_model, *, codex_home=None):
            nonlocal unknown_default_calls
            unknown_default_calls += 1
            return None

        monkeypatch.setattr(
            machine_module, "default_effort_for", unknown_model_default)
        assert await machine._resolve_codex_session_effort(ctx) == (
            machine_module.MODEL_DEFAULT_EFFORT)
        assert ctx.sdk.effort is None
        assert ctx.sdk.display_effort == machine_module.MODEL_DEFAULT_EFFORT
        assert ctx.sdk.display_effort_model == "gpt-default"
        assert unknown_default_calls == 1
        assert await machine._resolve_codex_session_effort(ctx) == (
            machine_module.MODEL_DEFAULT_EFFORT)
        assert unknown_default_calls == 1

        # A temporary catalog miss is throttled, not cached forever. The next
        # eligible control refresh can replace the truthful sentinel with the
        # concrete suggested default without pinning turn/start.
        ctx.sdk._display_effort_retry_at = 0

        async def recovered_model_default(_model, *, codex_home=None):
            return "high"

        monkeypatch.setattr(
            machine_module, "default_effort_for", recovered_model_default)
        assert await machine._resolve_codex_session_effort(ctx) == "high"
        assert ctx.sdk.effort is None
        assert ctx.sdk.display_effort == "high"

        # A failed effective-config read must still leave time for the catalog
        # fallback instead of immediately degrading to the sentinel.
        ctx.sdk.display_effort = None
        ctx.sdk.display_effort_model = None

        async def failed_configured_default():
            raise RuntimeError("config temporarily unavailable")

        ctx.sdk.configured_default_effort = failed_configured_default
        assert await machine._resolve_codex_session_effort(ctx) == "high"
        assert ctx.sdk.effort is None
        assert ctx.sdk.display_effort == "high"
        assert ctx.sdk._display_effort_retry_at is not None

        # A concrete catalog fallback is provisional when config/read failed.
        # Once the retry window opens, the recovered effective config replaces
        # it instead of leaving the UI pinned to the wrong model default.
        configured_recovery_calls = 0

        async def recovered_configured_default():
            nonlocal configured_recovery_calls
            configured_recovery_calls += 1
            return "medium"

        ctx.sdk.configured_default_effort = recovered_configured_default
        assert await machine._resolve_codex_session_effort(ctx) == "high"
        assert configured_recovery_calls == 0
        ctx.sdk._display_effort_retry_at = 0
        assert await machine._resolve_codex_session_effort(ctx) == "medium"
        assert configured_recovery_calls == 1
        assert ctx.sdk._display_effort_retry_at is not None

        # A concrete display cache is authoritative only for the cwd and
        # app-server generation that produced it.
        scoped_config_calls = 0

        async def scoped_configured_default():
            nonlocal scoped_config_calls
            scoped_config_calls += 1
            return "xhigh" if ctx.sdk._generation == 1 else "low"

        ctx.sdk.configured_default_effort = scoped_configured_default
        ctx.sdk._cwd = "/tmp/effort-two"
        assert await machine._resolve_codex_session_effort(ctx) == "xhigh"
        ctx.sdk._generation = 2
        assert await machine._resolve_codex_session_effort(ctx) == "low"
        assert scoped_config_calls == 2

        ctx.sdk.display_effort = None
        ctx.sdk.display_effort_model = None

        async def clamp(_model, effort, *, codex_home=None):
            assert effort == "xhigh"
            return effort

        monkeypatch.setattr(machine_module, "clamp_effort", clamp)
        assert await machine._resolve_codex_session_effort(
            ctx, preferred="xhigh") == "xhigh"
        assert ctx.sdk.effort == ctx.sdk.applied_effort == "xhigh"
        assert ctx.sdk.display_effort == "xhigh"
        assert ctx.sdk.display_effort_model == "gpt-default"

        # An explicit user selection must still apply to a native fork.
        ctx.sdk.effort = "high"
        ctx.sdk.applied_effort = "high"
        assert await machine._resolve_codex_session_effort(
            ctx, preferred="xhigh") == "xhigh"
        assert ctx.sdk.effort == ctx.sdk.applied_effort == "xhigh"

    asyncio.run(run())


def test_machine_effort_resolution_discards_stale_async_authority(monkeypatch):
    async def run():
        machine, _transport = _mk_machine()
        ctx = _mk_ctx("effort-race", "effort-race")
        ctx.engine = "codex"
        ctx.sdk = SimpleNamespace(
            model="gpt-before",
            effort=None,
            applied_effort=None,
            display_effort=None,
            display_effort_model=None,
            display_effort_cwd=None,
            display_effort_generation=None,
            _display_effort_retry_at=None,
            _cwd="/tmp/effort-before",
            _generation=1,
            _thread_settings_revision=0,
        )
        started = asyncio.Event()
        release = asyncio.Event()

        async def delayed_configured_default():
            started.set()
            await release.wait()
            return "xhigh"

        async def unexpected_catalog_default(*_args, **_kwargs):
            raise AssertionError("stale config result must not fall through")

        ctx.sdk.configured_default_effort = delayed_configured_default
        monkeypatch.setattr(
            machine_module, "default_effort_for", unexpected_catalog_default)
        resolving = asyncio.create_task(
            machine._resolve_codex_session_effort(ctx))
        await started.wait()

        # Simulate the authoritative thread/settings/updated snapshot which can
        # arrive while config/read is in flight. Its concrete clamp must win.
        ctx.sdk.model = "gpt-after"
        ctx.sdk.effort = "medium"
        ctx.sdk.applied_effort = "medium"
        ctx.sdk.display_effort = "medium"
        ctx.sdk.display_effort_model = "gpt-after"
        ctx.sdk.display_effort_cwd = os.path.realpath("/tmp/effort-after")
        ctx.sdk.display_effort_generation = 2
        ctx.sdk._cwd = "/tmp/effort-after"
        ctx.sdk._generation = 2
        ctx.sdk._thread_settings_revision = 1
        release.set()

        assert await resolving == "medium"
        assert ctx.sdk.effort == "medium"
        assert ctx.sdk.display_effort == "medium"
        assert ctx.sdk.display_effort_model == "gpt-after"
        assert ctx.sdk.display_effort_generation == 2

    asyncio.run(run())


def test_machine_model_effort_publish_never_mixes_async_authorities(monkeypatch):
    async def run():
        machine, transport = _mk_machine()
        ctx = _mk_ctx("effort-publish-race", "effort-publish-race")
        ctx.engine = "codex"
        ctx.announced_model = "gpt-ui-before"
        ctx.announced_effort = "high"
        ctx.sdk = SimpleNamespace(
            model="gpt-before",
            effort=None,
            applied_effort=None,
            display_effort=None,
            display_effort_model=None,
            display_effort_cwd=None,
            display_effort_generation=None,
            _display_effort_retry_at=None,
            _cwd="/tmp/effort-publish-before",
            _generation=1,
            _thread_settings_revision=0,
        )
        started = asyncio.Event()
        release = asyncio.Event()

        async def delayed_configured_default():
            started.set()
            await release.wait()
            return "xhigh"

        async def unexpected_catalog_default(*_args, **_kwargs):
            raise AssertionError("stale config result must not fall through")

        ctx.sdk.configured_default_effort = delayed_configured_default
        monkeypatch.setattr(
            machine_module, "default_effort_for", unexpected_catalog_default)
        publishing = asyncio.create_task(
            machine._publish_codex_model_effort(ctx))
        await started.wait()

        # No half-snapshot may escape while the nullable effort probe is still
        # tied to the old model. The authoritative notification replaces the
        # complete pair before the probe completes.
        assert not [
            event for event in transport.sent
            if isinstance(event, (Model, Effort))
        ]
        ctx.sdk.model = "gpt-after"
        ctx.sdk.effort = "medium"
        ctx.sdk.applied_effort = "medium"
        ctx.sdk.display_effort = "medium"
        ctx.sdk.display_effort_model = "gpt-after"
        ctx.sdk.display_effort_cwd = os.path.realpath(
            "/tmp/effort-publish-after")
        ctx.sdk.display_effort_generation = 2
        ctx.sdk._cwd = "/tmp/effort-publish-after"
        ctx.sdk._generation = 2
        ctx.sdk._thread_settings_revision = 1
        release.set()

        assert await publishing is True
        assert [
            (event.type, getattr(event, "model", None),
             getattr(event, "effort", None))
            for event in transport.sent
            if isinstance(event, (Model, Effort))
        ] == [
            ("model", "gpt-after", None),
            ("effort", None, "medium"),
        ]
        assert ctx.announced_model == "gpt-after"
        assert ctx.announced_effort == "medium"

    asyncio.run(run())


def test_machine_model_effort_publish_completes_old_pair_before_replacement():
    async def run():
        machine, transport = _mk_machine()
        ctx = _mk_ctx("effort-send-race", "effort-send-race")
        ctx.engine = "codex"
        ctx.sdk = SimpleNamespace(
            model="gpt-before",
            effort="high",
            applied_effort="high",
            display_effort="high",
            display_effort_model="gpt-before",
            display_effort_cwd=os.path.realpath("/tmp/effort-send-before"),
            display_effort_generation=1,
            _display_effort_retry_at=None,
            _cwd="/tmp/effort-send-before",
            _generation=1,
            _thread_settings_revision=0,
        )
        original_send = transport.send
        replaced = False

        async def send(event):
            nonlocal replaced
            await original_send(event)
            if isinstance(event, Model) and not replaced:
                replaced = True
                # A native settings notification lands while sending the first
                # frame. The old effort must still follow the old model before
                # a complete new pair replaces it.
                ctx.sdk.model = "gpt-after"
                ctx.sdk.effort = "medium"
                ctx.sdk.applied_effort = "medium"
                ctx.sdk.display_effort = "medium"
                ctx.sdk.display_effort_model = "gpt-after"
                ctx.sdk.display_effort_cwd = os.path.realpath(
                    "/tmp/effort-send-after")
                ctx.sdk.display_effort_generation = 2
                ctx.sdk._cwd = "/tmp/effort-send-after"
                ctx.sdk._generation = 2
                ctx.sdk._thread_settings_revision = 1

        transport.send = send
        published: list[object] = []
        assert await machine._publish_codex_model_effort(
            ctx, force=True, published=published,
        ) is True

        expected = [
            ("model", "gpt-before", None),
            ("effort", None, "high"),
            ("model", "gpt-after", None),
            ("effort", None, "medium"),
        ]
        assert [
            (event.type, getattr(event, "model", None),
             getattr(event, "effort", None))
            for event in transport.sent
        ] == expected
        assert [
            (event.type, getattr(event, "model", None),
             getattr(event, "effort", None))
            for event in published
        ] == expected
        assert ctx.announced_model == "gpt-after"
        assert ctx.announced_effort == "medium"

    asyncio.run(run())


def test_machine_forced_model_effort_publish_falls_back_after_probe_churn():
    async def run():
        machine, transport = _mk_machine()
        ctx = _mk_ctx("effort-probe-churn", "effort-probe-churn")
        ctx.engine = "codex"
        ctx.sdk = SimpleNamespace(
            model="gpt-0",
            effort="high",
            applied_effort="high",
            display_effort="high",
            display_effort_model="gpt-0",
            display_effort_cwd=os.path.realpath("/tmp/effort-probe-churn"),
            display_effort_generation=1,
            _display_effort_retry_at=None,
            _cwd="/tmp/effort-probe-churn",
            _generation=1,
            _thread_settings_revision=0,
        )
        probes = 0

        async def churning_effort(_ctx):
            nonlocal probes
            probes += 1
            ctx.sdk.model = f"gpt-{probes}"
            ctx.sdk.display_effort_model = ctx.sdk.model
            ctx.sdk._thread_settings_revision = probes
            return "high"

        machine._resolve_codex_session_effort = churning_effort
        published: list[object] = []
        assert await machine._publish_codex_model_effort(
            ctx, force=True, published=published,
        ) is True

        assert probes == 3
        assert [
            (event.type, getattr(event, "model", None),
             getattr(event, "effort", None))
            for event in transport.sent
        ] == [
            ("model", "gpt-3", None),
            ("effort", None, "high"),
        ]
        assert published == transport.sent
        assert ctx.announced_model == "gpt-3"
        assert ctx.announced_effort == "high"

    asyncio.run(run())


@pytest.mark.parametrize(
    "rollout_model,native_model,explicit_model,expected_model,expected_updates",
    [
        ("retired-model", "retired-model", None, "current-model", ["current-model"]),
        (None, "selected-model", None, "selected-model", []),
        ("retired-model", "selected-model", None, "selected-model", []),
        ("current-model", "selected-model", None, "selected-model", []),
        (None, "retired-model", None, "current-model", ["current-model"]),
        (None, "selected-model", "current-model", "current-model", ["current-model"]),
        (None, "selected-model", "unavailable", None, []),
    ],
)
@pytest.mark.parametrize("known_provider", [True, False])
def test_codex_resume_preserves_native_model_and_restores_nullable_effort(
        monkeypatch, tmp_path, rollout_model, native_model, explicit_model,
        expected_model, expected_updates, known_provider):
    handles = []

    class FakeCodexHandle:
        def __init__(self, _cfg, cwd=None, daemon_mode=None,
                     daemon_manager=None):
            handles.append(self)
            self.connect_calls = []
            self.cwd = cwd
            self._cwd = cwd
            self._generation = 1
            self.daemon_mode = daemon_mode
            self.daemon_manager = daemon_manager
            self.thread_id = None
            self.proc = SimpleNamespace(returncode=None)
            self.model = "gpt-test"
            self.effort = None
            self.applied_effort = None
            self.display_effort = None
            self.display_effort_model = None
            self.display_effort_cwd = None
            self.display_effort_generation = None
            self._display_effort_retry_at = None
            self._approval = "never"
            self.approval_policy = "never"
            self.permission_profile = None
            self.web_search = "cached"
            self.web_search_override = None
            self.collaboration_mode = "default"
            self.service_tier = None
            self.shared_daemon_affinity = False
            self.using_daemon_proxy = False
            self.preconnect_effort = None
            self.preconnect_model = None
            self.set_model_calls = []

        @property
        def approval(self):
            return self._approval

        @approval.setter
        def approval(self, value):
            self._approval = value
            self.approval_policy = value

        async def connect(self, **kwargs):
            self.connect_calls.append(kwargs)
            self.thread_id = kwargs["resume_id"]
            self.preconnect_effort = self.effort
            self.preconnect_model = self.model
            # The native selection can be newer than a stale or unreadable
            # rollout tail; availability must be decided after this receipt.
            self.model = native_model
            self.model_provider = "openai"
            # Some app-server versions omit the effective override on resume.
            self.effort = None
            self.applied_effort = None
            self.display_effort = None
            self.display_effort_model = None
            self.display_effort_cwd = None
            self.display_effort_generation = None

        async def set_model(self, model):
            self.set_model_calls.append(model)
            self.model = model

        async def configured_default_effort(self):
            return "medium"

        async def disconnect(self):
            self.proc = None

    async def run():
        thread_id = "nullable-effort-resume"
        machine, _transport = _mk_machine()
        machine.cfg.cc_cwd = str(tmp_path)
        monkeypatch.setattr(machine_module, "CodexHandle", FakeCodexHandle)
        monkeypatch.setattr(
            machine_module, "codex_session_provider",
            lambda *_args, **_kwargs: "openai" if known_provider else None,
        )
        monkeypatch.setattr(
            machine_module,
            "codex_session_cwd",
            lambda _thread_id: str(tmp_path),
        )
        monkeypatch.setattr(
            machine_module,
            "codex_session_settings",
            lambda *_args, **_kwargs: {
                "model": rollout_model,
                "effort": "high",
            },
        )

        async def catalog(*, codex_home=None, model_provider=None):
            assert model_provider == "openai"
            return [{
                "id": "current-model",
                "efforts": ["high"],
                "default_effort": "high",
                "is_default": True,
            }, {
                "id": "selected-model",
                "efforts": ["high"],
                "default_effort": "high",
            }]

        monkeypatch.setattr(machine_module, "codex_catalog", catalog)
        monkeypatch.setattr(
            machine_module, "codex_current_provider", lambda **_kwargs: "")

        async def unchanged_effort(_model, effort, **_kwargs):
            return effort

        monkeypatch.setattr(machine_module, "clamp_effort", unchanged_effort)
        machine._watch_session = AsyncMock(side_effect=lambda _sid: None)
        machine._prime_codex_ownership = (
            lambda _sid: asyncio.sleep(0, result=False))
        machine._load_history = lambda *_args: asyncio.sleep(0)

        ctx = await machine._spawn(
            resume_id=thread_id,
            engine="codex",
            space="code",
            model=explicit_model,
            bootstrap=expected_model is None,
        )

        if expected_model is None:
            assert ctx is None
            assert _transport.sent[-1].code == machine_module.ERR_BAD_PROMPT
            assert len(handles[0].connect_calls) == (0 if known_provider else 1)
            return
        assert ctx is not None
        assert ctx.sdk.preconnect_model == (
            "current-model" if known_provider else explicit_model or rollout_model or "gpt-test"
        )
        assert ctx.sdk.set_model_calls == expected_updates
        assert ctx.sdk.model == expected_model
        assert ctx.sdk.preconnect_effort == "high"
        assert ctx.sdk.effort == "high"
        assert ctx.sdk.applied_effort == "high"
        assert ctx.sdk.display_effort == "high"
        assert ctx.announced_effort == "high"

    asyncio.run(run())


def test_machine_effort_apply_preserves_authoritative_app_server_clamp(
        monkeypatch):
    async def run():
        machine, _transport = _mk_machine()
        ctx = _mk_ctx("effort-clamp", "effort-clamp")
        ctx.engine = "codex"
        ctx.sdk = SimpleNamespace(
            model="gpt-clamped",
            effort="high",
            applied_effort="high",
            display_effort="high",
            display_effort_model="gpt-clamped",
            display_effort_cwd=os.path.realpath("/tmp"),
            display_effort_generation=1,
            _display_effort_retry_at=None,
            _cwd="/tmp",
            _generation=1,
        )

        async def set_effort(_requested):
            # The authoritative notification adjusted the requested high level.
            ctx.sdk.effort = "medium"
            ctx.sdk.applied_effort = "medium"
            ctx.sdk.display_effort = "medium"
            return True

        ctx.sdk.set_effort = set_effort

        async def clamp(_model, effort, *, codex_home=None):
            assert effort == "high"
            return "high"

        monkeypatch.setattr(machine_module, "clamp_effort", clamp)
        assert await machine._apply_codex_effort(ctx, "high") == "medium"
        assert ctx.sdk.effort == ctx.sdk.applied_effort == "medium"
        assert ctx.sdk.display_effort == "medium"

    asyncio.run(run())


def test_codex_effort_can_return_to_native_default():
    async def run():
        handle = CodexHandle(_Cfg())
        handle.thread_id = "thread-effort-default"
        handle.effort = handle.applied_effort = handle.display_effort = "retired"
        handle._request = AsyncMock(return_value={})

        assert await handle.set_effort(None) is False
        handle._request.assert_awaited_once_with("thread/settings/update", {
            "threadId": "thread-effort-default", "effort": None,
        })
        assert handle.effort is None
        assert handle.applied_effort is None
        assert handle.display_effort is None

    asyncio.run(run())


def test_machine_unsupported_effort_without_default_clears_stale_override(monkeypatch):
    async def run():
        machine, _transport = _mk_machine()
        ctx = _mk_ctx("native-default", "native-default")
        ctx.engine = "codex"
        ctx.sdk = CodexHandle(_Cfg())
        ctx.sdk.thread_id = "native-default"
        ctx.sdk.model = "native-model"
        ctx.sdk.effort = ctx.sdk.applied_effort = "retired"
        ctx.sdk._request = AsyncMock(return_value={"config": {}})
        monkeypatch.setattr(machine_module, "clamp_effort", AsyncMock(return_value=None))
        monkeypatch.setattr(machine_module, "default_effort_for", AsyncMock(return_value=None))

        assert await machine._apply_codex_effort(ctx, "retired") == "model-default"
        assert ctx.sdk.effort is None
        assert ctx.sdk.applied_effort is None
        assert ctx.sdk.display_effort == "model-default"
        assert ctx.sdk._request.call_args_list[0].args == (
            "thread/settings/update", {"threadId": "native-default", "effort": None},
        )

    asyncio.run(run())


def test_machine_effort_apply_keeps_authoritative_null(monkeypatch):
    async def run():
        machine, _transport = _mk_machine()
        ctx = _mk_ctx("effort-null", "effort-null")
        ctx.engine = "codex"
        ctx.sdk = SimpleNamespace(
            model="gpt-null",
            effort="high",
            applied_effort="high",
            display_effort="high",
            display_effort_model="gpt-null",
            display_effort_cwd=os.path.realpath("/tmp"),
            display_effort_generation=1,
            _display_effort_retry_at=None,
            _cwd="/tmp",
            _generation=1,
        )

        async def set_effort(_requested):
            # An authoritative notification can reject/clear the override.
            ctx.sdk.effort = None
            ctx.sdk.applied_effort = None
            ctx.sdk.display_effort = None
            ctx.sdk.display_effort_model = None
            ctx.sdk.display_effort_cwd = None
            ctx.sdk.display_effort_generation = None
            return True

        async def configured_default():
            return None

        async def model_default(_model, *, codex_home=None):
            return "low"

        async def clamp(_model, effort, *, codex_home=None):
            return effort

        ctx.sdk.set_effort = set_effort
        ctx.sdk.configured_default_effort = configured_default
        monkeypatch.setattr(machine_module, "default_effort_for", model_default)
        monkeypatch.setattr(machine_module, "clamp_effort", clamp)

        assert await machine._apply_codex_effort(ctx, "high") == "low"
        assert ctx.sdk.effort is None
        assert ctx.sdk.applied_effort is None
        assert ctx.sdk.display_effort == "low"

    asyncio.run(run())


def test_codex_binary_resolution_probes_bounded_candidates_and_picks_newest(
        monkeypatch):
    monkeypatch.setattr(codex_runtime_module, "_BIN_CACHE", None)
    monkeypatch.setattr(codex_runtime_module, "_BIN_CACHE_INVENTORY", None)
    monkeypatch.delenv("CODEX_BIN", raising=False)
    monkeypatch.setattr(
        codex_runtime_module, "codex_candidates",
        lambda: ["old", "new", "broken"])
    versions = {"old": (0, 140, 0), "new": (0, 144, 1), "broken": (-1,)}
    monkeypatch.setattr(
        codex_runtime_module, "codex_version", lambda path: versions[path])

    assert codex_runtime_module.resolve_codex_bin() == "new"


def test_oversized_resume_prefers_only_a_newer_official_desktop_core(
        monkeypatch, tmp_path):
    managed = tmp_path / "managed-codex"
    desktop = tmp_path / "desktop-codex"
    rollout = tmp_path / "rollout.jsonl"
    managed.write_text("managed")
    desktop.write_text("desktop")
    managed.chmod(0o755)
    desktop.chmod(0o755)
    with rollout.open("wb") as stream:
        stream.truncate(
            codex_handle_module._OVERSIZED_RESUME_PRIVATE_CORE_MIN_BYTES)

    monkeypatch.delenv("CODEX_BIN", raising=False)
    monkeypatch.setattr(
        codex_handle_module, "_CODEX_DESKTOP_BIN_CANDIDATES",
        (str(desktop),),
    )
    monkeypatch.setattr(
        codex_handle_module, "codex_rollout_path", lambda _sid: str(rollout))
    versions = {
        str(managed): (0, 144, 6),
        str(desktop): (0, 145, 0),
    }
    monkeypatch.setattr(
        codex_handle_module, "_codex_version", lambda path: versions[path])

    choose = codex_handle_module._newer_private_core_for_oversized_resume
    assert choose(str(managed), "huge-thread") == str(desktop)

    with rollout.open("r+b") as stream:
        stream.truncate(
            codex_handle_module._OVERSIZED_RESUME_PRIVATE_CORE_MIN_BYTES - 1)
    assert choose(str(managed), "small-thread") is None

    with rollout.open("r+b") as stream:
        stream.truncate(
            codex_handle_module._OVERSIZED_RESUME_PRIVATE_CORE_MIN_BYTES)
    versions[str(desktop)] = versions[str(managed)]
    assert choose(str(managed), "same-version-thread") is None

    versions[str(desktop)] = (0, 145, 0)
    monkeypatch.setenv("CODEX_BIN", str(managed))
    assert choose(str(managed), "explicit-bin-thread") is None


def test_http_resume_fallback_is_bounded_to_oversized_desktop_openai_rollout(
        monkeypatch, tmp_path):
    rollout = tmp_path / "rollout.jsonl"

    def write_meta(**overrides):
        payload = {
            "id": "huge-thread",
            "originator": "Codex Desktop",
            "model_provider": "openai",
        }
        payload.update(overrides)
        first = json.dumps({
            "type": "session_meta", "payload": payload,
        }).encode() + b"\n"
        with rollout.open("wb") as stream:
            stream.write(first)
            stream.truncate(
                codex_handle_module._OVERSIZED_RESUME_PRIVATE_CORE_MIN_BYTES)

    monkeypatch.setattr(
        codex_handle_module, "codex_rollout_path", lambda _sid: str(rollout))
    requires_http = (
        codex_handle_module._oversized_desktop_openai_resume_requires_http)

    write_meta()
    assert requires_http("huge-thread") is True

    write_meta(originator="codex_cli_rs")
    assert requires_http("huge-thread") is False

    write_meta(model_provider="cubence")
    assert requires_http("huge-thread") is False

    write_meta()
    with rollout.open("r+b") as stream:
        stream.truncate(
            codex_handle_module._OVERSIZED_RESUME_PRIVATE_CORE_MIN_BYTES - 1)
    assert requires_http("small-thread") is False

    with rollout.open("wb") as stream:
        stream.write(b"{" + b"x" * (
            codex_handle_module._ROLLOUT_SESSION_META_MAX_BYTES + 1))
        stream.truncate(
            codex_handle_module._OVERSIZED_RESUME_PRIVATE_CORE_MIN_BYTES)
    assert requires_http("oversized-meta") is False


def test_codex_binary_resolution_reprobes_after_symlink_upgrade(
        monkeypatch, tmp_path):
    old = tmp_path / "codex-0.144.1"
    new = tmp_path / "codex-0.144.4"
    old.write_text("old")
    new.write_text("new release with a different identity")
    old.chmod(0o755)
    new.chmod(0o755)
    current = tmp_path / "codex"
    current.symlink_to(old)

    monkeypatch.setattr(codex_runtime_module, "_BIN_CACHE", None)
    monkeypatch.setattr(codex_runtime_module, "_BIN_CACHE_INVENTORY", None)
    monkeypatch.delenv("CODEX_BIN", raising=False)
    monkeypatch.setattr(
        codex_runtime_module, "codex_candidates", lambda: [str(current)])
    probed = []

    def version(path):
        probed.append(os.path.realpath(path))
        return ((0, 144, 4) if os.path.realpath(path) == str(new)
                else (0, 144, 1))

    monkeypatch.setattr(codex_runtime_module, "codex_version", version)
    assert codex_runtime_module.resolve_codex_bin() == str(current)
    assert probed == [str(old)]
    assert codex_runtime_module.resolve_codex_bin() == str(current)
    assert probed == [str(old)]

    current.unlink()
    current.symlink_to(new)
    assert codex_runtime_module.resolve_codex_bin() == str(current)
    assert probed == [str(old), str(new)]


def test_codex_config_defaults_use_only_top_level_toml_keys(
        monkeypatch, tmp_path):
    config = tmp_path / "config.toml"
    config.write_text(
        'model = "gpt-top"\nmodel_reasoning_effort = "high"\n'
        'web_search = "live"\n\n'
        '[profiles.work]\nmodel = "gpt-nested"\n'
        'model_reasoning_effort = "low"\nservice_tier = "fast"\n'
        'web_search = "cached"\n')
    monkeypatch.setattr(codex_sessions_module, "_CONFIG", str(config))

    assert codex_sessions_module.codex_model() == "gpt-top"
    assert codex_sessions_module.codex_effort() == "high"
    assert codex_sessions_module.codex_fast_enabled() is False
    assert codex_sessions_module.codex_web_search() == "live"


def test_codex_handle_has_no_retired_model_or_effort_fallback(tmp_path):
    handle = CodexHandle(_Cfg(), codex_home=str(tmp_path))

    assert codex_sessions_module.codex_model(
        codex_home=str(tmp_path)) == ""
    assert codex_sessions_module.codex_effort(
        codex_home=str(tmp_path)) == ""
    assert handle.model is None
    assert handle.effort is None
    assert handle.applied_effort is None


def test_codex_thread_settings_update_uses_official_01441_shapes(monkeypatch, tmp_path):
    async def catalog(**_kwargs):
        return [{"id": "gpt-after", "service_tiers": [{"id": "priority"}]}]

    monkeypatch.setattr(codex_handle_module, "codex_catalog", catalog)
    async def run():
        handle = CodexHandle(_Cfg(), codex_home=str(tmp_path))
        handle.thread_id = "thread-settings"
        handle.model = "gpt-before"
        handle.effort = "high"
        requests = []

        async def request(method, params=None):
            requests.append((method, params))
            if method == "permissionProfile/list":
                return {"data": [{
                    "id": ":danger-full-access",
                    "description": "Full access",
                    "allowed": True,
                }]}
            return {}

        handle._request = request
        await handle.set_permission_mode("on-request")
        await handle.set_permission_profile(":danger-full-access")
        await handle.set_model("gpt-after")
        await handle.set_effort("ultra")
        await handle.set_collaboration_mode("plan")
        await handle.set_service_tier("fast")
        await handle.set_service_tier(None)

        assert requests == [
            ("thread/settings/update", {
                "threadId": "thread-settings", "approvalPolicy": "on-request",
            }),
            ("permissionProfile/list", {
                "cwd": None, "limit": 128,
            }),
            ("thread/settings/update", {
                "threadId": "thread-settings",
                "permissions": ":danger-full-access",
            }),
            ("thread/settings/update", {
                "threadId": "thread-settings", "model": "gpt-after",
            }),
            ("thread/settings/update", {
                "threadId": "thread-settings", "effort": "ultra",
            }),
            ("thread/settings/update", {
                "threadId": "thread-settings",
                "collaborationMode": {
                    "mode": "plan",
                    "settings": {
                        "model": "gpt-after",
                        "developer_instructions": None,
                        "reasoning_effort": "ultra",
                    },
                },
            }),
            ("thread/settings/update", {
                "threadId": "thread-settings", "serviceTier": "priority",
            }),
            ("thread/settings/update", {
                "threadId": "thread-settings", "serviceTier": None,
            }),
        ]
        assert handle.approval == "on-request"
        assert handle.permission_profile == ":danger-full-access"
        assert handle.model == "gpt-after"
        assert handle.effort == "ultra"
        assert handle.collaboration_mode == "plan"
        assert handle.service_tier is None

    asyncio.run(run())


def test_codex_authoritative_thread_settings_restore_after_resume_or_notification():
    async def run():
        handle = CodexHandle(_Cfg())
        handle.model = "stale-model"
        handle.effort = "low"
        handle.approval = "never"
        handle.service_tier = None

        handle._apply_thread_settings({
            "model": "persisted-model",
            "reasoningEffort": "xhigh",
            "approvalPolicy": "on-request",
            "activePermissionProfile": {"id": ":workspace"},
            "serviceTier": "fast",
        })
        assert (handle.model, handle.effort, handle.approval,
                handle.permission_profile, handle.service_tier) == (
            "persisted-model", "xhigh", "on-request", ":workspace", "fast")

        handle.thread_id = "thread-settings"
        await handle._dispatch({
            "method": "thread/settings/updated",
            "params": {
                "threadId": "thread-settings",
                "threadSettings": {
                    "model": "notification-model",
                    "effort": "ultra",
                    "approvalPolicy": "untrusted",
                    "activePermissionProfile": {
                        "id": ":danger-full-access",
                    },
                    "serviceTier": None,
                    "collaborationMode": {
                        "mode": "plan",
                        "settings": {"model": "notification-model"},
                    },
                },
            },
        })
        assert (handle.model, handle.effort, handle.approval,
                handle.permission_profile, handle.service_tier,
                handle.collaboration_mode) == (
            "notification-model", "ultra", "untrusted",
            ":danger-full-access", None, "plan")

    asyncio.run(run())


def test_codex_configured_default_effort_is_bounded_and_scoped_per_cwd(
        monkeypatch):
    async def run():
        handle = CodexHandle(_Cfg(), cwd="/tmp/one")
        calls = []
        now = 0.0
        one = os.path.realpath("/tmp/one")
        two = os.path.realpath("/tmp/two")

        monkeypatch.setattr(
            codex_handle_module.time, "monotonic", lambda: now)

        async def request(method, params=None):
            calls.append((method, params))
            effort = "xhigh" if params["cwd"] == one else None
            return {"config": {"model_reasoning_effort": effort}}

        handle._request = request
        assert await handle.configured_default_effort() == "xhigh"
        assert await handle.configured_default_effort() == "xhigh"
        now = codex_handle_module._CONFIGURED_DEFAULT_EFFORT_CACHE_SECONDS + 1
        assert await handle.configured_default_effort() == "xhigh"
        handle._cwd = "/tmp/two"
        assert await handle.configured_default_effort() is None
        handle._generation += 1
        assert await handle.configured_default_effort() is None
        assert calls == [
            ("config/read", {"cwd": one, "includeLayers": False}),
            ("config/read", {"cwd": one, "includeLayers": False}),
            ("config/read", {"cwd": two, "includeLayers": False}),
            ("config/read", {"cwd": two, "includeLayers": False}),
        ]

    asyncio.run(run())


def test_codex_granular_approval_survives_resume_and_turn_start():
    async def run():
        handle = CodexHandle(_Cfg())
        handle.proc = SimpleNamespace(returncode=None)
        handle.thread_id = "granular-thread"
        handle.permission_profile = ":workspace"
        granular = {"granular": {
            "mcp_elicitations": True,
            "rules": False,
            "sandbox_approval": True,
            "request_permissions": True,
        }}
        handle._apply_thread_settings({"approvalPolicy": granular})
        assert handle.approval == "on-request"
        assert handle.approval_policy == granular

        requests = []

        async def request(method, params=None):
            requests.append((method, params))
            return {"turn": {"id": "granular-turn"}}

        handle._request = request
        await handle.query("keep granular")
        assert requests[-1][1]["approvalPolicy"] == granular
        assert requests[-1][1]["permissions"] == ":workspace"

    asyncio.run(run())


def test_codex_permission_profile_catalog_is_bounded_and_sanitized():
    async def run():
        handle = CodexHandle(_Cfg(), cwd="/tmp")
        handle.thread_id = "profiles-thread"
        calls = []

        async def request(method, params=None):
            calls.append((method, params))
            return {"data": [
                {
                    "id": ":workspace",
                    "description": "Workspace writes",
                    "allowed": True,
                },
                {"id": "", "description": "invalid", "allowed": True},
                {"id": ":blocked", "description": None, "allowed": False},
            ]}

        handle._request = request
        assert await handle.list_permission_profiles() == [
            {
                "id": ":workspace",
                "description": "Workspace writes",
                "allowed": True,
            },
            {"id": ":blocked", "description": None, "allowed": False},
        ]
        assert calls == [(
            "permissionProfile/list", {"cwd": "/tmp", "limit": 128},
        )]

    asyncio.run(run())


def test_codex_permission_profile_rejects_unknown_or_disallowed_selection():
    async def run():
        handle = CodexHandle(_Cfg(), cwd="/tmp")
        handle.thread_id = "profiles-thread"
        updates = []

        async def request(method, params=None):
            if method == "permissionProfile/list":
                return {"data": [
                    {"id": ":workspace", "allowed": True},
                    {"id": ":blocked", "allowed": False},
                ]}
            updates.append((method, params))
            return {}

        handle._request = request
        for profile in (":blocked", ":unknown"):
            with pytest.raises(ValueError, match="unavailable"):
                await handle.set_permission_profile(profile)
        assert updates == []

    asyncio.run(run())


def test_codex_permission_profile_one_shot_catalog_uses_requested_cwd(
        monkeypatch):
    async def run():
        calls = []

        async def rpc(method, params, cwd=None):
            calls.append((method, params, cwd))
            return {"data": [{
                "id": ":workspace",
                "description": "Workspace",
                "allowed": True,
            }]}

        monkeypatch.setattr(codex_permissions_module, "codex_rpc", rpc)
        assert await codex_permissions_module.codex_permission_profiles(
            "/tmp/project") == [{
                "id": ":workspace",
                "description": "Workspace",
                "allowed": True,
            }]
        assert calls == [(
            "permissionProfile/list",
            {"cwd": "/tmp/project", "limit": 128},
            "/tmp/project",
        )]

    asyncio.run(run())


def test_codex_web_search_reconnects_same_thread_with_validated_override():
    async def run():
        handle = CodexHandle(_Cfg(), cwd="/tmp/project")
        handle.thread_id = "search-thread"
        reconnects = []

        async def reconnect(resume_id, cwd=None, reason="reconnect"):
            reconnects.append((resume_id, cwd, reason))

        handle.force_reconnect = reconnect
        await handle.set_web_search("live")
        assert handle.web_search_override == "live"
        assert handle.web_search == "live"
        assert reconnects == [(
            "search-thread", "/tmp/project", "web search changed",
        )]
        with pytest.raises(ValueError):
            await handle.set_web_search("future-mode")

        handle.turn_active = True
        with pytest.raises(RuntimeError, match="active"):
            await handle.set_web_search("cached")
        assert handle.web_search == "live"

        work = CodexHandle(_Cfg(), cwd="/tmp/work", work_mode=True)
        work.thread_id = "work-thread"
        work.force_reconnect = reconnect
        await work.set_web_search("live")
        assert work.web_search_override == work.web_search == "live"
        assert reconnects[-1] == ("work-thread", "/tmp/work", "web search changed")

    asyncio.run(run())


def test_codex_web_search_failure_restores_approval_and_profile():
    async def run():
        handle = CodexHandle(_Cfg(), cwd="/tmp/project")
        handle.thread_id = "search-thread"
        handle.proc = SimpleNamespace(returncode=None)
        handle.approval = "on-request"
        handle.permission_profile = ":read-only"
        handle.web_search_override = "cached"
        handle.web_search = "cached"
        reconnects = []

        async def fail_reconnect(
            resume_id, cwd=None, reason="reconnect",
        ):
            assert (resume_id, cwd, reason) == (
                "search-thread", "/tmp/project", "web search changed")
            handle.approval = "never"
            handle.permission_profile = ":danger-full-access"
            handle.proc = None
            raise RuntimeError("replacement resume failed")

        async def restore_connect(**kwargs):
            reconnects.append((
                kwargs,
                handle.approval,
                handle.permission_profile,
                handle.web_search_override,
            ))
            handle.proc = SimpleNamespace(returncode=None)

        handle.force_reconnect = fail_reconnect
        handle.connect = restore_connect
        with pytest.raises(RuntimeError, match="replacement resume failed"):
            await handle.set_web_search("live")

        assert reconnects == [({
            "resume_id": "search-thread",
            "cwd": "/tmp/project",
            "preserve_controls": True,
        }, "on-request", ":read-only", "cached")]
        assert (
            handle.approval,
            handle.permission_profile,
            handle.web_search_override,
            handle.web_search,
        ) == ("on-request", ":read-only", "cached", "cached")

    asyncio.run(run())


def test_codex_force_reconnect_preserves_live_thread_controls():
    async def run():
        handle = CodexHandle(_Cfg(), cwd="/tmp/project")
        handle.thread_id = "resume-thread"
        calls = []

        async def disconnect():
            calls.append(("disconnect",))

        async def connect(**kwargs):
            calls.append(("connect", kwargs))

        handle.disconnect = disconnect
        handle.connect = connect
        await handle.force_reconnect(
            "resume-thread", "/tmp/project", reason="account switch")

        assert calls == [
            ("disconnect",),
            ("connect", {
                "resume_id": "resume-thread",
                "cwd": "/tmp/project",
                "preserve_controls": True,
            }),
        ]

    asyncio.run(run())


def test_codex_force_reconnect_restores_only_same_scope_explicit_effort():
    async def reconnect_case(
        *, resumed_model="gpt-test", resumed_cwd="/tmp/project",
        resumed_effort=None,
    ):
        handle = CodexHandle(_Cfg(), cwd="/tmp/project")
        handle.thread_id = "resume-thread"
        handle.model = "gpt-test"
        handle.effort = "max"
        handle.applied_effort = "max"
        handle.display_effort = "max"
        handle._generation = 7

        async def disconnect():
            return None

        async def connect(**_kwargs):
            handle._generation += 1
            handle.thread_id = "resume-thread"
            handle.model = resumed_model
            handle._cwd = resumed_cwd
            handle.effort = resumed_effort
            handle.applied_effort = resumed_effort
            handle.display_effort = resumed_effort
            handle.display_effort_model = (
                resumed_model if resumed_effort else None)
            handle.display_effort_cwd = (
                os.path.realpath(resumed_cwd) if resumed_effort else None)
            handle.display_effort_generation = (
                handle._generation if resumed_effort else None)

        handle.disconnect = disconnect
        handle.connect = connect
        await handle.force_reconnect(
            "resume-thread", "/tmp/project", reason="daemon replaced")
        return handle

    async def run():
        restored = await reconnect_case()
        assert restored.effort == restored.applied_effort == "max"
        assert restored.display_effort == "max"
        assert restored.display_effort_model == "gpt-test"
        assert restored.display_effort_cwd == os.path.realpath("/tmp/project")
        assert restored.display_effort_generation == 8

        authoritative = await reconnect_case(resumed_effort="high")
        assert authoritative.effort == authoritative.applied_effort == "high"
        assert authoritative.display_effort == "high"

        changed_model = await reconnect_case(resumed_model="gpt-new")
        assert changed_model.effort is None
        assert changed_model.display_effort is None

        changed_cwd = await reconnect_case(resumed_cwd="/tmp/other")
        assert changed_cwd.effort is None
        assert changed_cwd.display_effort is None

    asyncio.run(run())


def test_codex_work_profile_grants_runtime_helper_binary_and_registered_cwd(
        monkeypatch):
    async def run():
        spawned = []

        async def capture(*args, **_kwargs):
            spawned.extend(args)
            raise RuntimeError("captured work profile")

        monkeypatch.setenv("CODEX_HOME", "/home/test/.codex-custom")
        monkeypatch.setattr(
            codex_handle_module, "_resolve_codex_bin", lambda: "/usr/bin/codex")
        monkeypatch.setattr(
            codex_handle_module.asyncio, "create_subprocess_exec", capture)
        cwd = "/home/test/.codex-custom/cc-remote/work/chats/work-1/workspace"
        with pytest.raises(RuntimeError, match="captured work profile"):
            await CodexHandle(_Cfg(), cwd=cwd, work_mode=True).connect()

        stdio_index = spawned.index("/usr/bin/codex")
        assert spawned[stdio_index:stdio_index + 3] == [
            "/usr/bin/codex", "app-server", "--stdio",
        ]
        if os.name == "posix":
            assert spawned[:3] == [
                codex_handle_module.sys.executable,
                codex_handle_module._RLIMIT_EXEC,
                str(codex_handle_module._APP_SERVER_NOFILE_SOFT_LIMIT),
            ]
        overrides = [
            spawned[index + 1]
            for index, value in enumerate(spawned[:-1])
            if value == "-c"
        ]
        assert 'default_permissions="cc_remote_work"' in overrides
        filesystem = next(
            value for value in overrides
            if value.startswith("permissions.cc_remote_work.filesystem="))
        assert '":minimal" = "read"' in filesystem
        assert '"~"' not in filesystem
        assert '"/home/test/.codex-custom/tmp" = "read"' in filesystem
        assert '"/usr/bin/codex" = "read"' in filesystem
        assert f'"{cwd}" = "write"' in filesystem
        assert "permissions.cc_remote_work.network.enabled=false" in overrides

    asyncio.run(run())


def test_codex_work_turn_uses_named_profile_without_legacy_sandbox_policy():
    async def run():
        cwd = "/home/test/.codex/cc-remote/work/chats/work-1/workspace"
        handle = CodexHandle(_Cfg(), cwd=cwd, work_mode=True)
        handle.proc = SimpleNamespace(returncode=None)
        handle.thread_id = "work-thread"
        handle.model = "gpt-work"
        handle.effort = None
        handle.display_effort = codex_models_module.MODEL_DEFAULT_EFFORT
        requests = []

        async def request(method, params=None):
            requests.append((method, params))
            return {"turn": {"id": "work-turn"}}

        handle._request = request
        await handle.query("create a file")

        method, params = requests[-1]
        assert method == "turn/start"
        assert params["cwd"] == cwd
        assert params["approvalPolicy"] == "never"
        assert params["permissions"] == "cc_remote_work"
        assert "effort" not in params
        assert "sandboxPolicy" not in params

    asyncio.run(run())


@pytest.mark.parametrize(
    "work_mode,http_only,web_override,preserve_controls,preserve_profile", [
    (False, False, None, False, True),
    (False, True, None, False, True),
    (False, True, "live", False, True),
    (False, False, "live", False, True),
    (False, False, "live", True, True),
    (False, False, None, True, False),
    (True, False, None, False, True),
])
def test_codex_resume_adopts_native_settings_unless_controls_are_preserved(
        monkeypatch, work_mode, http_only, web_override, preserve_controls,
        preserve_profile):
    class FakeProcess:
        pid = 424243
        returncode = None
        stdin = stdout = stderr = SimpleNamespace()

        async def wait(self):
            self.returncode = 0
            return 0

        def terminate(self):
            self.returncode = 0

        def kill(self):
            self.returncode = 0

    async def run():
        process = FakeProcess()
        repair_calls = []

        def repair_provider_records(**kwargs):
            repair_calls.append(kwargs)
            return SimpleNamespace(
                changed_db_thread_ids=(),
                changed_rollout_thread_ids=(),
                deferred_thread_ids=(),
            )

        monkeypatch.setattr(
            codex_handle_module, "_resolve_codex_bin", lambda: "/usr/bin/codex")
        monkeypatch.setattr(
            codex_handle_module,
            "_oversized_desktop_openai_resume_requires_http",
            lambda _sid: http_only,
        )
        monkeypatch.setattr(
            codex_handle_module.asyncio, "create_subprocess_exec",
            lambda *_args, **_kwargs: asyncio.sleep(0, result=process))
        monkeypatch.setattr(
            codex_handle_module,
            "repair_http_provider_records",
            repair_provider_records,
        )
        monkeypatch.setattr(
            codex_handle_module,
            "canonical_thread_provider_is_restored",
            lambda _sid: True,
        )
        monkeypatch.setattr(codex_handle_module.os, "killpg", lambda *_args: None)
        handle = CodexHandle(_Cfg(), work_mode=work_mode)
        if preserve_controls:
            handle.approval = "never"
            handle.permission_profile = ":danger-full-access"
        if web_override:
            handle.web_search_override = web_override
            handle.web_search = web_override
        calls = []

        async def idle(*_args):
            await asyncio.Event().wait()

        async def request(method, params=None):
            calls.append((method, params))
            if method == "initialize":
                return {"userAgent": "codex_cli_rs/0.144.6 (test)"}
            if method == "skills/list":
                return _WORK_SKILLS_RESPONSE
            if method == "config/read":
                return _WORK_CONFIG_RESPONSE
            if method == "thread/resume":
                return {
                    "thread": {"id": "resume-thread"},
                    "model": "persisted-model",
                    "reasoningEffort": "ultra",
                    "approvalPolicy": "on-request",
                    "activePermissionProfile": {
                        "id": (
                            "cc_remote_work" if work_mode else ":workspace"
                        ),
                    },
                    "serviceTier": "fast",
                }
            raise AssertionError(method)

        handle._read_loop = idle
        handle._drain_stderr = idle
        handle._request = request
        handle._notify = lambda *_args, **_kwargs: asyncio.sleep(0)
        await handle.connect(
            resume_id="resume-thread",
            cwd="/tmp",
            preserve_controls=preserve_controls,
            preserve_permission_profile=preserve_profile,
        )

        expected_resume = {
            "threadId": "resume-thread", "cwd": "/tmp",
            "excludeTurns": True,
        }
        if http_only:
            expected_resume["modelProvider"] = (
                codex_handle_module._OPENAI_HTTP_RESUME_PROVIDER_ID)
        if preserve_controls:
            expected_resume["approvalPolicy"] = "never"
            if preserve_profile:
                expected_resume["permissions"] = ":danger-full-access"
        if work_mode:
            expected_resume.update({
                "baseInstructions": WORK_BASE_INSTRUCTIONS,
                "developerInstructions": WORK_DEVELOPER_INSTRUCTIONS,
                "personality": "none",
                "config": _expected_work_config(),
                "permissions": "cc_remote_work",
                "approvalPolicy": "never",
            })
        else:
            code_config = codex_handle_module._code_thread_config(
                http_only_resume=http_only,
                web_search=web_override,
            )
            if code_config is not None:
                expected_resume["config"] = code_config
        resume_call = next(call for call in calls if call[0] == "thread/resume")
        assert resume_call == ("thread/resume", expected_resume)
        assert not ({
            "sandbox", "sandboxPolicy", "approvalsReviewer",
        } & resume_call[1].keys())
        if not work_mode and not web_override and not http_only:
            assert not ({"config", "personality"} & resume_call[1].keys())
        assert (handle.model, handle.effort, handle.approval,
                handle.permission_profile, handle.service_tier) == (
            "persisted-model", "ultra",
            "never" if preserve_controls else "on-request",
            (
                "cc_remote_work" if work_mode
                else ":danger-full-access"
                if preserve_controls and preserve_profile
                else ":workspace"
            ),
            "fast",
        )
        await handle.disconnect()
        assert bool(repair_calls) is http_only

    asyncio.run(run())


def test_http_provider_guard_runs_after_every_persisting_request(monkeypatch):
    async def run():
        handle = CodexHandle(_Cfg())
        handle._http_provider_root_id = "root-thread"
        handle.thread_id = "root-thread"
        restored = []

        async def restore(**kwargs):
            restored.append(kwargs)

        async def send(message):
            handle._pending[message["id"]].set_result({"ok": True})

        monkeypatch.setattr(handle, "_restore_http_provider_state", restore)
        monkeypatch.setattr(handle, "_send", send)

        for method in sorted(
            codex_handle_module._HTTP_PROVIDER_PERSISTING_METHODS
        ):
            await handle._request(method, {"threadId": "root-thread"})
        await handle._request(
            "thread/read",
            {"threadId": "root-thread", "includeTurns": False},
        )

        assert restored == [
            {} for _ in codex_handle_module._HTTP_PROVIDER_PERSISTING_METHODS
        ]

    asyncio.run(run())


def test_http_provider_guard_isolated_to_explicit_codex_home(
    tmp_path, monkeypatch,
):
    async def run():
        codex_home = tmp_path / "codex-stack"
        handle = CodexHandle(_Cfg(), codex_home=str(codex_home))
        handle._http_provider_root_id = "root-thread"
        handle.thread_id = "child-thread"
        repair_calls = []
        restored_calls = []

        def repair(**kwargs):
            repair_calls.append(kwargs)
            return SimpleNamespace(
                changed_db_thread_ids=(),
                changed_rollout_thread_ids=(),
                deferred_thread_ids=(),
            )

        def restored(thread_id, **kwargs):
            restored_calls.append((thread_id, kwargs))
            return True

        monkeypatch.setattr(
            codex_handle_module, "repair_http_provider_records", repair)
        monkeypatch.setattr(
            codex_handle_module,
            "canonical_thread_provider_is_restored",
            restored,
        )

        await handle._restore_http_provider_state(
            include_descendants=True, strict=True)

        resolved_home = str(codex_home.resolve())
        assert repair_calls == [{
            "apply": True,
            "roots": {"root-thread"},
            "include_thread_ids": {"root-thread", "child-thread"},
            "codex_home": resolved_home,
            "journal_dir": str(
                codex_home.resolve()
                / ".cc-remote-provider-repair-journal"),
        }]
        assert restored_calls == [(
            "root-thread", {"codex_home": resolved_home})]

    asyncio.run(run())


def test_http_provider_guard_runs_for_late_persisting_notification(monkeypatch):
    async def run():
        handle = CodexHandle(_Cfg())
        handle._http_provider_root_id = "root-thread"
        handle.thread_id = "root-thread"
        restored = []

        async def restore(**kwargs):
            restored.append(kwargs)

        monkeypatch.setattr(handle, "_restore_http_provider_state", restore)
        await handle._dispatch({
            "method": "thread/status/changed",
            "params": {
                "threadId": "root-thread",
                "status": {"type": "idle"},
            },
        })

        assert restored == [{}]

    asyncio.run(run())


def test_http_provider_delayed_repair_stops_cleanly(monkeypatch):
    async def run():
        handle = CodexHandle(_Cfg())
        handle._http_provider_root_id = "root-thread"
        calls = []

        async def restore(**kwargs):
            calls.append(kwargs)

        monkeypatch.setattr(handle, "_restore_http_provider_state", restore)
        handle._schedule_http_provider_descendant_repair()
        tasks = set(handle._http_provider_repair_tasks)
        assert len(tasks) == 3

        handle._http_provider_repair_stop.set()
        await asyncio.gather(*tasks)

        assert calls == []
        assert handle._http_provider_repair_tasks == set()

    asyncio.run(run())


def test_codex_legacy_resume_rejects_oversized_rollout_before_request(
        monkeypatch, tmp_path):
    class FakeProcess:
        pid = 424245
        returncode = None
        stdin = stdout = stderr = SimpleNamespace()

        async def wait(self):
            self.returncode = 0
            return 0

        def terminate(self):
            self.returncode = 0

        def kill(self):
            self.returncode = 0

    async def run():
        process = FakeProcess()
        rollout = tmp_path / "large.jsonl"
        with rollout.open("wb") as stream:
            stream.seek(codex_handle_module._PROXY_MESSAGE_MAX)
            stream.write(b"\n")
        monkeypatch.setattr(
            codex_handle_module, "_resolve_codex_bin", lambda: "/usr/bin/codex")
        monkeypatch.setattr(
            codex_handle_module, "codex_rollout_path", lambda _sid: str(rollout))
        monkeypatch.setattr(
            codex_handle_module.asyncio, "create_subprocess_exec",
            lambda *_args, **_kwargs: asyncio.sleep(0, result=process))
        monkeypatch.setattr(codex_handle_module.os, "killpg", lambda *_args: None)

        handle = CodexHandle(_Cfg())
        calls = []

        async def idle(*_args):
            await asyncio.Event().wait()

        async def request(method, params=None):
            calls.append((method, params))
            if method == "initialize":
                return {"userAgent": "codex_cli_rs/0.144.5 (test)"}
            raise AssertionError(method)

        handle._read_loop = idle
        handle._drain_stderr = idle
        handle._request = request
        handle._notify = lambda *_args, **_kwargs: asyncio.sleep(0)
        with pytest.raises(RuntimeError, match="不支持超长会话的轻量恢复"):
            await handle.connect(resume_id="large-thread", cwd="/tmp")
        assert [method for method, _params in calls] == ["initialize"]
        assert handle.proc is None

    asyncio.run(run())


@pytest.mark.parametrize("work_mode,web_override", [
    (False, None),
    (False, "live"),
    (True, None),
])
def test_codex_fresh_thread_persists_all_first_turn_settings_before_return(
        monkeypatch, work_mode, web_override):
    class FakeProcess:
        pid = 424244
        returncode = None
        stdin = stdout = stderr = SimpleNamespace()

        async def wait(self):
            self.returncode = 0
            return 0

        def terminate(self):
            self.returncode = 0

        def kill(self):
            self.returncode = 0

    async def run():
        process = FakeProcess()
        monkeypatch.setattr(
            codex_handle_module, "_resolve_codex_bin", lambda: "/usr/bin/codex")
        monkeypatch.setattr(
            codex_handle_module.asyncio, "create_subprocess_exec",
            lambda *_args, **_kwargs: asyncio.sleep(0, result=process))
        monkeypatch.setattr(codex_handle_module.os, "killpg", lambda *_args: None)

        handle = CodexHandle(_Cfg(), work_mode=work_mode)
        handle.model = "first-model"
        handle.effort = "ultra"
        handle.applied_effort = "ultra"
        handle.approval = "on-request"
        handle.permission_profile = (
            "cc_remote_work" if work_mode else ":danger-full-access")
        handle.collaboration_mode = "plan"
        handle.service_tier = "fast"
        if web_override:
            handle.web_search_override = web_override
            handle.web_search = web_override
        calls = []

        async def idle(*_args):
            await asyncio.Event().wait()

        async def request(method, params=None):
            calls.append((method, params))
            if method == "initialize":
                return {"userAgent": "codex_cli_rs/0.144.6 (test)"}
            if method == "skills/list":
                return _WORK_SKILLS_RESPONSE
            if method == "config/read":
                return _WORK_CONFIG_RESPONSE
            if method == "thread/start":
                return {
                    "thread": {"id": "fresh-thread"},
                    "model": "first-model",
                    "reasoningEffort": "low",
                    "approvalPolicy": "on-request",
                    "activePermissionProfile": {
                        "id": handle.permission_profile,
                    },
                    "serviceTier": "priority",
                }
            if method == "thread/settings/update":
                await handle._dispatch({
                    "method": "thread/settings/updated",
                    "params": {
                        "threadId": "fresh-thread",
                        "threadSettings": {
                            "model": "first-model",
                            "effort": "ultra",
                            "approvalPolicy": "on-request",
                            "activePermissionProfile": {
                                "id": handle.permission_profile,
                            },
                            "serviceTier": "priority",
                            "collaborationMode": {
                                "mode": "plan",
                                "settings": {"model": "first-model"},
                            },
                        },
                    },
                })
                return {}
            raise AssertionError(method)

        handle._read_loop = idle
        handle._drain_stderr = idle
        handle._request = request
        handle._notify = lambda *_args, **_kwargs: asyncio.sleep(0)
        await handle.connect(cwd="/tmp")

        expected_start = {
            "cwd": "/tmp",
            "approvalPolicy": "on-request",
            "serviceTier": "fast",
            "model": "first-model",
            "permissions": (
                "cc_remote_work" if work_mode else ":danger-full-access"),
        }
        if work_mode:
            expected_start.update({
                "baseInstructions": WORK_BASE_INSTRUCTIONS,
                "developerInstructions": WORK_DEVELOPER_INSTRUCTIONS,
                "personality": "none",
                "config": _expected_work_config(),
                "permissions": "cc_remote_work",
            })
        elif web_override:
            expected_start["config"] = {"web_search": web_override}
        start_call = next(call for call in calls if call[0] == "thread/start")
        assert start_call == ("thread/start", expected_start)
        discovery_methods = [
            call for call in calls
            if call[0] in {"skills/list", "config/read"}
        ]
        if work_mode:
            assert discovery_methods == [
                ("skills/list", {"cwds": ["/tmp"], "forceReload": True}),
                ("config/read", {"cwd": "/tmp", "includeLayers": False}),
            ]
        else:
            # Code must keep the native process/config path byte-for-byte: no
            # Work inventory RPC and no thread-level config overlay.
            assert discovery_methods == []
        assert not ({
            "sandbox", "sandboxPolicy", "approvalsReviewer",
        } & start_call[1].keys())
        if not work_mode and not web_override:
            assert not ({"config", "personality"} & start_call[1].keys())
        settings_call = next(
            call for call in calls if call[0] == "thread/settings/update")
        assert settings_call == ("thread/settings/update", {
            "threadId": "fresh-thread",
            "collaborationMode": {
                "mode": "plan",
                "settings": {
                    "model": "first-model",
                    "developer_instructions": (
                        WORK_DEVELOPER_INSTRUCTIONS if work_mode else None),
                    "reasoning_effort": "ultra",
                },
            },
            "effort": "ultra",
            "permissions": (
                "cc_remote_work" if work_mode else ":danger-full-access"),
        })
        assert (handle.model, handle.effort, handle.approval,
                handle.permission_profile, handle.collaboration_mode,
                handle.service_tier) == (
            "first-model", "ultra",
            "on-request",
            "cc_remote_work" if work_mode else ":danger-full-access",
            "plan", "priority")
        await handle.disconnect()

    asyncio.run(run())


@pytest.mark.parametrize("work_mode,web_override", [
    (False, "live"),
    (True, None),
])
def test_codex_ephemeral_fork_replaces_coding_prompt_only_for_work(
        monkeypatch, work_mode, web_override):
    class FakeProcess:
        pid = 424245
        returncode = None
        stdin = stdout = stderr = SimpleNamespace()

        async def wait(self):
            self.returncode = 0
            return 0

        def terminate(self):
            self.returncode = 0

        def kill(self):
            self.returncode = 0

    async def run():
        process = FakeProcess()
        monkeypatch.setattr(
            codex_handle_module, "_resolve_codex_bin", lambda: "/usr/bin/codex")
        monkeypatch.setattr(
            codex_handle_module.asyncio, "create_subprocess_exec",
            lambda *_args, **_kwargs: asyncio.sleep(0, result=process))
        monkeypatch.setattr(codex_handle_module.os, "killpg", lambda *_args: None)

        handle = CodexHandle(_Cfg(), work_mode=work_mode)
        if web_override:
            handle.web_search_override = web_override
            handle.web_search = web_override
        calls = []

        async def idle(*_args):
            await asyncio.Event().wait()

        async def request(method, params=None):
            calls.append((method, params))
            if method == "initialize":
                return {"userAgent": "codex_cli_rs/0.144.6 (test)"}
            if method == "skills/list":
                return _WORK_SKILLS_RESPONSE
            if method == "config/read":
                return _WORK_CONFIG_RESPONSE
            if method == "thread/fork":
                return {"thread": {"id": "forked-thread"}}
            raise AssertionError(method)

        handle._read_loop = idle
        handle._drain_stderr = idle
        handle._request = request
        handle._notify = lambda *_args, **_kwargs: asyncio.sleep(0)
        await handle.connect(
            resume_id="parent-thread", cwd="/tmp", fork=True)

        expected_fork = {
            "threadId": "parent-thread",
            "ephemeral": True,
            "cwd": "/tmp",
            "approvalPolicy": "never",
            "excludeTurns": True,
        }
        if work_mode:
            expected_fork.update({
                "baseInstructions": WORK_BASE_INSTRUCTIONS,
                "developerInstructions": WORK_DEVELOPER_INSTRUCTIONS,
                "personality": "none",
                "config": _expected_work_config(),
                "permissions": "cc_remote_work",
            })
        elif web_override:
            expected_fork["config"] = {"web_search": web_override}
        fork_call = next(call for call in calls if call[0] == "thread/fork")
        assert fork_call == ("thread/fork", expected_fork)
        await handle.disconnect()

    asyncio.run(run())


def test_codex_model_change_emits_app_server_adjusted_effort(tmp_path):
    async def run():
        machine, transport = _mk_machine()
        ctx = _mk_ctx("codex-model", "codex-model")
        handle = CodexHandle(_Cfg(), codex_home=str(tmp_path))
        handle.thread_id = "codex-model"
        handle.model = "gpt-before"
        handle.effort = "ultra"
        handle._reader = asyncio.create_task(asyncio.Event().wait())
        ctx.sdk = handle
        ctx.engine = "codex"
        ctx.announced_effort = "ultra"
        machine.sessions[ctx.key] = ctx

        async def request(method, params=None):
            assert (method, params) == ("thread/settings/update", {
                "threadId": "codex-model", "model": "gpt-after",
            })
            await handle._dispatch({
                "method": "thread/settings/updated",
                "params": {
                    "threadId": "codex-model",
                    "threadSettings": {
                        "model": "gpt-provider-fallback",
                        "effort": "max",
                        "approvalPolicy": "never",
                        "serviceTier": None,
                    },
                },
            })
            return {}

        handle._request = request
        await machine._handle_set_model(SimpleNamespace(
            sid="codex-model", model="gpt-after"))

        assert handle.model == "gpt-provider-fallback"
        assert handle.effort == "max"
        assert [(event.type, getattr(event, "model", None),
                 getattr(event, "effort", None))
                for event in transport.sent] == [
            ("model", "gpt-provider-fallback", None),
            ("effort", None, "max"),
            ("fast", None, None),
        ]
        handle._reader.cancel()
        await asyncio.gather(handle._reader, return_exceptions=True)

    asyncio.run(run())


async def _dispatch_request(handle: CodexHandle, method: str, params) -> dict:
    sent: list[dict] = []

    async def send(message: dict) -> None:
        sent.append(message)

    handle._send = send  # type: ignore[method-assign]
    await handle._dispatch({
        "jsonrpc": "2.0", "id": 7, "method": method, "params": params,
    })
    if handle._server_request_tasks:
        await asyncio.gather(*list(handle._server_request_tasks))
    assert len(sent) == 1
    return sent[0]


def test_codex_approval_does_not_block_stdout_response_dispatch():
    async def run():
        started = asyncio.Event()
        release = asyncio.Event()

        async def approve(_method, _params):
            started.set()
            await release.wait()
            return "accept"

        handle = CodexHandle(_Cfg(), approval_callback=approve)
        handle.approval = "on-request"
        sent = []

        async def send(message):
            sent.append(message)

        handle._send = send
        await handle._dispatch({
            "jsonrpc": "2.0", "id": 7,
            "method": "item/commandExecution/requestApproval",
            "params": {"command": "true"},
        })
        await asyncio.wait_for(started.wait(), timeout=1)

        # The approval is still waiting for the user, but the sole reader can
        # already dispatch an unrelated response (not deadlock behind it).
        pending = asyncio.get_running_loop().create_future()
        handle._pending[99] = pending
        await handle._dispatch({"jsonrpc": "2.0", "id": 99, "result": {"ok": True}})
        assert await asyncio.wait_for(pending, timeout=1) == {"ok": True}

        release.set()
        await asyncio.gather(*list(handle._server_request_tasks))
        assert sent[-1] == {
            "jsonrpc": "2.0", "id": 7,
            "result": {"decision": "accept"},
        }

    asyncio.run(run())


def test_codex_server_request_tasks_are_capped_and_fail_closed(monkeypatch):
    async def run():
        release = asyncio.Event()

        async def approve(_method, _params):
            await release.wait()
            return "accept"

        monkeypatch.setattr(codex_handle_module, "_MAX_SERVER_REQUEST_TASKS", 2)
        handle = CodexHandle(_Cfg(), approval_callback=approve)
        handle.approval = "on-request"
        sent = []

        async def send(message):
            sent.append(message)

        handle._send = send
        for rid in (1, 2, 3):
            await handle._dispatch({
                "jsonrpc": "2.0", "id": rid,
                "method": "item/commandExecution/requestApproval",
                "params": {"command": "true"},
            })

        assert len(handle._server_request_tasks) == 2
        assert sent == [{
            "jsonrpc": "2.0", "id": 3,
            "result": {"decision": "decline"},
        }]

        release.set()
        await asyncio.gather(*list(handle._server_request_tasks))

    asyncio.run(run())


@pytest.mark.parametrize("decision", [
    "accept", "acceptForSession", "decline", "cancel",
])
def test_current_codex_approval_schema_returns_exact_decision(decision):
    async def run():
        calls = []

        async def approve(method, params):
            calls.append((method, params))
            return decision

        handle = CodexHandle(_Cfg(), approval_callback=approve)
        handle.approval = "on-request"
        response = await _dispatch_request(
            handle,
            "item/commandExecution/requestApproval",
            {"threadId": "t", "turnId": "u", "itemId": "i",
             "command": "rm -rf build", "cwd": "/tmp"},
        )
        assert response == {
            "jsonrpc": "2.0", "id": 7,
            "result": {"decision": decision},
        }
        assert calls and calls[0][0] == "item/commandExecution/requestApproval"

    asyncio.run(run())


@pytest.mark.parametrize(("decision", "legacy"), [
    ("accept", "approved"),
    ("acceptForSession", "approved_for_session"),
    ("decline", "denied"),
    ("cancel", "abort"),
])
def test_legacy_codex_approval_schema_maps_decisions(decision, legacy):
    async def run():
        async def approve(_method, _params):
            return decision

        handle = CodexHandle(_Cfg(), approval_callback=approve)
        handle.approval = "untrusted"
        response = await _dispatch_request(
            handle, "applyPatchApproval",
            {"callId": "call", "fileChanges": {"x.py": {}}},
        )
        assert response["result"] == {"decision": legacy}

    asyncio.run(run())


def test_never_policy_and_unknown_requests_fail_closed():
    async def run():
        called = False

        async def should_not_run(_method, _params):
            nonlocal called
            called = True
            return "accept"

        handle = CodexHandle(_Cfg(), approval_callback=should_not_run)
        handle.approval = "never"
        current = await _dispatch_request(
            handle, "item/fileChange/requestApproval",
            {"threadId": "t", "turnId": "u", "itemId": "i"},
        )
        assert current["result"] == {"decision": "decline"}
        legacy = await _dispatch_request(
            handle, "execCommandApproval", {"callId": "c", "command": ["id"]},
        )
        assert legacy["result"] == {"decision": "denied"}
        assert called is False

        # Unknown server requests are rejected before the approval callback, even
        # under an interactive policy. They can never masquerade as an approvable
        # command and gain a user-driven allow response.
        handle.approval = "on-request"
        unknown = await _dispatch_request(handle, "account/deleteEverything", {})
        assert unknown["error"]["code"] == -32601
        assert "unsupported server request" in unknown["error"]["message"]
        assert called is False

    asyncio.run(run())


def test_codex_approval_timeout_declines(monkeypatch):
    async def run():
        monkeypatch.setattr(codex_handle_module, "_APPROVAL_TIMEOUT", 0.01)
        machine, transport = _mk_machine()
        ctx = _mk_ctx("codex-timeout", "codex-timeout")
        ctx.engine = "codex"
        handle = CodexHandle(_Cfg())
        ctx.sdk = handle
        machine.sessions[ctx.key] = ctx
        handle.approval_callback = (
            lambda method, params: machine._on_codex_approval(
                ctx, method, params))
        handle.approval = "on-request"
        response = await _dispatch_request(
            handle, "item/commandExecution/requestApproval",
            {"threadId": "t", "turnId": "u", "itemId": "i"},
        )
        assert response["result"] == {"decision": "decline"}
        assert any(message.type == "ask_user" for message in transport.sent)
        assert ctx.pending_asks == {}

    asyncio.run(run())


def test_machine_codex_approval_uses_ask_user_choices():
    async def run():
        machine, _ = _mk_machine()
        ctx = _mk_ctx("codex-1", "codex-1")
        ctx.engine = "codex"
        captured = []
        answers = iter(["允许一次", "本会话允许", "拒绝", "取消", "unexpected"])

        async def ask(_ctx, question, options):
            captured.append((question, options))
            return next(answers)

        machine._on_ask = ask  # type: ignore[method-assign]
        decisions = []
        for _ in range(5):
            decisions.append(await machine._on_codex_approval(
                ctx, "item/commandExecution/requestApproval",
                {"command": "git clean -fd", "cwd": "/work", "reason": "cleanup"},
            ))
        assert decisions == [
            "accept", "acceptForSession", "decline", "cancel", "decline",
        ]
        assert [o["label"] for o in captured[0][1]] == [
            "允许一次", "本会话允许", "拒绝", "取消",
        ]
        assert "git clean -fd" in captured[0][0]
        assert "目录：/work" in captured[0][0]

    asyncio.run(run())


def test_machine_claude_tool_permission_allows_or_denies_once():
    async def run():
        machine, _ = _mk_machine()
        ctx = _mk_ctx("claude-1", "claude-1")
        captured = []
        answers = iter(["允许一次", "拒绝"])

        async def ask(_ctx, question, options):
            captured.append((question, options))
            return next(answers)

        machine._on_ask = ask  # type: ignore[method-assign]
        context = SimpleNamespace(suggestions=[object()])
        allowed = await machine._on_claude_tool_permission(
            ctx, "Bash", {"command": "git status"}, context)
        denied = await machine._on_claude_tool_permission(
            ctx, "Write", {"file_path": "/tmp/a"}, context)

        assert isinstance(allowed, PermissionResultAllow)
        assert isinstance(denied, PermissionResultDeny)
        assert [o["label"] for o in captured[0][1]] == ["允许一次", "拒绝"]
        assert "Bash" in captured[0][0] and "git status" in captured[0][0]

    asyncio.run(run())


def test_machine_claude_ask_user_question_preserves_input_and_collects_answers():
    async def run():
        machine, transport = _mk_machine()
        ctx = _mk_ctx("claude-question", "claude-question")
        ctx.state = "running"
        ctx.active_msg_id = "claude-question-turn"
        machine.sessions[ctx.key] = ctx
        tool_input = {
            "questions": [
                {
                    "question": "Which target?",
                    "header": "Target",
                    "options": [
                        {"label": "Mac", "description": "Local wrapper"},
                        {"label": "Linux", "description": "Remote wrapper"},
                    ],
                    "multiSelect": False,
                },
                {
                    "question": "Which checks?",
                    "header": "Checks",
                    "options": [
                        {"label": "Tests", "description": "Run tests"},
                        {"label": "Lint", "description": "Run lint"},
                    ],
                    "multiSelect": True,
                },
            ],
            "preview": "preserve-this-unknown-sdk-field",
        }
        task = asyncio.create_task(machine._on_claude_tool_permission(
            ctx, "AskUserQuestion", tool_input, SimpleNamespace(suggestions=[])))

        while not ctx.pending_asks:
            await asyncio.sleep(0)
        first_id = next(iter(ctx.pending_asks))
        first_event = next(
            message for message in transport.sent
            if message.type == "ask_user" and message.ask_id == first_id)
        assert first_event.header == "Target"
        assert first_event.multi_select is False
        assert first_event.allow_text is True
        assert [option["label"] for option in first_event.options] == ["Mac", "Linux"]
        assert len(first_event.questions) == 2
        assert first_event.questions[1].header == "Checks"
        assert first_event.questions[1].multi_select is True
        assert first_event.questions[1].allow_text is True
        # A stale single-page client must not advance a native batch.
        partial = await machine._handle_answer_question(AnswerQuestion(
            sid=ctx.key, ask_id=first_id, answer="Windows", client_id="client-1"))
        assert partial.code == "bad_prompt"
        assert not task.done()
        assert await machine._handle_answer_question(AnswerQuestion(
            sid=ctx.key,
            ask_id=first_id,
            answers=["Windows", ["Tests", "Custom audit"]],
            client_id="client-1",
        )) is None

        result = await task
        assert isinstance(result, PermissionResultAllow)
        assert result.updated_input == {
            **tool_input,
            "answers": {
                "Which target?": "Windows",
                "Which checks?": ["Tests", "Custom audit"],
            },
        }
        assert not any(
            message.type == "ask_user"
            and [option["label"] for option in message.options] == ["允许一次", "拒绝"]
            for message in transport.sent
        )
        receipts = [
            message for message in transport.sent
            if isinstance(message, StateEvent)
            and message.detail == "回答已收到，正在等待 Claude 继续。"
        ]
        assert len(receipts) == 1
        assert receipts[0].msg_id == "claude-question-turn"
        assert ctx.claude_progress_notice_active is True

    asyncio.run(run())


def test_machine_duplicate_answer_returns_correlated_error_to_second_client():
    async def run():
        machine, transport = _mk_machine()
        ctx = _mk_ctx("claude-question", "claude-question")
        machine.sessions[ctx.key] = ctx
        task = asyncio.create_task(machine._on_ask(
            ctx, "Choose", [{"label": "A"}, {"label": "B"}],
        ))
        while not ctx.pending_asks:
            await asyncio.sleep(0)
        ask_id = next(iter(ctx.pending_asks))
        first = SimpleNamespace(
            sid=ctx.key, ask_id=ask_id, answer="A",
            cmd_id="cmd-first", client_id="client-first",
        )
        second = SimpleNamespace(
            sid=ctx.key, ask_id=ask_id, answer="B",
            cmd_id="cmd-second", client_id="client-second",
        )
        assert await machine._handle_answer_question(first) is None
        duplicate = await machine._handle_answer_question(second)
        assert duplicate.type == "error"
        assert duplicate.request_id == "cmd-second"
        assert duplicate.to == "client-second"
        assert await task == "A"
        assert any(message.type == "ask_user_closed" for message in transport.sent)

    asyncio.run(run())


def test_claude_sdk_permission_callback_fails_closed_without_bridge():
    async def run():
        result = await SdkHandle(_Cfg())._can_use_tool(
            "Bash", {"command": "rm -rf /tmp/x"}, SimpleNamespace())
        assert isinstance(result, PermissionResultDeny)

    asyncio.run(run())


def test_codex_goal_rpc_uses_official_thread_api():
    async def run():
        handle = CodexHandle(_Cfg())
        handle.thread_id = "thread-1"
        requests = []

        async def request(method, params=None):
            requests.append((method, params))
            if method.endswith("/get"):
                return {"goal": None}
            if method.endswith("/set"):
                return {"goal": {
                    "threadId": "thread-1", "objective": "ship",
                    "status": "active", "tokensUsed": 0,
                    "timeUsedSeconds": 0, "createdAt": 1, "updatedAt": 1,
                    "futureSecret": "must-not-cross-the-wire",
                }}
            return {"cleared": True}

        handle._request = request
        assert await handle.get_goal() is None
        goal = await handle.set_goal(objective="ship", status="active", token_budget=12000)
        assert goal["objective"] == "ship"
        assert goal["engine"] == "codex"
        assert "futureSecret" not in goal
        assert await handle.clear_goal() is True
        assert requests == [
            ("thread/goal/get", {"threadId": "thread-1"}),
            ("thread/goal/set", {"threadId": "thread-1", "objective": "ship", "status": "active", "tokenBudget": 12000}),
            ("thread/goal/clear", {"threadId": "thread-1"}),
        ]

    asyncio.run(run())


def test_goal_wire_model_is_strict_and_shared_by_both_engines():
    base = {
        "threadId": "thread-1", "objective": "finish",
        "status": "active", "engine": "codex", "tokenBudget": None,
        "tokensUsed": 2, "timeUsedSeconds": 3,
        "createdAt": 1, "updatedAt": 2,
    }
    assert ThreadGoal(**base).engine == "codex"
    assert ThreadGoal(**{
        **base, "engine": "claude", "iterations": 4,
        "lastReason": "still working", "setAt": 1.5,
        "tokensAtStart": 10,
    }).iterations == 4
    with pytest.raises(ValidationError):
        ThreadGoal(**{**base, "futureSecret": "must-not-pass"})
    with pytest.raises(ValidationError):
        GoalState(goal={**base, "tokensUsed": True})


def test_codex_goal_notifications_are_sanitized_filtered_and_cleared():
    async def run():
        seen = []

        async def on_goal(goal):
            seen.append(goal)

        handle = CodexHandle(_Cfg(), goal_callback=on_goal)
        handle.thread_id = "thread-1"
        raw_goal = {
            "threadId": "thread-1", "objective": "ship",
            "status": "active", "tokensUsed": 7,
            "timeUsedSeconds": 9, "createdAt": 1, "updatedAt": 2,
            "futureSecret": "must-not-cross-the-wire",
        }
        await handle._dispatch({
            "method": "thread/goal/updated",
            "params": {"threadId": "other-thread", "goal": raw_goal},
        })
        assert seen == []
        assert handle.goal_revision == 0
        assert handle.last_goal_turn_id is None

        await handle._dispatch({
            "method": "thread/goal/updated",
            "params": {"threadId": "thread-1", "turnId": "turn-1",
                       "goal": raw_goal},
        })
        assert seen[0]["engine"] == "codex"
        assert seen[0]["tokensUsed"] == 7
        assert "futureSecret" not in seen[0]
        assert handle.last_goal == seen[0]
        assert handle.goal_revision == 1
        assert handle.last_goal_turn_id == "turn-1"

        await handle._dispatch({
            "method": "thread/goal/cleared",
            "params": {"threadId": "thread-1"},
        })
        assert seen[-1] is None
        assert handle.last_goal is None
        assert handle.goal_revision == 2
        assert handle.last_goal_turn_id is None

    asyncio.run(run())


def test_codex_goal_ignores_late_turn_updates_after_local_replacement(
    monkeypatch,
):
    clock = [100.0]
    monkeypatch.setattr(
        codex_handle_module.time, "monotonic", lambda: clock[0])

    async def run():
        seen = []

        async def on_goal(goal):
            seen.append(goal)

        handle = CodexHandle(_Cfg(), goal_callback=on_goal)
        handle.thread_id = "thread-1"
        old_goal = {
            "threadId": "thread-1", "objective": "old objective",
            "status": "active", "tokensUsed": 20,
            "timeUsedSeconds": 30, "createdAt": 1, "updatedAt": 20,
        }
        replacement = {
            "threadId": "thread-1", "objective": "new objective",
            "status": "active", "tokensUsed": 20,
            "timeUsedSeconds": 31, "createdAt": 1, "updatedAt": 21,
        }
        stale_progress = {
            **old_goal, "status": "active", "tokensUsed": 21,
            "timeUsedSeconds": 34, "createdAt": 1, "updatedAt": 24,
        }
        stale_completion = {
            **old_goal, "status": "complete", "tokensUsed": 22,
            "timeUsedSeconds": 38, "createdAt": 1, "updatedAt": 28,
        }

        async def request(method, params=None):
            if method == "thread/goal/get":
                assert params == {"threadId": "thread-1"}
                return {"goal": old_goal}
            assert (method, params) == (
                "thread/goal/set",
                {
                    "threadId": "thread-1",
                    "objective": "new objective",
                    "status": "active",
                },
            )
            return {"goal": replacement}

        handle._request = request
        assert (await handle.get_goal())["objective"] == "old objective"
        handle.turn_id = "old-turn"
        handle.turn_active = True
        assert (await handle.set_goal(
            objective="new objective", status="active"
        ))["objective"] == "new objective"
        fence = handle._goal_replacement_fence
        assert fence is not None and fence.authoritative

        # A previous turn may drain behind a long-running tool. The replacement
        # boundary is event-driven and must not expire on wall-clock time.
        clock[0] += 60 * 60

        await handle._dispatch({
            "method": "thread/goal/updated",
            "params": {
                "threadId": "thread-1", "turnId": "old-turn",
                "goal": stale_progress,
            },
        })
        await handle._dispatch({
            "method": "thread/goal/updated",
            "params": {
                "threadId": "thread-1", "turnId": "old-turn",
                "goal": stale_completion,
            },
        })

        assert seen == []
        assert handle.last_goal["objective"] == "new objective"
        assert handle.last_goal["status"] == "active"
        assert handle.goal_revision == 0

        current_completion = {
            **replacement, "status": "complete", "updatedAt": 29,
        }
        await handle._dispatch({
            "method": "thread/goal/updated",
            "params": {
                "threadId": "thread-1", "turnId": "replacement-turn",
                "goal": current_completion,
            },
        })
        assert seen[-1]["objective"] == "new objective"
        assert seen[-1]["status"] == "complete"
        assert handle.last_goal == seen[-1]
        assert handle.goal_revision == 1

        # A persisted read is authoritative even when another client restores
        # the exact objective protected by the short-lived local fence.
        async def restored_read(method, params=None):
            assert (method, params) == (
                "thread/goal/get", {"threadId": "thread-1"})
            return {"goal": {**old_goal, "updatedAt": 30}}

        handle._request = restored_read
        assert (await handle.get_goal())["objective"] == "old objective"
        restored_fence = handle._goal_replacement_fence
        assert restored_fence is not None and restored_fence.authoritative
        assert restored_fence.objective == "old objective"
        assert restored_fence.retired_turn_ids == {
            "new objective": {"replacement-turn"},
        }

    asyncio.run(run())


def test_codex_goal_accepts_unowned_shared_daemon_replacement():
    async def run():
        seen = []

        async def on_goal(goal):
            seen.append(goal)

        handle = CodexHandle(_Cfg(), goal_callback=on_goal)
        handle.thread_id = "thread-1"
        old_goal = {
            "threadId": "thread-1", "objective": "old objective",
            "status": "active", "tokensUsed": 10,
            "timeUsedSeconds": 20, "createdAt": 1, "updatedAt": 2,
        }
        external_replacement = {
            **old_goal,
            "objective": "another client's objective",
            "tokensUsed": 0,
            "timeUsedSeconds": 0,
            "updatedAt": 3,
        }

        await handle._dispatch({
            "method": "thread/goal/updated",
            "params": {
                "threadId": "thread-1", "turnId": "old-turn",
                "goal": old_goal,
            },
        })
        await handle._dispatch({
            "method": "thread/goal/updated",
            "params": {
                "threadId": "thread-1", "turnId": "old-continuation",
                "goal": {**old_goal, "tokensUsed": 11, "updatedAt": 2.5},
            },
        })
        await handle._dispatch({
            "method": "thread/goal/updated",
            "params": {
                "threadId": "thread-1", "turnId": "external-turn",
                "goal": external_replacement,
            },
        })

        assert [goal["objective"] for goal in seen] == [
            "old objective", "old objective",
            "another client's objective",
        ]
        assert handle.last_goal == seen[-1]
        assert handle.goal_revision == 3
        external_fence = handle._goal_replacement_fence
        assert external_fence is not None and external_fence.authoritative
        assert external_fence.objective == "another client's objective"
        assert external_fence.current_turn_ids == {"external-turn"}
        assert external_fence.retired_turn_ids == {
            "old objective": {"old-turn", "old-continuation"},
        }

        rapid_replacement = {
            **external_replacement,
            "objective": "rapid third objective",
            "updatedAt": 4,
        }
        await handle._dispatch({
            "method": "thread/goal/updated",
            "params": {
                "threadId": "thread-1", "turnId": "rapid-turn",
                "goal": rapid_replacement,
            },
        })
        rapid_fence = handle._goal_replacement_fence
        assert rapid_fence is not None and rapid_fence.authoritative
        assert rapid_fence.objective == "rapid third objective"
        assert rapid_fence.current_turn_ids == {"rapid-turn"}
        assert rapid_fence.retired_turn_ids == {
            "old objective": {"old-turn", "old-continuation"},
            "another client's objective": {"external-turn"},
        }

        # Another daemon client may restore an older public objective before its
        # original turn drains. The new turn is authoritative; retaining the old
        # turn id still lets us reject only that original generation.
        restored_old_objective = {
            **old_goal, "tokensUsed": 0, "timeUsedSeconds": 0,
            "updatedAt": 5,
        }
        await handle._dispatch({
            "method": "thread/goal/updated",
            "params": {
                "threadId": "thread-1", "turnId": "restored-turn",
                "goal": restored_old_objective,
            },
        })
        assert [goal["objective"] for goal in seen] == [
            "old objective",
            "old objective",
            "another client's objective",
            "rapid third objective",
            "old objective",
        ]
        restored_fence = handle._goal_replacement_fence
        assert restored_fence is not None and restored_fence.authoritative
        assert restored_fence.objective == "old objective"
        assert restored_fence.current_turn_ids == {"restored-turn"}
        assert restored_fence.retired_turn_ids == {
            "old objective": {"old-turn", "old-continuation"},
            "another client's objective": {"external-turn"},
            "rapid third objective": {"rapid-turn"},
        }

        # Turn-owned snapshots from the original Goal stay fenced even though
        # its objective text is current again under a different turn.
        await handle._dispatch({
            "method": "thread/goal/updated",
            "params": {
                "threadId": "thread-1", "turnId": "old-turn",
                "goal": {**old_goal, "tokensUsed": 11, "updatedAt": 6},
            },
        })
        await handle._dispatch({
            "method": "thread/goal/updated",
            "params": {
                "threadId": "thread-1", "turnId": "old-turn",
                "goal": {
                    **old_goal, "status": "usageLimited", "updatedAt": 6.5,
                },
            },
        })
        assert handle._goal_replacement_fence.retired_turn_ids[
            "old objective"
        ] == {"old-turn", "old-continuation"}
        await handle._dispatch({
            "method": "thread/goal/updated",
            "params": {
                "threadId": "thread-1", "turnId": "old-turn",
                "goal": {**old_goal, "tokensUsed": 12, "updatedAt": 6.75},
            },
        })
        await handle._dispatch({
            "method": "thread/goal/updated",
            "params": {
                "threadId": "thread-1", "turnId": "old-turn",
                "goal": {**old_goal, "status": "complete", "updatedAt": 7},
            },
        })
        assert handle._goal_replacement_fence.retired_turn_ids[
            "old objective"
        ] == {"old-continuation"}
        await handle._dispatch({
            "method": "thread/goal/updated",
            "params": {
                "threadId": "thread-1", "turnId": "old-continuation",
                "goal": {**old_goal, "tokensUsed": 12, "updatedAt": 7.5},
            },
        })
        await handle._dispatch({
            "method": "thread/goal/updated",
            "params": {
                "threadId": "thread-1", "turnId": "old-continuation",
                "goal": {**old_goal, "status": "complete", "updatedAt": 7.6},
            },
        })
        assert len(seen) == 5
        assert handle.last_goal["objective"] == "old objective"
        assert handle.last_goal_turn_id == "restored-turn"
        assert handle.goal_revision == 5
        assert handle._goal_replacement_fence.retired_turn_ids == {
            "another client's objective": {"external-turn"},
            "rapid third objective": {"rapid-turn"},
        }

        third_objective = {
            **rapid_replacement,
            "objective": "authoritative read objective",
            "updatedAt": 8,
        }

        async def external_read(method, params=None):
            assert (method, params) == (
                "thread/goal/get", {"threadId": "thread-1"})
            return {"goal": third_objective}

        handle._request = external_read
        assert (await handle.get_goal())["objective"] == (
            "authoritative read objective")
        assert handle.last_goal["objective"] == "authoritative read objective"

        # An explicit set notification is authoritative and may restore the
        # exact objective currently protected as the previous generation.
        await handle._dispatch({
            "method": "thread/goal/updated",
            "params": {
                "threadId": "thread-1", "turnId": None,
                "goal": {**external_replacement, "updatedAt": 9},
            },
        })
        assert len(seen) == 6
        assert handle.last_goal["objective"] == "another client's objective"
        fence = handle._goal_replacement_fence
        assert fence is not None
        assert fence.objective == "another client's objective"
        assert fence.retired_turn_ids == {
            "old objective": {"restored-turn"},
            "another client's objective": {"external-turn"},
            "rapid third objective": {"rapid-turn"},
        }

    asyncio.run(run())


def test_codex_goal_accepts_unbound_turn_owned_restore():
    async def run():
        seen = []

        async def on_goal(goal):
            seen.append(goal)

        handle = CodexHandle(_Cfg(), goal_callback=on_goal)
        handle.thread_id = "thread-1"
        original = {
            "threadId": "thread-1", "objective": "original objective",
            "status": "active", "tokensUsed": 4,
            "timeUsedSeconds": 8, "createdAt": 1, "updatedAt": 2,
        }

        async def get_original(method, params=None):
            assert (method, params) == (
                "thread/goal/get", {"threadId": "thread-1"})
            return {"goal": original}

        handle._request = get_original
        assert (await handle.get_goal())["objective"] == "original objective"
        initial_fence = handle._goal_replacement_fence
        assert initial_fence is not None
        assert initial_fence.current_turn_ids == set()

        intervening = {
            **original, "objective": "intervening objective", "updatedAt": 3,
        }
        await handle._dispatch({
            "method": "thread/goal/updated",
            "params": {
                "threadId": "thread-1", "turnId": "intervening-turn",
                "goal": intervening,
            },
        })
        assert handle.last_goal["objective"] == "intervening objective"
        assert "original objective" not in (
            handle._goal_replacement_fence.retired_turn_ids
        )

        await handle._dispatch({
            "method": "thread/goal/updated",
            "params": {
                "threadId": "thread-1", "turnId": "restored-turn",
                "goal": {**original, "updatedAt": 4},
            },
        })
        assert [goal["objective"] for goal in seen] == [
            "intervening objective", "original objective",
        ]
        assert handle.last_goal_turn_id == "restored-turn"
        restored_fence = handle._goal_replacement_fence
        assert restored_fence is not None and restored_fence.authoritative
        assert restored_fence.objective == "original objective"
        assert restored_fence.current_turn_ids == {"restored-turn"}
        assert restored_fence.retired_turn_ids == {
            "intervening objective": {"intervening-turn"},
        }

    asyncio.run(run())


def test_codex_goal_same_objective_resume_preserves_replacement_fence():
    async def run():
        seen = []

        async def on_goal(goal):
            seen.append(goal)

        handle = CodexHandle(_Cfg(), goal_callback=on_goal)
        handle.thread_id = "thread-1"
        old_goal = {
            "threadId": "thread-1", "objective": "old objective",
            "status": "active", "tokensUsed": 10,
            "timeUsedSeconds": 20, "createdAt": 1, "updatedAt": 2,
        }
        paused_goal = {
            **old_goal, "objective": "current objective", "status": "paused",
            "updatedAt": 3,
        }
        active_goal = {**paused_goal, "status": "active", "updatedAt": 4}

        await handle._dispatch({
            "method": "thread/goal/updated",
            "params": {
                "threadId": "thread-1", "turnId": "old-turn",
                "goal": old_goal,
            },
        })
        await handle._dispatch({
            "method": "thread/goal/updated",
            "params": {
                "threadId": "thread-1", "turnId": "current-turn",
                "goal": paused_goal,
            },
        })
        fence = handle._goal_replacement_fence
        assert fence is not None and fence.authoritative
        assert fence.retired_turn_ids == {"old objective": {"old-turn"}}
        seen.clear()

        async def resume_request(method, params=None):
            assert (method, params) == (
                "thread/goal/set",
                {"threadId": "thread-1", "status": "active"},
            )
            await handle._dispatch({
                "method": "thread/goal/updated",
                "params": {
                    "threadId": "thread-1", "turnId": "old-turn",
                    "goal": {**old_goal, "tokensUsed": 11, "updatedAt": 5},
                },
            })
            assert handle._goal_replacement_fence is fence
            assert handle.last_goal["objective"] == "current objective"
            return {"goal": active_goal}

        handle._request = resume_request
        resumed = await handle.set_goal(status="active")
        assert resumed["objective"] == "current objective"
        assert resumed["status"] == "active"
        assert seen == []
        assert handle._goal_replacement_fence is fence
        assert fence.authoritative
        assert fence.retired_turn_ids == {"old objective": {"old-turn"}}

    asyncio.run(run())


def test_codex_goal_replacement_retires_turn_learned_during_rpc():
    async def run():
        seen = []

        async def on_goal(goal):
            seen.append(goal)

        handle = CodexHandle(_Cfg(), goal_callback=on_goal)
        handle.thread_id = "thread-1"
        old_goal = {
            "threadId": "thread-1", "objective": "old objective",
            "status": "active", "tokensUsed": 10,
            "timeUsedSeconds": 20, "createdAt": 1, "updatedAt": 2,
        }
        replacement = {
            **old_goal, "objective": "new objective", "updatedAt": 3,
        }

        async def request(method, params=None):
            if method == "thread/goal/get":
                assert params == {"threadId": "thread-1"}
                return {"goal": old_goal}
            assert (method, params) == (
                "thread/goal/set",
                {
                    "threadId": "thread-1",
                    "objective": "new objective",
                    "status": "active",
                },
            )
            # The persisted baseline had no turn attribution. Learn the old
            # turn only after the replacement request has started.
            await handle._dispatch({
                "method": "thread/goal/updated",
                "params": {
                    "threadId": "thread-1", "turnId": "old-turn",
                    "goal": {**old_goal, "tokensUsed": 11, "updatedAt": 2.5},
                },
            })
            return {"goal": replacement}

        handle._request = request
        result = await handle.set_goal(
            objective="new objective", status="active")
        assert result["objective"] == "new objective"
        fence = handle._goal_replacement_fence
        assert fence is not None and fence.authoritative
        assert fence.objective == "new objective"
        assert fence.retired_turn_ids == {
            "old objective": {"old-turn"},
        }
        assert len(seen) == 1

        await handle._dispatch({
            "method": "thread/goal/updated",
            "params": {
                "threadId": "thread-1", "turnId": "old-turn",
                "goal": {**old_goal, "status": "complete", "updatedAt": 4},
            },
        })
        assert len(seen) == 1
        assert handle.last_goal["objective"] == "new objective"
        assert handle.last_goal["status"] == "active"
        assert fence.retired_turn_ids == {}

    asyncio.run(run())


def test_codex_goal_replacement_accepts_update_before_lost_response():
    async def run():
        seen = []

        async def on_goal(goal):
            seen.append(goal)

        handle = CodexHandle(_Cfg(), goal_callback=on_goal)
        handle.thread_id = "thread-1"
        old_goal = {
            "threadId": "thread-1", "objective": "old objective",
            "status": "active", "tokensUsed": 20,
            "timeUsedSeconds": 30, "createdAt": 1, "updatedAt": 20,
        }
        replacement = {
            "threadId": "thread-1", "objective": "new objective",
            "status": "active", "tokensUsed": 20,
            "timeUsedSeconds": 31, "createdAt": 1, "updatedAt": 21,
        }

        async def lost_response(method, params=None):
            assert (method, params) == (
                "thread/goal/set",
                {
                    "threadId": "thread-1",
                    "objective": "new objective",
                    "status": "active",
                },
            )
            # turn/started consumes the short-lived prompt candidate. The
            # independent replacement fence must still admit the matching Goal
            # notification before this RPC response is lost.
            await handle._dispatch({
                "method": "turn/started",
                "params": {"turn": {"id": "replacement-turn"}},
            })
            assert handle._goal_prompt_candidate is None
            await handle._dispatch({
                "method": "thread/goal/updated",
                "params": {
                    "threadId": "thread-1",
                    "turnId": "replacement-turn",
                    "goal": replacement,
                },
            })
            raise TimeoutError("response lost after Goal replacement")

        await handle._dispatch({
            "method": "thread/goal/updated",
            "params": {
                "threadId": "thread-1", "turnId": "old-turn",
                "goal": old_goal,
            },
        })
        seen.clear()
        handle._request = lost_response
        with pytest.raises(TimeoutError, match="response lost"):
            await handle.set_goal(
                objective="new objective", status="active")

        assert [goal["objective"] for goal in seen] == ["new objective"]
        assert handle.last_goal == seen[0]
        assert handle.goal_revision == 2
        assert handle.last_goal_turn_id == "replacement-turn"
        fence = handle._goal_replacement_fence
        assert fence is not None and fence.authoritative
        assert handle.take_goal_prompt("replacement-turn") == "new objective"

        await handle._dispatch({
            "method": "thread/goal/updated",
            "params": {
                "threadId": "thread-1", "turnId": "old-turn",
                "goal": {**old_goal, "status": "complete", "updatedAt": 22},
            },
        })
        assert [goal["objective"] for goal in seen] == ["new objective"]
        assert handle.last_goal == seen[0]
        assert handle.goal_revision == 2

    asyncio.run(run())


def test_machine_goal_emits_authoritative_state():
    async def run():
        machine, transport = _mk_machine()
        ctx = _mk_ctx("goal-1", "goal-1")
        ctx.engine = "codex"
        goal = {
            "threadId": "goal-1", "objective": "finish",
            "status": "active", "engine": "codex", "tokensUsed": 2,
            "timeUsedSeconds": 3, "createdAt": 1, "updatedAt": 1,
        }
        ctx.sdk = SimpleNamespace(get_goal=lambda: None)

        async def get_goal(): return goal
        async def set_goal(**_kwargs): return goal
        async def clear_goal(): return True
        ctx.sdk.get_goal = get_goal
        ctx.sdk.set_goal = set_goal
        ctx.sdk.clear_goal = clear_goal
        machine.sessions[ctx.key] = ctx
        await machine._handle_get_goal(SimpleNamespace(
            sid=ctx.key, client_id="client-1", cmd_id="goal-read-1"))
        await machine._handle_set_goal(SimpleNamespace(
            sid=ctx.key, client_id="client-1", objective="finish",
            status="active", token_budget=None))
        await machine._handle_clear_goal(SimpleNamespace(
            sid=ctx.key, client_id="client-1"))
        states = [m for m in transport.sent if isinstance(m, GoalState)]
        assert [state.goal.model_dump() if state.goal else None for state in states] == [
            ThreadGoal(**goal).model_dump(), ThreadGoal(**goal).model_dump(), None,
        ]
        # Reads are private one-shot responses; mutations are shared state and are
        # broadcast so another signed-in device updates immediately.
        assert [state.to for state in states] == ["client-1", None, None]
        assert [state.request_id for state in states] == [
            "goal-read-1", None, None,
        ]

        await machine._on_codex_goal(ctx, goal)
        assert isinstance(transport.sent[-1], GoalState)
        assert transport.sent[-1].to is None

    asyncio.run(run())


def test_codex_goal_auto_turn_claims_session_interrupts_and_completes():
    async def run():
        machine, transport = _mk_machine()
        ctx = _mk_ctx("goal-auto", "goal-auto")
        ctx.engine = "codex"
        handle = CodexHandle(_Cfg())
        handle.thread_id = ctx.session_id
        handle.proc = SimpleNamespace(returncode=None)
        ctx.sdk = handle
        machine.sessions[ctx.key] = ctx
        handle.turn_lifecycle_callback = (
            lambda phase, turn_id: machine._on_codex_turn_lifecycle(
                ctx, phase, turn_id))

        entered = asyncio.Event()
        release = asyncio.Event()
        requests = []
        goal = {
            "threadId": ctx.session_id, "objective": "finish tests",
            "status": "active", "tokensUsed": 0,
            "timeUsedSeconds": 0, "createdAt": 1, "updatedAt": 1,
        }

        async def request(method, params=None):
            requests.append((method, params))
            if method == "thread/goal/set":
                entered.set()
                await release.wait()
                return {"goal": goal}
            if method == "turn/interrupt":
                return {}
            raise AssertionError(method)

        handle._request = request
        set_task = asyncio.create_task(machine._handle_set_goal(SimpleNamespace(
            sid=ctx.key, client_id="client-1", cmd_id="goal-auto-command",
            objective="finish tests", status="active", token_budget=None,
        )))
        await entered.wait()
        assert ctx.state == "running"
        assert ctx.codex_goal_mutation == CodexGoalMutation(
            command_id="goal-auto-command",
            client_id="client-1",
            objective="finish tests",
            status="active",
            token_budget=None,
            goal_revision_before=0,
        )

        # The goal RPC has not returned and turn/started has not arrived yet, but
        # the session is already claimed: no second remote writer can slip in.
        busy = await machine._handle_query(SimpleNamespace(
            sid=ctx.key, prompt="race", images=None, files=None,
            msg_id="race-query",
        ))
        assert isinstance(busy, Error) and busy.code == "busy"

        await handle._dispatch({
            "method": "turn/started",
            "params": {"turn": {"id": "auto-1"}},
        })
        release.set()
        result = await set_task
        assert isinstance(result, GoalState)
        assert ctx.state == "running"
        assert ctx.codex_spontaneous_turn_id == "auto-1"
        assert ctx.codex_goal_mutation is not None
        assert ctx.codex_goal_mutation.turn_id == "auto-1"
        assert ctx.codex_goal_mutation.applied is True

        await machine._handle_interrupt(SimpleNamespace(sid=ctx.key))
        assert ctx.state == "interrupting"
        assert requests[-1] == (
            "turn/interrupt",
            {"threadId": ctx.session_id, "turnId": "auto-1"},
        )
        await handle._dispatch({
            "method": "turn/completed",
            "params": {"turn": {"id": "auto-1", "status": "interrupted"}},
        })
        spontaneous_task = ctx.codex_spontaneous_task
        assert spontaneous_task is not None
        await spontaneous_task
        assert ctx.state == "idle"
        assert ctx.codex_spontaneous_turn_id is None
        assert ctx.codex_goal_mutation is None
        assert [event.state for event in transport.sent
                if isinstance(event, StateEvent)][-3:] == [
                    "running", "interrupting", "idle",
                ]

    asyncio.run(run())


def test_codex_no_active_turn_interrupt_clears_only_phantom_spontaneous_state():
    async def run():
        machine, transport = _mk_machine()
        ctx = _mk_ctx("phantom-running", "phantom-running")
        ctx.engine = "codex"
        ctx.state = "running"
        ctx.active_msg_id = "phantom-turn"
        ctx.codex_spontaneous_turn_id = "phantom-turn"
        handle = CodexHandle(_Cfg())
        handle.proc = SimpleNamespace(returncode=None)
        handle.thread_id = ctx.session_id
        handle.turn_id = "phantom-turn"
        handle.turn_active = True
        handle._spontaneous_turn_id = "phantom-turn"
        ctx.sdk = handle
        machine.sessions[ctx.key] = ctx

        stalled = asyncio.Event()
        task = asyncio.create_task(stalled.wait())
        ctx.codex_spontaneous_task = task
        requests = []
        repairs = []

        async def request(method, params=None):
            requests.append((method, params))
            if method == "turn/interrupt":
                raise codex_handle_module.CodexAppServerError({
                    "code": -32600,
                    "message": "no active turn to interrupt",
                })
            assert method == "thread/read"
            return {"thread": {
                "id": ctx.session_id,
                "status": {"type": "idle"},
            }}

        async def repair(sid):
            repairs.append(sid)

        handle._request = request
        machine._push_mirrored_history = repair
        await machine._handle_interrupt(SimpleNamespace(sid=ctx.key))

        assert requests == [
            (
                "turn/interrupt",
                {"threadId": ctx.session_id, "turnId": "phantom-turn"},
            ),
            (
                "thread/read",
                {"threadId": ctx.session_id, "includeTurns": False},
            ),
        ]
        assert task.done() and task.cancelled()
        assert ctx.state == "idle"
        assert ctx.codex_spontaneous_task is None
        assert ctx.codex_spontaneous_turn_id is None
        assert ctx.active_msg_id is None
        assert ctx.interrupt_deadline is None
        assert not ctx.interrupt_event.is_set()
        assert handle.turn_active is False
        assert handle.turn_id is None
        assert handle._spontaneous_turn_id is None
        assert repairs == [ctx.session_id]
        terminals = [
            event for event in transport.sent if isinstance(event, TurnEnd)
        ]
        assert len(terminals) == 1
        assert terminals[0].turn_id == "phantom-turn"
        assert terminals[0].result.subtype == "interrupted"
        assert [event.state for event in transport.sent
                if isinstance(event, StateEvent)][-2:] == [
                    "interrupting", "idle",
                ]

    asyncio.run(run())


def test_codex_no_active_turn_interrupt_does_not_unlock_managed_consumer():
    async def run():
        machine, _transport = _mk_machine()
        ctx = _mk_ctx("managed-running", "managed-running")
        ctx.engine = "codex"
        ctx.state = "running"
        ctx.active_msg_id = "managed-turn"
        handle = CodexHandle(_Cfg())
        handle.proc = SimpleNamespace(returncode=None)
        handle.thread_id = ctx.session_id
        handle.turn_id = "managed-turn"
        handle.turn_active = True
        ctx.sdk = handle
        machine.sessions[ctx.key] = ctx

        stalled = asyncio.Event()
        task = asyncio.create_task(stalled.wait())
        ctx.turn_task = task

        async def request(_method, _params=None):
            raise codex_handle_module.CodexAppServerError({
                "code": -32600,
                "message": "no active turn to interrupt",
            })

        handle._request = request
        await machine._handle_interrupt(SimpleNamespace(sid=ctx.key))

        assert ctx.state == "interrupting"
        assert ctx.turn_task is task and not task.done()
        assert handle.turn_active is True
        assert handle.turn_id == "managed-turn"
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())


def test_codex_no_active_turn_waits_for_adjacent_real_terminal_without_duplicate():
    async def run():
        machine, transport = _mk_machine()
        ctx = _mk_ctx("fast-terminal", "fast-terminal")
        ctx.engine = "codex"
        ctx.state = "interrupting"
        ctx.active_msg_id = "fast-turn"
        ctx.codex_spontaneous_turn_id = "fast-turn"
        handle = CodexHandle(_Cfg())
        handle.proc = SimpleNamespace(returncode=None)
        handle.thread_id = ctx.session_id
        handle.turn_id = "fast-turn"
        handle.turn_active = True
        handle._spontaneous_turn_id = "fast-turn"
        handle._open_spontaneous_stream("fast-turn")
        ctx.sdk = handle
        machine.sessions[ctx.key] = ctx

        async def consume_real_turn():
            async for raw in handle.receive_spontaneous_response("fast-turn"):
                if not (
                    isinstance(raw, dict)
                    and raw.get("method") == "turn/completed"
                ):
                    continue
                await machine._emit(ctx, Delta(
                    message_id="final-message",
                    text="authoritative tail",
                    channel="final",
                ))
                await machine._emit(ctx, TurnEnd(
                    result={
                        "subtype": "success",
                        "duration_ms": 12,
                        "is_error": False,
                    },
                    turn_id="fast-turn",
                ))
                ctx.codex_spontaneous_turn_id = None
                ctx.codex_spontaneous_task = None
                ctx.active_msg_id = None
                await machine._set_state(ctx, "idle")

        task = asyncio.create_task(consume_real_turn())
        ctx.codex_spontaneous_task = task

        async def request(method, params=None):
            assert method == "thread/read"
            assert params == {
                "threadId": ctx.session_id,
                "includeTurns": False,
            }
            # This deliberately exceeds the removed 250 ms guess. The exact
            # terminal is still retained and must win without a duplicate end.
            await asyncio.sleep(0.35)
            await handle._dispatch({
                "method": "turn/completed",
                "params": {
                    "threadId": ctx.session_id,
                    "turn": {
                        "id": "fast-turn",
                        "status": "completed",
                    },
                },
            })
            return {"thread": {
                "id": ctx.session_id,
                "status": {"type": "idle"},
            }}

        handle._request = request

        reconciled = await machine._reconcile_codex_no_active_turn(
            ctx,
            codex_handle_module.CodexNoActiveTurnError(
                ctx.session_id, "fast-turn"),
        )

        assert reconciled is True
        assert task.done()
        assert ctx.state == "idle"
        assert [
            event.text for event in transport.sent
            if isinstance(event, Delta)
        ] == ["authoritative tail"]
        terminals = [
            event for event in transport.sent if isinstance(event, TurnEnd)
        ]
        assert len(terminals) == 1
        assert terminals[0].turn_id == "fast-turn"
        assert terminals[0].result.subtype == "success"

    asyncio.run(run())


def test_codex_no_active_turn_fence_yields_to_terminal_queued_behind_response():
    async def run():
        machine, transport = _mk_machine()
        ctx = _mk_ctx("fence-terminal", "fence-terminal")
        ctx.engine = "codex"
        ctx.state = "interrupting"
        ctx.active_msg_id = "fence-turn"
        ctx.codex_spontaneous_turn_id = "fence-turn"
        handle = CodexHandle(_Cfg())
        handle.proc = SimpleNamespace(returncode=None)
        handle.thread_id = ctx.session_id
        handle.turn_id = "fence-turn"
        handle.turn_active = True
        handle._spontaneous_turn_id = "fence-turn"
        handle._open_spontaneous_stream("fence-turn")
        ctx.sdk = handle
        machine.sessions[ctx.key] = ctx

        queue = handle._spontaneous_q
        assert queue is not None
        blocker = object()
        queue.put_control_nowait(blocker)
        blocker_seen = asyncio.Event()
        release_blocker = asyncio.Event()
        read_responded = asyncio.Event()
        repairs = []

        async def consume_real_turn():
            async for raw in handle.receive_spontaneous_response("fence-turn"):
                if raw is blocker:
                    blocker_seen.set()
                    await release_blocker.wait()
                    continue
                if isinstance(
                    raw, codex_handle_module.CodexNoActiveTurnFence
                ):
                    raw.reached.set()
                    await raw.release.wait()
                    continue
                if not (
                    isinstance(raw, dict)
                    and raw.get("method") == "turn/completed"
                ):
                    continue
                await machine._emit(ctx, Delta(
                    message_id="fence-final",
                    text="terminal after read response",
                    channel="final",
                ))
                await machine._emit(ctx, TurnEnd(
                    result={
                        "subtype": "success",
                        "duration_ms": 9,
                        "is_error": False,
                    },
                    turn_id="fence-turn",
                ))
                ctx.codex_spontaneous_turn_id = None
                ctx.codex_spontaneous_task = None
                ctx.active_msg_id = None
                await machine._set_state(ctx, "idle")

        consumer = asyncio.create_task(consume_real_turn())
        ctx.codex_spontaneous_task = consumer

        async def request(method, params=None):
            assert method == "thread/read"
            assert params == {
                "threadId": ctx.session_id,
                "includeTurns": False,
            }
            await blocker_seen.wait()
            read_responded.set()
            return {"thread": {
                "id": ctx.session_id,
                "status": {"type": "idle"},
            }}

        async def repair(sid):
            repairs.append(sid)

        handle._request = request
        machine._push_mirrored_history = repair
        reconcile_task = asyncio.create_task(
            machine._reconcile_codex_no_active_turn(
                ctx,
                codex_handle_module.CodexNoActiveTurnError(
                    ctx.session_id, "fence-turn"),
            ),
        )
        await read_responded.wait()
        while not any(
            isinstance(item, codex_handle_module.CodexNoActiveTurnFence)
            for item, _size in queue._items
        ):
            await asyncio.sleep(0)

        # This terminal is read after thread/read's response, but occupies the
        # reserved end slot before the consumer reaches the inserted fence.
        await handle._dispatch({
            "method": "turn/completed",
            "params": {
                "threadId": ctx.session_id,
                "turn": {
                    "id": "fence-turn",
                    "status": "completed",
                },
            },
        })
        release_blocker.set()
        assert await reconcile_task is True

        assert consumer.done()
        assert ctx.state == "idle"
        assert repairs == []
        assert [
            event.text for event in transport.sent
            if isinstance(event, Delta)
        ] == ["terminal after read response"]
        terminals = [
            event for event in transport.sent if isinstance(event, TurnEnd)
        ]
        assert len(terminals) == 1
        assert terminals[0].turn_id == "fence-turn"
        assert terminals[0].result.subtype == "success"

    asyncio.run(run())


def test_codex_no_active_turn_reconciles_done_consumer_with_residual_state():
    async def run():
        machine, transport = _mk_machine()
        ctx = _mk_ctx("cleanup-residual", "cleanup-residual")
        ctx.engine = "codex"
        ctx.state = "interrupting"
        ctx.active_msg_id = "residual-turn"
        ctx.codex_spontaneous_turn_id = "residual-turn"
        handle = CodexHandle(_Cfg())
        handle.proc = SimpleNamespace(returncode=None)
        handle.thread_id = ctx.session_id
        handle.turn_id = None
        handle.turn_active = False
        handle.remember_owned_turn_id("residual-turn")
        ctx.sdk = handle
        machine.sessions[ctx.key] = ctx

        task = asyncio.create_task(asyncio.sleep(0))
        await task
        ctx.codex_spontaneous_task = task
        repairs = []
        await machine._emit(ctx, TurnEnd(
            result={
                "subtype": "success",
                "duration_ms": 7,
                "is_error": False,
            },
            turn_id="residual-turn",
        ))

        async def request(method, params=None):
            assert method == "thread/read"
            assert params == {
                "threadId": ctx.session_id,
                "includeTurns": False,
            }
            return {"thread": {
                "id": ctx.session_id,
                "status": {"type": "idle"},
            }}

        async def repair(sid):
            repairs.append(sid)

        handle._request = request
        machine._push_mirrored_history = repair
        reconciled = await machine._reconcile_codex_no_active_turn(
            ctx,
            codex_handle_module.CodexNoActiveTurnError(
                ctx.session_id, "residual-turn"),
        )

        assert reconciled is True
        assert ctx.state == "idle"
        assert ctx.codex_spontaneous_turn_id is None
        assert ctx.codex_spontaneous_task is None
        assert handle.turn_active is False
        assert handle.turn_id is None
        assert repairs == []
        terminals = [
            event for event in transport.sent if isinstance(event, TurnEnd)
        ]
        assert len(terminals) == 1
        assert terminals[0].turn_id == "residual-turn"
        assert terminals[0].result.subtype == "success"

    asyncio.run(run())


@pytest.mark.parametrize(
    "thread_id,status",
    [
        ("other-thread", "idle"),
        ("status-active", "active"),
    ],
)
def test_codex_no_active_turn_rejects_wrong_thread_or_active_status(
    thread_id, status,
):
    async def run():
        machine, transport = _mk_machine()
        ctx = _mk_ctx("status-active", "status-active")
        ctx.engine = "codex"
        ctx.state = "interrupting"
        ctx.active_msg_id = "status-turn"
        ctx.codex_spontaneous_turn_id = "status-turn"
        handle = CodexHandle(_Cfg())
        handle.proc = SimpleNamespace(returncode=None)
        handle.thread_id = ctx.session_id
        handle.turn_id = "status-turn"
        handle.turn_active = True
        handle._spontaneous_turn_id = "status-turn"
        ctx.sdk = handle
        machine.sessions[ctx.key] = ctx

        stalled = asyncio.Event()
        task = asyncio.create_task(stalled.wait())
        ctx.codex_spontaneous_task = task

        async def request(method, params=None):
            assert method == "thread/read"
            assert params == {
                "threadId": ctx.session_id,
                "includeTurns": False,
            }
            return {"thread": {
                "id": thread_id,
                "status": {"type": status},
            }}

        handle._request = request
        reconciled = await machine._reconcile_codex_no_active_turn(
            ctx,
            codex_handle_module.CodexNoActiveTurnError(
                ctx.session_id, "status-turn"),
        )

        assert reconciled is False
        assert ctx.state == "interrupting"
        assert ctx.codex_spontaneous_turn_id == "status-turn"
        assert ctx.codex_spontaneous_task is task
        assert not task.done()
        assert handle.turn_active is True
        assert handle.turn_id == "status-turn"
        assert not [
            event for event in transport.sent if isinstance(event, TurnEnd)
        ]
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())


def test_repeated_codex_goal_during_auto_turn_is_idempotent():
    async def run():
        machine, transport = _mk_machine()
        ctx = _mk_ctx("goal-repeat", "goal-repeat")
        ctx.engine = "codex"
        ctx.state = "running"
        ctx.codex_spontaneous_turn_id = "goal-auto-turn"
        goal = {
            "threadId": ctx.session_id,
            "objective": "finish tests",
            "status": "active",
            "engine": "codex",
            "tokenBudget": 12000,
            "tokensUsed": 10,
            "timeUsedSeconds": 2,
            "createdAt": 1,
            "updatedAt": 2,
        }

        class Sdk:
            last_goal = goal
            goal_revision = 0
            last_goal_turn_id = None

            async def set_goal(self, **_kwargs):
                raise AssertionError("an applied Goal must not be submitted again")

        ctx.sdk = Sdk()
        ctx.codex_goal_mutation = CodexGoalMutation(
            command_id="goal-command-original",
            client_id="client-1",
            objective="finish tests",
            status="active",
            token_budget=12000,
            goal_revision_before=0,
            turn_id="goal-auto-turn",
            applied=True,
        )
        machine.sessions[ctx.key] = ctx

        repeated = await machine._handle_set_goal(SimpleNamespace(
            sid=ctx.key,
            client_id="client-1",
            cmd_id="goal-command-repeat",
            objective="finish tests",
            status="active",
            token_budget=12000,
        ))
        assert isinstance(repeated, GoalState)
        assert repeated.goal == ThreadGoal(**goal)
        assert not any(isinstance(event, Error) for event in transport.sent)
        assert ctx.state == "running"
        assert ctx.codex_spontaneous_turn_id == "goal-auto-turn"

        # A cached Goal by itself cannot make an unrelated future mutation look
        # successful, even when the payload and browser client happen to match.
        ctx.codex_goal_mutation = None
        stale = await machine._handle_set_goal(SimpleNamespace(
            sid=ctx.key,
            client_id="client-1",
            cmd_id="goal-command-stale",
            objective="finish tests",
            status="active",
            token_budget=12000,
        ))
        assert isinstance(stale, Error)
        assert stale.code == "busy"

        changed = await machine._handle_set_goal(SimpleNamespace(
            sid=ctx.key,
            client_id="client-1",
            cmd_id="goal-command-change",
            objective="ship release",
            status="active",
            token_budget=12000,
        ))
        assert isinstance(changed, Error)
        assert changed.code == "busy"

    asyncio.run(run())


def test_codex_goal_lost_response_reconciles_live_notification():
    async def run():
        machine, transport = _mk_machine()
        ctx = _mk_ctx("goal-lost-response", "goal-lost-response")
        ctx.engine = "codex"
        goal = {
            "threadId": ctx.session_id,
            "objective": "finish tests",
            "status": "active",
            "engine": "codex",
            "tokenBudget": 12000,
            "tokensUsed": 10,
            "timeUsedSeconds": 2,
            "createdAt": 1,
            "updatedAt": 2,
        }

        class Sdk:
            goal_revision = 0
            last_goal_turn_id = None
            last_goal = None
            turn_active = True

            async def set_goal(self, **_kwargs):
                self.last_goal = goal
                self.goal_revision = 1
                self.last_goal_turn_id = "goal-auto-turn"
                ctx.codex_spontaneous_turn_id = "goal-auto-turn"
                assert ctx.codex_goal_mutation is not None
                ctx.codex_goal_mutation.turn_id = "goal-auto-turn"
                raise TimeoutError("response lost after app-server applied Goal")

        ctx.sdk = Sdk()
        machine.sessions[ctx.key] = ctx
        result = await machine._handle_set_goal(SimpleNamespace(
            sid=ctx.key,
            client_id="client-1",
            cmd_id="goal-command",
            objective="finish tests",
            status="active",
            token_budget=12000,
        ))

        assert isinstance(result, GoalState)
        assert result.goal == ThreadGoal(**goal)
        assert ctx.state == "running"
        assert ctx.codex_goal_mutation is not None
        assert ctx.codex_goal_mutation.applied is True
        assert not any(isinstance(event, Error) for event in transport.sent)

    asyncio.run(run())


def test_clearing_live_codex_goal_interrupts_automatic_turn():
    async def run():
        machine, _transport = _mk_machine()
        ctx = _mk_ctx("goal-clear-auto", "goal-clear-auto")
        ctx.engine = "codex"
        ctx.state = "running"
        ctx.codex_spontaneous_turn_id = "auto-clear"
        requests = []

        class Sdk:
            async def clear_goal(self):
                requests.append(("clear", None))
                return True

            async def interrupt(self):
                requests.append(("interrupt", "auto-clear"))

        ctx.sdk = Sdk()
        machine.sessions[ctx.key] = ctx
        result = await machine._handle_clear_goal(SimpleNamespace(
            sid=ctx.key, client_id="client-1"))
        assert isinstance(result, GoalState) and result.goal is None
        assert requests == [("clear", None), ("interrupt", "auto-clear")]
        assert ctx.state == "interrupting"

    asyncio.run(run())


def test_managed_turn_unwind_preserves_live_auto_interrupt_state():
    async def run():
        machine, _transport = _mk_machine()
        ctx = _mk_ctx("managed-auto-overlap", None)
        ctx.engine = "codex"
        ctx.state = "interrupting"
        ctx.active_msg_id = "managed-message"
        ctx.codex_spontaneous_turn_id = "auto-overlap"
        ctx.interrupt_deadline = 123.0
        ctx.interrupt_event.set()
        ctx.turn_task = asyncio.current_task()

        # The managed send loses the pre-turn/start race and unwinds. Its finally
        # block must not erase the interrupt that now belongs to the auto turn.
        await machine._run_turn(ctx, "must not be submitted")
        assert ctx.state == "interrupting"
        assert ctx.codex_spontaneous_turn_id == "auto-overlap"
        assert ctx.interrupt_event.is_set()
        assert ctx.interrupt_deadline == 123.0
        assert ctx.active_msg_id == "managed-message"
        assert ctx.turn_task is None

        await machine._on_codex_turn_lifecycle(
            ctx, "completed", "auto-overlap")
        assert ctx.state == "idle"
        assert not ctx.interrupt_event.is_set()

    asyncio.run(run())


def test_managed_turn_exception_does_not_unlock_live_auto_turn():
    async def run():
        machine, _transport = _mk_machine()
        ctx = _mk_ctx("managed-auto-error", None)
        ctx.engine = "codex"
        ctx.state = "running"
        ctx.active_msg_id = "managed-error"
        ctx.codex_spontaneous_turn_id = "auto-after-error"
        ctx.turn_task = asyncio.current_task()

        class FailingSdk:
            tier_dirty = False
            model = None
            effort = None

            async def query(
                self, _prompt, images=None, *, client_user_message_id=None,
            ):
                raise RuntimeError("managed launch failed")

        ctx.sdk = FailingSdk()
        await machine._run_turn(ctx, "fails")
        assert ctx.state == "running"
        assert ctx.codex_spontaneous_turn_id == "auto-after-error"
        assert ctx.turn_task is None

        await machine._on_codex_turn_lifecycle(
            ctx, "completed", "auto-after-error")
        assert ctx.state == "idle"

    asyncio.run(run())


def test_managed_codex_turn_emits_authoritative_browser_turn_binding():
    async def run():
        machine, transport = _mk_machine()
        ctx = _mk_ctx("binding-session", "binding-session")
        ctx.engine = "codex"
        ctx.state = "running"
        ctx.active_msg_id = "browser-message"
        ctx.turn_task = asyncio.current_task()

        class AcceptedSdk:
            tier_dirty = False
            model = None
            effort = None
            collaboration_mode = "default"
            service_tier = None

            async def query(
                self, _prompt, images=None, *, client_user_message_id=None,
            ):
                return "native-turn"

            async def receive_response(self):
                yield {
                    "method": "turn/completed",
                    "params": {"turn": {
                        "id": "native-turn", "status": "completed",
                    }},
                }

        ctx.sdk = AcceptedSdk()
        machine._begin_codex_checkpoint = lambda _ctx: asyncio.sleep(0)
        machine._accept_codex_checkpoint = lambda _ctx: asyncio.sleep(0)
        await machine._run_turn(ctx, "hello")

        binding = next(
            event for event in transport.sent if isinstance(event, TurnBinding))
        assert binding.sid == "binding-session"
        assert binding.msg_id == "browser-message"
        assert binding.turn_id == "native-turn"
        assert [event.type for event in transport.sent].index("turn_binding") < [
            event.type for event in transport.sent
        ].index("turn_end")

    asyncio.run(run())


@pytest.mark.parametrize("initial_echo", [False, True])
def test_managed_codex_turn_projects_external_steers_once(initial_echo):
    async def run():
        machine, transport = _mk_machine()
        ctx = _mk_ctx("managed-steers", "managed-steers")
        ctx.engine = "codex"
        ctx.state = "running"
        ctx.active_msg_id = "browser-original"
        ctx.turn_task = asyncio.current_task()
        machine.sessions[ctx.key] = ctx
        observations = []
        first_steer_output = asyncio.Event()
        original_send = transport.send

        async def observe(message):
            if isinstance(message, Delta):
                lease = machine._codex_turn_leases.get(ctx.key)
                observations.append((
                    message.text, ctx.state, ctx.active_msg_id,
                    ctx.active_turn_binding.msg_id,
                    lease.msg_id if lease else None,
                ))
                if message.text == "one":
                    first_steer_output.set()
            await original_send(message)

        transport.send = observe

        def user(item_id, client_id, *, turn_id="native-turn", method="item/completed"):
            return {"method": method, "params": {
                "threadId": ctx.session_id, "turnId": turn_id,
                "item": {"type": "userMessage", "id": item_id,
                         "clientId": client_id, "text": "same prompt"},
            }}

        def delta(name):
            return {"method": "item/agentMessage/delta", "params": {
                "threadId": ctx.session_id, "turnId": "native-turn",
                "itemId": "answer-" + name, "delta": name,
            }}

        class AcceptedSdk:
            tier_dirty = False
            model = None
            effort = None
            collaboration_mode = "default"
            service_tier = None
            shared_daemon_affinity = True

            async def query(self, _prompt, images=None, *, client_user_message_id=None):
                assert client_user_message_id == "browser-original"
                return "native-turn"

            async def receive_response(self):
                # An unlabelled first echo cannot prove an external steer.
                yield user("unattributed", None)
                if initial_echo:
                    yield user("native-original", "browser-original")
                yield delta("original")
                yield user("foreign-user", "foreign-client", turn_id="other-turn")
                yield user("native-one", "external-one", method="item/started")
                yield user("native-one", "external-one")
                yield delta("one")
                await first_steer_output.wait()
                # Simulate _handle_steer's already-published RPC acceptance.
                accepted = TurnSteered(msg_id="remote-steer", turn_id="native-turn",
                                       prompt="same prompt")
                ctx.active_msg_id = accepted.msg_id
                machine._remember_codex_published_steer(ctx, accepted)
                machine._rebind_codex_turn(ctx, accepted.turn_id, accepted.msg_id)
                await machine._emit(ctx, accepted)
                yield user("native-two", "external-two", method="item/started")
                yield user("native-one", "external-one")
                yield user("native-original", "browser-original")
                yield user("native-remote", "remote-steer")
                yield user("native-two", "external-two")
                yield delta("two")
                yield {"method": "turn/completed", "params": {
                    "threadId": ctx.session_id,
                    "turn": {"id": "native-turn", "status": "completed"},
                }}

        ctx.sdk = AcceptedSdk()
        machine._ensure_codex_daemon_generation = (
            lambda *_args, **_kwargs: asyncio.sleep(0, result=True))
        machine._begin_codex_checkpoint = lambda _ctx: asyncio.sleep(0)
        machine._accept_codex_checkpoint = lambda _ctx: asyncio.sleep(0)
        await asyncio.wait_for(machine._run_turn(ctx, "same prompt"), timeout=2)

        assert observations == [
            ("original", "running", "browser-original", "browser-original", "browser-original"),
            ("one", "running", "external-one", "external-one", "external-one"),
            ("two", "running", "external-two", "external-two", "external-two"),
        ]
        assert [(event.msg_id, event.turn_id) for event in transport.sent
                if isinstance(event, TurnSteered)] == [
            ("external-one", "native-turn"), ("remote-steer", "native-turn"),
            ("external-two", "native-turn"),
        ]
        assert [(event.msg_id, event.client_msg_id) for event in transport.sent
                if isinstance(event, UserMsg) and event.client_msg_id] == [
            ("native-one", "external-one"), ("native-two", "external-two"),
        ]
        terminals = [event for event in transport.sent if isinstance(event, TurnEnd)]
        assert len(terminals) == 1 and not terminals[0].result.is_error
        assert ctx.state == "idle"

    asyncio.run(run())


def test_managed_codex_turn_replaces_stale_effort_with_model_default():
    async def run():
        machine, transport = _mk_machine()
        ctx = _mk_ctx("no-effort-session", "no-effort-session")
        ctx.engine = "codex"
        ctx.state = "running"
        ctx.active_msg_id = "browser-message"
        ctx.announced_effort = "ultra"
        ctx.turn_task = asyncio.current_task()

        class NoEffortSdk:
            tier_dirty = False
            model = None
            effort = None
            collaboration_mode = "default"
            service_tier = None

            async def query(
                self, _prompt, images=None, *, client_user_message_id=None,
            ):
                return "native-turn"

            async def receive_response(self):
                yield {
                    "method": "item/completed",
                    "params": {
                        "turnId": "native-turn",
                        "item": {
                            "id": "answer",
                            "type": "agentMessage",
                            "text": "done",
                        },
                    },
                }
                yield {
                    "method": "turn/completed",
                    "params": {"turn": {
                        "id": "native-turn", "status": "completed",
                    }},
                }

        ctx.sdk = NoEffortSdk()
        machine._begin_codex_checkpoint = lambda _ctx: asyncio.sleep(0)
        machine._accept_codex_checkpoint = lambda _ctx: asyncio.sleep(0)
        await machine._run_turn(ctx, "hello")

        assert ctx.announced_effort == machine_module.MODEL_DEFAULT_EFFORT
        assert [
            event.effort for event in transport.sent
            if isinstance(event, Effort)
        ] == [machine_module.MODEL_DEFAULT_EFFORT]
        assert not [event for event in transport.sent
                    if isinstance(event, Error)]
        terminal = [event for event in transport.sent
                    if isinstance(event, TurnEnd)]
        assert len(terminal) == 1
        assert terminal[0].result.is_error is False

    asyncio.run(run())


def test_managed_query_reconnect_refreshes_effort_without_blocking_stream():
    async def run():
        machine, transport = _mk_machine()
        ctx = _mk_ctx("query-reconnect-effort", "query-reconnect-effort")
        ctx.engine = "codex"
        ctx.state = "running"
        ctx.active_msg_id = "browser-message"
        ctx.announced_effort = "high"
        ctx.turn_task = asyncio.current_task()
        resolution_started = asyncio.Event()
        release_resolution = asyncio.Event()

        class ReconnectingSdk:
            tier_dirty = False
            model = "gpt-after-reconnect"
            effort = None
            applied_effort = None
            display_effort = "high"
            display_effort_model = model
            display_effort_cwd = os.path.realpath("/tmp")
            display_effort_generation = 1
            _display_effort_retry_at = None
            _cwd = "/tmp"
            _generation = 1
            _thread_settings_revision = 0
            collaboration_mode = "default"
            service_tier = None

            async def query(
                self, _prompt, images=None, *, client_user_message_id=None,
            ):
                # Model CodexHandle.query() repairing a dead app-server after
                # Machine's normal effort preflight has already completed.
                self._generation += 1
                self.display_effort = None
                self.display_effort_model = None
                self.display_effort_cwd = None
                self.display_effort_generation = None
                return "native-turn"

            async def configured_default_effort(self):
                resolution_started.set()
                await release_resolution.wait()
                return "medium"

            async def receive_response(self):
                yield {
                    "method": "item/completed",
                    "params": {
                        "turnId": "native-turn",
                        "item": {
                            "id": "answer",
                            "type": "agentMessage",
                            "text": "done",
                        },
                    },
                }
                yield {
                    "method": "turn/completed",
                    "params": {"turn": {
                        "id": "native-turn", "status": "completed",
                    }},
                }

        ctx.sdk = ReconnectingSdk()
        machine.sessions[ctx.key] = ctx
        machine._begin_codex_checkpoint = lambda _ctx: asyncio.sleep(0)
        machine._accept_codex_checkpoint = lambda _ctx: asyncio.sleep(0)

        await asyncio.wait_for(machine._run_turn(ctx, "hello"), timeout=0.5)
        await asyncio.wait_for(resolution_started.wait(), timeout=0.5)

        # The immediate sentinel removes the stale chip, while the config read
        # remains entirely outside the already-accepted turn's stream drain.
        assert ctx.state == "idle"
        assert [
            event.effort for event in transport.sent
            if isinstance(event, Effort)
        ] == [machine_module.MODEL_DEFAULT_EFFORT]

        release_resolution.set()
        for _ in range(20):
            if any(
                isinstance(event, Effort) and event.effort == "medium"
                for event in transport.sent
            ):
                break
            await asyncio.sleep(0)
        assert [
            event.effort for event in transport.sent
            if isinstance(event, Effort)
        ] == [machine_module.MODEL_DEFAULT_EFFORT, "medium"]
        assert ctx.announced_effort == "medium"

    asyncio.run(run())


def test_machine_goal_errors_are_routed_without_raw_exception_text():
    async def run():
        machine, transport = _mk_machine()
        ctx = _mk_ctx("goal-error", "goal-error")
        ctx.engine = "codex"

        async def fail(**_kwargs):
            raise RuntimeError("provider sk-secret must not cross the wire")

        ctx.sdk = SimpleNamespace(set_goal=fail)
        machine.sessions[ctx.key] = ctx
        await machine._handle_set_goal(SimpleNamespace(
            sid=ctx.key, client_id="client-1", objective="finish",
            status="active", token_budget=None))
        error = next(message for message in transport.sent
                     if isinstance(message, Error))
        assert error.to == "client-1"
        assert error.message == "设置 Goal 失败"
        assert "secret" not in error.message

    asyncio.run(run())


def test_codex_request_user_input_round_trips_all_answers():
    async def run():
        handle = CodexHandle(_Cfg())
        seen = []

        async def interact(method, params):
            seen.append((method, params))
            return {"answers": {"name": {"answers": ["Nancy"]}}}

        handle.interaction_callback = interact
        response = await _dispatch_request(handle, "item/tool/requestUserInput", {
            "threadId": "t", "turnId": "u", "itemId": "i",
            "questions": [{"id": "name", "header": "名称", "question": "你的名字？"}],
        })
        assert response["result"] == {"answers": {"name": {"answers": ["Nancy"]}}}
        assert seen[0][0] == "item/tool/requestUserInput"

    asyncio.run(run())


@pytest.mark.parametrize("resolved_elsewhere", [False, True])
def test_codex_request_user_input_keeps_one_batch_until_native_resolution(
    monkeypatch, resolved_elsewhere,
):
    async def run():
        monkeypatch.setattr(codex_handle_module, "_APPROVAL_TIMEOUT", 0)
        machine, transport = _mk_machine()
        ctx = _mk_ctx("codex-input", "codex-input")
        ctx.engine = "codex"
        ctx.state = "running"
        machine.sessions[ctx.key] = ctx
        handle = CodexHandle(
            _Cfg(), daemon_mode="off",
            interaction_callback=lambda method, params: machine._on_codex_interaction(
                ctx, method, params),
        )
        handle._using_daemon_proxy = True
        replies = []

        async def send(message):
            replies.append(message)

        handle._send = send  # type: ignore[method-assign]
        await handle._dispatch({
            "id": 7, "method": "item/tool/requestUserInput",
            "params": {"questions": [
                {"id": "pick", "header": "选择", "question": "选哪个？",
                 "options": [{"label": "A", "description": "first"}]},
                {"id": "token", "header": "密钥", "question": "请输入",
                 "isSecret": True},
            ]},
        })
        task, = handle._server_request_tasks
        async with asyncio.timeout(2):
            while not ctx.pending_asks and not task.done():
                await asyncio.sleep(0)
        ask = next(event for event in transport.sent if isinstance(event, AskUser))
        assert ctx.pending_asks[ask.ask_id].deadline is None
        assert ask.questions is not None
        assert len(ask.questions) == 2
        assert ask.questions[0].allow_text
        assert ask.questions[0].options == [{"label": "A", "ds": "first"}]
        assert ask.questions[1].allow_text and ask.questions[1].secret
        assert not task.done() and not replies

        await machine._handle_client_hello(Hello(role="client", client_id="reconnect"))
        restored = next(event for event in transport.sent
                        if isinstance(event, AskUser) and event.to == "reconnect")
        assert restored.ask_id == ask.ask_id and restored.questions == ask.questions
        if resolved_elsewhere:
            await handle._dispatch({"method": "serverRequest/resolved", "params": {"requestId": 7}})
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 2)
            assert not replies
        else:
            assert await machine._handle_answer_question(AnswerQuestion(
                sid=ctx.key, ask_id=ask.ask_id, client_id="reconnect",
                answers=["A", "sample-secret"],
            )) is None
            await asyncio.wait_for(task, 2)
            reply, = replies
            assert reply["id"] == 7
            assert reply["result"] == {"answers": {
                "pick": {"answers": ["A"]},
                "token": {"answers": ["sample-secret"]},
            }}
        closed, = [event for event in transport.sent if isinstance(event, AskUserClosed)]
        assert closed.ask_id == ask.ask_id
        assert closed.reason == ("cancelled" if resolved_elsewhere else "answered")
        assert not ctx.pending_asks and not ctx.ask_lock.locked()

    asyncio.run(run())


def test_machine_codex_generic_permissions_preserve_requested_profile():
    async def run():
        machine, _ = _mk_machine()
        ctx = _mk_ctx("codex-perm", "codex-perm")
        answers = iter(["允许本回合", "拒绝"])
        machine._on_ask = lambda *_args, **_kwargs: _next_answer(answers)  # type: ignore[method-assign]
        requested = {"network": {"enabled": True}}
        allowed = await machine._on_codex_interaction(ctx, "item/permissions/requestApproval", {"permissions": requested})
        denied = await machine._on_codex_interaction(ctx, "item/permissions/requestApproval", {"permissions": requested})
        assert allowed == {"permissions": requested, "scope": "turn"}
        assert denied == {"permissions": {}, "scope": "turn"}

    async def _next_answer(iterator):
        return next(iterator)

    asyncio.run(run())


def test_machine_codex_mcp_elicitation_form_returns_typed_content():
    async def run():
        machine, _ = _mk_machine()
        ctx = _mk_ctx("codex-mcp", "codex-mcp")
        answers = iter(["Nancy", "3"])

        async def ask(*_args, **_kwargs): return next(answers)
        machine._on_ask = ask  # type: ignore[method-assign]
        result = await machine._on_codex_interaction(ctx, "mcpServer/elicitation/request", {
            "mode": "form", "serverName": "demo", "message": "configure",
            "requestedSchema": {"type": "object", "properties": {
                "name": {"type": "string", "title": "Name"},
                "count": {"type": "integer", "title": "Count"},
            }, "required": ["name"]},
        })
        assert result == {"action": "accept", "content": {"name": "Nancy", "count": 3}}

    asyncio.run(run())


class _ControlSdk:
    def __init__(self, approval="never", fail_perm=False,
                 fail_collaboration=False, fail_profile=False):
        self.approval = approval
        self.approval_policy = approval
        self.permission_mode = approval
        self.permission_profile = ":workspace"
        self.web_search = "cached"
        self.web_search_override = None
        self.fail_perm = fail_perm
        self.fail_profile = fail_profile
        self.fail_collaboration = fail_collaboration
        self.collaboration_mode = "default"
        self.service_tier = None
        self.permission_calls: list[str] = []
        self.permission_profile_calls: list[str] = []
        self.web_search_calls: list[str] = []
        self.collaboration_calls: list[str] = []
        self.service_tier_calls: list[str | None] = []
        self.tier_dirty = False
        self.disconnected = False

    async def set_permission_mode(self, mode):
        self.permission_calls.append(mode)
        if self.fail_perm:
            raise RuntimeError("apply failed")
        self.approval = mode
        self.approval_policy = mode
        self.permission_mode = mode

    async def list_permission_profiles(self):
        return [
            {
                "id": ":workspace",
                "description": "Workspace",
                "allowed": True,
            },
            {
                "id": ":danger-full-access",
                "description": "Full access",
                "allowed": True,
            },
        ]

    async def set_permission_profile(self, profile):
        self.permission_profile_calls.append(profile)
        if self.fail_profile:
            raise RuntimeError("profile apply failed")
        self.permission_profile = profile

    async def set_web_search(self, mode):
        self.web_search_calls.append(mode)
        self.web_search = mode
        self.web_search_override = mode

    async def set_service_tier(self, tier):
        self.service_tier_calls.append(tier)
        self.service_tier = tier

    async def set_collaboration_mode(self, mode):
        self.collaboration_calls.append(mode)
        if self.fail_collaboration:
            raise RuntimeError("apply failed")
        self.collaboration_mode = mode

    async def disconnect(self):
        self.disconnected = True


def _control_ctx(key: str, engine: str, sdk=None):
    ctx = _mk_ctx(key, key)
    ctx.engine = engine
    ctx.sdk = sdk or _ControlSdk()
    return ctx


def test_permission_modes_are_engine_strict_and_broadcast_after_apply():
    async def run():
        machine, transport = _mk_machine()
        codex = _control_ctx("codex", "codex")
        claude = _control_ctx("claude", "claude")
        machine.sessions = {"codex": codex, "claude": claude}

        await machine._handle_set_perm(
            SimpleNamespace(sid="codex", mode="bypassPermissions"))
        assert codex.sdk.permission_calls == []
        assert transport.sent[-1].type == "error"

        await machine._handle_set_perm(
            SimpleNamespace(sid="codex", mode="on-request"))
        assert codex.sdk.permission_calls == ["on-request"]
        assert transport.sent[-1].type == "perm"
        assert transport.sent[-1].mode == "on-request"
        assert machine._codex_controls.get(
            "codex").approval_policy == "on-request"

        await machine._handle_set_perm(
            SimpleNamespace(sid="claude", mode="untrusted"))
        assert claude.sdk.permission_calls == []
        assert transport.sent[-1].type == "error"

        await machine._handle_set_perm(
            SimpleNamespace(sid="claude", mode="plan"))
        assert claude.sdk.permission_calls == ["plan"]
        assert transport.sent[-1].type == "perm"
        assert transport.sent[-1].mode == "plan"

        failing = _control_ctx("failing", "codex", _ControlSdk(fail_perm=True))
        machine.sessions["failing"] = failing
        await machine._handle_set_perm(
            SimpleNamespace(sid="failing", mode="on-request"))
        assert failing.announced_perm is None
        assert transport.sent[-1].type == "error"

    asyncio.run(run())


def test_codex_work_permission_uses_native_approval_controls():
    async def run():
        machine, transport = _mk_machine()
        work = _control_ctx("codex-work", "codex")
        work.space = "work"
        machine.sessions = {"codex-work": work}

        await machine._handle_set_perm(SimpleNamespace(
            sid="codex-work", mode="on-request"))
        assert work.sdk.permission_calls == ["on-request"]
        assert transport.sent[-1].type == "perm"
        assert transport.sent[-1].mode == "on-request"

        await machine._handle_set_perm(SimpleNamespace(
            sid="codex-work", mode="never"))
        assert work.sdk.permission_calls == ["on-request", "never"]
        assert transport.sent[-1].type == "perm"
        assert transport.sent[-1].mode == "never"

    asyncio.run(run())


def test_permission_profiles_are_codex_only_and_broadcast_after_apply():
    async def run():
        machine, transport = _mk_machine()
        codex = _control_ctx("codex", "codex")
        claude = _control_ctx("claude", "claude")
        machine.sessions = {"codex": codex, "claude": claude}

        catalog = await machine._handle_get_permission_profiles(
            SimpleNamespace(
                sid="codex", client_id="client-1", cmd_id="profiles-1"))
        assert isinstance(catalog, PermissionProfiles)
        assert catalog.to == "client-1"
        assert [profile.id for profile in catalog.profiles] == [
            ":workspace", ":danger-full-access",
        ]

        event = await machine._handle_set_permission_profile(
            SetPermissionProfile(
                sid="codex", profile=":danger-full-access"))
        assert isinstance(event, PermissionProfile)
        assert event.profile == ":danger-full-access"
        assert codex.sdk.permission_profile_calls == [
            ":danger-full-access",
        ]
        assert codex.announced_permission_profile == ":danger-full-access"
        assert machine._codex_controls.get(
            "codex").permission_profile == ":danger-full-access"

        codex.state = "running"
        applied = await machine._handle_set_permission_profile(
            SetPermissionProfile(
                sid="codex", profile=":workspace"))
        assert isinstance(applied, PermissionProfile)
        assert applied.profile == ":workspace"
        assert codex.state == "running"
        assert codex.sdk.permission_profile_calls == [
            ":danger-full-access", ":workspace",
        ]
        codex.state = "idle"

        rejected = await machine._handle_set_permission_profile(
            SetPermissionProfile(
                sid="claude", profile=":danger-full-access"))
        assert isinstance(rejected, Error)
        assert claude.sdk.permission_profile_calls == []

        work = _control_ctx("codex-work", "codex")
        work.space = "work"
        machine.sessions["codex-work"] = work
        applied = await machine._handle_set_permission_profile(
            SetPermissionProfile(
                sid="codex-work", profile=":danger-full-access"))
        assert isinstance(applied, PermissionProfile)
        assert applied.profile == ":danger-full-access"
        assert work.sdk.permission_profile_calls == [":danger-full-access"]

    asyncio.run(run())


def test_running_permission_switches_publish_in_request_order():
    async def run():
        machine, transport = _mk_machine()
        ctx = _control_ctx("ordered-permissions", "codex")
        ctx.state = "running"
        machine.sessions = {ctx.key: ctx}
        started = asyncio.Event()
        release = asyncio.Event()
        calls = []

        async def apply(profile):
            calls.append(profile)
            if profile == ":workspace":
                started.set()
                await release.wait()
            ctx.sdk.permission_profile = profile

        ctx.sdk.set_permission_profile = apply
        first = asyncio.create_task(machine._handle_set_permission_profile(
            SetPermissionProfile(sid=ctx.key, profile=":workspace")))
        await started.wait()
        second = asyncio.create_task(machine._handle_set_permission_profile(
            SetPermissionProfile(sid=ctx.key, profile=":danger-full-access")))
        await asyncio.sleep(0)
        assert calls == [":workspace"]
        release.set()
        await asyncio.gather(first, second)
        assert [event.profile for event in transport.sent
                if isinstance(event, PermissionProfile)] == [
                    ":workspace", ":danger-full-access"]
        assert ctx.state == "running"
        assert machine._codex_controls.get(
            ctx.session_id).permission_profile == ":danger-full-access"

    asyncio.run(run())


@pytest.mark.parametrize("disconnect", [False, True])
def test_live_permission_profile_timeout_does_not_claim_success(monkeypatch, disconnect):
    async def run():
        handle = CodexHandle(_Cfg(), cwd="/tmp")
        handle.thread_id = "permission-timeout"
        handle.permission_profile = ":workspace"
        handle._reader = asyncio.current_task()
        monkeypatch.setattr(
            codex_handle_module, "_THREAD_SETTINGS_NOTIFY_TIMEOUT", 0.01)

        async def request(method, params=None):
            if method == "permissionProfile/list":
                return {"data": [{"id": ":danger-full-access", "allowed": True}]}
            if disconnect:
                handle._reader = None
            return {}

        handle._request = request
        with pytest.raises(RuntimeError, match="did not confirm"):
            await handle.set_permission_profile(":danger-full-access")
        assert handle.permission_profile == ":workspace"

    asyncio.run(run())


def test_permission_profile_catalog_cannot_cross_a_cwd_change():
    async def run():
        handle = CodexHandle(_Cfg(), cwd="/tmp/original")
        handle.thread_id = "permission-scope"
        updates = []

        async def request(method, params=None):
            if method == "permissionProfile/list":
                handle._cwd = "/tmp/moved"
                return {"data": [{"id": ":custom", "allowed": True}]}
            updates.append(method)
            return {}

        handle._request = request
        with pytest.raises(RuntimeError, match="scope changed"):
            await handle.set_permission_profile(":custom")
        assert updates == []

    asyncio.run(run())


@pytest.mark.parametrize("changed", ["_cwd", "thread_id", "_generation"])
def test_waiting_permission_profile_cannot_update_a_changed_scope(changed):
    async def run():
        handle = CodexHandle(_Cfg(), cwd="/tmp/original")
        handle.thread_id = "permission-scope"
        catalog_read = asyncio.Event()
        updates = []

        async def request(method, params=None):
            if method == "permissionProfile/list":
                catalog_read.set()
                return {"data": [{"id": ":custom", "allowed": True}]}
            updates.append(params)
            return {}

        handle._request = request
        async with handle._thread_settings_lock:
            pending = asyncio.create_task(handle.set_permission_profile(":custom"))
            await catalog_read.wait()
            assert not pending.done()
            value = getattr(handle, changed)
            setattr(handle, changed, value + 1 if isinstance(value, int) else value + "-moved")
        with pytest.raises(RuntimeError, match="scope changed"):
            await pending
        assert updates == []

    asyncio.run(run())


def test_new_session_permission_profile_catalog_is_cwd_scoped(
        monkeypatch, tmp_path):
    async def run():
        machine, transport = _mk_machine()
        calls = []

        async def catalog(cwd):
            calls.append(cwd)
            return [{
                "id": ":custom",
                "description": "Project profile",
                "allowed": True,
            }]

        monkeypatch.setattr(machine_module, "codex_permission_profiles", catalog)
        event = await machine._handle_get_permission_profiles(
            SimpleNamespace(
                sid=None,
                cwd=str(tmp_path),
                client_id="client-new",
                cmd_id="profiles-new",
            ))
        assert isinstance(event, PermissionProfiles)
        assert event.sid is None
        assert event.to == "client-new"
        assert event.request_id == "profiles-new"
        assert event.cwd == str(tmp_path)
        assert [profile.id for profile in event.profiles] == [":custom"]
        assert calls == [str(tmp_path.resolve())]
        assert transport.sent[-1] is event

    asyncio.run(run())


def test_web_search_is_codex_only_idle_and_broadcast_after_reconnect():
    async def run():
        machine, transport = _mk_machine()
        codex = _control_ctx("codex", "codex")
        machine.sessions = {"codex": codex}
        machine._stamp_codex_daemon_epoch = lambda _ctx: asyncio.sleep(0)
        machine._persist_codex_session_controls = lambda _ctx: asyncio.sleep(0)

        event = await machine._handle_set_web_search(
            SetWebSearch(sid="codex", mode="live"))
        assert isinstance(event, WebSearch)
        assert event.mode == "live"
        assert codex.sdk.web_search_calls == ["live"]
        assert codex.announced_web_search == "live"

        codex.state = "running"
        rejected = await machine._handle_set_web_search(
            SetWebSearch(sid="codex", mode="cached"))
        assert isinstance(rejected, Error)
        assert rejected.code == "busy"
        assert codex.sdk.web_search_calls == ["live"]

        codex.state = "idle"
        codex.space = "work"
        applied = await machine._handle_set_web_search(
            SetWebSearch(sid="codex", mode="cached"))
        assert isinstance(applied, WebSearch)
        assert applied.mode == "cached"
        assert transport.sent[-1] is applied

    asyncio.run(run())


def test_web_search_reconnect_republishes_changed_nullable_effort():
    async def run():
        machine, transport = _mk_machine()
        sdk = _ControlSdk()
        sdk.model = "gpt-after-search-reconnect"
        sdk.effort = None
        sdk.applied_effort = None
        sdk.display_effort = None
        sdk._cwd = ctx_cwd = "/tmp/cc-remote-test-cwd"
        sdk._generation = 2

        async def set_web_search(mode):
            sdk.web_search_calls.append(mode)
            sdk.web_search = mode
            sdk.web_search_override = mode
            # Model a successful thread/resume whose authoritative thread
            # setting is null and whose effective config resolves concretely.
            sdk.display_effort = "medium"
            sdk.display_effort_model = sdk.model
            sdk.display_effort_cwd = os.path.realpath(ctx_cwd)
            sdk.display_effort_generation = sdk._generation

        sdk.set_web_search = set_web_search
        ctx = _control_ctx("codex", "codex", sdk)
        ctx.announced_model = "gpt-before-search-reconnect"
        ctx.announced_effort = "high"
        machine.sessions = {"codex": ctx}
        machine._stamp_codex_daemon_epoch = lambda _ctx: asyncio.sleep(0)
        machine._persist_codex_session_controls = (
            lambda _ctx: asyncio.sleep(0))

        result = await machine._handle_set_web_search(
            SetWebSearch(sid="codex", mode="live"))

        assert isinstance(result, WebSearch)
        assert [event.type for event in transport.sent] == [
            "model", "effort", "web_search",
        ]
        assert transport.sent[0].model == "gpt-after-search-reconnect"
        assert transport.sent[1].effort == "medium"
        assert ctx.announced_effort == "medium"

    asyncio.run(run())


def test_failed_web_search_republishes_restored_execution_controls():
    async def run():
        machine, transport = _mk_machine()
        sdk = _ControlSdk(approval="on-request")
        sdk.permission_profile = ":read-only"
        sdk.web_search = "cached"
        sdk.web_search_override = "cached"
        sdk.proc = SimpleNamespace(returncode=None)

        async def fail(_mode):
            raise RuntimeError("search reconnect failed after rollback")

        sdk.set_web_search = fail
        ctx = _control_ctx("codex", "codex", sdk)
        ctx.announced_perm = "never"
        ctx.announced_permission_profile = ":danger-full-access"
        ctx.announced_web_search = "live"
        machine.sessions = {"codex": ctx}

        result = await machine._handle_set_web_search(
            SetWebSearch(sid="codex", mode="live"))

        assert isinstance(result, Error)
        assert [event.type for event in transport.sent[-4:]] == [
            "perm", "permission_profile", "web_search", "error",
        ]
        assert transport.sent[-4].mode == "on-request"
        assert transport.sent[-3].profile == ":read-only"
        assert transport.sent[-2].mode == "cached"
        assert (
            ctx.announced_perm,
            ctx.announced_permission_profile,
            ctx.announced_web_search,
        ) == ("on-request", ":read-only", "cached")
        persisted = machine._codex_controls.get("codex")
        assert persisted.approval_policy == "on-request"
        assert persisted.permission_profile == ":read-only"
        assert persisted.web_search == "cached"

    asyncio.run(run())


def test_collaboration_modes_are_codex_only_and_broadcast_after_apply():
    async def run():
        machine, transport = _mk_machine()
        codex = _control_ctx("codex", "codex")
        claude = _control_ctx("claude", "claude")
        machine.sessions = {"codex": codex, "claude": claude}

        await machine._handle_set_collaboration_mode(
            SimpleNamespace(sid="codex", mode="plan"))
        assert codex.sdk.collaboration_calls == ["plan"]
        assert codex.sdk.permission_calls == []
        assert codex.sdk.approval == "never"
        assert codex.announced_collaboration_mode == "plan"
        assert isinstance(transport.sent[-1], CollaborationMode)
        assert transport.sent[-1].mode == "plan"

        await machine._handle_set_collaboration_mode(
            SimpleNamespace(sid="claude", mode="plan"))
        assert claude.sdk.collaboration_calls == []
        assert transport.sent[-1].type == "error"

        failing = _control_ctx(
            "failing", "codex", _ControlSdk(fail_collaboration=True))
        machine.sessions["failing"] = failing
        await machine._handle_set_collaboration_mode(
            SimpleNamespace(sid="failing", mode="plan"))
        assert failing.announced_collaboration_mode is None
        assert transport.sent[-1].type == "error"

    asyncio.run(run())


def test_client_hello_seeds_codex_defaults_without_control_plane_probes(monkeypatch):
    # This fast-path test must not scan the operator's real task/agent catalog.
    monkeypatch.setattr(
        "cc_remote.wrapper.codex_tasks.read_task_activity", lambda _home: {})
    monkeypatch.setattr(
        "cc_remote.wrapper.codex_agent_activity.CodexAgentActivity.read",
        lambda _reader, _home, _parents: {})

    async def run():
        machine, transport = _mk_machine()
        ctx = _control_ctx("codex", "codex")
        ctx.sdk.collaboration_mode = "plan"
        ctx.sdk.effort = None
        ctx.sdk.display_effort = machine_module.MODEL_DEFAULT_EFFORT
        second = _control_ctx("codex-2", "codex")
        second.sdk.effort = None
        second.sdk.display_effort = None
        machine.sessions = {"codex": ctx, "codex-2": second}

        async def unexpected_effort_probe(*_args, **_kwargs):
            raise AssertionError("client hello must remain a no-probe fast path")

        machine._resolve_codex_session_effort = unexpected_effort_probe

        await asyncio.wait_for(
            machine._handle_client_hello(SimpleNamespace(
                cursors={"codex": 0},
                generations={"codex": machine.instance_id},
                last_seq=None, client_id="client-1", route_id="route-1",
            )),
            timeout=0.1,
        )

        modes = [message for message in transport.sent
                 if message.type == "collaboration_mode"
                 and message.sid == "codex"]
        assert len(modes) == 1
        assert modes[0].mode == "plan"
        assert modes[0].sid == "codex"
        assert modes[0].to == "client-1"
        assert modes[0].route_id == "route-1"
        efforts = [message for message in transport.sent
                   if message.type == "effort"]
        assert {(event.sid, event.effort) for event in efforts} == {
            ("codex", machine_module.MODEL_DEFAULT_EFFORT),
            ("codex-2", machine_module.MODEL_DEFAULT_EFFORT),
        }
        assert all(event.to == "client-1" for event in efforts)
        assert all(event.route_id == "route-1" for event in efforts)

    asyncio.run(run())


def test_client_hello_never_mixes_model_effort_during_settings_update():
    async def run():
        machine, transport = _mk_machine()
        ctx = _control_ctx("codex", "codex")
        ctx.sdk.model = "gpt-before"
        ctx.sdk.effort = "high"
        ctx.sdk.display_effort = "high"
        ctx.sdk.display_effort_model = "gpt-before"
        ctx.sdk.display_effort_cwd = os.path.realpath(ctx.cwd)
        ctx.sdk.display_effort_generation = 1
        ctx.sdk._cwd = ctx.cwd
        ctx.sdk._generation = 1
        ctx.sdk._thread_settings_revision = 0
        machine.sessions = {"codex": ctx}
        original_send = transport.send
        replaced = False

        async def send(event):
            nonlocal replaced
            await original_send(event)
            if isinstance(event, Model) and not replaced:
                replaced = True
                ctx.sdk.model = "gpt-after"
                ctx.sdk.effort = "medium"
                ctx.sdk.display_effort = "medium"
                ctx.sdk.display_effort_model = "gpt-after"
                ctx.sdk.display_effort_generation = 2
                ctx.sdk._generation = 2
                ctx.sdk._thread_settings_revision = 1

        transport.send = send
        await machine._handle_client_hello(SimpleNamespace(
            cursors={}, generations={}, last_seq=None,
            client_id="client-1", route_id="route-1",
        ))

        assert [
            (event.type, getattr(event, "model", None),
             getattr(event, "effort", None))
            for event in transport.sent
            if isinstance(event, (Model, Effort))
        ] == [
            ("model", "gpt-before", None),
            ("effort", None, "high"),
            ("model", "gpt-after", None),
            ("effort", None, "medium"),
        ]

    asyncio.run(run())


def test_external_codex_turn_refreshes_collaboration_mode_without_changing_approval(
        monkeypatch):
    async def run():
        machine, transport = _mk_machine()
        ctx = _control_ctx("codex", "codex")
        ctx.sdk.approval = "on-request"
        machine.sessions = {"codex": ctx}
        monkeypatch.setattr(
            machine_module, "codex_session_settings",
            lambda *_args, **_kwargs: {"collaboration_mode": "plan"})

        await machine._refresh_codex_collaboration_mode(ctx)

        assert ctx.sdk.collaboration_mode == "plan"
        assert ctx.sdk.approval == "on-request"
        assert ctx.announced_collaboration_mode == "plan"
        assert isinstance(transport.sent[-1], CollaborationMode)
        assert transport.sent[-1].mode == "plan"

    asyncio.run(run())


def test_fast_toggle_updates_only_target_codex_thread_including_work():
    async def run():
        machine, transport = _mk_machine()
        one = _control_ctx("c1", "codex")
        one.space = "work"
        two = _control_ctx("c2", "codex")
        claude = _control_ctx("cc", "claude")
        machine.sessions = {"c1": one, "c2": two, "cc": claude}
        await machine._handle_set_service_tier(
            SimpleNamespace(sid="c1", service_tier="fast"))

        assert one.sdk.service_tier_calls == ["fast"]
        assert two.sdk.service_tier_calls == []
        assert claude.sdk.service_tier_calls == []
        fast = [message for message in transport.sent if message.type == "fast"]
        assert {message.sid for message in fast} == {"c1"}
        assert all(message.on is True for message in fast)

    asyncio.run(run())


def test_fast_toggle_uses_target_thread_state_and_can_clear_override():
    async def run():
        machine, transport = _mk_machine()
        ctx = _control_ctx("c1", "codex")
        ctx.sdk.service_tier = "fast"
        machine.sessions = {"c1": ctx}

        await machine._handle_set_service_tier(
            SimpleNamespace(sid="c1", service_tier="toggle"))

        assert ctx.sdk.service_tier_calls == [None]
        assert transport.sent[-1].type == "fast"
        assert transport.sent[-1].on is False

    asyncio.run(run())


def test_fast_accepts_app_server_priority_normalization(monkeypatch):
    async def catalog(**_kwargs):
        return [{"id": "test-model", "service_tiers": [{"id": "priority"}]}]

    monkeypatch.setattr(codex_handle_module, "codex_catalog", catalog)
    async def run():
        machine, transport = _mk_machine()
        ctx = _mk_ctx("c1", "c1")
        handle = CodexHandle(_Cfg())
        handle.thread_id = "c1"
        handle.model = "test-model"
        handle._reader = asyncio.create_task(asyncio.Event().wait())
        ctx.engine = "codex"
        ctx.sdk = handle
        machine.sessions = {"c1": ctx}

        async def request(method, params=None):
            assert (method, params) == ("thread/settings/update", {
                "threadId": "c1", "serviceTier": "priority",
            })
            await handle._dispatch({
                "method": "thread/settings/updated",
                "params": {
                    "threadId": "c1",
                    "threadSettings": {
                        "model": handle.model,
                        "effort": handle.effort,
                        "approvalPolicy": handle.approval,
                        "serviceTier": "priority",
                    },
                },
            })
            return {}

        handle._request = request
        await machine._handle_set_service_tier(SimpleNamespace(
            sid="c1", service_tier="fast"))

        assert handle.service_tier == "priority"
        assert transport.sent[-1].type == "fast"
        assert transport.sent[-1].on is True
        handle._reader.cancel()
        await asyncio.gather(handle._reader, return_exceptions=True)

    asyncio.run(run())


def test_codex_rename_archive_and_unarchive_use_app_server_for_hot_and_cold_sessions(
        monkeypatch):
    class OwnerSdk(_ControlSdk):
        def __init__(self):
            super().__init__()
            self.thread_id = "codex-id"
            self.turn_active = False
            self.turn_start_pending = False
            self.using_daemon_proxy = True
            self.shared_daemon_affinity = True
            self.daemon_mode = "auto"
            self.calls = []
            self.thread_archive_notifications_overflowed = False

        async def set_thread_name(self, thread_id, title):
            self.calls.append(("rename", thread_id, title))

        async def list_thread_delete_candidates(self):
            return (("codex-id", False),)

        async def read_thread_parent(self, _thread_id):
            return None

        async def archive_thread(self, thread_id):
            self.calls.append(("archive", thread_id))
            self.thread_id = None
            return (thread_id,)

        async def disconnect(self):
            self.calls.append(("disconnect",))
            await super().disconnect()

    class ColdOwner:
        def __init__(self):
            self.calls = []

        async def set_thread_name(self, thread_id, title):
            self.calls.append(("rename", thread_id, title))

        async def unarchive_thread(self, thread_id):
            self.calls.append(("unarchive", thread_id))
            return {"id": thread_id}

        async def disconnect(self):
            self.calls.append(("disconnect",))

    async def run():
        machine, transport = _mk_machine()
        owner = OwnerSdk()
        ctx = _control_ctx("codex-id", "codex", owner)
        machine.sessions = {"codex-id": ctx}
        rpc_calls = []
        refreshes = []
        cold_owners = []

        async def rpc(method, params, cwd=None):
            rpc_calls.append((method, params, cwd))
            return {}

        async def refresh(cmd):
            refreshes.append(cmd)

        def claude_only(*_args, **_kwargs):
            raise AssertionError("Codex control must not call the Claude SDK")

        monkeypatch.setattr(machine_module, "codex_rpc", rpc)
        monkeypatch.setattr(machine_module, "rename_session", claude_only)
        monkeypatch.setattr(machine_module, "tag_session", claude_only)
        machine._list_codex_sessions = refresh

        async def runtime_preflight(*_args, **_kwargs):
            return None

        async def no_external_owner(_sid):
            return False

        async def cold_control(_sid):
            control = ColdOwner()
            cold_owners.append(control)
            return control

        machine._runtime_control_preflight = runtime_preflight
        machine._codex_delete_external_owner = no_external_owner
        machine._codex_shared_control_for_wire = cold_control

        async def exact_archive_states(_profile, native_sids):
            return {
                native_sid: (
                    native_sid == "cold-codex-id"
                    or ("archive", native_sid) in owner.calls
                )
                for native_sid in native_sids
            }

        machine._codex_exact_archive_states = exact_archive_states
        monkeypatch.setattr(
            machine_module,
            "codex_thread_parent_maps",
            lambda **_kwargs: ({}, {}),
        )
        local_rollout = str(
            machine._codex_profile().home
            / "sessions"
            / "rollout-codex-id.jsonl"
        )
        monkeypatch.setattr(
            machine_module,
            "codex_thread_rollout_record",
            lambda _sid, **_kwargs: (local_rollout, False),
        )

        rename_hot = SimpleNamespace(session_id="codex-id", title="new")
        archive_hot = SimpleNamespace(session_id="codex-id", archived=True)
        await machine._handle_rename_session(rename_hot)
        await machine._handle_archive_session(archive_hot)

        # Sidebar rows need not be resident. A rollout match still routes the
        # mutation through the app-server instead of the Claude SDK.
        machine.sessions.clear()
        monkeypatch.setattr(
            machine_module, "codex_rollout_path",
            lambda session_id: "/tmp/rollout.jsonl"
            if session_id == "cold-codex-id" else None,
        )
        rename_cold = SimpleNamespace(
            session_id="cold-codex-id", title="cold new")
        unarchive_cold = SimpleNamespace(
            session_id="cold-codex-id", archived=False)
        await machine._handle_rename_session(rename_cold)
        await machine._handle_archive_session(unarchive_cold)

        assert owner.calls == [
            ("rename", "codex-id", "new"),
            ("archive", "codex-id"),
            ("disconnect",),
        ]
        assert [control.calls for control in cold_owners] == [
            [
                ("rename", "cold-codex-id", "cold new"),
                ("disconnect",),
            ],
            [
                ("unarchive", "cold-codex-id"),
                ("disconnect",),
            ],
        ]
        assert rpc_calls == []
        assert refreshes == [rename_hot, archive_hot, rename_cold, unarchive_cold]
        assert not [message for message in transport.sent if message.type == "error"]

    asyncio.run(run())


def test_codex_pin_is_wrapper_persistent_and_refreshes_sidebar():
    async def run():
        machine, transport = _mk_machine()
        async def legacy_native_pin(_sid, _pinned):
            return False
        machine._set_native_codex_pin = legacy_native_pin
        machine.sessions = {"codex-id": _control_ctx("codex-id", "codex")}
        refreshed = []

        async def refresh(cmd):
            refreshed.append(cmd)

        machine._list_codex_sessions = refresh
        pin = PinSession(
            session_id="codex-id", pinned=True, engine="codex",
            client_id="client-1")
        unpin = PinSession(
            session_id="codex-id", pinned=False, engine="codex",
            client_id="client-1")
        await machine._handle_pin_session(pin)
        assert machine._session_pins.ids("codex") == {"codex-id"}
        await machine._handle_pin_session(unpin)
        assert machine._session_pins.ids("codex") == set()
        assert refreshed == [pin, unpin]
        assert not [message for message in transport.sent
                    if message.type == "error"]

    asyncio.run(run())


def test_machine_codex_list_preserves_app_server_metadata(monkeypatch):
    async def run():
        machine, transport = _mk_machine()
        resident = _control_ctx("resident-id", "codex")
        resident.state = "interrupting"
        machine.sessions = {"resident-id": resident}
        requested_limits = []

        async def listed(limit):
            requested_limits.append(limit)
            return [
                {
                    "session_id": "resident-id",
                    "summary": "resident",
                    "first_prompt": "prompt",
                    "cwd": "/repo",
                    "last_modified": "20",
                    "git_branch": "main",
                    "tag": None,
                    "forked_from_id": "parent-id",
                    "status": "active",
                },
                {
                    "session_id": "cold-id",
                    "summary": "cold",
                    "first_prompt": None,
                    "cwd": "/cold",
                    "last_modified": "10",
                    "git_branch": None,
                    "tag": "archived",
                    "forked_from_id": None,
                    "status": "active",
                },
            ]

        monkeypatch.setattr(machine_module, "list_codex_sessions", listed)
        machine._session_pins.set_pinned("codex", "resident-id", True)
        await machine._list_codex_sessions(SimpleNamespace(client_id="client-1"))

        session_list = transport.sent[-1]
        assert session_list.type == "session_list"
        assert session_list.engine == "codex" and session_list.to == "client-1"
        hot, cold = session_list.sessions
        assert hot.summary == "resident" and hot.git_branch == "main"
        assert hot.forked_from_id == "parent-id" and hot.codex_status == "active"
        assert hot.state == "interrupting"
        assert hot.pinned is True and cold.pinned is False
        assert cold.tag == "archived" and cold.state == "running"
        assert requested_limits == [200]

    asyncio.run(run())


def test_codex_session_mutation_failure_refreshes_authoritative_list(monkeypatch):
    async def run():
        machine, transport = _mk_machine()
        machine.sessions = {"codex-id": _control_ctx("codex-id", "codex")}
        refreshed = []

        async def rpc(_method, _params, cwd=None):
            raise RuntimeError("request rejected")

        async def refresh(cmd):
            refreshed.append(cmd)

        monkeypatch.setattr(machine_module, "codex_rpc", rpc)
        machine._list_codex_sessions = refresh
        rename = SimpleNamespace(session_id="codex-id", title="new")
        archive = SimpleNamespace(session_id="codex-id", archived=True)

        await machine._handle_rename_session(rename)
        await machine._handle_archive_session(archive)

        assert refreshed == [rename, archive]
        errors = [message for message in transport.sent if message.type == "error"]
        assert len(errors) == 2

    asyncio.run(run())


class _FiniteTransport:
    def __init__(self, commands=()):
        self.sent = []
        self.commands = list(commands)
        self.on_connected = None
        self.started = False
        self.stopped = False

    async def start(self):
        self.started = True
        if self.on_connected:
            await self.on_connected()

    async def stop(self):
        self.stopped = True

    async def send(self, message):
        self.sent.append(message)

    async def incoming(self):
        for command in self.commands:
            yield command


@pytest.mark.parametrize(
    ("unsupported_cli", "expected_message"),
    [
        (False, "Claude 暂时不可用"),
        (True, "Claude CLI 2.1.257 版本过旧"),
    ],
)
def test_wrapper_stays_alive_when_claude_bootstrap_preflight_fails(
        monkeypatch, tmp_path, unsupported_cli, expected_message):
    async def run():
        def fail(_cli_path):
            if unsupported_cli:
                raise UnsupportedClaudeCliVersion("2.1.257", "2.1.258")
            raise RuntimeError("claude unavailable")

        monkeypatch.setattr(SdkHandle, "preflight", staticmethod(fail))
        machine, _ = _mk_machine()
        transport = _FiniteTransport()
        machine.transport = transport
        transport.on_connected = machine._on_transport_connected
        machine.cfg.state_dir = tmp_path / "state"
        machine.cfg.cc_cwd = str(tmp_path)

        await machine.run()

        assert transport.started is True and transport.stopped is True
        assert machine.sessions == {} and machine.focused_sid is None
        assert any(message.type == "hello" for message in transport.sent)
        assert any(
            message.type == "error" and expected_message in message.message
            for message in transport.sent
        )

    asyncio.run(run())


def test_empty_pool_accepts_codex_session_after_claude_bootstrap_failure(
        monkeypatch, tmp_path):
    class FakeCodexHandle:
        def __init__(self, _cfg, cwd=None, daemon_mode=None,
                     daemon_manager=None):
            self.cwd = cwd
            self.daemon_mode = daemon_mode
            self.daemon_manager = daemon_manager
            self.thread_id = None
            self.model = "gpt-test"
            self.effort = "high"
            self.applied_effort = "high"
            self.approval = "never"
            self.permission_profile = None
            self.web_search = "cached"
            self.web_search_override = None
            self.collaboration_mode = "default"
            self.service_tier = None
            self.approval_callback = None
            self.disconnected = False

        async def connect(self, **_kwargs):
            self.thread_id = "fresh-codex-thread"

        async def activate_runtime_events(self):
            return None

        async def disconnect(self):
            self.disconnected = True

    async def run():
        def fail(_cli_path):
            raise RuntimeError("claude unavailable")

        monkeypatch.setattr(SdkHandle, "preflight", staticmethod(fail))
        monkeypatch.setattr(machine_module, "CodexHandle", FakeCodexHandle)
        machine, _ = _mk_machine()
        transport = _FiniteTransport([
            NewSession(engine="codex", web_search="live"),
        ])
        machine.transport = transport
        transport.on_connected = machine._on_transport_connected
        machine.cfg.state_dir = tmp_path / "state"
        machine.cfg.cc_cwd = str(tmp_path)

        await machine.run()

        assert len(machine.sessions) == 1
        ctx = next(iter(machine.sessions.values()))
        assert ctx.engine == "codex"
        assert ctx.sdk.web_search == "live"
        assert ctx.sdk.web_search_override == "live"
        assert machine._codex_controls.get(
            "fresh-codex-thread").web_search == "live"
        assert machine.focused_sid == ctx.key
        assert any(message.type == "session_focus" for message in transport.sent)
        assert any(message.type == "perm" and message.mode == "never"
                   for message in transport.sent)
        assert ctx.sdk.disconnected is True

    asyncio.run(run())


@pytest.mark.parametrize("stale_catalog_entry", [
    None,
    {"id": ":removed-profile", "allowed": False},
])
def test_codex_resume_restores_migrated_cwd_and_discards_unavailable_profile(
        monkeypatch, tmp_path, stale_catalog_entry):
    class FakeCodexHandle:
        def __init__(self, _cfg, cwd=None, daemon_mode=None,
                     daemon_manager=None):
            self.cwd = cwd
            self.daemon_mode = daemon_mode
            self.daemon_manager = daemon_manager
            self.thread_id = None
            self.proc = SimpleNamespace(returncode=None)
            self.model = "gpt-test"
            self.effort = "high"
            self.applied_effort = "high"
            self._approval = "never"
            self.approval_policy = "never"
            self.permission_profile = None
            self.web_search = "cached"
            self.web_search_override = None
            self.collaboration_mode = "default"
            self.service_tier = None
            self.shared_daemon_affinity = False
            self.using_daemon_proxy = False
            self.connect_calls = []

        @property
        def approval(self):
            return self._approval

        @approval.setter
        def approval(self, value):
            self._approval = value
            self.approval_policy = value

        async def connect(self, **kwargs):
            self.connect_calls.append(kwargs)
            self.thread_id = kwargs["resume_id"]
            # Simulate the allowed cwd-aware native default returned by resume.
            self.permission_profile = ":workspace"

        async def disconnect(self):
            self.proc = None

    async def run():
        thread_id = "persisted-profile-thread"
        migrated_cwd = tmp_path / "migrated"
        migrated_cwd.mkdir()
        machine, _ = _mk_machine()
        machine.cfg.cc_cwd = str(tmp_path)
        machine._codex_controls.update(
            thread_id,
            approval_policy="on-request",
            permission_profile=":removed-profile",
            web_search="live",
        )
        machine._codex_controls.set_cwd_override(
            thread_id, str(migrated_cwd))
        catalog_calls = []

        async def catalog(cwd):
            catalog_calls.append(cwd)
            entries = [{
                "id": ":workspace",
                "description": "Workspace",
                "allowed": True,
            }]
            if stale_catalog_entry is not None:
                entries.insert(0, stale_catalog_entry)
            return entries

        monkeypatch.setattr(machine_module, "CodexHandle", FakeCodexHandle)
        monkeypatch.setattr(machine_module, "codex_permission_profiles", catalog)
        monkeypatch.setattr(
            machine_module, "codex_session_cwd",
            lambda _thread_id: str(tmp_path / "native-original"),
        )
        monkeypatch.setattr(
            machine_module, "codex_session_settings",
            lambda *_args: {
                "approval_policy": "on-request",
                "permission_profile": ":removed-profile",
            },
        )
        machine._watch_session = AsyncMock(side_effect=lambda _sid: None)
        machine._prime_codex_ownership = (
            lambda _sid: asyncio.sleep(0, result=False))
        machine._load_history = lambda *_args: asyncio.sleep(0)

        ctx = await machine._spawn(
            resume_id=thread_id,
            engine="codex",
            space="code",
        )

        assert ctx is not None
        assert ctx.sdk.connect_calls == [{
            "resume_id": thread_id,
            "cwd": str(migrated_cwd),
            "preserve_controls": True,
            "preserve_permission_profile": False,
        }]
        assert ctx.sdk.approval == "on-request"
        assert ctx.sdk.permission_profile == ":workspace"
        assert ctx.sdk.web_search == "live"
        assert catalog_calls == [str(migrated_cwd)]
        persisted = machine._codex_controls.get(thread_id)
        assert persisted.approval_policy == "on-request"
        assert persisted.permission_profile == ":workspace"
        assert persisted.web_search == "live"
        assert persisted.cwd_override == str(migrated_cwd)

    asyncio.run(run())


def test_failed_claude_preflight_does_not_evict_codex(monkeypatch):
    async def run():
        def fail(cli_path):
            assert cli_path == "/opt/cc-remote/bin/claude"
            raise RuntimeError("claude unavailable")

        monkeypatch.setattr(SdkHandle, "preflight", staticmethod(fail))
        machine, _ = _mk_machine()
        machine.cfg.claude_bin = "/opt/cc-remote/bin/claude"
        machine.cfg.max_concurrent_sessions = 1
        codex = _control_ctx("codex-id", "codex")
        machine.sessions = {"codex-id": codex}

        spawned = await machine._spawn(
            resume_id=None, cwd="/tmp", engine="claude")

        assert spawned is None
        assert machine.sessions == {"codex-id": codex}
        assert codex.sdk.disconnected is False

    asyncio.run(run())


def test_codex_steer_targets_exact_active_turn_and_runs_provider_guard(
        monkeypatch):
    async def run():
        handle = CodexHandle(_Cfg())
        handle.proc = SimpleNamespace(returncode=None)
        handle.thread_id = "thread-1"
        handle.turn_id = "turn-1"
        handle.turn_active = True
        requests = []
        restored = []

        async def send(request):
            requests.append(request)
            handle._pending[request["id"]].set_result({"turnId": "turn-1"})

        async def restore(**kwargs):
            restored.append(kwargs)

        monkeypatch.setattr(handle, "_send", send)
        monkeypatch.setattr(handle, "_restore_http_provider_state", restore)

        result = await handle.steer(
            "keep checking",
            images=["/tmp/diagram.png"],
            client_user_message_id="message-2",
        )

        assert result == "turn-1"
        assert requests == [{
            "jsonrpc": "2.0",
            "id": 1,
            "method": "turn/steer",
            "params": {
                "threadId": "thread-1",
                "expectedTurnId": "turn-1",
                "input": [
                    {"type": "text", "text": "keep checking"},
                    {"type": "localImage", "path": "/tmp/diagram.png"},
                ],
                "clientUserMessageId": "message-2",
            },
        }]
        assert restored == [{}]
        assert handle.thread_id == "thread-1"
        assert handle.turn_id == "turn-1"
        assert handle.turn_active is True

    asyncio.run(run())


@pytest.mark.parametrize("stream_kind", ["managed", "spontaneous"])
def test_codex_handle_inserts_steer_fence_at_response_before_provider_repair(
    monkeypatch, stream_kind,
):
    async def run():
        handle = CodexHandle(_Cfg())
        handle.proc = SimpleNamespace(returncode=None)
        handle.thread_id = "thread-1"
        handle.turn_id = "turn-1"
        handle.turn_active = True
        handle.remember_owned_turn_id("turn-1")
        if stream_kind == "managed":
            handle._open_managed_stream()
            queue = handle._turn_q
        else:
            handle._spontaneous_turn_id = "turn-1"
            handle._open_spontaneous_stream("turn-1")
            queue = handle._spontaneous_q
        assert queue is not None
        before = {"method": "before-steer"}
        after = {"method": "after-steer"}
        assert queue.put_nowait(before)
        repair_started = asyncio.Event()
        release_repair = asyncio.Event()

        async def send(request):
            assert request["method"] == "turn/steer"
            assert request["params"]["expectedTurnId"] == "turn-1"
            await handle._dispatch({
                "jsonrpc": "2.0",
                "id": request["id"],
                "result": {"turnId": "turn-1"},
            })

        async def restore(**_kwargs):
            repair_started.set()
            await release_repair.wait()

        monkeypatch.setattr(handle, "_send", send)
        monkeypatch.setattr(handle, "_restore_http_provider_state", restore)
        steer_task = asyncio.create_task(handle.steer(
            "new constraint", client_user_message_id="message-2",
        ))
        await repair_started.wait()
        boundary = next(iter(handle._pending_response_boundaries.values()))
        assert isinstance(boundary.fence, codex_handle_module.CodexSteerFence)
        assert queue.put_nowait(after)

        # Provider repair is still blocked, but the response-dispatch fence is
        # already ahead of every post-response notification.
        assert await queue.get() is before
        assert await queue.get() is boundary.fence
        assert await queue.get() is after

        release_repair.set()
        acceptance = await steer_task
        assert isinstance(
            acceptance, codex_handle_module.CodexSteerAcceptance)
        assert acceptance.fence is boundary.fence
        assert handle._pending_response_boundaries == {}

        # A later live-detail overflow may shed frames, never the ordering
        # or identity controls. The gap belongs before the retained user
        # boundary.
        proof = codex_handle_module.CodexSteerUserIdentityProof(
            thread_id="thread-1",
            expected_turn_id="turn-1",
            native_turn_id="native-turn-1",
            native_message_id="native-message-2",
            client_message_id="message-2",
            generation=0,
        )
        assert queue.put_nowait(before)
        queue.put_control_nowait(acceptance.fence)
        queue.put_control_first_nowait(proof)
        queue.begin_gap(CodexManagedOverflow("turn-1"))
        assert isinstance(await queue.get(), CodexManagedOverflow)
        assert await queue.get() is proof
        assert await queue.get() is acceptance.fence
        acceptance.fence.release_now()

    asyncio.run(run())


@pytest.mark.parametrize("stream_kind", ["managed", "spontaneous"])
def test_wrapper_steer_does_not_wait_for_fence_after_end_was_dequeued(
    stream_kind,
):
    async def run():
        machine, transport = _mk_machine()
        handle = CodexHandle(_Cfg())
        handle.proc = SimpleNamespace(returncode=None)
        handle.thread_id = "steer-session"
        handle.turn_id = "native-turn"
        handle.turn_active = True
        handle.remember_owned_turn_id("native-turn")
        if stream_kind == "managed":
            handle._open_managed_stream()
            queue = handle._turn_q
        else:
            handle._spontaneous_turn_id = "native-turn"
            handle._open_spontaneous_stream("native-turn")
            queue = handle._spontaneous_q
        assert queue is not None
        ctx = _install_running_steer_context(machine, handle)
        end_dequeued = asyncio.Event()
        gate_released = asyncio.Event()

        async def consume_terminal():
            raw = await queue.get()
            assert isinstance(raw, dict)
            assert raw.get("method") == "turn/completed"
            assert queue.end_delivered is True
            end_dequeued.set()
            await ctx.codex_steer_gate.wait()
            gate_released.set()

        consumer = asyncio.create_task(consume_terminal())

        async def send(request):
            assert request["method"] == "turn/steer"
            await handle._dispatch({
                "method": "turn/completed",
                "params": {
                    "threadId": handle.thread_id,
                    "turn": {
                        "id": "native-turn",
                        "status": "completed",
                    },
                },
            })
            await end_dequeued.wait()
            await handle._dispatch({
                "jsonrpc": "2.0",
                "id": request["id"],
                "result": {"turnId": "native-turn"},
            })

        handle._send = send
        result = await asyncio.wait_for(
            machine._handle_steer(Steer(
                sid=ctx.key,
                cmd_id="steer-command",
                client_id="client-1",
                prompt="one final constraint",
                msg_id="steer-message",
            )),
            timeout=0.5,
        )
        await consumer

        assert isinstance(result, TurnSteered)
        assert transport.sent[-1] is result
        assert gate_released.is_set()
        assert queue.end_delivered is True
        assert handle._pending_response_boundaries == {}
        assert not any(
            isinstance(item, codex_handle_module.CodexSteerFence)
            for item, _size in queue._items
        )

    asyncio.run(run())


def test_codex_steer_releases_response_fence_when_provider_repair_fails(
    monkeypatch,
):
    async def run():
        handle = CodexHandle(_Cfg())
        handle.proc = SimpleNamespace(returncode=None)
        handle.thread_id = "thread-1"
        handle.turn_id = "turn-1"
        handle.turn_active = True
        handle.remember_owned_turn_id("turn-1")
        handle._open_managed_stream()
        queue = handle._turn_q
        assert queue is not None
        captured = []

        async def send(request):
            await handle._dispatch({
                "jsonrpc": "2.0",
                "id": request["id"],
                "result": {"turnId": "turn-1"},
            })
            captured.extend(handle._pending_response_boundaries.values())

        async def fail_repair(**_kwargs):
            raise RuntimeError("repair failed")

        monkeypatch.setattr(handle, "_send", send)
        monkeypatch.setattr(
            handle, "_restore_http_provider_state", fail_repair)
        with pytest.raises(codex_handle_module.CodexSteerOutcomeUnknown):
            await handle.steer("continue")

        assert len(captured) == 1
        fence = captured[0].fence
        assert isinstance(fence, codex_handle_module.CodexSteerFence)
        assert fence.release.is_set()
        assert handle._pending_response_boundaries == {}
        assert await queue.get() is fence

    asyncio.run(run())


def test_codex_request_timeout_cleans_pending_steer_boundary(monkeypatch):
    async def run():
        handle = CodexHandle(_Cfg())
        boundary = codex_handle_module._CodexSteerResponseBoundary(
            "thread-1", "turn-1")

        async def send(_request):
            return None

        monkeypatch.setattr(codex_handle_module, "_REQ_TIMEOUT", 0.01)
        monkeypatch.setattr(handle, "_send", send)
        with pytest.raises(asyncio.TimeoutError):
            await handle._request(
                "turn/steer",
                {},
                response_boundary=boundary,
            )

        assert handle._pending == {}
        assert handle._pending_response_boundaries == {}

    asyncio.run(run())


def test_codex_disconnect_releases_pending_steer_boundary():
    async def run():
        handle = CodexHandle(_Cfg())
        boundary = codex_handle_module._CodexSteerResponseBoundary(
            "thread-1", "turn-1")
        boundary.fence = codex_handle_module.CodexSteerFence()
        handle._pending_response_boundaries[7] = boundary

        await handle.disconnect()

        assert boundary.fence.release.is_set()
        assert handle._pending_response_boundaries == {}

    asyncio.run(run())


def test_codex_steer_rejects_a_result_for_another_turn_without_rebinding():
    async def run():
        handle = CodexHandle(_Cfg())
        handle.proc = SimpleNamespace(returncode=None)
        handle.thread_id = "thread-1"
        handle.turn_id = "turn-1"
        handle.turn_active = True

        async def request(method, params, *, response_boundary=None):
            assert method == "turn/steer"
            assert params["expectedTurnId"] == "turn-1"
            return {"turnId": "turn-2"}

        handle._request = request
        with pytest.raises(
            codex_handle_module.CodexAppServerError,
        ) as caught:
            await handle.steer("continue")

        assert caught.value.steer_turn_changed is True
        assert handle.turn_id == "turn-1"
        assert handle.turn_active is True

    asyncio.run(run())


def test_codex_steer_transport_failure_is_outcome_unknown():
    async def run():
        handle = CodexHandle(_Cfg())
        handle.proc = SimpleNamespace(returncode=None)
        handle.thread_id = "thread-1"
        handle.turn_id = "turn-1"
        handle.turn_active = True

        async def request(method, params, *, response_boundary=None):
            assert method == "turn/steer"
            assert params["expectedTurnId"] == "turn-1"
            raise RuntimeError("response channel closed after write")

        handle._request = request
        with pytest.raises(codex_handle_module.CodexSteerOutcomeUnknown):
            await handle.steer(
                "continue",
                client_user_message_id="message-2",
            )

        assert handle.turn_id == "turn-1"
        assert handle.turn_active is True

    asyncio.run(run())


@pytest.mark.parametrize("turn_kind", ["review", "compact"])
def test_codex_structured_active_turn_not_steerable_error_is_preserved(
        turn_kind):
    error = codex_handle_module.CodexAppServerError({
        "code": -32600,
        "message": "invalid request",
        "data": {
            "codexErrorInfo": {
                "activeTurnNotSteerable": {"turnKind": turn_kind},
            },
        },
    })

    assert error.code == -32600
    assert error.active_turn_not_steerable is True
    assert error.unsteerable_turn_kind == turn_kind
    assert error.steer_turn_changed is False


def _install_running_steer_context(machine, sdk):
    ctx = _mk_ctx("steer-session", "steer-session")
    ctx.engine = "codex"
    ctx.sdk = sdk
    ctx.state = "running"
    ctx.active_msg_id = "original-message"
    ctx.turn_task = object()
    ctx.codex_checkpoint_turn_id = "native-turn"
    ctx.codex_checkpoint_ready = True
    ctx.codex_checkpoint_accepted = True
    machine.sessions[ctx.key] = ctx
    return ctx


def test_wrapper_steer_success_echoes_without_mutating_turn_lifecycle():
    class Sdk:
        turn_id = "native-turn"
        turn_active = True

        def __init__(self):
            self.calls = []

        async def steer(
            self, prompt, images=None, *, client_user_message_id=None,
        ):
            self.calls.append((prompt, images, client_user_message_id))
            return self.turn_id

    async def run():
        machine, transport = _mk_machine()
        sdk = Sdk()
        ctx = _install_running_steer_context(machine, sdk)
        original_task = ctx.turn_task

        result = await machine._handle_steer(Steer(
            sid=ctx.key,
            cmd_id="steer-command",
            client_id="client-1",
            prompt="check the other branch",
            msg_id="steer-message",
        ))

        assert isinstance(result, TurnSteered)
        assert result.msg_id == "steer-message"
        assert result.turn_id == "native-turn"
        assert result.prompt == "check the other branch"
        assert result.sid == ctx.key
        assert sdk.calls == [
            ("check the other branch", [], "steer-message"),
        ]
        assert transport.sent[-1] is result
        assert ctx.state == "running"
        assert ctx.turn_task is original_task
        assert ctx.active_msg_id == "steer-message"
        assert ctx.interrupt_deadline is None
        assert not ctx.interrupt_event.is_set()
        assert sdk.turn_id == "native-turn"
        assert sdk.turn_active is True
        assert ctx.codex_checkpoint_turn_id == "native-turn"
        assert ctx.codex_checkpoint_ready is True
        assert ctx.codex_checkpoint_accepted is True

    asyncio.run(run())


def test_wrapper_steer_rebinds_lease_before_live_echo_failure():
    class Sdk:
        turn_id = "native-turn"
        turn_active = True
        shared_daemon_affinity = True

        async def steer(
            self, prompt, images=None, *, client_user_message_id=None,
        ):
            assert prompt == "accepted before disconnect"
            assert images == []
            assert client_user_message_id == "steer-message"
            return self.turn_id

    async def run():
        machine, transport = _mk_machine()
        ctx = _install_running_steer_context(machine, Sdk())
        machine._claim_codex_turn(
            ctx, "native-turn", "original-message")
        original_send = transport.send

        async def fail_live_echo(message):
            if isinstance(message, TurnSteered):
                raise RuntimeError("relay disconnected after native acceptance")
            await original_send(message)

        transport.send = fail_live_echo
        result = await machine._handle_steer(Steer(
            sid=ctx.key,
            cmd_id="steer-command",
            client_id="client-1",
            prompt="accepted before disconnect",
            msg_id="steer-message",
        ))

        assert isinstance(result, TurnSteered)
        lease = machine._codex_turn_leases.get(ctx.key)
        assert lease is not None
        assert lease.turn_id == "native-turn"
        assert lease.msg_id == "steer-message"
        assert ctx.active_msg_id == "steer-message"

    asyncio.run(run())


def test_wrapper_steer_failure_is_correlated_without_lifecycle_mutation():
    class Sdk:
        turn_id = "native-turn"
        turn_active = True

        async def steer(self, *_args, **_kwargs):
            raise codex_handle_module.CodexAppServerError({
                "code": -32600,
                "message": "invalid request",
                "data": {
                    "codexErrorInfo": {
                        "activeTurnNotSteerable": {"turnKind": "review"},
                    },
                },
            })

    async def run():
        machine, transport = _mk_machine()
        ctx = _install_running_steer_context(machine, Sdk())
        original_task = ctx.turn_task

        result = await machine._handle_steer(Steer(
            sid=ctx.key,
            prompt="continue",
            msg_id="steer-message",
            cmd_id="steer-command",
            client_id="client-1",
        ))

        assert isinstance(result, Error)
        assert result.code == ERR_NOT_STEERABLE
        assert result.msg_id == "steer-message"
        assert result.request_id == "steer-command"
        assert result.to == "client-1"
        assert transport.sent[-1] is result
        assert not any(isinstance(event, TurnSteered)
                       for event in transport.sent)
        assert ctx.state == "running"
        assert ctx.turn_task is original_task
        assert ctx.active_msg_id == "original-message"
        assert ctx.interrupt_deadline is None
        assert not ctx.interrupt_event.is_set()
        assert ctx.sdk.turn_id == "native-turn"
        assert ctx.sdk.turn_active is True
        assert ctx.codex_checkpoint_turn_id == "native-turn"
        assert ctx.codex_checkpoint_ready is True
        assert ctx.codex_checkpoint_accepted is True

    asyncio.run(run())


def test_wrapper_rejects_new_steer_after_interrupt_has_started():
    class Sdk:
        turn_id = "native-turn"
        turn_active = True

        def __init__(self):
            self.calls = 0

        async def steer(self, *_args, **_kwargs):
            self.calls += 1
            return self.turn_id

    async def run():
        machine, _transport = _mk_machine()
        sdk = Sdk()
        ctx = _install_running_steer_context(machine, sdk)
        ctx.state = "interrupting"

        result = await machine._handle_steer(Steer(
            sid=ctx.key,
            prompt="too late",
            msg_id="steer-message",
            cmd_id="steer-command",
            client_id="client-1",
        ))

        assert isinstance(result, Error)
        assert result.code == ERR_NOT_STEERABLE
        assert sdk.calls == 0
        assert ctx.state == "interrupting"

    asyncio.run(run())


def test_wrapper_rejects_steer_while_turn_start_owner_is_unproven():
    class Sdk:
        turn_id = "unproven-native-turn"
        turn_active = True

        def __init__(self):
            self.calls = 0

        async def steer(self, *_args, **_kwargs):
            self.calls += 1
            return self.turn_id

    async def run():
        machine, transport = _mk_machine()
        sdk = Sdk()
        ctx = _install_running_steer_context(machine, sdk)
        ctx.codex_turn_start_reconciling = True

        result = await machine._handle_steer(Steer(
            sid=ctx.key,
            prompt="must not reach an unproven turn",
            msg_id="steer-message",
            cmd_id="steer-command",
            client_id="client-1",
        ))

        assert isinstance(result, Error)
        assert result.code == ERR_NOT_STEERABLE
        assert result.to == "client-1"
        assert sdk.calls == 0
        assert not any(
            isinstance(event, TurnSteered) for event in transport.sent
        )

    asyncio.run(run())


def test_wrapper_rechecks_turn_start_reconciliation_inside_steer_lock():
    class Sdk:
        turn_id = "unproven-native-turn"
        turn_active = True

        def __init__(self):
            self.calls = 0

        async def steer(self, *_args, **_kwargs):
            self.calls += 1
            return self.turn_id

    async def run():
        machine, _transport = _mk_machine()
        sdk = Sdk()
        ctx = _install_running_steer_context(machine, sdk)
        await ctx.steer_lock.acquire()
        try:
            task = asyncio.create_task(machine._handle_steer(Steer(
                sid=ctx.key,
                prompt="races the generation disconnect",
                msg_id="steer-message",
                cmd_id="steer-command",
                client_id="client-1",
            )))
            # Let the command pass its initial check and block on steer_lock.
            await asyncio.sleep(0)
            ctx.codex_turn_start_reconciling = True
        finally:
            ctx.steer_lock.release()

        result = await asyncio.wait_for(task, timeout=1.0)
        assert isinstance(result, Error)
        assert result.code == ERR_NOT_STEERABLE
        assert sdk.calls == 0

    asyncio.run(run())


def test_wrapper_uncertain_steer_waits_for_exact_native_user_identity():
    class Sdk:
        turn_id = "native-turn"
        turn_active = True

        def __init__(self):
            self.calls = 0

        async def steer(self, *_args, **_kwargs):
            self.calls += 1
            raise codex_handle_module.CodexSteerOutcomeUnknown(
                "response lost")

    async def run():
        machine, transport = _mk_machine()
        sdk = Sdk()
        ctx = _install_running_steer_context(machine, sdk)
        command = Steer(
            sid=ctx.key,
            prompt="continue",
            msg_id="steer-message",
            cmd_id="steer-command",
            client_id="client-1",
        )

        result = await machine._handle_steer(command)

        assert isinstance(result, Error)
        assert result.code == ERR_STEER_UNKNOWN
        assert result.request_id == "steer-command"
        assert ctx.codex_uncertain_steer is not None
        assert ctx.codex_steer_gate.is_set()
        assert sdk.calls == 1
        assert not any(
            isinstance(event, TurnSteered) for event in transport.sent)

        duplicate = await machine._handle_steer(Steer(
            sid=ctx.key,
            prompt="do not duplicate",
            msg_id="steer-message-2",
            cmd_id="steer-command-2",
            client_id="client-1",
        ))
        assert isinstance(duplicate, Error)
        assert duplicate.code == ERR_STEER_UNKNOWN
        assert sdk.calls == 1

        foreign = {
            "method": "item/started",
            "params": {
                "threadId": ctx.session_id,
                "turnId": "native-turn",
                "item": {
                    "id": "foreign-user",
                    "type": "userMessage",
                    "clientId": "another-message",
                },
            },
        }
        assert await machine._confirm_uncertain_codex_steer(
            ctx, foreign) is False

        exact = {
            "method": "item/started",
            "params": {
                "threadId": ctx.session_id,
                "turnId": "native-turn",
                "item": {
                    "id": "steered-user",
                    "type": "userMessage",
                    "clientId": "steer-message",
                },
            },
        }
        assert await machine._confirm_uncertain_codex_steer(
            ctx, exact) is True
        assert ctx.codex_uncertain_steer is None
        assert ctx.active_msg_id == "steer-message"
        steered = [
            event for event in transport.sent
            if isinstance(event, TurnSteered)
        ]
        assert len(steered) == 1
        assert steered[0].msg_id == "steer-message"

        completed = {
            **exact,
            "method": "item/completed",
        }
        assert await machine._confirm_uncertain_codex_steer(
            ctx, completed) is False
        assert len([
            event for event in transport.sent
            if isinstance(event, TurnSteered)
        ]) == 1

    asyncio.run(run())


def test_wrapper_reliable_steer_retry_replays_echo_without_second_rpc():
    class Sdk:
        turn_id = "native-turn"
        turn_active = True

        def __init__(self):
            self.calls = 0

        async def steer(self, *_args, **_kwargs):
            self.calls += 1
            return self.turn_id

    async def run():
        machine, transport = _mk_machine()
        sdk = Sdk()
        ctx = _install_running_steer_context(machine, sdk)
        command = Steer(
            sid=ctx.key,
            prompt="continue",
            msg_id="steer-message",
            cmd_id="steer-command",
            client_id="client-1",
        )

        await machine._process_command(command)
        await machine._process_command(command)

        steered = [
            event for event in transport.sent
            if isinstance(event, TurnSteered)
        ]
        acks = [
            event for event in transport.sent
            if isinstance(event, CommandAck)
        ]
        assert sdk.calls == 1
        assert len(steered) == 1
        assert steered[0].to is None
        assert [event.msg_id for event in steered] == ["steer-message"]
        assert len(acks) == 2
        assert all(event.cmd_id == "steer-command" for event in acks)

    asyncio.run(run())


def test_wrapper_stop_is_not_blocked_by_pending_steer():
    class Sdk:
        turn_id = "native-turn"
        turn_active = True

        def __init__(self):
            self.steer_started = asyncio.Event()
            self.release_steer = asyncio.Event()
            self.interrupted = asyncio.Event()

        async def steer(self, *_args, **_kwargs):
            self.steer_started.set()
            await self.release_steer.wait()
            return self.turn_id

        async def interrupt(self):
            self.interrupted.set()

    async def run():
        machine, _transport = _mk_machine()
        sdk = Sdk()
        ctx = _install_running_steer_context(machine, sdk)
        steer_task = asyncio.create_task(machine._handle_steer(Steer(
            sid=ctx.key,
            cmd_id="steer-command",
            client_id="client-1",
            prompt="continue",
            msg_id="steer-message",
        )))
        await asyncio.wait_for(sdk.steer_started.wait(), timeout=1)

        await asyncio.wait_for(
            machine._handle_interrupt(Interrupt(sid=ctx.key)),
            timeout=1,
        )

        assert sdk.interrupted.is_set()
        assert not steer_task.done()
        assert ctx.state == "interrupting"
        sdk.release_steer.set()
        await asyncio.wait_for(steer_task, timeout=1)

    asyncio.run(run())


def test_codex_stream_terminal_waits_for_accepted_steer_boundary():
    class Sdk:
        async def receive_spontaneous_response(self, turn_id):
            assert turn_id == "native-turn"
            yield {
                "method": "turn/completed",
                "params": {"turn": {
                    "id": turn_id,
                    "status": "completed",
                }},
            }

    async def run():
        machine, transport = _mk_machine()
        ctx = _mk_ctx("steer-order", "steer-order")
        ctx.engine = "codex"
        ctx.sdk = Sdk()
        ctx.state = "running"
        ctx.codex_spontaneous_turn_id = "native-turn"
        ctx.codex_steer_gate.clear()
        machine.sessions[ctx.key] = ctx
        machine._record_codex_unavailable_turn = (
            lambda *_args, **_kwargs: asyncio.sleep(0))

        task = asyncio.create_task(machine._run_codex_spontaneous_turn(
            ctx, "native-turn", announce_running=False))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not any(
            isinstance(event, TurnEnd) for event in transport.sent)

        await machine._emit(ctx, TurnSteered(
            msg_id="steer-message",
            turn_id="native-turn",
            prompt="one more constraint",
        ))
        ctx.codex_steer_gate.set()
        await asyncio.wait_for(task, timeout=1)

        narrative = [
            event.type for event in transport.sent
            if isinstance(event, (TurnSteered, TurnEnd))
        ]
        assert narrative == ["turn_steered", "turn_end"]
        assert ctx.state == "idle"

    asyncio.run(run())


def test_codex_steer_fence_drains_old_backlog_before_new_user_boundary():
    class Sdk:
        turn_id = "native-turn"
        turn_active = True

        def __init__(self):
            self.queue = asyncio.Queue()

        async def receive_spontaneous_response(self, turn_id):
            assert turn_id == self.turn_id
            while True:
                value = await self.queue.get()
                yield value
                if (
                    isinstance(value, dict)
                    and value.get("method") == "turn/completed"
                ):
                    return

        async def steer(
            self, prompt, images=None, *, client_user_message_id=None,
        ):
            assert prompt == "new constraint"
            assert images == []
            assert client_user_message_id == "steer-message"
            await self.queue.put({
                "method": "item/agentMessage/delta",
                "params": {
                    "threadId": "steer-backlog",
                    "turnId": self.turn_id,
                    "itemId": "old-output",
                    "delta": "old backlog",
                },
            })
            fence = codex_handle_module.CodexSteerFence()
            await self.queue.put(fence)
            return codex_handle_module.CodexSteerAcceptance(
                self.turn_id, fence)

    async def run():
        machine, transport = _mk_machine()
        sdk = Sdk()
        ctx = _mk_ctx("steer-backlog", "steer-backlog")
        ctx.engine = "codex"
        ctx.sdk = sdk
        ctx.state = "running"
        ctx.active_msg_id = "original-message"
        ctx.codex_spontaneous_turn_id = sdk.turn_id
        machine.sessions[ctx.key] = ctx
        machine._record_codex_unavailable_turn = (
            lambda *_args, **_kwargs: asyncio.sleep(0))

        consumer = asyncio.create_task(machine._run_codex_spontaneous_turn(
            ctx, sdk.turn_id, announce_running=False))
        await asyncio.sleep(0)
        steer = asyncio.create_task(machine._handle_steer(Steer(
            sid=ctx.key,
            cmd_id="steer-command",
            client_id="client-1",
            prompt="new constraint",
            msg_id="steer-message",
        )))
        result = await asyncio.wait_for(steer, timeout=1)
        assert isinstance(result, TurnSteered)

        await sdk.queue.put({
            "method": "item/agentMessage/delta",
            "params": {
                "threadId": "steer-backlog",
                "turnId": sdk.turn_id,
                "itemId": "new-output",
                "delta": "new output",
            },
        })
        await sdk.queue.put({
            "method": "turn/completed",
            "params": {
                "threadId": "steer-backlog",
                "turn": {
                    "id": sdk.turn_id,
                    "status": "completed",
                },
            },
        })
        await asyncio.wait_for(consumer, timeout=1)

        narrative = [
            ("delta", event.text)
            if isinstance(event, Delta)
            else (event.type, getattr(event, "msg_id", None))
            for event in transport.sent
            if isinstance(event, (Delta, TurnSteered, TurnEnd))
        ]
        assert narrative == [
            ("delta", "old backlog"),
            ("turn_steered", "steer-message"),
            ("delta", "new output"),
            ("turn_end", None),
        ]

    asyncio.run(run())


def test_codex_goal_pause_keeps_current_auto_turn_visible_and_confirms_exact_request():
    async def run():
        machine, transport = _mk_machine()
        ctx = _mk_ctx("goal-pause", "goal-pause")
        ctx.engine = "codex"
        ctx.state = "running"
        ctx.codex_spontaneous_turn_id = "live-auto-turn"
        calls = []
        async def set_goal(**kwargs):
            calls.append(kwargs)
            return {"threadId": ctx.session_id, "objective": "ship", "engine": "codex",
                "status": kwargs["status"], "tokensUsed": 123, "timeUsedSeconds": 3, "tokenBudget": 1000}
        ctx.sdk = SimpleNamespace(set_goal=set_goal)
        machine.sessions[ctx.key] = ctx
        for status in ["paused", "complete"]:
            result = await machine._handle_set_goal(SimpleNamespace(sid=ctx.key, client_id="viewer",
                cmd_id="change-" + status, objective=None, token_budget=None, status=status))
            assert isinstance(result, GoalState) and result.goal.status == status
            assert result.request_id == "change-" + status
            assert ctx.state == "running" and ctx.codex_spontaneous_turn_id == "live-auto-turn"
        assert calls == [{"status": "paused"}, {"status": "complete"}]
        assert not any(isinstance(frame, (TurnEnd, Error)) for frame in transport.sent)
    asyncio.run(run())
