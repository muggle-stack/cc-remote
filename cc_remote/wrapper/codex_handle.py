"""Codex app-server lifecycle: connect / query / interrupt / receive / disconnect.

The Codex analog of SdkHandle (sdk.py). Drives either a private ``app-server
--stdio`` process (Work/compatibility) or one short-lived ``app-server proxy``
connection to the official shared Code daemon. Both present the SAME async
JSON-RPC surface the machine's per-turn consumer expects:

  connect(resume_id, cwd) -> initialize/initialized handshake + thread/start|resume
  query(prompt)           -> turn/start (opens a fresh per-turn queue)
  receive_response()      -> async-gen of raw notification dicts until turn/completed
  interrupt()             -> turn/interrupt {threadId, turnId}
  disconnect()            -> terminate only the owned stdio/proxy subprocess

Model-agnostic: whatever backend Codex is pointed at (user's cc-switch) is Codex's
concern. The sole exception is a process-local HTTP transport alias for an
oversized Codex Desktop/OpenAI resume whose native WebSocket transport is known
to fail before Codex can perform its own HTTPS fallback. It never mutates the
user's config or changes third-party providers.
"""
from __future__ import annotations

import asyncio
import base64
from datetime import date, timedelta
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import signal
import sqlite3
import sys
import time
from collections import OrderedDict, deque
from typing import Any, Awaitable, Callable, Optional

from cc_remote import __version__
from cc_remote.media_upload import MEDIA_PROMPT_MARKER
from cc_remote.rpc_reply import release_reply
from cc_remote.wrapper.artifact_inspection import SERVER_NAME as ARTIFACT_PREVIEW_SERVER
from cc_remote.wrapper.artifact_inspection import (
    CodexArtifactScope,
    bind_codex_scope,
    codex_mcp_config,
    discard_pending_codex_scope,
    prepare_codex_scope,
)
from cc_remote.wrapper.rollout_io import rollout_open, rollout_size
from cc_remote.log import logger
from cc_remote.task_store import parse_task_receipt
from cc_remote.wrapper.token_usage import CodexUsageTracker
from cc_remote.wrapper.btw_history import CodexBtwCompletions
from cc_remote.wrapper.codex_video import prepare_video_inputs
from cc_remote.wrapper.video_inspection import inspect_video
from cc_remote.protocol import (
    MAX_SAFE_WIRE_INTEGER,
    MAX_SAFE_WIRE_TIMESTAMP_SECONDS,
    MAX_STATUS_RESET_CREDITS,
    MAX_STATUS_USAGE_BUCKETS,
    Notice,
    Fast,
    RateLimitUpdate,
    ThreadGoal,
)
from cc_remote.wrapper.codex_daemon import (
    CodexServerIdentity,
    CodexDaemonUpgradeRequired,
    CodexDaemonManager,
    codex_daemon_mode,
    default_codex_daemon_manager,
)
from cc_remote.wrapper.codex_context_settings import NativeContextSettings, model_context_bounds
from cc_remote.wrapper.codex_sessions import (
    codex_approval,
    codex_context_window,
    codex_effort,
    codex_service_tier,
    codex_model,
    codex_rollout_path,
    codex_web_search,
)
from cc_remote.wrapper.codex_provider_repair import (
    CANONICAL_OPENAI_PROVIDER_ID,
    HTTP_COMPAT_PROVIDER_ID,
    canonical_thread_provider_is_restored,
    repair_http_provider_records,
)
from cc_remote.wrapper.codex_runtime import (
    codex_env as _runtime_codex_env,
    codex_startup,
    codex_version as _runtime_codex_version,
    resolve_codex_bin as _runtime_resolve_codex_bin,
)
from cc_remote.wrapper.codex_permissions import normalize_permission_profiles
from cc_remote.wrapper.codex_approvals import ApprovalDecision, valid_approval_decision
from cc_remote.wrapper.codex_errors import model_provider_mismatch
from cc_remote.wrapper.codex_models import (
    codex_catalog, normalize_service_tier, resolve_service_tier,
)
from cc_remote.wrapper.work_prompt import (
    WORK_BASE_INSTRUCTIONS,
    WORK_DEVELOPER_INSTRUCTIONS,
)
from cc_remote.wrapper.work_context import recover_codex_context_usage
from cc_remote.wrapper.codex_context_usage import read_codex_context_estimate

log = logger("cc_remote.wrapper.codex_handle")

_REQ_TIMEOUT = 60.0
_TASK_CALLBACK_ORIGIN_TIMEOUT_SECONDS = 0.5
_APPROVAL_TIMEOUT = 5 * 60.0
_MAX_SERVER_REQUEST_TASKS = 32
_THREAD_SETTINGS_NOTIFY_TIMEOUT = 1.0
_CONFIGURED_DEFAULT_EFFORT_CACHE_SECONDS = 30.0
_OWNED_TURN_IDS_MAX = 512
_STATUS_RATE_LIMIT_MAX = 16
_STATUS_USAGE_BUCKET_SCAN_MAX = 4096
_RUNTIME_EVENT_PENDING_MAX = 32
_RUNTIME_EVENT_SEEN_MAX = 128
_THREAD_DELETE_NOTIFY_MAX = 512
_THREAD_DELETE_NOTIFY_TIMEOUT = 1.0
_APP_SERVER_NOFILE_SOFT_LIMIT = 4096
_RLIMIT_EXEC = str(Path(__file__).with_name("rlimit_exec.py"))
_THREAD_ARCHIVE_NOTIFY_MAX = 512
_THREAD_ARCHIVE_NOTIFY_TIMEOUT = 1.0
_THREAD_DELETE_LIST_PAGE_SIZE = 100
_THREAD_DELETE_LIST_MAX_PAGES = 20
_THREAD_DELETE_LIST_MAX_IDS = 4096
_PENDING_STEER_USER_IDENTITIES_MAX = 512
_ACTIVE_STREAM_TURN_IDS_MAX = 8
_NOTICE_MESSAGE_MAX = 2 * 1024
_NOTICE_DETAIL_MAX = 4 * 1024
_NOTICE_PATH_MAX = 1024
_NOTICE_PATH_SAMPLE_MAX = 3
_MANAGED_QUEUE_MIN_ITEMS = 64
_MANAGED_QUEUE_MAX_ITEMS = 256
_MANAGED_QUEUE_MIN_BYTES = 4 * 1024 * 1024
_SPONTANEOUS_QUEUE_MIN_ITEMS = 64
_SPONTANEOUS_QUEUE_MAX_ITEMS = 256
_SPONTANEOUS_QUEUE_MIN_BYTES = 4 * 1024 * 1024
_WORK_SKILL_LIMIT = 512
_WORK_MCP_SERVER_LIMIT = 128
_WORK_PATH_MAX = 4096
_WORK_NAME_MAX = 256
_COMPACTION_CONTINUATION_GRACE_SECONDS = 5.0
_COMPACTION_CONTINUATION_PROBE_TIMEOUT_SECONDS = 1.0
_GOAL_PROMPT_CANDIDATE_TTL_SECONDS = 30.0
_PROXY_HANDSHAKE_MAX = 16 * 1024
_PROXY_HANDSHAKE_TIMEOUT = 5.0
_PROXY_MESSAGE_MAX = 16 * 1024 * 1024
_DAEMON_GENERATION_CONNECT_ATTEMPTS = 2
_TURN_START_RECONCILE_PAGE_SIZE = 8
_LIGHTWEIGHT_RESUME_MIN_VERSION = (0, 144, 6)
_THREAD_REVERT_MIN_VERSION = (0, 154, 0)
# The managed shared daemon intentionally follows Codex's standalone release
# channel.  The desktop app can temporarily bundle a newer official app-server
# core.  Only very large rollouts opt into that private core; normal Code
# sessions keep the shared daemon and its CLI <-> Remote live channel.
_OVERSIZED_RESUME_PRIVATE_CORE_MIN_BYTES = 256 * 1024 * 1024
_ROLLOUT_SESSION_META_MAX_BYTES = 1024 * 1024
_OPENAI_HTTP_BASE_URL = "https://chatgpt.com/backend-api/codex"
_CODEX_DESKTOP_BIN_CANDIDATES = (
    "/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex",
    "/Applications/Codex.app/Contents/Resources/codex-cli/bin/codex",
    "/Applications/ChatGPT.app/Contents/Resources/codex",
    "/Applications/Codex.app/Contents/Resources/codex",
)
_WEBSOCKET_GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_WORK_DISABLED_FEATURES = (
    "apps",
    "hooks",
    "memories",
    "multi_agent",
    "multi_agent_v2",
    "personality",
    "plugin_sharing",
    "plugins",
    "remote_plugin",
    "tool_suggest",
)
_HTTP_PROVIDER_PERSISTING_METHODS = frozenset({
    "review/start",
    "thread/compact/start",
    "thread/goal/clear",
    "thread/goal/set",
    "thread/revert",
    "thread/rollback",
    "thread/settings/update",
    "turn/start",
    "turn/steer",
})
_HTTP_PROVIDER_PERSISTING_NOTIFICATIONS = frozenset({
    "thread/settings/updated",
    "thread/status/changed",
    "turn/completed",
    "turn/started",
})
_EXTERNAL_THREAD_STARTED_SOURCES = frozenset({"cli", "vscode", "exec"})

ApprovalCallback = Callable[[str, dict], Awaitable[ApprovalDecision]]
InteractionCallback = Callable[[str, dict], Awaitable[dict[str, Any]]]
GoalCallback = Callable[[Optional[dict[str, Any]]], Awaitable[None]]
TurnLifecycleCallback = Callable[[str, str], Awaitable[None]]
ThreadStartedCallback = Callable[[str], None]
RuntimeEvent = Notice | RateLimitUpdate | Fast
RuntimeEventCallback = Callable[[RuntimeEvent], Awaitable[None]]


class CodexProxyProtocolError(RuntimeError):
    """The local proxy stream violated its RFC 6455 boundary."""


class CodexDaemonProxyClosed(RuntimeError):
    """A shared app-server proxy closed without a native turn terminal.

    This is an internal lifecycle signal, not an authoritative Codex terminal.
    Machine uses the previous initialized app-server version only after one
    bounded reconnect to distinguish an official daemon upgrade from an
    ordinary transport interruption. Raw proxy/daemon diagnostics are never
    carried to the browser.
    """

    __slots__ = ("app_server_version", "generation", "close_kind")

    def __init__(
        self,
        app_server_version: Optional[str],
        generation: int,
        *,
        close_kind: str,
    ) -> None:
        self.app_server_version = (
            app_server_version
            if isinstance(app_server_version, str) and app_server_version
            else None
        )
        self.generation = generation
        self.close_kind = close_kind
        super().__init__("Codex shared app-server proxy closed")


class CodexAppServerDisconnected(RuntimeError):
    """A resident JSON-RPC request lost its app-server transport."""

    __slots__ = ("app_server_version", "generation")

    def __init__(
        self,
        app_server_version: Optional[str],
        generation: int,
    ) -> None:
        self.app_server_version = (
            app_server_version
            if isinstance(app_server_version, str) and app_server_version
            else None
        )
        self.generation = generation
        super().__init__("codex app-server disconnected")


class CodexTurnStartDisconnected(RuntimeError):
    """``turn/start`` lost its response after the submission boundary.

    ``accepted`` is true only when the old generation emitted an exact
    ``clientUserMessageId`` user item before disconnecting.  False means the
    outcome is unknown, not that replay is safe.
    """

    __slots__ = (
        "accepted",
        "app_server_version",
        "client_message_id",
        "generation",
        "native_turn_id",
        "native_message_id",
    )

    def __init__(
        self,
        app_server_version: Optional[str],
        generation: int,
        *,
        accepted: bool,
        client_message_id: Optional[str] = None,
        native_turn_id: Optional[str] = None,
        native_message_id: Optional[str] = None,
    ) -> None:
        self.accepted = bool(accepted)
        self.app_server_version = (
            app_server_version
            if isinstance(app_server_version, str) and app_server_version
            else None
        )
        self.generation = generation
        self.client_message_id = client_message_id
        self.native_turn_id = native_turn_id
        self.native_message_id = native_message_id
        super().__init__("Codex turn/start outcome interrupted by disconnect")


class CodexTurnStartReconciliation:
    """Bounded authoritative state for one interrupted ``turn/start``.

    ``matched_turn_id`` is populated only when the replacement app-server
    exposes the exact registered client id/native user item (or the already
    proven native task id).  ``thread_active`` without a match is deliberately
    not ownership proof; Machine keeps the session blocked and polls instead of
    adopting or replaying somebody else's concurrent turn.
    """

    __slots__ = (
        "active_turn_id",
        "latest_turn_id",
        "matched_turn_active",
        "matched_turn_id",
        "matched_turn_is_latest",
        "newer_turns_present",
        "page_truncated",
        "thread_active",
    )

    def __init__(
        self,
        *,
        thread_active: bool,
        active_turn_id: Optional[str],
        matched_turn_id: Optional[str],
        matched_turn_active: bool,
        latest_turn_id: Optional[str] = None,
        matched_turn_is_latest: bool = False,
        newer_turns_present: bool = False,
        page_truncated: bool = False,
    ) -> None:
        self.thread_active = bool(thread_active)
        self.active_turn_id = active_turn_id
        self.matched_turn_id = matched_turn_id
        self.matched_turn_active = bool(matched_turn_active)
        self.latest_turn_id = latest_turn_id
        self.matched_turn_is_latest = bool(matched_turn_is_latest)
        self.newer_turns_present = bool(newer_turns_present)
        self.page_truncated = bool(page_truncated)


class _CodexDaemonGenerationChanged(RuntimeError):
    """The managed daemon child changed while a proxy was initializing."""


class CodexSharedThreadNotLoaded(RuntimeError):
    """Only an exact thread/read miss can request a fresh shared resume."""


class CodexEphemeralThreadGone(RuntimeError):
    """The exact in-memory fork no longer exists; never silently re-fork it."""

    def __init__(self, thread_id: str):
        self.thread_id = thread_id
        super().__init__("Codex ephemeral thread has been destroyed")


class CodexAppServerError(RuntimeError):
    """Typed JSON-RPC error returned by the official Codex app-server."""

    def __init__(self, error: Any):
        self.error = error
        self.code = error.get("code") if isinstance(error, dict) else None
        data = error.get("data") if isinstance(error, dict) else None
        message = error.get("message") if isinstance(error, dict) else None
        self.model_provider_mismatch = model_provider_mismatch(self.code, data, message)
        self.codex_error_info = (
            data.get("codexErrorInfo")
            if isinstance(data, dict)
            and isinstance(data.get("codexErrorInfo"), dict)
            else {}
        )
        fragments: list[str] = []
        if isinstance(error, dict):
            for value in (error.get("message"), error.get("data")):
                if isinstance(value, str):
                    fragments.append(value)
                elif isinstance(value, dict):
                    nested = value.get("message")
                    if isinstance(nested, str):
                        fragments.append(nested)
        elif isinstance(error, str):
            fragments.append(error)
        self.message = " ".join(fragments)[:4096]
        # Preserve the previous RuntimeError text for callers/tests which match
        # native app-server diagnostics, while exposing structured fields to
        # control paths that need an authoritative classification.
        super().__init__(str(error))

    @property
    def no_active_turn(self) -> bool:
        return "no active turn to interrupt" in self.message.lower()

    @property
    def active_turn_not_steerable(self) -> bool:
        if isinstance(
            self.codex_error_info.get("activeTurnNotSteerable"), dict
        ):
            return True
        compact = re.sub(r"[^a-z]", "", self.message.lower())
        return "activeturnnotsteerable" in compact

    @property
    def unsteerable_turn_kind(self) -> Optional[str]:
        value = self.codex_error_info.get("activeTurnNotSteerable")
        if not isinstance(value, dict):
            return None
        kind = value.get("turnKind")
        return kind if isinstance(kind, str) else None

    @property
    def steer_turn_changed(self) -> bool:
        text = self.message.lower()
        return (
            "expectedturnid" in re.sub(r"[^a-z]", "", text)
            or ("expected turn" in text and "mismatch" in text)
            or ("expected active turn id" in text and "but found" in text)
            or "no active turn" in text
        )


class CodexNoActiveTurnError(RuntimeError):
    """A strict interrupt target was authoritatively reported inactive."""

    def __init__(self, thread_id: str, turn_id: str):
        self.thread_id = thread_id
        self.turn_id = turn_id
        super().__init__("Codex app-server reports no active turn")


class CodexSteerOutcomeUnknown(RuntimeError):
    """turn/steer was written but no authoritative response was observed."""


class CodexArchiveOutcomeUnknown(RuntimeError):
    """thread/archive was submitted without an authoritative response."""


def _restore_nullable_explicit_effort(
    handle: Any,
    effort: object,
    *,
    thread_id: object,
    model: object,
    cwd: object,
) -> bool:
    """Restore one previously confirmed explicit effort after nullable resume.

    The new app-server's concrete value always wins. A nullable response may
    reuse the old explicit value only when the native thread, model and cwd all
    still match. Display projections and catalog/config defaults are never
    accepted as restoration sources.
    """
    if (
        not isinstance(effort, str)
        or not effort.strip()
        or not isinstance(thread_id, str)
        or not thread_id
        or not isinstance(model, str)
        or not model
        or not isinstance(cwd, str)
        or not cwd
        or getattr(handle, "effort", None) is not None
        or getattr(handle, "thread_id", None) != thread_id
        or getattr(handle, "model", None) != model
    ):
        return False
    current_cwd = getattr(handle, "_cwd", None) or getattr(handle, "cwd", None)
    if not isinstance(current_cwd, str) or not current_cwd:
        return False
    expected_cwd = os.path.realpath(cwd)
    if os.path.realpath(current_cwd) != expected_cwd:
        return False

    restored = effort.strip()[:64]
    handle.effort = restored
    handle.applied_effort = restored
    handle.display_effort = restored
    handle.display_effort_model = model
    handle.display_effort_cwd = expected_cwd
    handle.display_effort_generation = getattr(handle, "_generation", None)
    handle._display_effort_retry_at = None
    return True


def _websocket_client_frame(
    payload: bytes, *, opcode: int = 0x1, fin: bool = True,
) -> bytes:
    """Build one masked client frame for the local app-server proxy."""
    if opcode not in {0x0, 0x1, 0x2, 0x8, 0x9, 0xA}:
        raise CodexProxyProtocolError("invalid WebSocket opcode")
    if len(payload) > _PROXY_MESSAGE_MAX:
        raise CodexProxyProtocolError("WebSocket payload exceeds limit")
    if opcode >= 0x8 and (not fin or len(payload) > 125):
        raise CodexProxyProtocolError("invalid WebSocket control frame")
    first = (0x80 if fin else 0) | opcode
    length = len(payload)
    if length <= 125:
        header = bytes((first, 0x80 | length))
    elif length <= 0xFFFF:
        header = bytes((first, 0x80 | 126)) + length.to_bytes(2, "big")
    else:
        header = bytes((first, 0x80 | 127)) + length.to_bytes(8, "big")
    mask = os.urandom(4)
    if len(mask) != 4:
        raise CodexProxyProtocolError("invalid WebSocket mask")
    masked = bytes(value ^ mask[index & 3]
                   for index, value in enumerate(payload))
    return header + mask + masked


class CodexSpontaneousOverflow:
    """Internal bridge signal: live detail was shed to protect stdout reading."""

    __slots__ = ("turn_id",)

    def __init__(self, turn_id: str):
        self.turn_id = turn_id


class CodexManagedOverflow:
    """Internal signal: managed live detail was shed before its consumer ran."""

    __slots__ = ("turn_id",)

    def __init__(self, turn_id: Optional[str]):
        self.turn_id = turn_id


class CodexSpontaneousClosed:
    """Internal bridge signal: app-server ended before a terminal notification."""

    __slots__ = ("turn_id",)

    def __init__(self, turn_id: str):
        self.turn_id = turn_id


class CodexSteerFence:
    """In-order barrier between pre-steer and post-steer notifications."""

    __slots__ = ("reached", "release")

    def __init__(self):
        self.reached = asyncio.Event()
        self.release = asyncio.Event()

    def release_now(self) -> None:
        self.release.set()


class CodexSteerUserIdentityProof:
    """Content-free proof that one official user item is a Remote input.

    Shared app-server notifications can flush either ``turn/start`` or a steer
    under a different native task from the control turn returned to this handle.
    The foreign frame must remain filtered, but its exact upstream ``clientId``
    is safe to use as an identity bridge when this generation registered it.
    """

    __slots__ = (
        "thread_id",
        "expected_turn_id",
        "native_turn_id",
        "native_message_id",
        "client_message_id",
        "generation",
        "kind",
    )

    def __init__(
        self,
        *,
        thread_id: str,
        expected_turn_id: Optional[str],
        native_turn_id: str,
        native_message_id: str,
        client_message_id: str,
        generation: int,
        kind: str = "steer",
    ) -> None:
        self.thread_id = thread_id
        self.expected_turn_id = expected_turn_id
        self.native_turn_id = native_turn_id
        self.native_message_id = native_message_id
        self.client_message_id = client_message_id
        self.generation = generation
        self.kind = kind


class CodexOwnedTurnProbe:
    """Content-free official proof for one active control turn."""

    __slots__ = ("turn_id", "native_user_message_ids")

    def __init__(
        self,
        *,
        turn_id: str,
        native_user_message_ids: tuple[str, ...],
    ) -> None:
        self.turn_id = turn_id
        self.native_user_message_ids = native_user_message_ids


class _PendingSteerUserIdentity:
    """One bounded, generation-owned client id awaiting official identity."""

    __slots__ = (
        "thread_id",
        "expected_turn_id",
        "client_message_id",
        "generation",
        "queue",
        "state",
        "proof",
        "delivered",
        "completed_seen",
        "kind",
    )

    def __init__(
        self,
        *,
        thread_id: str,
        expected_turn_id: Optional[str],
        client_message_id: str,
        generation: int,
        queue: Any,
        kind: str = "steer",
    ) -> None:
        self.thread_id = thread_id
        self.expected_turn_id = expected_turn_id
        self.client_message_id = client_message_id
        self.generation = generation
        self.queue = queue
        self.state = "pending"
        self.proof: Optional[CodexSteerUserIdentityProof] = None
        self.delivered = False
        self.completed_seen = False
        self.kind = kind


class CodexNoActiveTurnFence:
    """In-order barrier after an authoritative inactive thread/read response."""

    __slots__ = ("reached", "release")

    def __init__(self):
        self.reached = asyncio.Event()
        self.release = asyncio.Event()

    def release_now(self) -> None:
        self.release.set()


class _GoalPromptCandidate:
    """One short-lived Goal objective awaiting its spontaneous native turn."""

    __slots__ = ("objective", "generation", "revision", "deadline")

    def __init__(
        self,
        objective: str,
        generation: int,
        revision: int,
        deadline: float,
    ):
        self.objective = objective
        self.generation = generation
        self.revision = revision
        self.deadline = deadline


class _GoalReplacementFence:
    """Track Goal objectives still draining behind newer replacements."""

    __slots__ = (
        "objective",
        "current_turn_ids",
        "retired_turn_ids",
        "generation",
        "authoritative",
    )

    def __init__(
        self,
        objective: str,
        current_turn_ids: set[str],
        retired_turn_ids: dict[str, set[str]],
        generation: int,
    ):
        self.objective = objective
        self.current_turn_ids = current_turn_ids
        self.retired_turn_ids = retired_turn_ids
        self.generation = generation
        self.authoritative = False


class _CodexCompactionContinuation:
    """One managed compaction turn spanning native compact turn ids.

    ``logical_turn_id`` is frozen for the response consumer. ``native_turn_id``
    follows app-server so interrupt and rollout ownership always target the real
    active task. The queue/process/thread fences prevent another subscribed
    daemon turn from inheriting this narrow continuation right.
    """

    __slots__ = (
        "thread_id",
        "native_turn_id",
        "logical_turn_id",
        "generation",
        "queue",
        "awaiting_replacement",
        "interruption_consumed",
        "suppression_enabled",
        "deadline",
        "suppressed_terminal",
        "suppressed_size",
        "candidate_turn_id",
        "candidate_started",
        "candidate_size",
        "probing",
        "settled",
        "expiry_task",
    )

    def __init__(
        self,
        *,
        thread_id: str,
        native_turn_id: str,
        logical_turn_id: str,
        generation: int,
        queue: Any,
    ):
        self.thread_id = thread_id
        self.native_turn_id = native_turn_id
        self.logical_turn_id = logical_turn_id
        self.generation = generation
        self.queue = queue
        self.awaiting_replacement = False
        self.interruption_consumed = False
        self.suppression_enabled = True
        self.deadline = 0.0
        self.suppressed_terminal: Optional[dict] = None
        self.suppressed_size: Optional[int] = None
        self.candidate_turn_id: Optional[str] = None
        self.candidate_started: Optional[dict] = None
        self.candidate_size: Optional[int] = None
        self.probing = False
        self.settled = asyncio.Event()
        self.settled.set()
        self.expiry_task: Optional[asyncio.Task] = None


class CodexNoActiveTurnConfirmation:
    """Exact inactive-thread proof plus its raw notification boundary."""

    __slots__ = ("fence", "_queue", "authoritative_terminal")

    def __init__(
        self,
        *,
        fence: Optional[CodexNoActiveTurnFence],
        queue: Optional["_SpontaneousNotificationQueue"],
        authoritative_terminal: bool,
    ):
        self.fence = fence
        self._queue = queue
        self.authoritative_terminal = authoritative_terminal

    def terminal_pending(self) -> bool:
        return bool(
            self._queue is not None
            and self._queue.has_turn_completed()
        )


class CodexSteerAcceptance(str):
    """String-compatible turn id carrying its raw-notification fence."""

    fence: Optional[CodexSteerFence]

    def __new__(
        cls,
        turn_id: str,
        fence: Optional[CodexSteerFence] = None,
    ):
        value = super().__new__(cls, turn_id)
        value.fence = fence
        return value


class _CodexSteerResponseBoundary:
    """Mutable response-dispatch handoff for one exact turn/steer RPC."""

    __slots__ = ("thread_id", "turn_id", "client_message_id", "fence")

    def __init__(
        self,
        thread_id: str,
        turn_id: str,
        client_message_id: Optional[str] = None,
    ):
        self.thread_id = thread_id
        self.turn_id = turn_id
        self.client_message_id = client_message_id
        self.fence: Optional[CodexSteerFence] = None

    def release(self) -> None:
        if self.fence is not None:
            self.fence.release_now()


class _CodexTurnStartResponseBoundary:
    """Bind a pending Remote input at the exact ``turn/start`` response."""

    __slots__ = ("thread_id", "client_message_id")

    def __init__(self, thread_id: str, client_message_id: Optional[str]):
        self.thread_id = thread_id
        self.client_message_id = client_message_id

    def release(self) -> None:
        # Query owns cleanup of the registered identity.  This common hook keeps
        # request/disconnect cleanup polymorphic with the steer fence.
        return


class _SpontaneousNotificationQueue:
    """Single-loop FIFO bounded by both parsed frames and original wire bytes.

    The app-server stdout reader must keep draining even if the relay is slow.  A
    regular ``asyncio.Queue.put`` would transfer relay backpressure all the way to
    stdout and can deadlock JSON-RPC responses/approvals.  This queue therefore has
    a synchronous, fail-fast producer and one asynchronous consumer. One item and
    a small byte allowance are reserved for the authoritative terminal/close
    frame, so a saturated live-detail queue can never erase turn completion.
    """

    def __init__(self, max_items: int, max_bytes: int):
        self.max_items = max(2, max_items)
        self.max_bytes = max(1024, max_bytes)
        self.max_end_bytes = min(
            4 * 1024,
            max(512, self.max_bytes // 8),
        )
        self._live_max_items = self.max_items - 1
        self._live_max_bytes = self.max_bytes - self.max_end_bytes
        self._items: deque[tuple[object, int]] = deque()
        self._end: Optional[tuple[object, int]] = None
        self._bytes = 0
        self._ready = asyncio.Event()
        self._lossy = False
        self._post_gap_items: set[str] = set()
        self._end_delivered = False
        self.origin_ready: asyncio.Event | None = None
        self.task_callback = False

    @property
    def byte_size(self) -> int:
        return self._bytes

    def qsize(self) -> int:
        return len(self._items) + (1 if self._end is not None else 0)

    def has_turn_completed(self) -> bool:
        return bool(
            self._end is not None
            and isinstance(self._end[0], dict)
            and self._end[0].get("method") == "turn/completed"
        )

    @property
    def end_delivered(self) -> bool:
        """Whether this bridge consumer has removed its reserved end item."""
        return self._end_delivered

    def put_nowait(self, item: object, size: int = 0) -> bool:
        size = max(0, size)
        if not self._can_put_live(size):
            return False
        self._items.append((item, size))
        self._bytes += size
        self._ready.set()
        return True

    def put_control_nowait(self, item: object) -> None:
        """Insert one zero-byte ordering control outside live-frame capacity."""
        self._items.append((item, 0))
        self._ready.set()

    def put_control_first_nowait(self, item: object) -> None:
        """Prepend one zero-byte identity proof before buffered model frames."""
        self._items.appendleft((item, 0))
        self._ready.set()

    def remap_turn_id(self, native_turn_id: str, control_turn_id: str) -> bool:
        """Rewrite already-buffered frames after ``turn/start`` returns.

        The stdout reader can receive an exact client-id user item and a few
        following frames before the request coroutine wakes up.  They belong to
        this queue, but the logical control id is not known until the JSON-RPC
        response.  Rewrite only the proven native id and keep byte accounting
        bounded; arbitrary queued controls and sibling turns are untouched.
        """
        if native_turn_id == control_turn_id:
            return True

        def rewrite(item: object, old_size: int) -> tuple[object, int]:
            if (
                not isinstance(item, dict)
                or _notification_turn_id(item) != native_turn_id
            ):
                return item, old_size
            raw_params = item.get("params")
            if not isinstance(raw_params, dict):
                return item, old_size
            mapped = dict(item)
            params = dict(raw_params)
            params["turnId"] = control_turn_id
            raw_turn = raw_params.get("turn")
            if (
                isinstance(raw_turn, dict)
                and raw_turn.get("id") == native_turn_id
            ):
                params["turn"] = {**raw_turn, "id": control_turn_id}
            mapped["params"] = params
            try:
                size = len(json.dumps(
                    mapped,
                    ensure_ascii=False,
                    separators=(",", ":"),
                ).encode("utf-8", errors="surrogatepass"))
            except Exception:
                return item, old_size
            return mapped, size

        items = deque(rewrite(item, size) for item, size in self._items)
        end = (
            rewrite(*self._end)
            if self._end is not None else None
        )
        live_bytes = sum(size for _item, size in items)
        end_bytes = end[1] if end is not None else 0
        if (
            live_bytes > self._live_max_bytes
            or end_bytes > self.max_end_bytes
            or live_bytes + end_bytes > self.max_bytes
        ):
            return False
        self._items = items
        self._end = end
        self._bytes = live_bytes + end_bytes
        return True

    def _can_put_live(self, size: int) -> bool:
        return not (
            self._end is not None
            or size > self._live_max_bytes
            or len(self._items) >= self._live_max_items
            or self._bytes + size > self._live_max_bytes
        )

    def put_terminal_nowait(self, item: dict, size: int) -> bool:
        """Retain exactly one terminal in the queue's reserved end slot."""
        size = max(0, size)
        if self.has_turn_completed():
            return True
        if size > self.max_end_bytes:
            return False
        if self._end is not None:
            _old_item, old_size = self._end
            self._bytes = max(0, self._bytes - old_size)
        self._end = (item, size)
        self._bytes += size
        self._ready.set()
        return True

    def put_end_nowait(self, item: object, size: int = 0) -> bool:
        """Retain one EOF/close sentinel without competing with live detail."""
        size = max(0, size)
        if self._end is not None or size > self.max_end_bytes:
            return False
        self._end = (item, size)
        self._bytes += size
        self._ready.set()
        return True

    def begin_gap(self, marker: object) -> None:
        """Drop one stale live tail and open a bounded loss epoch."""
        # Control-plane ordering and identity boundaries are not lossy live
        # detail. Preserve them even when later output overflows before the
        # consumer reaches the barrier.
        controls = [
            entry for entry in self._items
            if isinstance(
                entry[0], (
                    CodexSteerFence,
                    CodexSteerUserIdentityProof,
                    CodexNoActiveTurnFence,
                )
            )
        ]
        self._items.clear()
        if self._end is None:
            self._bytes = 0
        else:
            self._bytes = self._end[1]
        self._lossy = True
        self._post_gap_items.clear()
        # A zero-byte marker always fits in the live reservation. It precedes
        # the preserved fence because this gap discarded at least part of the
        # backlog that existed before the fence was consumed; attributing the
        # loss warning to the new user segment would be misleading.
        self._items.append((marker, 0))
        self._items.extend(controls)
        self._ready.set()

    def retry_after_gap_nowait(self, message: dict, size: int) -> bool:
        """Retain the overflow-triggering frame when it is safe and now fits."""
        size = max(0, size)
        # Check capacity before lifecycle admission mutates the tracker. A single
        # oversized start must not authorize its later orphan deltas.
        if not self._can_put_live(size):
            return False
        if not self.accepts_after_gap(message):
            return False
        return self.put_nowait(message, size)

    def accepts_after_gap(self, message: dict) -> bool:
        """Admit only post-gap frames whose lifecycle boundary is intact.

        Normal turns retain app-server compatibility with delta-only and
        completion-only providers. Once frames were shed, however, forwarding an
        orphan incremental update lets the translator resurrect a tool or message
        whose start was lost. Keep strict delta admission for the remainder of
        that turn while allowing authoritative completion snapshots.
        """
        if not self._lossy:
            return True

        method = message.get("method")
        params = (
            message.get("params")
            if isinstance(message.get("params"), dict)
            else {}
        )
        if not isinstance(method, str):
            return False
        if not method.startswith(("item/", "hook/")):
            # Turn/model/error/thread notifications are self-contained snapshots.
            return True

        if method == "item/started":
            item = params.get("item")
            item_id = item.get("id") if isinstance(item, dict) else None
            return self._admit_post_gap_start("item", item_id)
        if method == "item/reasoning/summaryPartAdded":
            return self._admit_post_gap_start(
                "item", params.get("itemId"))
        if method == "item/completed":
            item = params.get("item")
            item_id = item.get("id") if isinstance(item, dict) else None
            if (
                not isinstance(item, dict)
                or not isinstance(item.get("type"), str)
                or not item["type"]
            ):
                return False
            return self._admit_post_gap_completion("item", item_id)
        if method == "item/autoApprovalReview/started":
            return self._admit_post_gap_start(
                "review", params.get("reviewId"))
        if method == "item/autoApprovalReview/completed":
            if not isinstance(params.get("review"), dict):
                return False
            return self._admit_post_gap_completion(
                "review", params.get("reviewId"))
        if method == "hook/started":
            run = params.get("run")
            run_id = run.get("id") if isinstance(run, dict) else None
            return self._admit_post_gap_start("hook", run_id)
        if method == "hook/completed":
            run = params.get("run")
            run_id = run.get("id") if isinstance(run, dict) else None
            if not isinstance(run, dict):
                return False
            return self._admit_post_gap_completion("hook", run_id)

        # Every other item notification is an incremental update to itemId.
        item_id = params.get("itemId")
        return self._post_gap_key("item", item_id) in self._post_gap_items

    def _admit_post_gap_start(self, kind: str, value: Any) -> bool:
        key = self._post_gap_key(kind, value)
        if key is None:
            return False
        if key in self._post_gap_items:
            return True
        if len(self._post_gap_items) >= self.max_items:
            return False
        self._post_gap_items.add(key)
        return True

    def _admit_post_gap_completion(self, kind: str, value: Any) -> bool:
        """Admit one authoritative, self-contained completion snapshot.

        Completion-only items are part of the official app-server contract. The
        start may have reached the consumer before the gap, been shed inside the
        gap, or never have been emitted by this provider revision. A valid
        completion closes a tracked lifecycle when present, but never depends on
        that tracker for admission. Incremental deltas remain strict above.
        """
        key = self._post_gap_key(kind, value)
        if key is None:
            return False
        self._post_gap_items.discard(key)
        return True

    @staticmethod
    def _post_gap_key(kind: str, value: Any) -> Optional[str]:
        if (
            not isinstance(value, str)
            or not value
            or len(value) > 4096
        ):
            return None
        digest = hashlib.sha256(
            value.encode("utf-8", errors="surrogatepass"),
        ).hexdigest()
        return f"{kind}:{digest}"

    async def get(self) -> object:
        while not self._items and self._end is None:
            self._ready.clear()
            if not self._items and self._end is None:
                await self._ready.wait()
        if self._items:
            item, size = self._items.popleft()
        else:
            assert self._end is not None
            item, size = self._end
            self._end = None
            self._end_delivered = True
        self._bytes = max(0, self._bytes - size)
        if not self._items and self._end is None:
            self._ready.clear()
        return item

_NEW_APPROVAL_METHODS = frozenset({
    "item/commandExecution/requestApproval",
    "item/fileChange/requestApproval",
})
_LEGACY_APPROVAL_METHODS = frozenset({
    "execCommandApproval",
    "applyPatchApproval",
})
_INTERACTION_METHODS = frozenset({
    "item/tool/requestUserInput",
    "item/permissions/requestApproval",
    "mcpServer/elicitation/request",
})
_LEGACY_DECISIONS = {
    "accept": "approved",
    "acceptForSession": "approved_for_session",
    "decline": "denied",
    "cancel": "abort",
}

_TURN_NOTIFICATION_PREFIXES = ("item/", "turn/", "hook/")
_TURN_QUEUE_PREFIXES = ("item/", "turn/", "hook/")
_MODEL_TURN_METHODS = frozenset({
    "model/rerouted",
    "model/safetyBuffering/updated",
    "model/verification",
})
_TURN_QUEUE_METHODS = frozenset({
    "error", "thread/compacted", "thread/tokenUsage/updated", *_MODEL_TURN_METHODS,
})


def _notification_thread_id(message: dict) -> Optional[str]:
    params = message.get("params")
    if not isinstance(params, dict):
        return None
    value = params.get("threadId")
    if isinstance(value, str) and value:
        return value
    thread = params.get("thread")
    if isinstance(thread, dict):
        value = thread.get("id") or thread.get("sessionId")
        if isinstance(value, str) and value:
            return value
    return None


def _notification_turn_id(message: dict) -> Optional[str]:
    params = message.get("params")
    if not isinstance(params, dict):
        return None
    value = params.get("turnId")
    if isinstance(value, str) and value:
        return value
    turn = params.get("turn")
    if isinstance(turn, dict):
        value = turn.get("id")
        if isinstance(value, str) and value:
            return value
    return None


def _server_request_key(value: Any) -> Optional[object]:
    if isinstance(value, str) and value:
        return value
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _is_turn_notification(method: Any) -> bool:
    return (
        isinstance(method, str)
        and (method in _MODEL_TURN_METHODS
             or method.startswith(_TURN_NOTIFICATION_PREFIXES))
    )


def _is_turn_queue_notification(method: Any) -> bool:
    return (
        isinstance(method, str)
        and (method in _TURN_QUEUE_METHODS
             or method.startswith(_TURN_QUEUE_PREFIXES))
    )


def _codex_version(path: str) -> tuple[int, ...]:
    """Compatibility seam for private-core selection and existing tests."""
    return _runtime_codex_version(path)


def _newer_private_core_for_oversized_resume(
    managed_bin: str, resume_id: Optional[str], codex_home: Optional[str] = None,
) -> Optional[str]:
    """Select a newer official desktop app-server for one oversized thread.

    ``app-server daemon`` always executes the managed standalone Codex binary;
    it cannot be pointed at the desktop app's bundled core.  During a staggered
    rollout the desktop core may contain large-history/compaction fixes that the
    managed daemon does not yet have.  Starting that official core over stdio is
    therefore a narrow compatibility fallback, not a second history engine:
    thread/resume still owns all native context and uses ``excludeTurns``.

    Explicit ``CODEX_BIN`` remains authoritative.  Small/ordinary sessions stay
    on the shared daemon so terminal CLI bidirectional updates are unaffected.
    """
    if (not resume_id or os.environ.get("CODEX_BIN")
            or managed_bin in _CODEX_DESKTOP_BIN_CANDIDATES):
        return None
    rollout_path = (
        codex_rollout_path(resume_id)
        if codex_home is None
        else codex_rollout_path(resume_id, codex_home=codex_home)
    )
    if not rollout_path:
        return None
    try:
        history_size = rollout_size(rollout_path)
    except OSError:
        return None
    if history_size < _OVERSIZED_RESUME_PRIVATE_CORE_MIN_BYTES:
        return None

    managed_version = _codex_version(managed_bin)
    if managed_version == (-1,):
        return None
    best_path: Optional[str] = None
    best_version = managed_version
    for candidate in _CODEX_DESKTOP_BIN_CANDIDATES:
        if not os.path.isfile(candidate) or not os.access(candidate, os.X_OK):
            continue
        version = _codex_version(candidate)
        if version > best_version:
            best_path = candidate
            best_version = version
    if best_path is not None:
        log.info(
            "oversized Codex resume uses newer official private core",
            rollout_bytes=history_size,
            managed_version=".".join(map(str, managed_version)),
            private_version=".".join(map(str, best_version)),
        )
    return best_path


def _is_oversized_desktop_openai_rollout(
    resume_id: Optional[str], codex_home: Optional[str] = None,
) -> bool:
    """Identify the Desktop context eligible for an HTTP-only ephemeral fork.

    Some very large Codex Desktop rollouts contain many compact records whose
    effective replacement history still includes embedded images.  The native
    OpenAI Responses WebSocket can close before ``response.completed`` for
    these requests; Codex retries the same WebSocket five times before falling
    back to HTTPS.  That turns a valid request into minutes of apparent Remote
    failure.

    Only a new ephemeral fork can use the HTTP alias. A resumed thread keeps
    its original provider and relies on Codex's native transport fallback.
    """
    if not resume_id:
        return False
    rollout_path = (
        codex_rollout_path(resume_id)
        if codex_home is None
        else codex_rollout_path(resume_id, codex_home=codex_home)
    )
    if not rollout_path:
        return False
    try:
        if rollout_size(
                rollout_path) < _OVERSIZED_RESUME_PRIVATE_CORE_MIN_BYTES:
            return False
        with rollout_open(rollout_path, "rb") as stream:
            first_line = stream.readline(_ROLLOUT_SESSION_META_MAX_BYTES + 1)
    except OSError:
        return False
    if (not first_line or len(first_line) > _ROLLOUT_SESSION_META_MAX_BYTES
            or not first_line.endswith(b"\n")):
        return False
    try:
        record = json.loads(first_line)
    except (UnicodeDecodeError, json.JSONDecodeError, TypeError):
        return False
    if not isinstance(record, dict) or record.get("type") != "session_meta":
        return False
    payload = record.get("payload")
    if not isinstance(payload, dict):
        return False
    return (
        payload.get("model_provider") == "openai"
        and payload.get("originator") == "Codex Desktop"
    )


def _append_openai_http_fork_provider(argv: list[str]) -> None:
    """Register a private, process-local alias for official OpenAI HTTP."""
    provider = f"model_providers.{HTTP_COMPAT_PROVIDER_ID}"
    argv.extend([
        "-c", f'{provider}.name="cc-remote OpenAI HTTP"',
        "-c", f'{provider}.base_url={json.dumps(_OPENAI_HTTP_BASE_URL)}',
        "-c", f'{provider}.wire_api="responses"',
        "-c", f"{provider}.requires_openai_auth=true",
        "-c", f"{provider}.supports_websockets=false",
    ])


def _openai_http_fork_config() -> dict[str, Any]:
    """Register the HTTP compatibility alias for a new ephemeral fork.

    ``thread/fork.config`` is evaluated by the app-server which owns the
    parent. Supplying the alias there lets a shared daemon select official
    Responses HTTP without writing the user's config.toml or starting a second
    independently writable app-server.
    """
    return {
        "model_providers": {
            HTTP_COMPAT_PROVIDER_ID: {
                "name": "cc-remote OpenAI HTTP",
                "base_url": _OPENAI_HTTP_BASE_URL,
                "wire_api": "responses",
                "requires_openai_auth": True,
                "supports_websockets": False,
            },
        },
    }


def _code_thread_config(
    *, web_search: Optional[str], http_only_fork: bool = False,
    artifact_scope: CodexArtifactScope | None = None,
) -> Optional[dict[str, Any]]:
    """Compose independent Code-time overrides without losing either one."""
    config: dict[str, Any] = {}
    if http_only_fork:
        config.update(_openai_http_fork_config())
    if web_search:
        config["web_search"] = web_search
    if artifact_scope is not None:
        config["mcp_servers"] = {ARTIFACT_PREVIEW_SERVER: codex_mcp_config(artifact_scope)}
    return config or None


def _semantic_version(value: Optional[str]) -> tuple[int, ...]:
    """Return the numeric release prefix used for app-server feature gates."""
    if not isinstance(value, str):
        return (-1,)
    match = re.match(r"^(\d+)\.(\d+)\.(\d+)", value.strip())
    return tuple(int(group) for group in match.groups()) if match else (-1,)


def _supports_lightweight_resume(value: Optional[str]) -> bool:
    """Whether app-server supports excludeTurns on thread/resume/fork."""
    return _semantic_version(value) >= _LIGHTWEIGHT_RESUME_MIN_VERSION


def _resolve_codex_bin() -> str:
    """Compatibility seam for resident handle call sites."""
    return _runtime_resolve_codex_bin()


def _codex_env(
    bin_path: str, codex_home: Optional[str] = None,
) -> dict[str, str]:
    """Compatibility seam for wrapper-owned Codex child environments."""
    if codex_home is None:
        return _runtime_codex_env(bin_path)
    return _runtime_codex_env(bin_path, codex_home)


def _profile_codex_env(
    bin_path: str, codex_home: Optional[str],
) -> dict[str, str]:
    return (_codex_env(bin_path) if codex_home is None
            else _codex_env(bin_path, codex_home))


def _profile_rollout_path(
    session_id: str, codex_home: Optional[str],
) -> Optional[str]:
    return (
        codex_rollout_path(session_id)
        if codex_home is None
        else codex_rollout_path(session_id, codex_home=codex_home)
    )


def _codex_runtime_tmp(codex_home: Optional[str] = None) -> str:
    """Return the private runtime directory Codex uses for sandbox launchers.

    Work leaves unspecified paths ungranted and opens only its own workspace.
    Codex stages ``codex-linux-sandbox`` below ``$CODEX_HOME/tmp`` before every
    tool call, so that narrow runtime path must remain readable as well.
    """
    selected_home = (
        codex_home or os.environ.get("CODEX_HOME")
        or os.path.expanduser("~/.codex")
    )
    selected_home = os.path.abspath(os.path.expanduser(selected_home))
    return os.path.join(selected_home, "tmp")


def _initialize_params() -> dict[str, Any]:
    """Declare the capability required by collaborationMode/list and turn/start."""
    return {
        "clientInfo": {"name": "cc-remote", "version": __version__},
        "capabilities": {"experimentalApi": True},
    }


def _work_thread_config(
    skills_response: Any,
    config_response: Any,
) -> dict[str, Any]:
    """Build a fail-closed Work-only app-server config overlay.

    Work intentionally keeps the user's account, provider, model catalog and
    thread store in the normal ``CODEX_HOME``.  Passing this overlay on the
    thread RPC is therefore narrower than creating a second home, while still
    preventing personal Skills, plugins, MCP servers and collaboration agents
    from being inserted into the model context.  Code threads never call this
    helper and continue to inherit the native Codex configuration unchanged.
    """
    if not isinstance(skills_response, dict):
        raise RuntimeError("codex skills/list returned an invalid response")
    entries = skills_response.get("data")
    if not isinstance(entries, list):
        raise RuntimeError("codex skills/list returned an invalid response")

    skill_paths: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise RuntimeError("codex skills/list returned an invalid entry")
        skills = entry.get("skills")
        if not isinstance(skills, list):
            raise RuntimeError("codex skills/list returned an invalid entry")
        for skill in skills:
            if not isinstance(skill, dict):
                raise RuntimeError("codex skills/list returned an invalid skill")
            # Missing ``enabled`` meant enabled in older app-server responses.
            if skill.get("enabled") is False:
                continue
            path = skill.get("path")
            if (not isinstance(path, str) or not path
                    or len(path) > _WORK_PATH_MAX):
                raise RuntimeError("codex skills/list returned an invalid path")
            skill_paths.add(path)
            if len(skill_paths) > _WORK_SKILL_LIMIT:
                raise RuntimeError("codex Work skill inventory exceeds limit")

    if not isinstance(config_response, dict):
        raise RuntimeError("codex config/read returned an invalid response")
    effective = config_response.get("config")
    if not isinstance(effective, dict):
        raise RuntimeError("codex config/read returned an invalid response")
    raw_mcp = effective.get("mcp_servers", {})
    if not isinstance(raw_mcp, dict):
        raise RuntimeError("codex config/read returned invalid MCP settings")
    if len(raw_mcp) > _WORK_MCP_SERVER_LIMIT:
        raise RuntimeError("codex Work MCP inventory exceeds limit")
    mcp_servers: dict[str, dict[str, bool]] = {}
    for name in raw_mcp:
        if (not isinstance(name, str) or not name
                or len(name) > _WORK_NAME_MAX):
            raise RuntimeError("codex config/read returned an invalid MCP name")
        mcp_servers[name] = {"enabled": False}

    return {
        "features": {name: False for name in _WORK_DISABLED_FEATURES},
        "agents": {"enabled": False},
        # Work artifacts may legitimately be called AGENTS.md.  They are data,
        # not a route for re-introducing Code/project instructions.
        "project_doc_max_bytes": 0,
        "project_doc_fallback_filenames": [],
        # Keep the native indexed research tool needed by general Work tasks,
        # without inheriting a user's Code-time live-search preference.
        "web_search": "cached",
        "skills": {
            "config": [
                {"path": path, "enabled": False}
                for path in sorted(skill_paths)
            ],
        },
        "mcp_servers": mcp_servers,
    }


class CodexHandle:
    def __init__(self, cfg, cwd: Optional[str] = None,
                 work_mode: bool = False,
                 approval_callback: Optional[ApprovalCallback] = None,
                 interaction_callback: Optional[InteractionCallback] = None,
                 goal_callback: Optional[GoalCallback] = None,
                 turn_lifecycle_callback: Optional[TurnLifecycleCallback] = None,
                 thread_started_callback: Optional[ThreadStartedCallback] = None,
                 runtime_event_callback: Optional[RuntimeEventCallback] = None,
                 daemon_mode: Optional[str] = None,
                 daemon_manager: Optional[CodexDaemonManager] = None,
                 codex_home: Optional[str] = None):
        self.cfg = cfg
        self.codex_home = (
            os.path.realpath(os.path.expanduser(codex_home))
            if codex_home else None
        )
        self.proc: Optional[asyncio.subprocess.Process] = None
        self.thread_id: Optional[str] = None
        # SessionControl may display this binding. A send always reads it anew.
        self._direct_input_binding: tuple[int, str] | None = None
        self._direct_input_revision = 0
        self._artifact_scope: CodexArtifactScope | None = None
        self.model_provider: Optional[str] = None
        # Separate native fork lifetime from this disposable transport. A proxy
        # reconnect can preserve an ephemeral thread; replacing its server cannot.
        self._ephemeral_thread_id: Optional[str] = None
        self._ephemeral_server_identity: Optional[CodexServerIdentity] = None
        self._ephemeral_private_generation: Optional[int] = None
        self._ephemeral_thread_gone = False
        self.btw_completions: CodexBtwCompletions | None = None
        # A shared daemon can publish every subscribed thread immediately after
        # initialize, before thread/resume returns and assigns ``thread_id``.
        # Freeze the requested resume id across that bind window so only the
        # intended thread can claim turn lifecycle state.
        self._shared_resume_binding_thread_id: Optional[str] = None
        self.turn_id: Optional[str] = None
        self.turn_start_pending = False
        self.turn_active = False
        # A control/API turn can be streamed and persisted beneath another
        # native task after a cross-client steer. Keep turn_id logical; exact
        # native-item proofs may add only a bounded set of active aliases.
        self._active_stream_turn_ids: set[str] = set()
        # App-server 0.147 can emit thread/compacted followed by an
        # ``interrupted`` turn/completed for the same native turn, then keep
        # appending items to that turn. The compact notification is the only
        # authoritative evidence that this otherwise-terminal boundary is a
        # continuation fence rather than a real user interrupt.
        self._compaction_continuation_turn_id: Optional[str] = None
        self._managed_compaction_continuation: Optional[
            _CodexCompactionContinuation
        ] = None
        # Inline Review has two different app-server turn ids.  The response and
        # visible lifecycle use the outer id, while a nested reviewer turn is the
        # thread's actual interrupt target.  Keep them separate: collapsing both
        # into ``turn_id`` makes cancel target the outer id and makes the rollout
        # watcher mistake the nested task for a native terminal turn.
        self._review_active = False
        self._review_outer_turn_id: Optional[str] = None
        self._review_execution_turn_id: Optional[str] = None
        self._review_execution_ready = asyncio.Event()
        # turn/start ids produced by this wrapper. Codex can flush a rollout for
        # tens of seconds after turn/completed; retaining ids lets the transcript
        # watcher attribute those late records to us instead of to a terminal.
        self._owned_turn_ids: OrderedDict[str, None] = OrderedDict()
        self._cwd = cwd
        self.work_mode = work_mode
        requested_daemon_mode = (
            daemon_mode if daemon_mode is not None
            else getattr(daemon_manager, "mode", None)
        )
        self.daemon_mode = (
            "off" if work_mode else codex_daemon_mode(requested_daemon_mode))
        self.daemon_manager = (
            daemon_manager
            if daemon_manager is not None
            else default_codex_daemon_manager(
                self.daemon_mode, codex_home=self.codex_home)
        )
        self._using_daemon_proxy = False
        self._control_only_connection = False
        # Once a Code session has joined the official shared app-server, a
        # transport interruption must not silently turn it into a private stdio
        # session.  Keep this affinity across proxy reconnects so Machine can
        # preserve bidirectional ownership while the short-lived proxy is down.
        self._daemon_proxy_established = False
        self._daemon_process_identity: Optional[CodexServerIdentity] = None
        self._proxy_read_buffer = bytearray()
        self._proxy_close_sent = False
        self._send_lock = asyncio.Lock()
        self._work_config: Optional[dict[str, Any]] = None
        self._id = 0
        self._pending: dict[int, asyncio.Future] = {}
        self._pending_response_boundaries: dict[
            int, _CodexSteerResponseBoundary | _CodexTurnStartResponseBoundary
        ] = {}
        self._pending_steer_user_identities: OrderedDict[
            str, _PendingSteerUserIdentity
        ] = OrderedDict()
        self._turn_q: Optional[Any] = None
        self._managed_overflow = False
        self._reader: Optional[asyncio.Task] = None
        self._stderr_task: Optional[asyncio.Task] = None
        self._thread_settings_updated = asyncio.Event()
        self._thread_settings_lock = asyncio.Lock()
        self._thread_delete_target: Optional[str] = None
        self._thread_deleted_ids: Optional[list[str]] = None
        self.thread_delete_notifications_overflowed = False
        self._thread_delete_done = asyncio.Event()
        self._thread_archive_target: Optional[str] = None
        self._thread_archived_ids: Optional[list[str]] = None
        self.thread_archive_notifications_overflowed = False
        self._thread_archive_done = asyncio.Event()
        self._thread_settings_revision = 0
        # Human approval can take minutes.  It must not block the sole stdout
        # reader, which still has to consume turn/interrupt and other RPC replies.
        # Keep detached request handlers generation-owned and cancel them on
        # disconnect so an old approval cannot reply to a new app-server process.
        self._server_request_tasks: set[asyncio.Task] = set()
        self._server_request_tasks_by_id: dict[object, asyncio.Task] = {}
        self._pending_server_request_ids: set[object] = set()
        # POSIX transport children get their own group. For stdio this includes
        # tool descendants; in daemon mode it contains only this proxy chain.
        self._process_group: Optional[int] = None
        self._generation = 0
        self._dead = False
        self.approval_callback = approval_callback
        self.interaction_callback = interaction_callback
        self.goal_callback = goal_callback
        self.turn_lifecycle_callback = turn_lifecycle_callback
        self.thread_started_callback = thread_started_callback
        self.metadata_changed_callback: Optional[ThreadStartedCallback] = None
        # App-server can emit initialize/config warnings before thread/start has
        # returned.  Machine binds this callback immediately but activates it only
        # after the SessionContext has a non-null routing key.  Until then, keep a
        # bounded, deduplicated queue so no notice can be broadcast with sid=None.
        self.runtime_event_callback = runtime_event_callback
        self._runtime_events_active = False
        self._runtime_event_pending: OrderedDict[str, RuntimeEvent] = OrderedDict()
        self._runtime_event_seen: OrderedDict[str, None] = OrderedDict()
        self._runtime_rate_keys: OrderedDict[str, str] = OrderedDict()
        self._runtime_event_lock = asyncio.Lock()
        # The process-local HTTP alias is a transport implementation detail.
        # Codex persists it after several otherwise unrelated thread mutations;
        # serialize the narrow durable-state repair so concurrent controls
        # cannot race each other or expose the alias to ordinary App/CLI clients.
        self._http_provider_root_id: Optional[str] = None
        self._http_provider_repair_lock = asyncio.Lock()
        self._http_provider_repair_tasks: set[asyncio.Task] = set()
        self._http_provider_repair_stop = asyncio.Event()
        self.last_token_usage: Optional[dict] = None
        self._turn_usage = CodexUsageTracker()
        self._context_usage_turn_id: Optional[str] = None
        self.context_window: Optional[int] = None
        self._rollout_context_recovery_attempted = False
        self.app_server_version: Optional[str] = None
        self.last_thread_status: Optional[dict] = None
        # A new token invalidates observations without retaining this handle.
        self.idle_activity = object()
        self._initial_idle = False
        self.bound_codex_home: str | None = None
        self.last_rate_limits: Optional[dict] = None
        self.last_rate_limits_by_id: dict[str, dict] = {}
        self.last_goal: Optional[dict[str, Any]] = None
        self.goal_revision = 0
        self.last_goal_turn_id: Optional[str] = None
        # A newly-created or actually-modified Goal objective is a visible user
        # boundary even though app-server starts its turn without turn/start.
        # Keep the objective separate from mutable Goal status/usage updates and
        # consume it exactly once when the correlated native turn is projected.
        self._goal_objective_baseline: Optional[str] = None
        self._goal_status_baseline: Optional[str] = None
        self._goal_baseline_loaded = False
        self._goal_prompt_pending: OrderedDict[str, str] = OrderedDict()
        self._goal_prompt_candidate: Optional[_GoalPromptCandidate] = None
        self._manual_compact_request: asyncio.Future[bool] | None = None
        self._manual_compact_candidate: str | None = None
        self._manual_compact_generation = -1
        self._explicit_interrupt_turn: tuple[int, str] | None = None
        # Prompt correlation ends as soon as turn/started claims its candidate.
        # Keep retired objectives independently across response -> notification
        # gaps. Authoritative external replacements extend the same fence so
        # delayed old-turn updates cannot regress state after rapid edits either.
        self._goal_replacement_fence: Optional[_GoalReplacementFence] = None
        # A goal/automatic continuation can start without query(), hence without
        # a response queue owned by Machine._run_turn.  Track that one turn
        # separately so the machine can lock the session, expose interrupt, and
        # return to idle at its authoritative turn/completed notification.
        self._spontaneous_turn_id: Optional[str] = None
        self._spontaneous_q: Optional[_SpontaneousNotificationQueue] = None
        self._spontaneous_queue_turn_id: Optional[str] = None
        self._spontaneous_overflow = False
        # Per-session Codex settings, persisted through the official
        # thread/settings/update API and repeated on turn/start for an atomic first
        # turn. Config.toml is read-only here and supplies fresh-thread defaults.
        # Codex equivalents of cc's model / effort / permission-mode. Defaults come
        # from ~/.codex/config.toml; the client overrides them via set_* .
        configured_model = (
            codex_model() if self.codex_home is None
            else codex_model(codex_home=self.codex_home)
        )
        self.model: Optional[str] = configured_model or None
        configured_effort = (
            codex_effort() if self.codex_home is None
            else codex_effort(codex_home=self.codex_home)
        )
        self.effort: Optional[str] = configured_effort or None
        self.applied_effort = self.effort                   # keep machine's spawn-time check a no-op
        # UI projection may be ``model-default`` when app-server reports a null
        # thread override and its effective config has no explicit fallback.
        # Query must continue to use only ``effort``; never send that display
        # sentinel to turn/start.
        self.display_effort: Optional[str] = self.effort
        self.display_effort_model: Optional[str] = (
            self.model if self.display_effort else None
        )
        self.display_effort_cwd: Optional[str] = (
            os.path.realpath(self._cwd)
            if self.display_effort and isinstance(self._cwd, str) and self._cwd
            else None
        )
        self.display_effort_generation: Optional[int] = (
            self._generation if self.display_effort else None
        )
        self._display_effort_retry_at: Optional[float] = None
        # A null thread override falls through to app-server's effective config
        # before the selected model's catalog default. Cache that read per cwd
        # and app-server generation; it is presentation state only and must not
        # become a turn/start override.
        self._configured_default_effort: Optional[str] = None
        self._configured_default_effort_cwd: Optional[str] = None
        self._configured_default_effort_generation: Optional[int] = None
        self._configured_default_effort_read_at: Optional[float] = None
        self._configured_default_effort_known = False
        # Work starts with a private profile and no approval prompts. Explicit
        # per-session choices use the same native controls as Code.
        self.approval: str = (
            "never" if self.work_mode else (
                codex_approval() if self.codex_home is None
                else codex_approval(codex_home=self.codex_home)
            ))  # UI/callback projection
        # Official named profile id (for example ``:workspace`` or
        # ``:danger-full-access``).  It is independent from approvalPolicy:
        # the profile says what the sandbox may access; approvalPolicy says
        # whether Codex may ask to exceed that access.
        self.permission_profile: Optional[str] = (
            "cc_remote_work" if self.work_mode else None
        )
        # app-server has no thread/settings field for search. A Code override is
        # applied through config.web_search on start/resume/fork and retained
        # locally so controlled reconnects preserve it.
        self.web_search_override: Optional[str] = None
        self.context_settings = NativeContextSettings()
        self.web_search: str = (
            "cached" if self.work_mode else (
                codex_web_search() if self.codex_home is None
                else codex_web_search(codex_home=self.codex_home)
            )
        )
        self.collaboration_mode: str = "default"            # default | plan; independent of approval
        self.service_tier: Optional[str] = (
            codex_service_tier() if self.codex_home is None
            else codex_service_tier(codex_home=self.codex_home)
        )                                                    # thread-scoped; None = standard

    async def activate_runtime_events(self) -> None:
        """Release initialization-time notices after Machine can route them.

        Activation is deliberately separate from assigning the callback: a new
        SessionContext does not receive its temp/real key until connect() has
        completed.  The pending queue stays bounded even if activation never
        happens because connect failed.
        """
        async with self._runtime_event_lock:
            callback = self.runtime_event_callback
            if callback is None:
                return
            self._runtime_events_active = True
            pending = list(self._runtime_event_pending.values())
            self._runtime_event_pending.clear()
        for event in pending:
            if (isinstance(event, Notice) and event.thread_id is not None
                    and self.thread_id is not None
                    and event.thread_id != self.thread_id):
                log.warning(
                    "foreign pending codex notice dropped",
                    event_type=event.type,
                    category=event.category,
                )
                continue
            try:
                await callback(event)
            except Exception as exc:
                log.warning(
                    "codex runtime event callback failed",
                    event_type=event.type,
                    error_type=type(exc).__name__,
                )

    @property
    def ephemeral_thread_destroyed(self) -> bool:
        if not self._ephemeral_thread_id or self.thread_id != self._ephemeral_thread_id:
            return False
        if self._ephemeral_thread_gone:
            return True
        if self._ephemeral_private_generation is not None:
            return bool(
                self._generation != self._ephemeral_private_generation
                or self.proc is None or self.proc.returncode is not None
            )
        expected = self._ephemeral_server_identity
        observe = getattr(self.daemon_manager, "current_process_identity", None)
        observed = observe() if expected is not None and callable(observe) else None
        # A temporarily unreadable PID/socket, or a change in identity source,
        # is not proof of destruction. Do not permanently lock recoverable chats.
        return bool(expected is not None and observed is not None
                    and type(expected) is type(observed) and expected != observed)

    async def _require_loaded_ephemeral_thread(self, thread_id: str) -> None:
        if thread_id != self._ephemeral_thread_id:
            return
        if self.ephemeral_thread_destroyed:
            raise CodexEphemeralThreadGone(thread_id)
        try:
            await self._request("thread/read", {
                "threadId": thread_id, "includeTurns": False,
            })
        except CodexAppServerError as exc:
            # Only the official exact-identity miss is final. Transport, auth,
            # malformed replies and generic JSON-RPC errors remain retryable.
            if (exc.code == -32600 and isinstance(exc.error, dict)
                    and exc.error.get("message") == f"thread not loaded: {thread_id}"):
                self._ephemeral_thread_gone = True
                raise CodexEphemeralThreadGone(thread_id) from exc
            raise

    @property
    def using_daemon_proxy(self) -> bool:
        """Whether this live handle is attached to the shared Codex daemon."""
        return bool(
            self._using_daemon_proxy
            and self.proc is not None
            and not self._dead
            and getattr(self.proc, "returncode", None) is None
        )

    @property
    def bound_daemon_identity(self) -> CodexServerIdentity | None:
        """Server generation seen at bind, without probing or launching it."""
        return self._daemon_process_identity

    @property
    def idle_observation_blocker(self) -> str | None:
        """Inspect only this proxy's memory. Never launch or poll an app-server."""
        if (not self._daemon_proxy_established or not self.using_daemon_proxy
                or self._reader is None or self._reader.done()
                or self._daemon_process_identity is None or self._ephemeral_thread_id
                or self._control_only_connection):
            return "proxy_unconfirmed"
        if reason := self.idle_operation_blocker:
            return reason
        status = self.last_thread_status
        if status is None:
            return None if self._initial_idle else "proxy_unconfirmed"
        return None if status.get("type") == "idle" else "native_active"

    @property
    def idle_operation_blocker(self) -> str | None:
        """Local work that also bars replacing an unsubscribed proxy."""
        if self._pending_server_request_ids or self._server_request_tasks:
            return "question"
        if self.last_goal is not None and self.last_goal.get("status") != "complete":
            return "goal"
        if (self.turn_active or self.turn_id or self.turn_attribution_pending
                or self._spontaneous_turn_id or self._spontaneous_q is not None
                or self._turn_q is not None or self._review_active
                or self._managed_compaction_continuation or self._manual_compact_request):
            return "native_active"
        if (self._pending or self._pending_response_boundaries or self._send_lock.locked()
                or self._thread_settings_lock.locked() or self._http_provider_repair_tasks):
            return "operation"
        return None

    @property
    def daemon_process_generation_current(self) -> bool:
        """Whether this proxy still targets the server generation it joined.

        Managers without the official identity surface retain normal WebSocket
        liveness. Once that surface exists, an unavailable or different server
        is a stale generation even when the proxy subprocess has not observed
        EOF yet.
        """
        if not self.using_daemon_proxy:
            return False
        expected = self._daemon_process_identity
        observe = getattr(
            self.daemon_manager, "current_process_identity", None,
        )
        if not callable(observe):
            # Third-party/test managers without the official PID observation
            # surface use WebSocket liveness only.
            return True
        current = observe()
        if expected is None:
            # A manager which implements identity observation but cannot return
            # the generation is temporarily unavailable, not "unsupported".
            # Fail closed so a later preflight reconnects and binds it.
            return False
        return current == expected

    @property
    def shared_input_ready(self) -> bool:
        return bool(
            self.thread_id and self.shared_daemon_affinity
            and self._direct_input_binding == (self._generation, self.thread_id)
            and self.daemon_process_generation_current
        )

    def _invalidate_direct_input(self) -> None:
        self._direct_input_binding = None
        self._direct_input_revision += 1

    def _observe_direct_input(self, thread: object) -> bool | None:
        """Record only an exact loaded thread on this connection, never a catalog row."""
        self._invalidate_direct_input()
        if not isinstance(thread, dict) or thread.get("id") != self.thread_id:
            return False
        status = thread.get("status")
        if not isinstance(status, dict) or status.get("type") not in ("idle", "active"):
            return False
        available = thread.get("canAcceptDirectInput")
        if available is None:
            return None  # Older daemons still require the full writer check.
        if available is not True or not self.thread_id:
            return False
        self._direct_input_binding = (self._generation, self.thread_id)
        return True

    async def read_shared_input_ready(self, thread_id: str) -> bool | None:
        """Check the existing binding, without resuming, loading turns or sending input."""
        if self.thread_id != thread_id:
            return False
        if not self.daemon_process_generation_current:
            self._invalidate_direct_input()
            return False
        generation = self._generation
        revision = self._direct_input_revision
        try:
            response = await self._request("thread/read", {
                "threadId": thread_id, "includeTurns": False,
            })
        except (Exception, asyncio.CancelledError) as exc:
            if (self._generation == generation and self.thread_id == thread_id
                    and revision == self._direct_input_revision):
                self._invalidate_direct_input()
                if (isinstance(exc, CodexAppServerError) and exc.code == -32600
                        and isinstance(exc.error, dict)
                        and exc.error.get("message") == f"thread not loaded: {thread_id}"
                        and self.daemon_process_generation_current):
                    raise CodexSharedThreadNotLoaded from exc
            raise
        if (self._generation != generation or self.thread_id != thread_id
                or revision != self._direct_input_revision):
            return False
        if not self.daemon_process_generation_current:
            self._invalidate_direct_input()
            return False
        thread = response.get("thread") if isinstance(response, dict) else None
        ready = self._observe_direct_input(thread)
        if (isinstance(thread, dict) and thread.get("id") == thread_id
                and isinstance(thread.get("status"), dict)
                and thread["status"].get("type") == "notLoaded"):
            raise CodexSharedThreadNotLoaded
        return ready

    @property
    def shared_daemon_affinity(self) -> bool:
        """Whether this Code session belongs to the shared app-server.

        Unlike ``using_daemon_proxy``, this remains true while the per-client
        proxy reconnects.  It is deliberately sticky for the handle lifetime:
        falling back to a private stdio app-server after joining the shared
        daemon would split one thread into two independently writable owners.
        """
        return bool(
            not self.work_mode
            and self.daemon_mode == "auto"
            and (self._daemon_proxy_established or self._using_daemon_proxy)
        )

    async def _publish_runtime_event(self, event: RuntimeEvent) -> None:
        key = _runtime_event_key(event)
        async with self._runtime_event_lock:
            if isinstance(event, (RateLimitUpdate, Fast)):
                # Rate values can legitimately cycle (99 -> 100 -> 99). Dedup
                # only a consecutive identical snapshot for the same public
                # limit, not every value observed in the global LRU window.
                identity = ("speed" if isinstance(event, Fast)
                            else "rate:" + (event.limit_id or "__default__"))
                previous = self._runtime_rate_keys.get(identity)
                if previous == key and key in self._runtime_event_seen:
                    self._runtime_event_seen.move_to_end(key)
                    self._runtime_rate_keys.move_to_end(identity)
                    return
                if previous is not None:
                    self._runtime_event_seen.pop(previous, None)
                    if isinstance(event, Fast):
                        self._runtime_event_pending.pop(previous, None)
                self._runtime_rate_keys[identity] = key
                self._runtime_rate_keys.move_to_end(identity)
                while len(self._runtime_rate_keys) > _STATUS_RATE_LIMIT_MAX:
                    _, evicted_key = self._runtime_rate_keys.popitem(last=False)
                    self._runtime_event_seen.pop(evicted_key, None)
            if key in self._runtime_event_seen:
                self._runtime_event_seen.move_to_end(key)
                return
            self._runtime_event_seen[key] = None
            while len(self._runtime_event_seen) > _RUNTIME_EVENT_SEEN_MAX:
                self._runtime_event_seen.popitem(last=False)
            callback = self.runtime_event_callback
            if not self._runtime_events_active or callback is None:
                self._runtime_event_pending[key] = event
                while len(self._runtime_event_pending) > _RUNTIME_EVENT_PENDING_MAX:
                    dropped, _ = self._runtime_event_pending.popitem(last=False)
                    # A capacity drop was never delivered; allow a later repeat
                    # to re-enter after Machine has activated the route.
                    self._runtime_event_seen.pop(dropped, None)
                return
        try:
            await callback(event)
        except Exception as exc:
            # Never include exception text: transports may echo payload details.
            log.warning(
                "codex runtime event callback failed",
                event_type=event.type,
                error_type=type(exc).__name__,
            )

    async def _proxy_handshake(
        self, proc: asyncio.subprocess.Process,
    ) -> None:
        """Upgrade the proxy's raw stdio stream to a local WebSocket."""
        if proc.stdin is None or proc.stdout is None:
            raise CodexProxyProtocolError("proxy stdio unavailable")
        nonce_bytes = os.urandom(16)
        if len(nonce_bytes) != 16:
            raise CodexProxyProtocolError("invalid WebSocket nonce")
        nonce = base64.b64encode(nonce_bytes).decode("ascii")
        request = (
            "GET / HTTP/1.1\r\n"
            "Host: localhost\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {nonce}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "\r\n"
        ).encode("ascii")
        async with self._send_lock:
            proc.stdin.write(request)
            await proc.stdin.drain()

        received = bytearray()
        marker = b"\r\n\r\n"
        while marker not in received:
            remaining = _PROXY_HANDSHAKE_MAX - len(received)
            if remaining <= 0:
                raise CodexProxyProtocolError("proxy handshake exceeds limit")
            chunk = await proc.stdout.read(min(4096, remaining))
            if not chunk:
                raise CodexProxyProtocolError("proxy closed during handshake")
            received.extend(chunk)
        boundary = received.find(marker) + len(marker)
        if boundary > _PROXY_HANDSHAKE_MAX:
            raise CodexProxyProtocolError("proxy handshake exceeds limit")
        header_bytes = bytes(received[:boundary - len(marker)])
        trailing = received[boundary:]
        try:
            lines = header_bytes.decode("ascii").split("\r\n")
        except UnicodeDecodeError as exc:
            raise CodexProxyProtocolError("non-ASCII proxy handshake") from exc
        if not lines or re.fullmatch(r"HTTP/1\.[01] 101(?: .*)?", lines[0]) is None:
            raise CodexProxyProtocolError("proxy handshake was not HTTP 101")
        headers: dict[str, list[str]] = {}
        for line in lines[1:]:
            if not line or line[:1] in {" ", "\t"} or ":" not in line:
                raise CodexProxyProtocolError("malformed proxy handshake header")
            name, value = line.split(":", 1)
            if not name or any(ord(char) <= 32 or ord(char) >= 127 for char in name):
                raise CodexProxyProtocolError("malformed proxy handshake header")
            headers.setdefault(name.lower(), []).append(value.strip())
        upgrades = headers.get("upgrade", [])
        connections = headers.get("connection", [])
        accepts = headers.get("sec-websocket-accept", [])
        connection_tokens = {
            token.strip().lower()
            for value in connections for token in value.split(",")
        }
        expected = base64.b64encode(hashlib.sha1(
            nonce.encode("ascii") + _WEBSOCKET_GUID,
        ).digest()).decode("ascii")
        if (len(upgrades) != 1 or upgrades[0].lower() != "websocket"
                or "upgrade" not in connection_tokens
                or len(accepts) != 1
                or not hmac.compare_digest(accepts[0], expected)):
            raise CodexProxyProtocolError("proxy handshake validation failed")
        self._proxy_read_buffer = bytearray(trailing)

    async def _open_process(
        self, argv: list[str], codex_bin: str, *, daemon_proxy: bool,
    ) -> None:
        process_argv = argv
        if os.name == "posix" and not daemon_proxy:
            # A private stdio app-server owns archive recursion itself.  Raise
            # only that child so resident Work sessions and daemon-off Code
            # sessions cannot inherit the wrapper's commonly-low FD ceiling.
            process_argv = [
                sys.executable,
                _RLIMIT_EXEC,
                str(_APP_SERVER_NOFILE_SOFT_LIMIT),
                *argv,
            ]
        proc = await asyncio.create_subprocess_exec(
            *process_argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=self._cwd,
            env=_profile_codex_env(codex_bin, self.codex_home),
            # JSONL and reassembled WebSocket messages share this hard ceiling.
            limit=_PROXY_MESSAGE_MAX,
            start_new_session=(os.name == "posix"),
        )
        self.proc = proc
        self._using_daemon_proxy = daemon_proxy
        self._proxy_read_buffer.clear()
        self._proxy_close_sent = False
        self._process_group = proc.pid if os.name == "posix" else None
        self._clear_steer_user_identities()
        self._generation += 1
        generation = self._generation
        self._dead = False
        # A new app-server/account generation must not inherit a stale runtime
        # snapshot if its first status refresh partially fails.
        self.app_server_version = None
        self.last_thread_status = None
        self.bound_codex_home = None
        self.idle_activity = object()
        self._initial_idle = False
        self.last_rate_limits = None
        self.last_rate_limits_by_id = {}
        self.last_goal = None
        self.goal_revision = 0
        self.last_goal_turn_id = None
        self._goal_objective_baseline = None
        self._goal_status_baseline = None
        self._goal_baseline_loaded = False
        self._goal_prompt_pending.clear()
        self._goal_prompt_candidate = None
        self._goal_replacement_fence = None
        self._spontaneous_turn_id = None
        self._active_stream_turn_ids.clear()
        self._compaction_continuation_turn_id = None
        self._discard_managed_compaction_continuation()
        self.last_token_usage = None
        self._turn_usage = CodexUsageTracker()
        self._context_usage_turn_id = None
        self.context_window = None
        self._rollout_context_recovery_attempted = False
        self._configured_default_effort = None
        self._configured_default_effort_cwd = None
        self._configured_default_effort_generation = None
        self._configured_default_effort_read_at = None
        self._configured_default_effort_known = False
        if self.effort:
            self.display_effort = self.effort
            self.display_effort_model = self.model
            self.display_effort_cwd = (
                os.path.realpath(self._cwd)
                if isinstance(self._cwd, str) and self._cwd else None
            )
            self.display_effort_generation = self._generation
        else:
            self.display_effort = None
            self.display_effort_model = None
            self.display_effort_cwd = None
            self.display_effort_generation = None
        self._display_effort_retry_at = None
        self._stderr_task = asyncio.create_task(
            self._drain_stderr(proc, generation))
        try:
            if daemon_proxy:
                await asyncio.wait_for(
                    self._proxy_handshake(proc),
                    timeout=_PROXY_HANDSHAKE_TIMEOUT,
                )
        except BaseException:
            await self.disconnect()
            raise
        self._reader = asyncio.create_task(self._read_loop(proc, generation))

    async def connect(
        self,
        resume_id: Optional[str] = None,
        cwd: Optional[str] = None,
        fork: bool = False,
        preserve_controls: bool = False,
        preserve_permission_profile: bool = True,
        control_only: bool = False,
        _bind_generation_attempt: int = 0,
    ) -> None:
        if control_only and (resume_id is not None or fork or self.work_mode):
            raise ValueError(
                "control-only Codex connections cannot bind a thread"
            )
        if self.proc is not None:
            await self.disconnect()
        async with codex_startup(self.codex_home, _REQ_TIMEOUT) as ready:
            await self._connect_after_admission(
                resume_id, cwd, fork, preserve_controls, preserve_permission_profile,
                control_only, _bind_generation_attempt, ready,
            )

    async def _connect_after_admission(
        self, resume_id: Optional[str], cwd: Optional[str], fork: bool,
        preserve_controls: bool, preserve_permission_profile: bool, control_only: bool,
        _bind_generation_attempt: int, ready: Callable[[], None],
    ) -> None:
        # Arm this before the reader starts. A shared daemon can publish a
        # sibling thread/started during initialize, and a control connection
        # must never adopt that unrelated thread while it is still unbound.
        self._control_only_connection = control_only
        self._shared_resume_binding_thread_id = None
        self._cwd = cwd or self._cwd or getattr(self.cfg, "cc_cwd", None) or os.getcwd()
        # version-probes subprocesses on first call; keep it off the event loop.
        codex_bin = await asyncio.to_thread(_resolve_codex_bin)
        private_core = None
        http_only_fork = False
        if fork and not self.work_mode:
            http_only_fork = await asyncio.to_thread(
                _is_oversized_desktop_openai_rollout, resume_id, self.codex_home,
            )
        if not self.work_mode and not self._daemon_proxy_established:
            private_core = await asyncio.to_thread(
                _newer_private_core_for_oversized_resume,
                codex_bin,
                resume_id,
            ) if self.codex_home is None else await asyncio.to_thread(
                _newer_private_core_for_oversized_resume,
                codex_bin,
                resume_id, self.codex_home,
            )
        # The managed binary owns the shared daemon.  A newer desktop core is
        # only a private-stdio fallback if no shared control plane is available;
        # choosing it before probing the daemon would split terminal and Web
        # into two independently writable app-servers for every large thread.
        stdio_codex_bin = private_core or codex_bin
        self._http_provider_root_id = resume_id if http_only_fork else None
        if http_only_fork:
            self._http_provider_repair_stop.clear()
        child_env = _profile_codex_env(codex_bin, self.codex_home)
        stdio_argv = [stdio_codex_bin, "app-server", "--stdio"]
        if http_only_fork:
            _append_openai_http_fork_provider(stdio_argv)
            log.info(
                "oversized Codex Desktop fork uses official HTTP transport",
                thread_id=resume_id,
            )
        if self.work_mode:
            # One app-server process belongs to one resident session, so a
            # per-process permission profile can enforce this Work cwd without
            # mutating the user's global ~/.codex/config.toml.
            # The arg0 sandbox helper is a symlink to this exact executable. A
            # grant for CODEX_HOME/tmp alone leaves that target invisible inside
            # bwrap and every tool fails with ENOENT before its command starts.
            filesystem_entries = [
                '":minimal" = "read"',
                f'{json.dumps(_codex_runtime_tmp() if self.codex_home is None else _codex_runtime_tmp(self.codex_home))} = "read"',
                f'{json.dumps(os.path.realpath(codex_bin))} = "read"',
                f'{json.dumps(self._cwd)} = "write"',
            ]
            filesystem = "{ " + ", ".join(filesystem_entries) + " }"
            stdio_argv.extend([
                "-c", 'default_permissions="cc_remote_work"',
                "-c", f"permissions.cc_remote_work.filesystem={filesystem}",
                "-c", "permissions.cc_remote_work.network.enabled=false",
            ])
        proxy_argv: Optional[list[str]] = None
        strict_shared = bool(
            getattr(
                self.daemon_manager,
                "strict_shared_affinity",
                False,
            )
        )
        if not self.work_mode and self.daemon_mode == "auto":
            try:
                proxy_argv = await self.daemon_manager.proxy_args(
                    codex_bin, child_env)
                strict_shared = strict_shared or bool(
                    getattr(
                        self.daemon_manager,
                        "strict_shared_affinity",
                        False,
                    )
                )
            except CodexDaemonUpgradeRequired:
                # Starting private stdio here would appear healthy while
                # silently severing the terminal CLI <-> Remote live channel.
                raise
            except Exception as exc:
                strict_shared = strict_shared or bool(
                    getattr(
                        self.daemon_manager,
                        "strict_shared_affinity",
                        False,
                    )
                )
                if strict_shared:
                    raise
                log.warning(
                    "Codex daemon preparation failed; using stdio",
                    error_type=type(exc).__name__,
                )
        attempts = (
            [(proxy_argv, True, codex_bin),
             (stdio_argv, False, stdio_codex_bin)]
            if proxy_argv is not None
            else [(stdio_argv, False, stdio_codex_bin)]
        )
        if strict_shared and proxy_argv is not None:
            attempts = [(proxy_argv, True, codex_bin)]
        if self._daemon_proxy_established:
            if proxy_argv is None:
                raise RuntimeError(
                    "shared Codex app-server proxy is unavailable")
            # A previously shared thread must never reconnect through private
            # stdio.  Leave the handle disconnected and let Machine retry the
            # shared proxy instead of manufacturing a false external-CLI lock.
            attempts = [(proxy_argv, True, codex_bin)]
        if control_only:
            if proxy_argv is None:
                raise RuntimeError(
                    "shared Codex app-server proxy is unavailable"
                )
            attempts = [(proxy_argv, True, codex_bin)]
        initialized: Any = None
        connected = False
        for candidate_argv, daemon_proxy, attempt_codex_bin in attempts:
            argv = candidate_argv
            generation_attempt = 0
            while True:
                self._shared_resume_binding_thread_id = (
                    resume_id
                    if daemon_proxy and resume_id and not fork
                    else None
                )
                observe = getattr(
                    self.daemon_manager,
                    "current_process_identity",
                    None,
                )
                try:
                    generation_before = (
                        observe()
                        if daemon_proxy and callable(observe) else None
                    )
                    await self._open_process(
                        argv, attempt_codex_bin, daemon_proxy=daemon_proxy)
                    initialized = await self._request(
                        "initialize", _initialize_params())
                    self.app_server_version = _app_server_version(initialized)
                    await self._notify("initialized")
                    if daemon_proxy:
                        generation_after = (
                            observe() if callable(observe) else None
                        )
                        if callable(observe) and (
                            generation_before is None or generation_after is None
                        ):
                            raise _CodexDaemonGenerationChanged(
                                "Cannot verify Codex app-server identity during "
                                "proxy initialize"
                            )
                        if callable(observe) and (
                            generation_before != generation_after
                        ):
                            raise _CodexDaemonGenerationChanged(
                                "Codex app-server changed during proxy initialize"
                            )
                        self._daemon_proxy_established = True
                        self._daemon_process_identity = generation_after
                    connected = True
                    break
                except asyncio.CancelledError:
                    await self.disconnect()
                    raise
                except Exception as exc:
                    await self.disconnect()
                    if not daemon_proxy:
                        raise
                    self.daemon_manager.invalidate()
                    if isinstance(exc, _CodexDaemonGenerationChanged):
                        generation_attempt += 1
                        if (
                            generation_attempt
                            >= _DAEMON_GENERATION_CONNECT_ATTEMPTS
                        ):
                            log.warning(
                                "Codex app-server identity verification failed",
                                attempts=generation_attempt,
                                reason=str(exc),
                            )
                            raise
                        refreshed = await self.daemon_manager.proxy_args(
                            codex_bin, child_env)
                        if refreshed is None:
                            raise RuntimeError(
                                "shared Codex app-server proxy is unavailable"
                            ) from exc
                        argv = refreshed
                        log.info(
                            "retrying Codex proxy after app-server identity failure",
                            attempt=generation_attempt + 1,
                        )
                        continue
                    if (
                        strict_shared
                        or self._daemon_proxy_established
                        or control_only
                    ):
                        log.warning(
                            "Codex shared daemon proxy unavailable; reconnect required",
                            error_type=type(exc).__name__,
                        )
                        raise
                    log.warning(
                        "Codex daemon proxy unavailable; using stdio",
                        error_type=type(exc).__name__,
                    )
                    break
            if connected:
                break
        if not connected:  # pragma: no cover - the attempt list is never empty
            raise RuntimeError("unable to start Codex app-server transport")
        # Let discovery proceed before thread binding or any nested RPC.
        ready()
        bound_thread_id: Optional[str] = None
        artifact_scope = None
        fork_account = None
        self._artifact_scope = None
        context_config = await self.context_settings.validated_config(self) if not self.work_mode else {}
        try:
            if control_only:
                log.info("codex control connection established", cwd=self._cwd)
                return
            state_dir = getattr(self.cfg, "state_dir", None)
            if not self.work_mode:
                # A legacy/default account can omit the codex_home argument.
                self.bound_codex_home = os.path.realpath(
                    child_env.get("CODEX_HOME") or Path.home() / ".codex")
            if self.bound_codex_home is not None and state_dir is not None:
                account = self.bound_codex_home
                if fork and resume_id:
                    fork_account = account
                try:
                    artifact_scope = await asyncio.to_thread(
                        prepare_codex_scope, Path(state_dir), account, None if fork else resume_id,
                        ephemeral_fork=fork_account is not None,
                    )
                except (OSError, ValueError, sqlite3.Error) as exc:
                    log.warning("Codex artifact inspection unavailable", error_type=type(exc).__name__)
            if self.work_mode:
                # Inspect the effective native runtime rather than guessing at
                # user-configured skill and MCP names.  Failure is fatal: silently
                # falling back would leak Code's global context into Work again.
                skills_response, config_response = await asyncio.gather(
                    self._request("skills/list", {
                        "cwds": [self._cwd],
                        # Work must not miss a skill installed since the last
                        # native cache snapshot; a partial inventory would make
                        # the supposedly isolated context depend on timing.
                        "forceReload": True,
                    }),
                    self._request("config/read", {
                        "cwd": self._cwd,
                        "includeLayers": False,
                    }),
                )
                self._work_config = _work_thread_config(
                    skills_response, config_response)
                self._work_config["web_search"] = self.web_search_override or "cached"
                self._remember_configured_default_effort(config_response)

            if fork and resume_id:
                # ephemeral /btw fork: inherits resume_id's context into a throwaway
                # thread; the parent thread is never touched (verified: fork answers
                # from parent context, parent stays coherent).
                fork_params: dict[str, Any] = {
                    "threadId": resume_id, "ephemeral": True,
                    "cwd": self._cwd,
                    "approvalPolicy": self.approval_policy,
                }
                if self.permission_profile:
                    fork_params["permissions"] = self.permission_profile
                code_config = _code_thread_config(
                    http_only_fork=http_only_fork,
                    web_search=(
                        None if self.work_mode else self.web_search_override
                    ),
                    artifact_scope=artifact_scope,
                )
                if code_config is not None:
                    fork_params["config"] = code_config
                if http_only_fork:
                    fork_params["modelProvider"] = (
                        HTTP_COMPAT_PROVIDER_ID)
                if self.work_mode:
                    fork_params.update({
                        "baseInstructions": WORK_BASE_INSTRUCTIONS,
                        "developerInstructions": WORK_DEVELOPER_INSTRUCTIONS,
                        "personality": "none",
                        "config": self._work_config,
                    })
                if _supports_lightweight_resume(self.app_server_version):
                    # Official app-server pagination contract: fork the durable
                    # context without serializing its complete turn history over
                    # this control connection. History remains available through
                    # thread/turns/list (and cc-remote's bounded projection).
                    fork_params["excludeTurns"] = True
                res = await self._request("thread/fork", fork_params)
                self.thread_id = _thread_id_of(res)
                bound_thread_id = self.thread_id
                self._ephemeral_thread_id = self.thread_id
                self.btw_completions = CodexBtwCompletions(
                    min(getattr(self.cfg, "ring_max_bytes", 24 * 1024 * 1024), 24 * 1024 * 1024),
                    min(getattr(self.cfg, "ring_max_events", 10000), 10000),
                    self.cfg.tool_result_max,
                )
                self._ephemeral_server_identity = self._daemon_process_identity
                self._ephemeral_private_generation = (
                    None if daemon_proxy else self._generation)
                self._ephemeral_thread_gone = False
            elif resume_id:
                await self._require_loaded_ephemeral_thread(resume_id)
                # A replacement daemon reconstructs approval/profile from
                # config defaults rather than the last live thread settings.
                # Controlled reconnects repeat the exact settings that the old
                # generation had already accepted.
                resume_params: dict[str, Any] = {
                    "threadId": resume_id, "cwd": self._cwd,
                }
                preserved_approval = (
                    self.approval_policy if preserve_controls else None)
                preserved_profile = (
                    self.permission_profile
                    if preserve_controls and preserve_permission_profile
                    else None
                )
                if preserve_controls:
                    resume_params["approvalPolicy"] = preserved_approval
                    if self.context_settings.pending and self.model:
                        resume_params["model"] = self.model
                        resume_params["serviceTier"] = self.service_tier
                    if preserve_permission_profile and preserved_profile:
                        resume_params["permissions"] = preserved_profile
                # Native resume restores the saved provider. The custom HTTP
                # alias is a different provider and would reject this resume.
                if self.work_mode:
                    resume_params.update({
                        "baseInstructions": WORK_BASE_INSTRUCTIONS,
                        "developerInstructions": WORK_DEVELOPER_INSTRUCTIONS,
                        "personality": "none",
                        "config": self._work_config,
                        "approvalPolicy": self.approval_policy,
                        "permissions": self.permission_profile or "cc_remote_work",
                    })
                else:
                    code_config = _code_thread_config(
                        web_search=self.web_search_override,
                        artifact_scope=artifact_scope,
                    )
                    if code_config is not None:
                        resume_params["config"] = code_config
                    if context_config:
                        resume_params.setdefault("config", {}).update(context_config)
                    elif self.context_settings.pending and self.context_settings.max_tokens is None:
                        # Some({}) deliberately requests a fresh native config.
                        # Omitting config only rejoins and retains the old override.
                        resume_params.setdefault("config", {})
                if _supports_lightweight_resume(self.app_server_version):
                    # Since Codex 0.144.6, excludeTurns is the official way for
                    # clients with a paged history UI to resume a live thread.
                    # It prevents a multi-hundred-MiB rollout from becoming one
                    # oversized JSON-RPC response while preserving native context.
                    resume_params["excludeTurns"] = True
                else:
                    # Older app-servers reject excludeTurns. Preserve legacy
                    # compatibility only while the rollout can fit within the
                    # transport ceiling; otherwise fail before the stdout reader
                    # is destroyed by an oversized thread/resume response.
                    rollout_path = await asyncio.to_thread(
                        _profile_rollout_path, resume_id, self.codex_home)
                    try:
                        rollout_size = (
                            await asyncio.to_thread(os.path.getsize, rollout_path)
                            if rollout_path else 0
                        )
                    except OSError:
                        rollout_size = 0
                    if rollout_size > _PROXY_MESSAGE_MAX:
                        version = self.app_server_version or "unknown"
                        minimum = ".".join(
                            str(part) for part in _LIGHTWEIGHT_RESUME_MIN_VERSION)
                        raise RuntimeError(
                            "Codex app-server " + version
                            + " 不支持超长会话的轻量恢复；请升级 Codex 至 "
                            + minimum + " 或更高版本"
                        )
                res = await self._request("thread/resume", resume_params)
                self.thread_id = _thread_id_of(res) or resume_id
                bound_thread_id = self.thread_id
                self._shared_resume_binding_thread_id = None
            else:
                params: dict[str, Any] = {
                    "cwd": self._cwd,
                    "approvalPolicy": self.approval_policy,
                    "serviceTier": self.service_tier,
                }
                if self.model:
                    params["model"] = self.model
                if self.permission_profile:
                    params["permissions"] = self.permission_profile
                if not self.work_mode:
                    code_config = _code_thread_config(
                        web_search=self.web_search_override,
                        artifact_scope=artifact_scope,
                    )
                    if code_config is not None:
                        params["config"] = code_config
                if context_config:
                    params.setdefault("config", {}).update(context_config)
                if self.work_mode:
                    params.update({
                        "baseInstructions": WORK_BASE_INSTRUCTIONS,
                        "developerInstructions": WORK_DEVELOPER_INSTRUCTIONS,
                        "personality": "none",
                        "config": self._work_config,
                    })
                res = await self._request("thread/start", params)
                self.thread_id = _thread_id_of(res)
                bound_thread_id = self.thread_id
            if not self.thread_id:
                raise RuntimeError("codex app-server did not return a thread id")
            if self.using_daemon_proxy and isinstance(res, dict):
                thread = res.get("thread")
                self._observe_direct_input(thread)
                # A quiet resume may never emit thread/status/changed.
                self._initial_idle = bool(
                    isinstance(thread, dict) and thread.get("id") == self.thread_id
                    and isinstance(thread.get("status"), dict)
                    and thread["status"].get("type") == "idle")

            if http_only_fork:
                await self._restore_http_provider_state(strict=True)
            if isinstance(res, dict):
                authoritative = res
                if not resume_id:
                    # thread/start has no effort/collaboration params in 0.144.1.
                    # Preserve an explicit new-session first-turn selection instead
                    # of replacing it with the response's config-derived default.
                    authoritative = dict(res)
                    authoritative.pop("reasoningEffort", None)
                if http_only_fork:
                    # Some fork responses omit the provider entirely.
                    self.model_provider = CANONICAL_OPENAI_PROVIDER_ID
                self._apply_thread_settings(authoritative)
                if resume_id and not fork and preserve_controls:
                    # Some generations echo config-derived defaults even when
                    # resume overrides were accepted. Keep the next turn pinned
                    # to the controls carried across the generation boundary.
                    if isinstance(preserved_approval, str):
                        self.approval = preserved_approval
                    else:
                        granular = _copy_granular_approval(preserved_approval)
                        if granular is not None:
                            self.approval_policy = granular
                            self._approval = "on-request"
                    if preserve_permission_profile:
                        self.permission_profile = preserved_profile
            if not resume_id:
                # thread/start cannot carry effort or collaborationMode in 0.144.1.
                # Persist both before the new-session command can return, so even a
                # blank session that is evicted before its first query retains the
                # complete selection. turn/start still repeats the same values.
                sticky: dict[str, Any] = {
                    "collaborationMode": self._collaboration_setting(
                        self.collaboration_mode),
                }
                if self.effort:
                    sticky["effort"] = self.effort
                if self.permission_profile:
                    sticky["permissions"] = self.permission_profile
                await self._update_thread_settings(
                    wait_for_notification=True, **sticky)
            if daemon_proxy and callable(observe):
                generation_after_bind = observe()
                if (
                    self._daemon_process_identity is None
                    or generation_after_bind is None
                    or generation_after_bind != self._daemon_process_identity
                ):
                    raise _CodexDaemonGenerationChanged(
                        "Codex app-server changed while binding its thread"
                    )
            if artifact_scope is not None:
                self._artifact_scope = artifact_scope
                try:
                    await asyncio.to_thread(
                        bind_codex_scope, artifact_scope, self.thread_id, self._cwd,
                        fork_account=fork_account,
                    )
                except (OSError, ValueError, sqlite3.Error) as exc:
                    log.warning("Codex artifact workspace unavailable", error_type=type(exc).__name__)
        except BaseException as exc:
            if artifact_scope is not None and fork_account is None:
                try:
                    await asyncio.to_thread(discard_pending_codex_scope, artifact_scope)
                except (OSError, sqlite3.Error) as cleanup_error:
                    log.warning("Codex artifact scope cleanup failed",
                                error_type=type(cleanup_error).__name__)
            # initialize is not the complete connection boundary: resume/start
            # and sticky settings still target the same daemon child. If that
            # child is replaced after initialize, rebind the already-known
            # native thread on the replacement generation. No turn input has
            # been submitted yet, so resuming that identity is idempotent. A
            # lost brand-new thread/start response has no recoverable id and is
            # deliberately not retried, avoiding duplicate blank sessions.
            retry_thread_id = (
                bound_thread_id
                or (
                    resume_id
                    if isinstance(resume_id, str) and not fork
                    else None
                )
            )
            retryable_generation_failure = isinstance(
                exc,
                (
                    _CodexDaemonGenerationChanged,
                    CodexAppServerDisconnected,
                    CodexDaemonProxyClosed,
                    ConnectionError,
                    EOFError,
                    asyncio.TimeoutError,
                ),
            )
            if (
                daemon_proxy
                and retryable_generation_failure
                and isinstance(retry_thread_id, str)
                and retry_thread_id
                and _bind_generation_attempt
                    < _DAEMON_GENERATION_CONNECT_ATTEMPTS - 1
            ):
                self.daemon_manager.invalidate()
                await self.disconnect()
                log.info(
                    "retrying Codex thread bind after daemon generation change",
                    thread_id=retry_thread_id,
                    attempt=_bind_generation_attempt + 2,
                )
                await self.connect(
                    resume_id=retry_thread_id,
                    cwd=self._cwd,
                    preserve_controls=True,
                    preserve_permission_profile=preserve_permission_profile,
                    _bind_generation_attempt=_bind_generation_attempt + 1,
                )
                return
            await self.disconnect()
            raise
        # Shared resume can silently retain a cached configuration. Neither a
        # loaded/list snapshot nor thread status notifications prove that THIS
        # request applied its overrides: another client's same-thread reload can
        # emit even a complete notLoaded -> idle cycle while our RPC is pending.
        # The native resume response exposes no context configuration receipt,
        # so shared resumes need a later source-validated runtime sample.
        # Start and fresh private resume have no competing cache entry; fork
        # does not submit context_config and cannot confirm it either.
        if not (fork and resume_id) and self.context_settings.pending and (
            self.context_settings.max_tokens is None or context_config
        ):
            if not resume_id or not daemon_proxy:
                await self.context_settings.confirm_applied(self)
                self.context_window = self.context_settings.applied_effective_window
            else:
                # This resume submitted the preference, including on a cold
                # attach. Lack of a receipt must not trigger another reload at
                # every idle/query boundary. A new explicit save can retry.
                self.context_settings.mark_attempted(self.model)
        if (self.context_settings.applied_model is not None
                and self.context_settings.applied_model == self.model
                and self.context_window is None):
            self.context_window = self.context_settings.applied_effective_window
        log.info("codex connected", thread_id=self.thread_id, cwd=self._cwd,
                 resume=bool(resume_id), fork=fork)

    async def _media_input(self, prompt, images, attachments):
        if not attachments:
            return _to_input(prompt, images)
        display = prompt if isinstance(prompt, str) else str(prompt)
        audio = []
        video_files = []
        ids = []
        instructions = []
        modalities = {"text", "image"}
        if _semantic_version(self.app_server_version) >= (0, 177, 3):
            try:
                catalog = await self._request("model/list", {"limit": 100})
                for model in (catalog or {}).get("data", []):
                    selected = (self.model in (model.get("model"), model.get("id"))
                                if self.model else model.get("isDefault"))
                    if selected:
                        modalities = set(model.get("inputModalities") or modalities)
                        break
            except (OSError, RuntimeError, asyncio.TimeoutError):
                log.warning("Codex media input capabilities unavailable")
        overview_files = []
        for path, meta in attachments:
            identifier = meta["media_id"]
            ids.append(identifier)
            if meta["media_type"].startswith("audio/") and "audio" in modalities:
                audio.append(path)
            elif meta["media_type"].startswith("video/"):
                video_files.append((path, meta))
            else:
                instructions.append(f"An attached file is available on this device at {json.dumps(path, ensure_ascii=False)}.")
        if video_files:
            video_instructions, overview_files = await prepare_video_inputs(
                self._request, self.thread_id, self._artifact_scope, display, video_files,
                audio="audio" in modalities,
            )
            instructions.extend(video_instructions)
        marker = MEDIA_PROMPT_MARKER + ",".join(ids) + f"\noriginal-images:{len(images or ())}\n"
        inputs = _to_input(display + marker + "\n".join(instructions), images, audio)
        # Preserve the opening sample for local-only installations. Avoid a
        # second decode and duplicate model inputs when the connector is ready.
        if overview_files and ("image" in modalities or "audio" in modalities):
            try:
                async with asyncio.timeout(10):
                    for path, title in overview_files:
                        try:
                            sample = await inspect_video(
                                Path(path), start_seconds=0, seconds=2,
                                frames=2 if "image" in modalities else 0, audio="audio" in modalities,
                            )
                        except (OSError, ValueError):
                            log.warning("Codex video opening sample unavailable")
                            continue
                        inputs.append({"type": "text", "text": f"Opening sample (first 2 seconds) of {title}:"})
                        for item in sample:
                            if item.type == "text":
                                inputs.append({"type": "text", "text": item.text})
                            else:
                                inputs.append({"type": item.type, "url": f"data:{item.mimeType};base64,{item.data}"})
            except TimeoutError:
                log.warning("Codex video opening sample timed out")
        return inputs

    async def query(
        self,
        prompt,
        images=None,
        *,
        client_user_message_id: Optional[str] = None,
        media_attachments=(),
    ) -> Optional[str]:
        if self.thread_id and (
            self.proc is None or self._dead or self.proc.returncode is not None
        ):
            await self.force_reconnect(self.thread_id, self._cwd, reason="app-server unavailable")
        await self._release_managed_compaction_continuation()
        assert self.proc is not None and self.thread_id, "connect() first"
        input_items = await self._media_input(prompt, images, media_attachments)
        thread_id = self.thread_id
        self._open_managed_stream()
        if self.btw_completions is not None:
            self.btw_completions.initial_owner = client_user_message_id
        queue = self._turn_q
        params = {
            "threadId": thread_id,
            "input": input_items,
            "approvalPolicy": self.approval_policy,
        }
        if self.permission_profile:
            params["permissions"] = self.permission_profile
        if self.work_mode:
            params["cwd"] = self._cwd
            # Do not add the legacy sandboxPolicy here. Codex gives legacy
            # sandbox settings precedence over named permission profiles; the
            # old workspaceWrite policy therefore re-protected this cwd merely
            # because Work lives below ~/.codex.
        if self.model:
            params["model"] = self.model
        if self.effort:
            params["effort"] = self.effort
        # Codex Plan mode is a collaboration-mode override, not an approval
        # policy. The app-server schema requires settings.model. Code selects the
        # built-in mode instructions with null; Work repeats its isolated policy.
        collaboration_model = self.model or (
            codex_model() if self.codex_home is None
            else codex_model(codex_home=self.codex_home)
        )
        if collaboration_model:
            params["collaborationMode"] = self._collaboration_setting(
                self.collaboration_mode)
        elif self.collaboration_mode == "plan":
            raise RuntimeError("Codex Plan mode requires an active model")
        # null is intentional: in app-server 0.144.1 it clears a persisted Fast
        # override, while omission would leave the previous tier unchanged.
        params["serviceTier"] = self.service_tier
        registered_identity = self._register_query_user_identity(
            client_user_message_id,
            thread_id,
        )
        if registered_identity:
            params["clientUserMessageId"] = client_user_message_id
        response_boundary = (
            _CodexTurnStartResponseBoundary(
                thread_id,
                client_user_message_id,
            )
            if registered_identity else None
        )
        pending_identity = (
            self._pending_steer_user_identities.get(client_user_message_id)
            if registered_identity
            and isinstance(client_user_message_id, str)
            else None
        )
        # Mark the turn active before awaiting the RPC.  app-server may dispatch
        # turn/completed immediately after the response, before this coroutine is
        # scheduled again; setting this afterwards would resurrect a completed
        # turn and leave ownership attribution stuck on "ours".
        # The previous completed turn id is never a valid owner for notifications
        # emitted while this turn/start is pending. Clear it before the RPC so an
        # early turn/started (or even turn/completed) can claim the new id without
        # being mistaken for a stale cross-turn frame.
        self.turn_id = None
        self.turn_active = True
        self.turn_start_pending = True
        try:
            if response_boundary is None:
                res = await self._request("turn/start", params)
            else:
                res = await self._request(
                    "turn/start",
                    params,
                    response_boundary=response_boundary,
                )
        except BaseException as exc:
            proof = (
                pending_identity.proof
                if pending_identity is not None
                and pending_identity.state != "ambiguous"
                else None
            )
            self._discard_steer_user_identity(client_user_message_id)
            self.turn_active = False
            self.turn_id = None
            if self._turn_q is queue:
                self._turn_q = None
            self._managed_overflow = False
            if (
                self.shared_daemon_affinity
                and isinstance(exc, (
                    CodexAppServerDisconnected,
                    ConnectionError,
                    EOFError,
                    asyncio.TimeoutError,
                ))
            ):
                raise CodexTurnStartDisconnected(
                    getattr(
                        exc,
                        "app_server_version",
                        self.app_server_version,
                    ),
                    getattr(exc, "generation", self._generation),
                    accepted=proof is not None,
                    client_message_id=(
                        client_user_message_id
                        if registered_identity else None
                    ),
                    native_turn_id=(
                        proof.native_turn_id if proof is not None else None
                    ),
                    native_message_id=(
                        proof.native_message_id if proof is not None else None
                    ),
                ) from exc
            raise
        finally:
            self.turn_start_pending = False
        turn = (res or {}).get("turn") or {}
        returned_turn_id = turn.get("id")
        if isinstance(returned_turn_id, str) and returned_turn_id:
            self.remember_owned_turn_id(returned_turn_id)
            # A very fast turn can complete before the turn/start response. Do
            # not resurrect it as interruptible after its authoritative terminal
            # notification already cleared turn_active.
            if self.turn_active:
                self.turn_id = returned_turn_id
            return returned_turn_id
        return None

    async def steer(
        self,
        prompt,
        images=None,
        *,
        client_user_message_id: Optional[str] = None,
        task_callback_turn_id: str | None = None,
        media_attachments=(),
    ) -> str:
        """Append input to the exact active turn without changing lifecycle."""
        await self._wait_managed_compaction_settled()
        if self.thread_id and (
            self.proc is None or self._dead or self.proc.returncode is not None
        ):
            raise RuntimeError("codex app-server unavailable during steer")
        input_items = await self._media_input(prompt, images, media_attachments)
        if not (
            self.proc and self.thread_id and self.turn_active and self.turn_id
        ):
            raise CodexAppServerError({
                "code": -32600,
                "message": "active turn not steerable",
            })
        thread_id = self.thread_id
        turn_id = self.turn_id
        if task_callback_turn_id is not None and (
            turn_id != task_callback_turn_id
            or not self._is_task_callback_turn(task_callback_turn_id)
        ):
            raise CodexAppServerError({
                "code": -32600,
                "message": "expected turn mismatch before turn/steer",
            })
        params: dict[str, Any] = {
            "threadId": thread_id,
            "expectedTurnId": turn_id,
            "input": input_items,
        }
        if client_user_message_id:
            params["clientUserMessageId"] = client_user_message_id
        self._register_steer_user_identity(
            client_user_message_id,
            thread_id,
            turn_id,
        )
        boundary = _CodexSteerResponseBoundary(
            thread_id,
            turn_id,
            client_user_message_id,
        )
        try:
            result = await self._request(
                "turn/steer",
                params,
                response_boundary=boundary,
            )
        except CodexAppServerError:
            self._discard_steer_user_identity(client_user_message_id)
            raise
        except Exception as exc:
            raise CodexSteerOutcomeUnknown(
                "Codex app-server did not confirm turn/steer") from exc
        returned_turn_id = (
            result.get("turnId") if isinstance(result, dict) else None
        )
        if returned_turn_id != turn_id:
            boundary.release()
            if task_callback_turn_id is not None:
                # A malformed success response cannot prove input was rejected.
                raise CodexSteerOutcomeUnknown(
                    "Codex app-server did not confirm the expected receipt turn")
            self._discard_steer_user_identity(client_user_message_id)
            raise CodexAppServerError({
                "code": -32600,
                "message": "expected turn mismatch after turn/steer",
            })
        self._accept_steer_user_identity(client_user_message_id)
        return CodexSteerAcceptance(turn_id, boundary.fence)

    def _steer_user_identity_queue(self, turn_id: str) -> Any:
        if isinstance(self._turn_q, _SpontaneousNotificationQueue):
            return self._turn_q
        if (
            self._spontaneous_queue_turn_id == turn_id
            and isinstance(self._spontaneous_q, _SpontaneousNotificationQueue)
        ):
            return self._spontaneous_q
        return None

    def _register_user_identity(
        self,
        client_message_id: Optional[str],
        thread_id: str,
        expected_turn_id: Optional[str],
        *,
        kind: str,
        queue: Any,
    ) -> bool:
        """Register one content-free upstream client id for this generation."""
        if (
            kind not in {"query", "steer"}
            or not isinstance(client_message_id, str)
            or not _STATUS_WIRE_ID.fullmatch(client_message_id)
            or not _STATUS_WIRE_ID.fullmatch(thread_id)
            or (
                expected_turn_id is not None
                and not _STATUS_WIRE_ID.fullmatch(expected_turn_id)
            )
        ):
            return False
        pending = _PendingSteerUserIdentity(
            thread_id=thread_id,
            expected_turn_id=expected_turn_id,
            client_message_id=client_message_id,
            generation=self._generation,
            queue=queue,
            kind=kind,
        )
        self._pending_steer_user_identities.pop(client_message_id, None)
        self._pending_steer_user_identities[client_message_id] = pending
        while (
            len(self._pending_steer_user_identities)
            > _PENDING_STEER_USER_IDENTITIES_MAX
        ):
            self._pending_steer_user_identities.popitem(last=False)
        return True

    def _register_query_user_identity(
        self,
        client_message_id: Optional[str],
        thread_id: str,
    ) -> bool:
        return self._register_user_identity(
            client_message_id,
            thread_id,
            None,
            kind="query",
            queue=self._turn_q,
        )

    def _register_steer_user_identity(
        self,
        client_message_id: Optional[str],
        thread_id: str,
        expected_turn_id: str,
    ) -> bool:
        """Register only a safe client id; never retain its prompt or content."""
        return self._register_user_identity(
            client_message_id,
            thread_id,
            expected_turn_id,
            kind="steer",
            queue=self._steer_user_identity_queue(expected_turn_id),
        )

    def _discard_steer_user_identity(
        self, client_message_id: Optional[str],
    ) -> None:
        if isinstance(client_message_id, str):
            self._pending_steer_user_identities.pop(client_message_id, None)

    def _clear_steer_user_identities(self) -> None:
        self._pending_steer_user_identities.clear()

    def _deliver_steer_user_identity(
        self, pending: _PendingSteerUserIdentity,
    ) -> bool:
        proof = pending.proof
        queue = pending.queue
        if (
            proof is None
            or not isinstance(proof.expected_turn_id, str)
            or not _STATUS_WIRE_ID.fullmatch(proof.expected_turn_id)
            or pending.generation != self._generation
            or pending.thread_id != self.thread_id
            or not isinstance(queue, _SpontaneousNotificationQueue)
            or queue.end_delivered
        ):
            return False
        if pending.delivered:
            if (
                pending.completed_seen
                and self._pending_steer_user_identities.get(
                    pending.client_message_id) is pending
            ):
                self._pending_steer_user_identities.pop(
                    pending.client_message_id, None)
            return True
        self.bind_owned_turn_stream(
            proof.expected_turn_id,
            proof.native_turn_id,
        )
        if pending.kind == "query":
            queue.put_control_first_nowait(proof)
        else:
            queue.put_control_nowait(proof)
        pending.delivered = True
        if (
            pending.completed_seen
            and self._pending_steer_user_identities.get(
                pending.client_message_id) is pending
        ):
            self._pending_steer_user_identities.pop(
                pending.client_message_id, None)
        return True

    def _accept_query_user_identity(
        self,
        client_message_id: Optional[str],
        control_turn_id: str,
    ) -> None:
        if (
            not isinstance(client_message_id, str)
            or not _STATUS_WIRE_ID.fullmatch(control_turn_id)
        ):
            return
        pending = self._pending_steer_user_identities.get(client_message_id)
        if pending is None or pending.kind != "query":
            return
        pending.expected_turn_id = control_turn_id
        proof = pending.proof
        if proof is not None:
            proof.expected_turn_id = control_turn_id
            queue = pending.queue
            if isinstance(queue, _SpontaneousNotificationQueue):
                if not queue.remap_turn_id(
                    proof.native_turn_id,
                    control_turn_id,
                ):
                    self._pending_steer_user_identities.pop(
                        client_message_id, None)
                    log.warning(
                        "Codex query stream identity remap exceeded queue bounds",
                        thread_id=pending.thread_id,
                    )
                    return
        pending.state = "accepted"
        self._deliver_steer_user_identity(pending)

    def _accept_steer_user_identity(
        self, client_message_id: Optional[str],
    ) -> None:
        if not isinstance(client_message_id, str):
            return
        pending = self._pending_steer_user_identities.get(client_message_id)
        if pending is None:
            return
        pending.state = "accepted"
        self._deliver_steer_user_identity(pending)

    def mark_steer_outcome_unknown(
        self, client_message_id: Optional[str],
    ) -> None:
        """Arm a timed-out steer after Machine publishes its uncertainty state."""
        if not isinstance(client_message_id, str):
            return
        pending = self._pending_steer_user_identities.get(client_message_id)
        if pending is None:
            return
        pending.state = "uncertain"
        self._deliver_steer_user_identity(pending)

    def _capture_steer_user_identity(self, message: dict) -> bool:
        """Extract a registered identity before foreign-frame filtering.

        This deliberately copies only bounded ids.  Prompt text, images,
        tool output and every other foreign field remain inaccessible to the
        managed/spontaneous consumers.
        """
        if message.get("method") not in {"item/started", "item/completed"}:
            return False
        params = message.get("params")
        item = params.get("item") if isinstance(params, dict) else None
        if not isinstance(item, dict) or item.get("type") != "userMessage":
            return False
        client_message_id = item.get("clientId")
        pending = (
            self._pending_steer_user_identities.get(client_message_id)
            if isinstance(client_message_id, str) else None
        )
        if pending is None:
            return False
        thread_id = _notification_thread_id(message)
        native_turn_id = _notification_turn_id(message)
        native_message_id = item.get("id")
        if (
            pending.generation != self._generation
            or thread_id != pending.thread_id
            or not isinstance(native_turn_id, str)
            or not _STATUS_WIRE_ID.fullmatch(native_turn_id)
            or not isinstance(native_message_id, str)
            or not _STATUS_WIRE_ID.fullmatch(native_message_id)
        ):
            return False
        proof = CodexSteerUserIdentityProof(
            thread_id=thread_id,
            expected_turn_id=pending.expected_turn_id,
            native_turn_id=native_turn_id,
            native_message_id=native_message_id,
            client_message_id=pending.client_message_id,
            generation=pending.generation,
            kind=pending.kind,
        )
        previous = pending.proof
        if previous is not None:
            if (
                previous.native_turn_id == proof.native_turn_id
                and previous.native_message_id == proof.native_message_id
            ):
                if message.get("method") == "item/completed":
                    pending.completed_seen = True
                if pending.state in {"accepted", "uncertain"}:
                    self._deliver_steer_user_identity(pending)
                return True
            # One client id proving two native items is ambiguous. Fail closed
            # instead of letting arrival order choose a durable alias.
            pending.state = "ambiguous"
            self._pending_steer_user_identities.pop(
                pending.client_message_id, None)
            log.warning(
                "conflicting Codex user identities dropped",
                thread_id=thread_id,
            )
            return True
        pending.proof = proof
        pending.completed_seen = message.get("method") == "item/completed"
        if pending.kind == "query" and pending.expected_turn_id is None:
            # The exact upstream client id proves this native task belongs to
            # the in-flight turn/start even if its JSON-RPC response has not yet
            # reached the request coroutine. Admit only that bounded task so
            # immediately following frames can be retained and remapped once
            # the response supplies the logical control id.
            if (
                native_turn_id not in self._active_stream_turn_ids
                and len(self._active_stream_turn_ids)
                >= _ACTIVE_STREAM_TURN_IDS_MAX
            ):
                self._pending_steer_user_identities.pop(
                    pending.client_message_id, None)
                log.warning(
                    "Codex query stream identity cap reached",
                    thread_id=thread_id,
                )
                return True
            self._active_stream_turn_ids.add(native_turn_id)
            self.remember_owned_turn_id(native_turn_id)
        if pending.state in {"accepted", "uncertain"}:
            self._deliver_steer_user_identity(pending)
        return True

    def remember_owned_turn_id(self, turn_id: str) -> None:
        self._owned_turn_ids[turn_id] = None
        self._owned_turn_ids.move_to_end(turn_id)
        while len(self._owned_turn_ids) > _OWNED_TURN_IDS_MAX:
            self._owned_turn_ids.popitem(last=False)

    def bind_owned_turn_stream(
        self,
        control_turn_id: str,
        stream_turn_id: str,
    ) -> bool:
        """Admit one exactly proven native stream into the active control turn."""
        if (
            not isinstance(control_turn_id, str)
            or not _STATUS_WIRE_ID.fullmatch(control_turn_id)
            or not isinstance(stream_turn_id, str)
            or not _STATUS_WIRE_ID.fullmatch(stream_turn_id)
            or not self.turn_active
            or self.turn_id != control_turn_id
        ):
            return False
        if stream_turn_id == control_turn_id:
            self.remember_owned_turn_id(stream_turn_id)
            return True
        if (
            stream_turn_id not in self._active_stream_turn_ids
            and len(self._active_stream_turn_ids) >= _ACTIVE_STREAM_TURN_IDS_MAX
        ):
            return False
        self._active_stream_turn_ids.add(stream_turn_id)
        self.remember_owned_turn_id(stream_turn_id)
        return True

    @property
    def owned_turn_ids(self) -> frozenset[str]:
        return frozenset(self._owned_turn_ids)

    @property
    def compaction_continuation_turn_ids(self) -> frozenset[str]:
        """Native/logical ids backed by an exact live continuation proof.

        The wire field predates split control/stream ids and is also the
        browser's guarded way to reopen a persisted compact-interrupt shell.
        A source-proven active stream alias supplies the same narrow fact: these
        ids are one still-running task, not a generic in-progress guess.
        """
        ids = set(self._active_stream_turn_ids)
        if ids and self.turn_active and self.turn_id is not None:
            ids.add(self.turn_id)
        fence = self._managed_compaction_continuation
        if (
            fence is None
            or not fence.suppression_enabled
            or not self._managed_compaction_fence_current(
                fence, check_deadline=False)
        ):
            return frozenset(ids)
        ids.update({fence.logical_turn_id, fence.native_turn_id})
        return frozenset(ids)

    @property
    def turn_attribution_pending(self) -> bool:
        """Whether a rollout task may still belong to the current local launch.

        Ordinary turns learn their id from ``turn/start``. Inline Review is
        different: ``review/start`` returns the visible outer id first, then
        app-server announces a second nested id which is the rollout writer and
        interrupt target. Keep the ownership watcher in its attribution grace
        until that second notification has arrived.
        """
        return bool(
            self.turn_start_pending
            or (self._review_active
                and self._review_execution_turn_id is None)
        )

    def _begin_review_tracking(self) -> None:
        self._review_active = True
        self._review_outer_turn_id = None
        self._review_execution_turn_id = None
        self._review_execution_ready = asyncio.Event()

    def _clear_review_tracking(self) -> None:
        # Wake an interrupt which is waiting for the nested reviewer id.  It will
        # re-check the ids/active flag and avoid issuing a stale RPC.
        self._review_execution_ready.set()
        self._review_active = False
        self._review_outer_turn_id = None
        self._review_execution_turn_id = None

    async def receive_response(self):
        """Async-gen of this turn's raw notification dicts, ending at turn/completed."""
        q = self._turn_q
        if q is None:
            return
        terminal_seen = False
        try:
            while True:
                msg = await q.get()
                if msg is None:      # sentinel pushed by the reader on turn/completed
                    break
                yield msg
                if isinstance(msg, CodexDaemonProxyClosed):
                    # This is an incomplete transport boundary, never a native
                    # turn terminal. Machine classifies it after reconnect.
                    break
                # The fail-fast managed bridge preserves terminal frames without
                # spending a third queue slot on a sentinel. Legacy asyncio.Queue
                # tests may still append one; it is harmlessly abandoned below.
                if isinstance(msg, dict) and msg.get("method") == "turn/completed":
                    terminal_seen = True
                    break
        finally:
            if self._turn_q is q:
                self._turn_q = None
            self._managed_overflow = False
            # An automatic continuation may have started after this managed
            # queue received its terminal sentinel but before its consumer
            # unwound. Do not let the old generator clear the new turn's active
            # ownership (thread-scoped hooks depend on this flag).
            if self._spontaneous_turn_id is None:
                self.turn_active = False
            if terminal_seen:
                await self._restore_http_provider_state(
                    include_descendants=True,
                )
                self._schedule_http_provider_descendant_repair()

    def _notification_queue_limits(
        self, *, managed: bool,
    ) -> tuple[int, int]:
        reader_cap = max(1, int(getattr(self.cfg, "turn_reader_queue_cap", 4)))
        item_cap = (
            min(
                _MANAGED_QUEUE_MAX_ITEMS,
                max(_MANAGED_QUEUE_MIN_ITEMS, reader_cap * 16),
            )
            if managed
            else min(
                _SPONTANEOUS_QUEUE_MAX_ITEMS,
                max(_SPONTANEOUS_QUEUE_MIN_ITEMS, reader_cap * 16),
            )
        )
        ws_cap = max(1024, int(getattr(
            self.cfg, "ws_max_size_bytes", 16 * 1024 * 1024)))
        tool_cap = max(1024, int(getattr(self.cfg, "tool_result_max", 65536)))
        byte_cap = min(
            ws_cap,
            max(
                (_MANAGED_QUEUE_MIN_BYTES if managed
                 else _SPONTANEOUS_QUEUE_MIN_BYTES),
                tool_cap * 16,
            ),
        )
        return item_cap, byte_cap

    @staticmethod
    def _notification_is_user_message(message: dict) -> bool:
        if message.get("method") not in {"item/started", "item/completed"}:
            return False
        params = message.get("params")
        item = params.get("item") if isinstance(params, dict) else None
        return isinstance(item, dict) and item.get("type") == "userMessage"

    @staticmethod
    def _notification_is_context_compaction(message: dict) -> bool:
        """Recognize the current authoritative app-server compact item."""
        if message.get("method") != "item/completed":
            return False
        params = message.get("params")
        item = params.get("item") if isinstance(params, dict) else None
        return (
            isinstance(item, dict)
            and item.get("type") == "contextCompaction"
        )

    def _managed_compaction_fence_current(
        self,
        fence: Optional[_CodexCompactionContinuation] = None,
        *,
        check_deadline: bool = True,
    ) -> bool:
        fence = fence or self._managed_compaction_continuation
        if fence is None or self._managed_compaction_continuation is not fence:
            return False
        if (
            fence.generation != self._generation
            or fence.thread_id != self.thread_id
            or fence.queue is not self._turn_q
            or self._spontaneous_turn_id is not None
            or self._review_active
            or not self.turn_active
            or fence.native_turn_id != self.turn_id
        ):
            return False
        if (
            check_deadline
            and fence.awaiting_replacement
            and not fence.probing
            and fence.deadline > 0
            and asyncio.get_running_loop().time() > fence.deadline
        ):
            return False
        return True

    @staticmethod
    def _cancel_compaction_expiry(
        fence: _CodexCompactionContinuation,
    ) -> None:
        task = fence.expiry_task
        fence.expiry_task = None
        if task is not None and task is not asyncio.current_task():
            task.cancel()

    def _discard_managed_compaction_continuation(self) -> None:
        fence = self._managed_compaction_continuation
        self._managed_compaction_continuation = None
        if fence is not None:
            fence.settled.set()
            self._cancel_compaction_expiry(fence)

    async def _release_managed_compaction_continuation(self) -> bool:
        """Release the old terminal and replay an unconfirmed replacement.

        A replacement ``turn/started`` is not enough to merge two native turns:
        it may be an independent prompt arriving beside the compact boundary.
        When the fence expires or meets a user boundary, close the managed turn
        first, then replay that withheld start through the ordinary spontaneous
        path so neither lifecycle can disappear.
        """
        fence = self._managed_compaction_continuation
        if fence is None:
            return False
        terminal = fence.suppressed_terminal
        raw_size = fence.suppressed_size
        candidate_started = fence.candidate_started
        candidate_size = fence.candidate_size
        deliver = bool(
            terminal is not None
            and self._managed_compaction_fence_current(
                fence, check_deadline=False)
        )
        replay_candidate = bool(deliver and candidate_started is not None)
        self._managed_compaction_continuation = None
        fence.settled.set()
        self._cancel_compaction_expiry(fence)
        self._compaction_continuation_turn_id = None
        if not deliver:
            return False
        await self._dispatch(terminal, raw_size=raw_size)
        if replay_candidate:
            await self._dispatch(candidate_started, raw_size=candidate_size)
        return True

    async def _wait_managed_compaction_settled(self) -> None:
        """Wait for exact continuation attribution before issuing a steer."""
        fence = self._managed_compaction_continuation
        if (
            fence is None
            or fence.settled.is_set()
            or not self._managed_compaction_fence_current(
                fence, check_deadline=False)
        ):
            return
        remaining = max(
            0.0,
            fence.deadline - asyncio.get_running_loop().time(),
        )
        try:
            await asyncio.wait_for(
                fence.settled.wait(),
                timeout=(
                    remaining
                    + _COMPACTION_CONTINUATION_PROBE_TIMEOUT_SECONDS
                    + 0.25
                ),
            )
        except asyncio.TimeoutError:
            if self._managed_compaction_continuation is fence:
                await self._release_managed_compaction_continuation()

    async def _expire_managed_compaction_continuation(
        self, fence: _CodexCompactionContinuation,
    ) -> None:
        try:
            delay = max(
                0.0,
                fence.deadline - asyncio.get_running_loop().time(),
            )
            await asyncio.sleep(delay)
            if (
                self._managed_compaction_continuation is not fence
                or not fence.awaiting_replacement
                or not self._managed_compaction_fence_current(
                    fence, check_deadline=False)
            ):
                return
            fence.probing = True
            still_running = False
            try:
                still_running = await asyncio.wait_for(
                    self._probe_managed_compaction_continuation(fence),
                    timeout=(
                        _COMPACTION_CONTINUATION_PROBE_TIMEOUT_SECONDS
                    ),
                )
            except asyncio.TimeoutError:
                pass
            except Exception as exc:
                log.warning(
                    "Codex compaction continuation probe failed",
                    error_type=type(exc).__name__,
                )
            finally:
                fence.probing = False

            if self._managed_compaction_continuation is not fence:
                return
            if (
                still_running
                and fence.awaiting_replacement
                and self._managed_compaction_fence_current(
                    fence, check_deadline=False)
            ):
                # The official status endpoints prove that the exact native
                # turn is still in progress. Drop only the compact-interrupt
                # shell; the eventual real terminal remains authoritative.
                fence.awaiting_replacement = False
                fence.suppressed_terminal = None
                fence.suppressed_size = None
                fence.settled.set()
                fence.expiry_task = None
                self._compaction_continuation_turn_id = None
                return
            # ``_request`` replies are dispatched by the sole stdout reader.
            # A continuation item may therefore have confirmed this fence
            # while the final probe reply was being delivered. Never replay
            # the previously suppressed terminal after that confirmation.
            if (
                fence.awaiting_replacement
                and not fence.settled.is_set()
            ):
                await self._release_managed_compaction_continuation()
        except asyncio.CancelledError:
            return
        except Exception as exc:
            log.warning(
                "Codex compaction continuation expiry failed",
                error_type=type(exc).__name__,
            )

    async def _probe_managed_compaction_continuation(
        self, fence: _CodexCompactionContinuation,
    ) -> bool:
        """Prove once that a compact-interrupted native turn is still active.

        This runs only in the detached expiry task. Never await these requests
        from ``_dispatch``: their replies are consumed by the same stdout reader.
        """
        if not self._managed_compaction_fence_current(
            fence, check_deadline=False,
        ):
            return False
        response = await self._request("thread/read", {
            "threadId": fence.thread_id,
            "includeTurns": False,
        })
        thread = response.get("thread") if isinstance(response, dict) else None
        status = thread.get("status") if isinstance(thread, dict) else None
        if (
            not isinstance(thread, dict)
            or thread.get("id") != fence.thread_id
            or not isinstance(status, dict)
            or status.get("type") != "active"
            or not self._managed_compaction_fence_current(
                fence, check_deadline=False)
        ):
            return False
        page = await self._request("thread/turns/list", {
            "threadId": fence.thread_id,
            "cursor": None,
            "limit": 1,
            "sortDirection": "desc",
            "itemsView": "notLoaded",
        })
        turns = page.get("data") if isinstance(page, dict) else None
        latest = turns[0] if isinstance(turns, list) and len(turns) == 1 else None
        return bool(
            isinstance(latest, dict)
            and latest.get("id") == fence.native_turn_id
            and latest.get("status") == "inProgress"
            and self._managed_compaction_fence_current(
                fence, check_deadline=False)
        )

    def _arm_managed_compaction_continuation(
        self, native_turn_id: str,
    ) -> None:
        queue = self._turn_q
        thread_id = self.thread_id
        if (
            queue is None
            or not thread_id
            or self._spontaneous_turn_id is not None
            or self._review_active
        ):
            return
        previous = self._managed_compaction_continuation
        logical_turn_id = native_turn_id
        suppression_enabled = True
        if (
            previous is not None
            and self._managed_compaction_fence_current(
                previous, check_deadline=False)
            and previous.native_turn_id == native_turn_id
        ):
            # A repeated compact notification is not proof that the suppressed
            # terminal has gained a continuation. Keep the original deadline
            # and terminal intact; replacing this fence would silently lose the
            # only authoritative close if no further model item arrives.
            if previous.awaiting_replacement:
                return
            logical_turn_id = previous.logical_turn_id
            suppression_enabled = previous.suppression_enabled
        self._discard_managed_compaction_continuation()
        fence = _CodexCompactionContinuation(
            thread_id=thread_id,
            native_turn_id=native_turn_id,
            logical_turn_id=logical_turn_id,
            generation=self._generation,
            queue=queue,
        )
        fence.suppression_enabled = suppression_enabled
        self._managed_compaction_continuation = fence

    def _confirm_same_id_compaction_continuation(
        self, message: dict,
    ) -> None:
        fence = self._managed_compaction_continuation
        if (
            fence is None
            or not fence.awaiting_replacement
            or not self._managed_compaction_fence_current(fence)
            or _notification_turn_id(message) != fence.native_turn_id
            or self._notification_is_context_compaction(message)
            or message.get("method") in {
                "turn/completed", "thread/compacted", "error",
            }
        ):
            return
        fence.awaiting_replacement = False
        fence.suppressed_terminal = None
        fence.suppressed_size = None
        fence.settled.set()
        self._cancel_compaction_expiry(fence)

    def _can_stage_managed_compaction_replacement(
        self,
        message: dict,
        target_thread_id: Optional[str],
        target_turn_id: Optional[str],
    ) -> bool:
        fence = self._managed_compaction_continuation
        if (
            message.get("method") != "turn/started"
            or fence is None
            or not fence.awaiting_replacement
            or not self._managed_compaction_fence_current(fence)
            or target_thread_id != fence.thread_id
            or target_turn_id is None
            or target_turn_id == fence.native_turn_id
            or (
                fence.candidate_turn_id is not None
                and fence.candidate_turn_id != target_turn_id
            )
        ):
            return False
        return True

    def _stage_managed_compaction_replacement(
        self,
        message: dict,
        raw_size: Optional[int],
    ) -> bool:
        target_thread_id = _notification_thread_id(message)
        target_turn_id = _notification_turn_id(message)
        if not self._can_stage_managed_compaction_replacement(
            message, target_thread_id, target_turn_id,
        ):
            return False
        fence = self._managed_compaction_continuation
        assert fence is not None and target_turn_id is not None
        if fence.candidate_turn_id is None:
            fence.candidate_turn_id = target_turn_id
            fence.candidate_started = message
            fence.candidate_size = raw_size
        return True

    def _managed_compaction_candidate_matches(self, message: dict) -> bool:
        fence = self._managed_compaction_continuation
        return bool(
            fence is not None
            and fence.awaiting_replacement
            and fence.candidate_turn_id is not None
            and self._managed_compaction_fence_current(fence)
            and _notification_turn_id(message) == fence.candidate_turn_id
        )

    async def _confirm_managed_compaction_replacement(
        self, message: dict,
    ) -> bool:
        fence = self._managed_compaction_continuation
        if (
            fence is None
            or not self._managed_compaction_candidate_matches(message)
            or fence.candidate_turn_id is None
            or fence.candidate_started is None
        ):
            return False
        candidate_turn_id = fence.candidate_turn_id
        candidate_started = fence.candidate_started
        candidate_size = fence.candidate_size
        fence.awaiting_replacement = False
        fence.suppressed_terminal = None
        fence.suppressed_size = None
        fence.candidate_turn_id = None
        fence.candidate_started = None
        fence.candidate_size = None
        fence.native_turn_id = candidate_turn_id
        fence.interruption_consumed = False
        fence.settled.set()
        self._cancel_compaction_expiry(fence)
        self.turn_id = candidate_turn_id
        self.remember_owned_turn_id(candidate_turn_id)
        logical_started = self._logicalize_managed_compaction_notification(
            candidate_started)
        logical_size = (
            candidate_size
            if logical_started is candidate_started
            else self._notification_wire_size(logical_started)
        )
        queue = self._turn_q
        if queue is not None and not self._queue_managed_notification(
            logical_started, logical_size,
        ):
            await queue.put(logical_started)
        return True

    def _logicalize_managed_compaction_notification(
        self, message: dict,
    ) -> dict:
        fence = self._managed_compaction_continuation
        target_turn_id = _notification_turn_id(message)
        if (
            fence is None
            or not self._managed_compaction_fence_current(
                fence, check_deadline=False)
            or target_turn_id != fence.native_turn_id
            or fence.logical_turn_id == target_turn_id
        ):
            return message
        logical = dict(message)
        raw_params = message.get("params")
        if not isinstance(raw_params, dict):
            return message
        params = dict(raw_params)
        params["turnId"] = fence.logical_turn_id
        raw_turn = raw_params.get("turn")
        if isinstance(raw_turn, dict) and raw_turn.get("id") == target_turn_id:
            params["turn"] = {
                **raw_turn,
                "id": fence.logical_turn_id,
            }
        logical["params"] = params
        return logical

    def _logicalize_active_stream_notification(
        self, message: dict,
    ) -> dict:
        """Project a proven native stream task onto its control-turn id."""
        target_turn_id = _notification_turn_id(message)
        logical_turn_id = self.turn_id
        if (
            target_turn_id not in self._active_stream_turn_ids
            or not isinstance(logical_turn_id, str)
            or target_turn_id == logical_turn_id
        ):
            return message
        raw_params = message.get("params")
        if not isinstance(raw_params, dict):
            return message
        logical = dict(message)
        params = dict(raw_params)
        params["turnId"] = logical_turn_id
        raw_turn = raw_params.get("turn")
        if isinstance(raw_turn, dict) and raw_turn.get("id") == target_turn_id:
            params["turn"] = {**raw_turn, "id": logical_turn_id}
        logical["params"] = params
        return logical

    def _open_managed_stream(self) -> None:
        """Create a bounded producer that can never block JSON-RPC stdout."""
        self._discard_managed_compaction_continuation()
        # A query/review has its own authoritative user boundary. It must never
        # consume a delayed Goal objective which was waiting for an automatic
        # continuation.
        self._goal_prompt_candidate = None
        self._active_stream_turn_ids.clear()
        item_cap, byte_cap = self._notification_queue_limits(managed=True)
        self._turn_q = _SpontaneousNotificationQueue(item_cap, byte_cap)
        self._managed_overflow = False

    def _open_spontaneous_stream(
        self, turn_id: str, *, observe_origin: bool = False,
    ) -> None:
        """Create the bounded raw-notification bridge before announcing a turn."""
        if self._spontaneous_q is not None:
            self._close_spontaneous_stream(self._spontaneous_queue_turn_id)
        item_cap, byte_cap = self._notification_queue_limits(managed=False)
        self._spontaneous_q = _SpontaneousNotificationQueue(item_cap, byte_cap)
        if observe_origin:
            self._spontaneous_q.origin_ready = asyncio.Event()
        self._spontaneous_queue_turn_id = turn_id
        self._spontaneous_overflow = False

    def _observe_spontaneous_origin(self, message: dict) -> None:
        q = self._spontaneous_q
        if (
            q is None or q.origin_ready is None
            or _notification_thread_id(message) != self.thread_id
            or _notification_turn_id(message) != self._spontaneous_queue_turn_id
        ):
            return
        method = message.get("method")
        if method == "turn/completed":
            q.origin_ready.set()
            return
        if method not in {"item/started", "item/completed"}:
            return
        params = message.get("params")
        item = params.get("item") if isinstance(params, dict) else None
        if not isinstance(item, dict):
            return
        kind = item.get("type")
        if not q.origin_ready.is_set():
            # Only the opening item can establish a receipt turn. A later
            # tool output can have been appended to somebody else's turn.
            q.task_callback = (
                kind == "functionCallOutput" and parse_task_receipt(item) is not None
            )
            q.origin_ready.set()
        elif kind in ("userMessage", "enteredReviewMode", "contextCompaction"):
            q.task_callback = False

    def _is_task_callback_turn(self, turn_id: str) -> bool:
        return bool(
            self._spontaneous_queue_turn_id == turn_id
            and self._spontaneous_q is not None
            and self._spontaneous_q.task_callback
            and not self._review_active
            and (self.last_goal or {}).get("status") != "active"
        )

    async def wait_for_task_callback_turn(self, turn_id: str) -> bool:
        """Allow the native receipt item to follow turn/started on stdout."""
        q = self._spontaneous_q
        if self._spontaneous_queue_turn_id != turn_id or q is None or q.origin_ready is None:
            return False
        if not q.origin_ready.is_set():
            try:
                await asyncio.wait_for(
                    q.origin_ready.wait(), timeout=_TASK_CALLBACK_ORIGIN_TIMEOUT_SECONDS)
            except asyncio.TimeoutError:
                return False
        return self._spontaneous_q is q and self._is_task_callback_turn(turn_id)

    @staticmethod
    def _notification_wire_size(message: dict) -> int:
        try:
            return len(json.dumps(
                message, ensure_ascii=False, separators=(",", ":"),
            ).encode("utf-8", errors="surrogatepass"))
        except Exception:
            # Invalid/non-JSON values are already unusable as app-server frames.
            # Charging the full single-frame allowance fails closed without
            # copying arbitrary object representations into logs.
            return 16 * 1024 * 1024

    @staticmethod
    def _minimal_turn_completed(message: dict) -> dict:
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        raw_turn = params.get("turn") if isinstance(params.get("turn"), dict) else {}
        turn: dict[str, Any] = {}
        turn_id = raw_turn.get("id") or params.get("turnId")
        if isinstance(turn_id, str) and 0 < len(turn_id) <= 512:
            turn["id"] = turn_id
        status = raw_turn.get("status")
        if status in {"completed", "interrupted", "failed"}:
            turn["status"] = status
        duration = raw_turn.get("durationMs")
        if isinstance(duration, (int, float)) and not isinstance(duration, bool):
            try:
                turn["durationMs"] = max(0, int(duration))
            except (OverflowError, ValueError):
                pass
        out_params: dict[str, Any] = {"turn": turn}
        thread_id = params.get("threadId")
        if isinstance(thread_id, str) and 0 < len(thread_id) <= 512:
            out_params["threadId"] = thread_id
        if isinstance(turn_id, str) and 0 < len(turn_id) <= 512:
            out_params["turnId"] = turn_id
        return {"method": "turn/completed", "params": out_params}

    def _retain_terminal_notification(
        self,
        q: _SpontaneousNotificationQueue,
        message: dict,
        size: int,
    ) -> None:
        terminal_message = message
        terminal_size = size
        if terminal_size > q.max_end_bytes:
            terminal_message = self._minimal_turn_completed(message)
            terminal_size = self._notification_wire_size(terminal_message)
        if q.put_terminal_nowait(terminal_message, terminal_size):
            return
        # The bounded minimal form above is normally below 2 KiB. Keep one
        # schema-valid status-only terminal even if untrusted ids were extreme.
        params = (
            message.get("params")
            if isinstance(message.get("params"), dict)
            else {}
        )
        raw_turn = (
            params.get("turn")
            if isinstance(params.get("turn"), dict)
            else {}
        )
        status = raw_turn.get("status")
        tiny = {
            "method": "turn/completed",
            "params": {
                "turn": {
                    "status": (
                        status
                        if status in {"completed", "interrupted", "failed"}
                        else "failed"
                    ),
                },
            },
        }
        q.put_terminal_nowait(tiny, self._notification_wire_size(tiny))

    def _queue_spontaneous_notification(
        self, message: dict, raw_size: Optional[int] = None,
    ) -> bool:
        """Offer one current-turn frame without ever awaiting relay backpressure."""
        q = self._spontaneous_q
        turn_id = self._spontaneous_queue_turn_id
        if q is None or turn_id is None:
            return False
        if self.btw_completions is not None:
            self.btw_completions.observe(message)
        method = message.get("method")
        terminal = method == "turn/completed"
        size = (
            raw_size if isinstance(raw_size, int) and raw_size >= 0
            else self._notification_wire_size(message)
        )
        if terminal:
            self._retain_terminal_notification(q, message, size)
            return True
        if not q.accepts_after_gap(message):
            return True
        if q.put_nowait(message, size):
            return True

        if not self._spontaneous_overflow:
            log.warning(
                "codex spontaneous notification bridge overflow",
                turn_id=turn_id,
                queued=q.qsize(),
                queued_bytes=q.byte_size,
            )
        self._spontaneous_overflow = True
        q.begin_gap(CodexSpontaneousOverflow(turn_id))
        q.retry_after_gap_nowait(message, size)
        return True

    def _queue_managed_notification(
        self, message: dict, raw_size: Optional[int] = None,
    ) -> bool:
        """Offer a managed-turn frame without blocking the sole stdout reader.

        review/start can emit multiple item notifications before its RPC response.
        A regular bounded ``asyncio.Queue.put`` deadlocks once full because the
        response which starts the consumer is waiting behind those notifications.
        On overflow retain one gap signal, then admit only intact new item
        lifecycles; the authoritative terminal has its own reserved end slot.
        """
        q = self._turn_q
        if not isinstance(q, _SpontaneousNotificationQueue):
            return False
        if self.btw_completions is not None:
            self.btw_completions.observe(message)
        method = message.get("method")
        terminal = method == "turn/completed"
        size = (
            raw_size if isinstance(raw_size, int) and raw_size >= 0
            else self._notification_wire_size(message)
        )
        if terminal:
            self._retain_terminal_notification(q, message, size)
            return True
        if not q.accepts_after_gap(message):
            return True
        if q.put_nowait(message, size):
            return True

        turn_id = self.turn_id or _notification_turn_id(message)
        if not self._managed_overflow:
            log.warning(
                "codex managed notification bridge overflow",
                turn_id=turn_id,
                queued=q.qsize(),
                queued_bytes=q.byte_size,
            )
            self._managed_overflow = True
        q.begin_gap(CodexManagedOverflow(turn_id))
        q.retry_after_gap_nowait(message, size)
        return True

    def _close_spontaneous_stream(self, turn_id: Optional[str]) -> None:
        """Wake the bridge consumer after disconnect/EOF, without blocking stdout."""
        q = self._spontaneous_q
        current = self._spontaneous_queue_turn_id
        if q is None or current is None or (turn_id and turn_id != current):
            return
        if q.origin_ready is not None:
            q.task_callback = False
            q.origin_ready.set()
        if q.has_turn_completed():
            return
        closed = CodexSpontaneousClosed(current)
        if q.put_end_nowait(closed):
            return

    def _discard_spontaneous_stream(self, turn_id: str) -> None:
        """Drop a recovery bridge that was never exposed to a consumer."""
        if self._spontaneous_queue_turn_id != turn_id:
            return
        self._spontaneous_q = None
        self._spontaneous_queue_turn_id = None
        self._spontaneous_overflow = False

    def receive_spontaneous_response(self, turn_id: str):
        """Bind this turn's queue now, before a successor can replace it."""
        q = self._spontaneous_q
        if q is None or self._spontaneous_queue_turn_id != turn_id:
            q = None
        return self._receive_spontaneous_queue(q)

    async def _receive_spontaneous_queue(self, q):
        """Yield exactly one captured turn, even if its consumer starts late."""
        if q is None:
            return
        terminal_seen = False
        try:
            while True:
                item = await q.get()
                yield item
                if isinstance(item, CodexSpontaneousClosed):
                    break
                if isinstance(item, dict) and item.get("method") == "turn/completed":
                    terminal_seen = True
                    break
        finally:
            if self._spontaneous_q is q:
                self._spontaneous_q = None
                self._spontaneous_queue_turn_id = None
                self._spontaneous_overflow = False
            if terminal_seen:
                await self._restore_http_provider_state(
                    include_descendants=True,
                )
                self._schedule_http_provider_descendant_repair()

    async def interrupt(self) -> None:
        fence = self._managed_compaction_continuation
        if fence is not None:
            if (
                fence.awaiting_replacement
                and fence.candidate_started is not None
            ):
                # The withheld start is the newest exact native task. A user
                # interrupt is itself sufficient attribution evidence: expose
                # the logical continuation before targeting that native id.
                await self._confirm_managed_compaction_replacement(
                    fence.candidate_started)
                fence = self._managed_compaction_continuation
            elif fence.awaiting_replacement:
                # The compact terminal already proved there is no steerable task
                # yet. End the UI grace immediately instead of sending a stale
                # interrupt RPC to the completed native id.
                await self._release_managed_compaction_continuation()
                return
            # A user stop is authoritative. Keep only the native->logical id
            # mapping so its eventual terminal still closes the original row;
            # never suppress that terminal as another compact boundary.
            if fence is not None:
                fence.suppression_enabled = False
        if not (self.proc and self.thread_id and self.turn_id):
            raise RuntimeError("codex turn is not running")
        # Spontaneous turns have no managed continuation fence. Stop still owns
        # their real terminal, including a compaction item arriving after Stop.
        self._explicit_interrupt_turn = (self._generation, self.turn_id)
        target_thread_id = self.thread_id
        target_turn_id = self._review_execution_turn_id or self.turn_id
        try:
            await self._request(
                "turn/interrupt", {
                    "threadId": target_thread_id,
                    "turnId": target_turn_id,
                },
            )
            return
        except Exception as first_error:
            # A click can race review/start's outer response and the nested
            # turn/started notification.  app-server serializes both on stdout,
            # so a rejected outer interrupt is normally followed immediately by
            # the authoritative nested id.  Wait briefly and retry only when the
            # target actually changed; unrelated interrupt failures still surface.
            if self._review_active and self._review_execution_turn_id is None:
                ready = self._review_execution_ready
                try:
                    await asyncio.wait_for(ready.wait(), timeout=1.0)
                except asyncio.TimeoutError:
                    pass
            retry_turn_id = self._review_execution_turn_id
            if (self._review_active and retry_turn_id
                    and retry_turn_id != target_turn_id):
                try:
                    await self._request(
                        "turn/interrupt", {
                            "threadId": target_thread_id,
                            "turnId": retry_turn_id,
                        },
                    )
                except CodexAppServerError as retry_error:
                    if retry_error.no_active_turn:
                        raise CodexNoActiveTurnError(
                            target_thread_id, retry_turn_id) from retry_error
                    raise
                return
            if (isinstance(first_error, CodexAppServerError)
                    and first_error.no_active_turn):
                raise CodexNoActiveTurnError(
                    target_thread_id, target_turn_id) from first_error
            raise

    async def confirm_no_active_turn(
        self, thread_id: str, turn_id: str,
    ) -> Optional[CodexNoActiveTurnConfirmation]:
        """Prove one spontaneous turn inactive at a raw-stream boundary.

        ``turn/interrupt`` can report no active turn before a nearby terminal
        notification reaches the bridge consumer. ``thread/read`` is issued on
        the same app-server transport and its response gives the stdout reader a
        deterministic ordering point. A zero-byte fence inserted immediately
        after that response lets the machine drain every preceding live frame
        before deciding whether a synthetic terminal is still necessary.
        """
        if self.thread_id != thread_id:
            return None
        queue = (
            self._spontaneous_q
            if (
                self._spontaneous_queue_turn_id == turn_id
                and isinstance(
                    self._spontaneous_q, _SpontaneousNotificationQueue
                )
            )
            else None
        )
        terminal_already_observed = bool(
            self.turn_id is None
            and not self.turn_active
            and turn_id in self._owned_turn_ids
        )
        if not (
            self.turn_id == turn_id
            and self.turn_active
        ) and queue is None and not terminal_already_observed:
            return None

        result = await self._request(
            "thread/read",
            {"threadId": thread_id, "includeTurns": False},
        )
        raw_thread = result.get("thread") if isinstance(result, dict) else None
        if not isinstance(raw_thread, dict) or raw_thread.get("id") != thread_id:
            return None
        raw_status = raw_thread.get("status")
        status_type = (
            raw_status.get("type") if isinstance(raw_status, dict) else None
        )
        if status_type not in {"idle", "notLoaded", "systemError"}:
            return None

        current_queue = (
            self._spontaneous_q
            if (
                self._spontaneous_q is queue
                and self._spontaneous_queue_turn_id == turn_id
            )
            else None
        )
        authoritative_terminal = bool(
            (current_queue is not None
             and current_queue.has_turn_completed())
            or terminal_already_observed
            or (
                self.turn_id is None
                and not self.turn_active
                and self._spontaneous_turn_id != turn_id
            )
        )
        if authoritative_terminal:
            return CodexNoActiveTurnConfirmation(
                fence=None,
                queue=current_queue,
                authoritative_terminal=True,
            )

        # A different active turn may have begun while thread/read was in flight.
        # Never use the old interrupt miss to clear that newer lifecycle.
        if (
            self.thread_id != thread_id
            or self.turn_id != turn_id
            or not self.turn_active
        ):
            return None
        fence = (
            CodexNoActiveTurnFence()
            if current_queue is not None
            else None
        )
        if current_queue is not None and fence is not None:
            current_queue.put_control_nowait(fence)
        return CodexNoActiveTurnConfirmation(
            fence=fence,
            queue=current_queue,
            authoritative_terminal=False,
        )

    def reconcile_no_active_turn(
        self, thread_id: str, turn_id: str,
    ) -> bool:
        """Commit one previously confirmed inactive local turn."""
        if self.thread_id != thread_id:
            return False
        if self.turn_id not in {None, turn_id}:
            return False
        if self.turn_id is None and self.turn_active:
            return False
        self.turn_active = False
        self.turn_start_pending = False
        if self.turn_id == turn_id:
            self.turn_id = None
        if self._spontaneous_turn_id == turn_id:
            self._close_spontaneous_stream(turn_id)
            self._spontaneous_turn_id = None
        return True

    async def delete_thread(
        self, expected_thread_id: Optional[str] = None,
    ) -> tuple[str, ...]:
        """Delete the loaded thread through its authoritative app-server."""
        loaded_thread_id = self.thread_id
        thread_id = expected_thread_id or loaded_thread_id
        if not thread_id:
            raise RuntimeError("connect() or an explicit thread id is required")
        if loaded_thread_id is None and not (
            self._control_only_connection and self.using_daemon_proxy
        ):
            raise RuntimeError(
                "unloaded Codex deletion requires a live control connection"
            )
        if (
            loaded_thread_id is not None
            and expected_thread_id is not None
            and expected_thread_id != loaded_thread_id
        ):
            raise ValueError("loaded Codex thread does not match delete target")
        if self.turn_active or self.turn_start_pending:
            raise RuntimeError("Codex turn is active")
        if self._thread_delete_target is not None:
            raise RuntimeError("Codex thread deletion is already active")
        self._thread_delete_target = thread_id
        self._thread_deleted_ids = []
        self.thread_delete_notifications_overflowed = False
        self._thread_delete_done.clear()
        try:
            await self._request(
                "thread/delete",
                {"threadId": thread_id},
            )
            if self._reader is not None and not self._reader.done():
                loop = asyncio.get_running_loop()
                notification_deadline = (
                    loop.time() + _THREAD_DELETE_NOTIFY_TIMEOUT
                )
                try:
                    await asyncio.wait_for(
                        self._thread_delete_done.wait(),
                        timeout=_THREAD_DELETE_NOTIFY_TIMEOUT,
                    )
                except asyncio.TimeoutError:
                    log.warning(
                        "Codex thread deletion notification timed out",
                        thread_id=thread_id,
                    )
                else:
                    # The current app-server emits the root last, but the wire
                    # contract promises one notification per deleted thread,
                    # not that the root is the final notification. Keep the
                    # collector alive for the original bounded window so a
                    # root-first batch cannot strand local descendants.
                    remaining = notification_deadline - loop.time()
                    if remaining > 0:
                        await asyncio.sleep(remaining)
            deleted_ids = list(self._thread_deleted_ids)
        finally:
            self._thread_delete_target = None
            self._thread_deleted_ids = None
            self._thread_delete_done.clear()
        if thread_id not in deleted_ids:
            deleted_ids.append(thread_id)
        if self.thread_id == thread_id:
            self.thread_id = None
        self._shared_resume_binding_thread_id = None
        return tuple(deleted_ids)

    async def archive_thread(
        self, expected_thread_id: Optional[str] = None,
    ) -> tuple[str, ...]:
        """Archive a thread through the app-server which owns its writer."""
        loaded_thread_id = self.thread_id
        thread_id = expected_thread_id or loaded_thread_id
        if not thread_id:
            raise RuntimeError("connect() or an explicit thread id is required")
        if loaded_thread_id is None and not (
            self._control_only_connection and self.using_daemon_proxy
        ):
            raise RuntimeError(
                "unloaded Codex archive requires a live control connection"
            )
        if (
            loaded_thread_id is not None
            and expected_thread_id is not None
            and expected_thread_id != loaded_thread_id
        ):
            raise ValueError("loaded Codex thread does not match archive target")
        if not _STATUS_WIRE_ID.fullmatch(thread_id):
            raise ValueError("invalid Codex thread id")
        if self.turn_active or self.turn_start_pending:
            raise RuntimeError("Codex turn is active")
        if self._thread_archive_target is not None:
            raise RuntimeError("Codex thread archive is already active")
        self._thread_archive_target = thread_id
        self._thread_archived_ids = []
        self.thread_archive_notifications_overflowed = False
        self._thread_archive_done.clear()
        try:
            try:
                await self._request(
                    "thread/archive",
                    {"threadId": thread_id},
                )
            except CodexAppServerError:
                # A JSON-RPC error is a terminal boundary. The caller may read
                # the exact tree and safely compensate any partial mutation.
                raise
            except Exception as exc:
                # From the request write onward, timeout/EOF cannot prove that
                # the shared app-server stopped mutating the archive tree.
                raise CodexArchiveOutcomeUnknown(
                    "Codex archive outcome is unknown"
                ) from exc
            if self._reader is not None and not self._reader.done():
                loop = asyncio.get_running_loop()
                notification_deadline = (
                    loop.time() + _THREAD_ARCHIVE_NOTIFY_TIMEOUT
                )
                try:
                    await asyncio.wait_for(
                        self._thread_archive_done.wait(),
                        timeout=_THREAD_ARCHIVE_NOTIFY_TIMEOUT,
                    )
                except asyncio.TimeoutError:
                    log.warning(
                        "Codex thread archive notification timed out",
                        thread_id=thread_id,
                    )
                else:
                    # The wire contract does not order root and descendant
                    # notifications. Keep the bounded collector open for the
                    # same window even after the target has been observed.
                    remaining = notification_deadline - loop.time()
                    if remaining > 0:
                        await asyncio.sleep(remaining)
            archived_ids = list(self._thread_archived_ids)
        finally:
            self._thread_archive_target = None
            self._thread_archived_ids = None
            self._thread_archive_done.clear()
        if thread_id not in archived_ids:
            archived_ids.append(thread_id)
        if self.thread_id == thread_id:
            self.thread_id = None
        self._shared_resume_binding_thread_id = None
        return tuple(archived_ids)

    async def unarchive_thread(self, thread_id: str) -> dict[str, Any]:
        """Restore one archived thread without resuming its model context."""
        loaded_thread_id = self.thread_id
        if not isinstance(thread_id, str) or not _STATUS_WIRE_ID.fullmatch(
            thread_id
        ):
            raise ValueError("invalid Codex thread id")
        if loaded_thread_id is None and not (
            self._control_only_connection and self.using_daemon_proxy
        ):
            raise RuntimeError(
                "unloaded Codex unarchive requires a live control connection"
            )
        if loaded_thread_id is not None and loaded_thread_id != thread_id:
            raise ValueError("loaded Codex thread does not match unarchive target")
        response = await self._request(
            "thread/unarchive",
            {"threadId": thread_id},
        )
        thread = response.get("thread") if isinstance(response, dict) else None
        if not isinstance(thread, dict) or thread.get("id") != thread_id:
            raise RuntimeError("Codex thread/unarchive returned another thread")
        return thread

    async def set_thread_name(self, thread_id: str, name: str) -> None:
        """Rename one thread through its authoritative app-server."""
        loaded_thread_id = self.thread_id
        if not isinstance(thread_id, str) or not _STATUS_WIRE_ID.fullmatch(
            thread_id
        ):
            raise ValueError("invalid Codex thread id")
        if loaded_thread_id is None and not (
            self._control_only_connection and self.using_daemon_proxy
        ):
            raise RuntimeError(
                "unloaded Codex rename requires a live control connection"
            )
        if loaded_thread_id is not None and loaded_thread_id != thread_id:
            raise ValueError("loaded Codex thread does not match rename target")
        await self._request(
            "thread/name/set",
            {"threadId": thread_id, "name": name},
        )

    async def read_thread_parent(self, thread_id: str) -> Optional[str]:
        """Return one thread's authoritative native fork parent."""
        if (
            not isinstance(thread_id, str)
            or not _STATUS_WIRE_ID.fullmatch(thread_id)
        ):
            raise ValueError("invalid Codex thread id")
        response = await self._request(
            "thread/read",
            {"threadId": thread_id, "includeTurns": False},
        )
        thread = (
            response.get("thread")
            if isinstance(response, dict) else None
        )
        if not isinstance(thread, dict) or thread.get("id") != thread_id:
            raise RuntimeError("Codex thread/read returned another thread")
        parent = thread.get("forkedFromId")
        if parent is None:
            return None
        if (
            not isinstance(parent, str)
            or not _STATUS_WIRE_ID.fullmatch(parent)
        ):
            raise RuntimeError("Codex thread/read returned an invalid parent")
        return parent

    async def read_shared_thread_activity(
        self, thread_id: str,
    ) -> tuple[str, dict[str, Any] | None]:
        """Read activity on the shared daemon without resuming the thread."""
        if not self.using_daemon_proxy or self.thread_id not in (None, thread_id):
            raise RuntimeError("Codex thread activity requires its shared daemon")
        generation = self._generation
        response = await self._request("thread/read", {
            "threadId": thread_id, "includeTurns": False,
        })
        thread = response.get("thread") if isinstance(response, dict) else None
        status = thread.get("status") if isinstance(thread, dict) else None
        state = status.get("type") if isinstance(status, dict) else None
        if (not isinstance(thread, dict) or thread.get("id") != thread_id
                or not isinstance(state, str) or state not in _THREAD_STATUSES):
            raise RuntimeError("Codex thread/read returned invalid activity")
        latest = None
        if state in {"idle", "notLoaded"}:
            page = await self._request("thread/turns/list", {
                "threadId": thread_id, "cursor": None, "limit": 1,
                "sortDirection": "desc", "itemsView": "summary",
            })
            turns = page.get("data") if isinstance(page, dict) else None
            if not isinstance(turns, list) or len(turns) > 1:
                raise RuntimeError("Codex returned an invalid latest-turn page")
            if turns:
                latest = turns[0]
                if (not isinstance(latest, dict) or not isinstance(latest.get("id"), str)
                        or latest.get("status") not in (
                            "completed", "interrupted", "failed", "inProgress")):
                    raise RuntimeError("Codex returned invalid latest-turn activity")
        if generation != self._generation or not self.using_daemon_proxy:
            raise RuntimeError("Codex daemon connection changed during activity read")
        return state, latest

    async def unsubscribe_idle_thread(self, thread_id: str) -> bool:
        """Drop only this client's subscription. Keep the proxy for status reads."""
        if (self.thread_id != thread_id or not self.shared_daemon_affinity
                or not self.daemon_process_generation_current or self.idle_observation_blocker):
            return False
        generation = self._generation
        self._invalidate_direct_input()
        result = await self._request("thread/unsubscribe", {"threadId": thread_id})
        return (self._generation == generation and self.thread_id == thread_id
                and self.daemon_process_generation_current and isinstance(result, dict)
                and result.get("status") == "unsubscribed")

    async def resume_idle_thread(
        self, thread_id: str, cwd: str, *, verify: Callable[[], Awaitable[bool]],
    ) -> bool:
        """Own the replacement proxy until its native bind and resident both check out."""
        if (not self.shared_daemon_affinity or not self._daemon_proxy_established
                or self.thread_id != thread_id or self.idle_operation_blocker):
            return False
        previous, generation = self.proc, self._generation
        accepted = False
        try:
            try:
                await self.force_reconnect(thread_id, cwd, reason="resume idle Codex subscription")
            finally:
                # A cancellation can arrive after spawning but before returning.
                proxy, opened = self.proc, self._generation
            # _initial_idle requires an exact id and status in the bind response.
            # A later status notification alone cannot prove this subscription.
            accepted = bool(
                proxy is not None and opened != generation and self._initial_idle
                and self.thread_id == thread_id and not self.idle_observation_blocker
                and self.daemon_process_generation_current and await verify()
                and self.proc is proxy and self._generation == opened and self.thread_id == thread_id
                and self.daemon_process_generation_current and not self.idle_observation_blocker
            )
            return accepted
        finally:
            # Never disconnect a pre-existing proxy or a successor that won
            # while the Wrapper was checking the resident and its ownership.
            if (not accepted and proxy is not None and proxy is not previous
                    and self.proc is proxy and self._generation == opened):
                try:
                    await self.disconnect()
                except Exception as exc:
                    log.warning("idle Codex proxy cleanup failed", error_type=type(exc).__name__)

    async def list_thread_delete_candidates(
        self,
    ) -> tuple[tuple[str, bool], ...]:
        """List every bounded native thread before a recursive delete."""
        candidates: dict[str, bool] = {}
        for archived in (False, True):
            cursor: Optional[str] = None
            seen_cursors: set[str] = set()
            for _page in range(_THREAD_DELETE_LIST_MAX_PAGES):
                params: dict[str, Any] = {
                    "archived": archived,
                    "limit": _THREAD_DELETE_LIST_PAGE_SIZE,
                    "sortKey": "updated_at",
                    "sortDirection": "desc",
                }
                if cursor is not None:
                    params["cursor"] = cursor
                response = await self._request("thread/list", params)
                rows = (
                    response.get("data")
                    if isinstance(response, dict)
                    else None
                )
                if not isinstance(rows, list):
                    raise RuntimeError(
                        "Codex thread/list returned an invalid response"
                    )
                if len(rows) > _THREAD_DELETE_LIST_PAGE_SIZE:
                    raise RuntimeError(
                        "Codex thread/list exceeded its requested page size"
                    )
                for thread in rows:
                    thread_id = (
                        thread.get("id")
                        if isinstance(thread, dict)
                        else None
                    )
                    if (
                        not isinstance(thread_id, str)
                        or not _STATUS_WIRE_ID.fullmatch(thread_id)
                    ):
                        raise RuntimeError(
                            "Codex thread/list returned an invalid thread"
                        )
                    status = thread.get("status")
                    status_type = (
                        status.get("type")
                        if isinstance(status, dict)
                        else status
                    )
                    candidates[thread_id] = bool(
                        candidates.get(thread_id)
                        or status_type == "active"
                    )
                    if len(candidates) > _THREAD_DELETE_LIST_MAX_IDS:
                        raise RuntimeError(
                            "Codex deletion catalog exceeds the safety limit"
                        )
                next_cursor = response.get("nextCursor")
                if next_cursor in (None, ""):
                    break
                if (
                    not isinstance(next_cursor, str)
                    or next_cursor in seen_cursors
                ):
                    raise RuntimeError(
                        "Codex thread/list returned an invalid cursor"
                    )
                seen_cursors.add(next_cursor)
                cursor = next_cursor
            else:
                raise RuntimeError(
                    "Codex deletion catalog exceeds the page limit"
                )
        return tuple(candidates.items())

    async def list_loaded_thread_ids(self) -> tuple[str, ...]:
        """List the bounded set of threads cached by this app-server owner."""
        loaded: list[str] = []
        seen_ids: set[str] = set()
        cursor: Optional[str] = None
        seen_cursors: set[str] = set()
        for _page in range(_THREAD_DELETE_LIST_MAX_PAGES):
            params: dict[str, Any] = {
                "limit": _THREAD_DELETE_LIST_PAGE_SIZE,
            }
            if cursor is not None:
                params["cursor"] = cursor
            response = await self._request("thread/loaded/list", params)
            rows = (
                response.get("data")
                if isinstance(response, dict)
                else None
            )
            if not isinstance(rows, list):
                raise RuntimeError(
                    "Codex thread/loaded/list returned an invalid response"
                )
            if len(rows) > _THREAD_DELETE_LIST_PAGE_SIZE:
                raise RuntimeError(
                    "Codex thread/loaded/list exceeded its requested page size"
                )
            for thread_id in rows:
                if (
                    not isinstance(thread_id, str)
                    or not _STATUS_WIRE_ID.fullmatch(thread_id)
                ):
                    raise RuntimeError(
                        "Codex thread/loaded/list returned an invalid thread"
                    )
                if thread_id in seen_ids:
                    continue
                seen_ids.add(thread_id)
                loaded.append(thread_id)
                if len(loaded) > _THREAD_DELETE_LIST_MAX_IDS:
                    raise RuntimeError(
                        "Codex loaded-thread catalog exceeds the safety limit"
                    )
            next_cursor = response.get("nextCursor")
            if next_cursor in (None, ""):
                return tuple(loaded)
            if (
                not isinstance(next_cursor, str)
                or next_cursor in seen_cursors
            ):
                raise RuntimeError(
                    "Codex thread/loaded/list returned an invalid cursor"
                )
            seen_cursors.add(next_cursor)
            cursor = next_cursor
        raise RuntimeError("Codex loaded-thread catalog exceeds the page limit")

    async def disconnect(self) -> None:
        self._http_provider_repair_stop.set()
        proc = self.proc
        process_group = self._process_group
        daemon_proxy = self._using_daemon_proxy
        disconnect_version = self.app_server_version
        disconnect_generation = self._generation
        spontaneous_turn_id = self._spontaneous_turn_id
        self._close_spontaneous_stream(spontaneous_turn_id)
        self._spontaneous_turn_id = None
        self._compaction_continuation_turn_id = None
        self._goal_prompt_candidate = None
        self._goal_replacement_fence = None
        self._discard_managed_compaction_continuation()
        self._clear_review_tracking()
        tasks = [t for t in (self._reader, self._stderr_task)
                 if t is not None and t is not asyncio.current_task()]
        server_tasks = [
            task for task in self._server_request_tasks
            if task is not asyncio.current_task()
        ]
        self._server_request_tasks.clear()
        self._server_request_tasks_by_id.clear()
        self._pending_server_request_ids.clear()
        for boundary in self._pending_response_boundaries.values():
            boundary.release()
        self._pending_response_boundaries.clear()
        self._clear_steer_user_identities()
        self.proc = None
        self._process_group = None
        self._reader = None
        self._stderr_task = None
        self._generation += 1  # invalidate callbacks from the old process
        self._dead = True
        for t in tasks + server_tasks:
            t.cancel()
        if tasks or server_tasks:
            await asyncio.gather(*tasks, *server_tasks, return_exceptions=True)
        if proc is not None:
            def stop(sig: signal.Signals, *, force: bool = False) -> None:
                try:
                    if process_group is not None:
                        os.killpg(process_group, sig)
                    elif proc.returncode is None:
                        (proc.kill() if force else proc.terminate())
                except ProcessLookupError:
                    pass
                except Exception as exc:
                    log.warning("codex process stop failed",
                                signal=sig.name, error=str(exc))

            if proc.returncode is None:
                stop(signal.SIGTERM)
                try:
                    await asyncio.wait_for(proc.wait(), timeout=3.0)
                except asyncio.TimeoutError:
                    stop(getattr(signal, "SIGKILL", signal.SIGTERM), force=True)
                    await proc.wait()
            # For stdio this also cleans tool descendants.  For daemon mode the
            # process group contains only this connection's proxy; the shared
            # app-server was started independently by the official manager.
            if process_group is not None:
                stop(signal.SIGKILL, force=True)
        self._using_daemon_proxy = False
        self._daemon_process_identity = None
        self._control_only_connection = False
        self._shared_resume_binding_thread_id = None
        self._proxy_read_buffer.clear()
        self._proxy_close_sent = False
        if self._turn_q is not None:
            self._force_turn_sentinel(self._turn_q)
            self._turn_q = None
        self._managed_overflow = False
        for fut in list(self._pending.values()):
            if not fut.done():
                fut.set_exception(CodexAppServerDisconnected(
                    disconnect_version,
                    disconnect_generation,
                ))
        self._pending.clear()
        self.turn_id = None
        self.turn_start_pending = False
        self.turn_active = False
        self._active_stream_turn_ids.clear()
        if spontaneous_turn_id is not None:
            await self._publish_turn_lifecycle(
                "completed", spontaneous_turn_id)
        await self._restore_http_provider_state(include_descendants=True)
        self._http_provider_root_id = None
        repair_tasks = [
            task for task in self._http_provider_repair_tasks
            if task is not asyncio.current_task()
        ]
        if repair_tasks:
            await asyncio.gather(*repair_tasks, return_exceptions=True)
        self._http_provider_repair_tasks.clear()
        if daemon_proxy:
            log.debug("codex daemon proxy disconnected")

    async def force_reconnect(self, resume_id: Optional[str], cwd: Optional[str] = None,
                              reason: str = "reconnect") -> None:
        log.warning("codex force-reconnect", reason=reason)
        target = resume_id or self.thread_id
        if target == self._ephemeral_thread_id and self.ephemeral_thread_destroyed:
            raise CodexEphemeralThreadGone(target)
        previous_thread_id = self.thread_id
        previous_model = self.model
        previous_cwd = self._cwd
        previous_effort = (
            self.effort
            if target is not None and target == previous_thread_id
            else None
        )
        await self.disconnect()
        await self.connect(
            resume_id=target,
            cwd=cwd or self._cwd,
            preserve_controls=True,
        )
        _restore_nullable_explicit_effort(
            self,
            previous_effort,
            thread_id=previous_thread_id,
            model=previous_model,
            cwd=previous_cwd,
        )

    # --- live controls (persisted for this thread by app-server 0.144.1) ---
    @property
    def cwd(self) -> Optional[str]:
        """The effective cwd last confirmed by app-server."""
        return self._cwd

    @property
    def approval(self) -> str:
        return self._approval

    @approval.setter
    def approval(self, value: str) -> None:
        # Existing machine/tests assign this projection directly. Keep the raw
        # policy in lockstep for named policies; granular snapshots set _approval
        # directly so turn/start can preserve their full official object.
        self._approval = value
        self.approval_policy: Any = value

    async def _update_thread_settings(
        self, *, wait_for_notification: bool = False,
        _expected_scope: Optional[tuple[object, ...]] = None, **settings: Any,
    ) -> bool:
        # All live controls share one notification event. A second request must
        # not clear/consume the first request's authoritative snapshot.
        async with self._thread_settings_lock:
            if _expected_scope is not None and _expected_scope != (
                    self.thread_id, self._cwd, self._generation):
                raise RuntimeError("Codex permission scope changed before update")
            return await self._update_thread_settings_serialized(
                wait_for_notification=wait_for_notification, **settings)

    async def _update_thread_settings_serialized(
        self, *, wait_for_notification: bool = False, **settings: Any,
    ) -> bool:
        if not self.thread_id:
            raise RuntimeError("connect() first")
        if wait_for_notification:
            self._thread_settings_updated.clear()
        await self._request(
            "thread/settings/update",
            {"threadId": self.thread_id, **settings},
        )
        # The response is intentionally empty in 0.144.1. Its full authoritative
        # snapshot arrives on thread/settings/updated and may include a model-driven
        # effort adjustment. Wait only on a real connected reader; isolated unit
        # fakes and older servers fall back to the requested value without hanging.
        if wait_for_notification and self._reader is not None:
            try:
                await asyncio.wait_for(
                    self._thread_settings_updated.wait(),
                    timeout=_THREAD_SETTINGS_NOTIFY_TIMEOUT,
                )
                await self._restore_http_provider_state()
                return True
            except asyncio.TimeoutError:
                log.warning("codex thread settings notification timed out")
        return False

    def _collaboration_setting(self, mode: str) -> dict[str, Any]:
        model = self.model or (
            codex_model() if self.codex_home is None
            else codex_model(codex_home=self.codex_home)
        )
        if not model:
            raise RuntimeError("Codex collaboration mode requires an active model")
        settings: dict[str, Any] = {
            "model": model,
            "developer_instructions": (
                WORK_DEVELOPER_INSTRUCTIONS if self.work_mode else None),
        }
        if self.effort:
            settings["reasoning_effort"] = self.effort
        return {"mode": mode, "settings": settings}

    def _apply_thread_settings(self, settings: dict[str, Any]) -> None:
        """Adopt a resume response or thread/settings/updated snapshot.

        Resume responses use ``reasoningEffort`` while notification snapshots
        use ``effort``. Both expose the remaining settings with the same names.
        Granular approval objects are preserved in ``approval_policy`` while the
        current UI receives their lossless-compatible ``on-request`` projection.
        """
        self._thread_settings_revision += 1
        thread = settings.get("thread")
        provider = settings.get("modelProvider")
        if not provider and isinstance(thread, dict):
            provider = thread.get("modelProvider")
        if (isinstance(provider, str) and provider.strip() and len(provider) <= 256
                and not any(ord(char) < 32 for char in provider)):
            provider = provider.strip()
            # The fork's transport alias is private to its app-server. Native
            # settings notifications echo it after model/effort changes, but
            # model/list runs in a separate process with the account's provider.
            if self._http_provider_root_id is not None and provider == HTTP_COMPAT_PROVIDER_ID:
                provider = CANONICAL_OPENAI_PROVIDER_ID
            self.model_provider = provider
        cwd = settings.get("cwd")
        if (isinstance(cwd, str) and os.path.isabs(cwd)
                and 0 < len(cwd) <= 4096):
            self._cwd = os.path.realpath(cwd)

        model = settings.get("model")
        if isinstance(model, str) and model:
            self.model = model[:256]

        effort_key = "effort" if "effort" in settings else "reasoningEffort"
        if effort_key in settings:
            effort = settings.get(effort_key)
            if effort is None:
                self.effort = None
                self.applied_effort = None
                self.display_effort = None
                self.display_effort_model = None
                self.display_effort_cwd = None
                self.display_effort_generation = None
                self._display_effort_retry_at = None
            elif isinstance(effort, str) and effort:
                self.effort = effort[:64]
                self.applied_effort = self.effort
                self.display_effort = self.effort
                self.display_effort_model = self.model
                self.display_effort_cwd = (
                    os.path.realpath(self._cwd)
                    if isinstance(self._cwd, str) and self._cwd else None
                )
                self.display_effort_generation = self._generation
                self._display_effort_retry_at = None

        approval = settings.get("approvalPolicy")
        if isinstance(approval, str) and approval in {
            "untrusted",
            "on-request",
            "never",
        }:
            self.approval = approval
        else:
            granular = _copy_granular_approval(approval)
            if granular is not None:
                self.approval_policy = granular
                # Remote's current wire has only named modes. Project granular to
                # the interactive behavior without destroying the raw policy.
                self._approval = "on-request"

        if "serviceTier" in settings:
            tier = settings.get("serviceTier")
            if tier is None:
                self.service_tier = None
            elif isinstance(tier, str) and tier:
                self.service_tier = tier[:64]

        collaboration = settings.get("collaborationMode")
        if isinstance(collaboration, dict):
            mode = collaboration.get("mode")
            if mode in {"default", "plan"}:
                self.collaboration_mode = mode

        active_key = (
            "activePermissionProfile"
            if "activePermissionProfile" in settings
            else "active_permission_profile"
        )
        active_profile = settings.get(active_key)
        if isinstance(active_profile, dict):
            profile_id = active_profile.get("id")
            if isinstance(profile_id, str) and 0 < len(profile_id) <= 256:
                self.permission_profile = profile_id
        elif active_key in settings:
            self.permission_profile = None

    def _remember_configured_default_effort(
        self,
        response: object,
        *,
        cwd: Optional[str] = None,
        generation: Optional[int] = None,
    ) -> Optional[str]:
        if not isinstance(response, dict):
            raise RuntimeError("codex config/read returned an invalid response")
        config = response.get("config")
        if not isinstance(config, dict):
            raise RuntimeError("codex config/read returned an invalid response")
        raw = config.get("model_reasoning_effort")
        if raw is not None and (
            not isinstance(raw, str) or not raw or len(raw) > 64
        ):
            raise RuntimeError(
                "codex config/read returned an invalid reasoning effort")
        resolved_cwd = os.path.realpath(cwd or self._cwd)
        resolved_generation = (
            self._generation if generation is None else generation)
        # config/read is asynchronous. A cwd migration or reconnect may finish
        # while the old request is in flight; never label that old response as
        # belonging to the new scope. The caller separately revalidates before
        # using the returned value as a display projection.
        if (os.path.realpath(self._cwd) == resolved_cwd
                and self._generation == resolved_generation):
            self._configured_default_effort = raw
            self._configured_default_effort_cwd = resolved_cwd
            self._configured_default_effort_generation = resolved_generation
            self._configured_default_effort_read_at = time.monotonic()
            self._configured_default_effort_known = True
        return raw

    async def configured_default_effort(self) -> Optional[str]:
        """Read the effective config fallback for a null thread override."""
        cwd = os.path.realpath(self._cwd)
        generation = self._generation
        if (
            self._configured_default_effort_known
            and self._configured_default_effort_cwd == cwd
            and self._configured_default_effort_generation == generation
            and self._configured_default_effort_read_at is not None
            and time.monotonic() - self._configured_default_effort_read_at
                < _CONFIGURED_DEFAULT_EFFORT_CACHE_SECONDS
        ):
            return self._configured_default_effort
        response = await self._request("config/read", {
            "cwd": cwd,
            "includeLayers": False,
        })
        return self._remember_configured_default_effort(
            response, cwd=cwd, generation=generation)

    async def set_model(self, model: str) -> None:
        if not isinstance(model, str) or not model:
            raise ValueError("Codex model must be non-empty")
        configured_window = max(self.context_settings.window or 0,
                                self.context_settings.applied_window or 0)
        if configured_window:
            bounds = await asyncio.to_thread(model_context_bounds, model, self.codex_home)
            if bounds is None or configured_window > bounds.max_window:
                raise ValueError("当前会话的上下文配置超过目标模型上限；请先恢复默认上下文设置")
        # Validate and mutate in the same lane as speed changes. A stale model
        # check must never apply a paid tier to a different model.
        async with self._thread_settings_lock:
            settings: dict[str, Any] = {"model": model}
            if normalize_service_tier(self.service_tier) != "default":
                catalog = await codex_catalog(
                    codex_home=self.codex_home, model_provider=self.model_provider)
                try:
                    tier = resolve_service_tier(model, self.service_tier, catalog)
                except ValueError:
                    # Never carry a model-specific paid tier onto an unsupported
                    # model or silently upgrade it to a different paid speed.
                    tier = None
                settings["serviceTier"] = tier
            authoritative = await self._update_thread_settings_serialized(
                wait_for_notification=True, **settings)
            if not authoritative:
                self.model = model
                if "serviceTier" in settings:
                    self.service_tier = settings["serviceTier"]
        log.info("codex thread model set", requested=model, applied=self.model)

    async def set_cwd(
        self, cwd: str, *, reason: str = "thread cwd update",
    ) -> str:
        """Retarget subsequent turns and require an authoritative snapshot."""
        if not isinstance(cwd, str) or not cwd:
            raise ValueError("Codex cwd must be non-empty")
        target = os.path.realpath(os.path.expanduser(cwd))
        if not os.path.isabs(target) or not await asyncio.to_thread(
            os.path.isdir, target
        ):
            raise ValueError("Codex cwd must be an existing absolute directory")
        authoritative = await self._update_thread_settings(
            cwd=target,
            wait_for_notification=True,
        )
        effective = self._cwd
        if (
            not authoritative
            or not isinstance(effective, str)
            or os.path.realpath(effective) != target
        ):
            raise RuntimeError(
                "Codex app-server did not confirm the requested cwd"
            )
        if self._artifact_scope is not None and self.thread_id is not None:
            await asyncio.to_thread(bind_codex_scope, self._artifact_scope, self.thread_id, effective)
        log.info(
            "codex thread cwd set",
            requested=target,
            applied=effective,
            reason=reason,
        )
        return effective

    async def set_effort(self, effort: Optional[str]) -> bool:
        if effort is not None and (not isinstance(effort, str) or not effort):
            raise ValueError("Codex effort must be non-empty")
        authoritative = await self._update_thread_settings(
            effort=effort, wait_for_notification=True)
        if not authoritative:
            self._apply_thread_settings({"effort": effort})
        log.info("codex thread effort set", requested=effort,
                 applied=self.effort)
        return authoritative

    async def set_service_tier(self, tier: Optional[str]) -> None:
        async with self._thread_settings_lock:
            scope = (self.model, self.model_provider, self.thread_id, self._generation)
            catalog = (await codex_catalog(
                codex_home=self.codex_home, model_provider=self.model_provider)
                       if normalize_service_tier(tier) != "default" else [])
            if scope != (self.model, self.model_provider, self.thread_id, self._generation):
                raise ValueError("模型或会话已变化，请重新选择速度。")
            normalized = resolve_service_tier(self.model, tier, catalog)
            authoritative = await self._update_thread_settings_serialized(
                serviceTier=normalized, wait_for_notification=True)
            if not authoritative:
                self.service_tier = normalized
        log.info("codex thread service tier set", requested=normalized,
                 applied=self.service_tier)

    async def set_permission_mode(self, mode: str) -> None:
        # Codex "mode" = approval policy (untrusted | on-request | never).
        if mode not in ("untrusted", "on-request", "never"):
            raise ValueError(f"unsupported codex approval policy: {mode}")
        authoritative = await self._update_thread_settings(
            approvalPolicy=mode, wait_for_notification=True)
        if not authoritative:
            self.approval = mode
        log.info("codex thread approval set", requested=mode,
                 applied=self.approval)

    async def list_permission_profiles(self) -> list[dict[str, Any]]:
        """Return the bounded, cwd-aware profile catalog from app-server."""
        return normalize_permission_profiles(await self._request(
            "permissionProfile/list",
            {"cwd": self._cwd, "limit": 128},
        ))

    async def set_permission_profile(self, profile: str) -> None:
        if (not isinstance(profile, str) or not profile
                or len(profile) > 256):
            raise ValueError("Codex permission profile must be non-empty")
        scope = (self.thread_id, self._cwd, self._generation)
        catalog = await self.list_permission_profiles()
        if scope != (self.thread_id, self._cwd, self._generation):
            raise RuntimeError("Codex permission scope changed during catalog read")
        selected = next(
            (item for item in catalog if item["id"] == profile), None)
        if selected is None or not selected["allowed"]:
            raise ValueError(
                "Codex permission profile is unavailable for this cwd")
        had_reader = self._reader is not None
        authoritative = await self._update_thread_settings(
            permissions=profile, wait_for_notification=True,
            _expected_scope=scope)
        if scope != (self.thread_id, self._cwd, self._generation):
            raise RuntimeError("Codex permission scope changed during update")
        if not authoritative:
            if had_reader:
                raise RuntimeError("Codex did not confirm the permission profile")
            self.permission_profile = profile
        log.info(
            "codex permission profile set",
            requested=profile,
            applied=self.permission_profile,
        )

    async def set_web_search(self, mode: str) -> None:
        """Apply search mode by resuming the same thread with its config."""
        if mode not in {"cached", "live"}:
            raise ValueError(f"unsupported Codex web search mode: {mode}")
        if not self.thread_id:
            raise RuntimeError("connect() first")
        if self.turn_active or self.turn_start_pending:
            raise RuntimeError("Codex turn is active")
        if (self.web_search_override == mode and self.web_search == mode):
            return
        thread_id = self.thread_id
        previous_approval = self._approval
        previous_approval_policy = self.approval_policy
        granular_approval = _copy_granular_approval(
            previous_approval_policy)
        if granular_approval is not None:
            previous_approval_policy = granular_approval
        previous_profile = self.permission_profile
        previous_override = self.web_search_override
        previous_mode = self.web_search
        self.web_search_override = mode
        self.web_search = mode
        try:
            await self.force_reconnect(
                thread_id,
                self._cwd,
                reason="web search changed",
            )
        except BaseException:
            # The failed replacement process may have reported its config
            # defaults before failing later in resume. Roll back the complete
            # execution boundary, not just search, before reconnecting.
            self._approval = previous_approval
            self.approval_policy = previous_approval_policy
            self.permission_profile = previous_profile
            self.web_search_override = previous_override
            self.web_search = previous_mode
            if self.proc is None:
                try:
                    await self.connect(
                        resume_id=thread_id,
                        cwd=self._cwd,
                        preserve_controls=True,
                    )
                except Exception:
                    log.exception(
                        "codex web search rollback reconnect failed",
                        thread_id=thread_id,
                    )
            raise
        log.info("codex web search set", mode=mode, thread_id=thread_id)

    async def set_collaboration_mode(self, mode: str) -> None:
        if mode not in ("default", "plan"):
            raise ValueError(f"unsupported codex collaboration mode: {mode}")
        authoritative = await self._update_thread_settings(
            collaborationMode=self._collaboration_setting(mode),
            wait_for_notification=True,
        )
        if not authoritative:
            self.collaboration_mode = mode
        log.info("codex thread collaboration mode set", requested=mode,
                 applied=self.collaboration_mode)

    async def get_goal(self) -> Optional[dict]:
        assert self.thread_id, "connect() first"
        result = await self._request("thread/goal/get", {"threadId": self.thread_id})
        goal = (result or {}).get("goal")
        if goal is None:
            self.last_goal = None
            self._goal_objective_baseline = None
            self._goal_status_baseline = None
            self._goal_baseline_loaded = True
            self._goal_replacement_fence = None
            return None
        candidate = _sanitize_thread_goal(goal, self.thread_id)
        previous_objective = self._goal_objective_baseline
        previous_goal_turn_id = self.last_goal_turn_id
        self.last_goal = candidate
        self._goal_objective_baseline = self.last_goal.get("objective")
        self._goal_status_baseline = self.last_goal.get("status")
        self._goal_baseline_loaded = True
        # Unlike a streamed snapshot, thread/goal/get reads the app-server's
        # current persisted Goal. It is the escape hatch for an external client
        # intentionally restoring the objective fenced below.
        self._observe_goal_objective(
            self.last_goal.get("objective"),
            previous_objective=previous_objective,
            previous_turn_ids=(
                {previous_goal_turn_id}
                if previous_goal_turn_id is not None else set()
            ),
            authoritative=True,
        )
        if self._goal_objective_baseline != previous_objective:
            # A persisted snapshot has no turn attribution. Do not let the last
            # extension turn from the replaced objective become the new
            # objective's owner.
            self.last_goal_turn_id = None
        return self.last_goal

    def _current_goal_replacement_fence(
        self,
    ) -> Optional[_GoalReplacementFence]:
        fence = self._goal_replacement_fence
        if fence is None:
            return None
        if fence.generation != self._generation:
            self._goal_replacement_fence = None
            return None
        return fence

    def _observe_goal_objective(
        self,
        objective: Any,
        *,
        previous_objective: Any = None,
        turn_id: Optional[str] = None,
        previous_turn_ids: Optional[set[str]] = None,
        authoritative: bool = False,
    ) -> None:
        """Advance one authoritative response/notification fence."""
        fence = self._current_goal_replacement_fence()
        if not isinstance(objective, str):
            return
        if fence is None and (authoritative or turn_id is not None):
            observed_turn_ids = {turn_id} if turn_id is not None else set()
            if objective == previous_objective:
                observed_turn_ids.update(previous_turn_ids or set())
            self._rotate_goal_replacement_fence(
                objective,
                previous_objective=previous_objective,
                current_turn_ids=observed_turn_ids,
                previous_turn_ids=previous_turn_ids,
                authoritative=True,
            )
            return
        if fence is not None and objective == fence.objective:
            if (
                isinstance(previous_objective, str)
                and previous_objective
                and previous_objective != objective
            ):
                known_previous_turn_ids = {
                    item for item in (previous_turn_ids or set())
                    if isinstance(item, str) and item
                }
                if known_previous_turn_ids:
                    fence.retired_turn_ids.setdefault(
                        previous_objective, set()
                    ).update(known_previous_turn_ids)
            fence.authoritative = True
            if isinstance(turn_id, str) and turn_id:
                fence.current_turn_ids.add(turn_id)
            return
        if not authoritative:
            return
        self._rotate_goal_replacement_fence(
            objective,
            previous_objective=previous_objective,
            current_turn_ids={turn_id} if turn_id else set(),
            previous_turn_ids=previous_turn_ids,
            authoritative=True,
        )

    def _rotate_goal_replacement_fence(
        self,
        objective: str,
        *,
        previous_objective: Any,
        current_turn_ids: Optional[set[str]] = None,
        previous_turn_ids: Optional[set[str]] = None,
        authoritative: bool,
    ) -> None:
        current = self._current_goal_replacement_fence()
        retired_turn_ids = {
            retired_objective: set(turn_ids)
            for retired_objective, turn_ids in (
                current.retired_turn_ids.items() if current is not None else ()
            )
        }
        if (
            current is not None
            and current.authoritative
            and current.objective != objective
        ):
            if current.current_turn_ids:
                retired_turn_ids.setdefault(
                    current.objective, set()
                ).update(current.current_turn_ids)
        if (
            isinstance(previous_objective, str)
            and previous_objective
            and previous_objective != objective
        ):
            known_previous_turn_ids = {
                item for item in (previous_turn_ids or set())
                if isinstance(item, str) and item
            }
            if known_previous_turn_ids:
                retired_turn_ids.setdefault(
                    previous_objective, set()
                ).update(known_previous_turn_ids)
        replacement = _GoalReplacementFence(
            objective,
            {
                item for item in (current_turn_ids or set())
                if isinstance(item, str) and item
            },
            retired_turn_ids,
            self._generation,
        )
        replacement.authoritative = authoritative
        self._goal_replacement_fence = replacement

    def _is_superseded_goal_update(
        self,
        candidate: dict[str, Any],
        turn_id: Optional[str],
    ) -> bool:
        """Reject only old turns fenced by a Goal replacement.

        The public Goal contract has no generation id. A permanent
        different-objective filter would therefore drop legitimate replacements
        made by another shared-daemon client. Retain objectives retired by
        authoritative set responses, persisted reads, or accepted replacement
        notifications. Quarantine observed old turn ids until their individual
        drain boundary, clear, or reconnect. Without an old turn id, public
        objective text cannot distinguish a delayed update from a legitimate
        same-objective restore, so turn-owned updates remain authoritative.
        Explicit set notifications use turnId=null and remain authoritative
        even when another client restores that exact objective.
        """
        fence = self._current_goal_replacement_fence()
        if (
            fence is None
            or not fence.authoritative
            or not isinstance(turn_id, str)
            or not turn_id
        ):
            return False
        incoming_objective = candidate.get("objective")
        if not isinstance(incoming_objective, str):
            return False
        retired_turn_ids = fence.retired_turn_ids.get(
            incoming_objective, set()
        )
        if (
            incoming_objective == fence.objective
            and turn_id in fence.current_turn_ids
        ):
            return False
        # A restored objective can have the same public text but a new automatic
        # turn. The app-server does not expose its internal Goal generation id,
        # so reject only turn ids observed on a retired generation.
        superseded = turn_id in retired_turn_ids
        if superseded and candidate.get("status") == "complete":
            # Listener FIFO makes this the retired turn's drain boundary. Drop
            # only that turn because multiple generations may reuse one public
            # objective string.
            if turn_id in retired_turn_ids:
                retired_turn_ids.discard(turn_id)
                if not retired_turn_ids:
                    fence.retired_turn_ids.pop(incoming_objective, None)
        return superseded

    def take_goal_prompt(self, turn_id: str) -> Optional[str]:
        """Consume the one visible objective owned by ``turn_id``."""
        return self._goal_prompt_pending.pop(turn_id, None)

    def _seed_goal_prompt_candidate(self, objective: str) -> None:
        self._goal_prompt_candidate = _GoalPromptCandidate(
            objective=objective,
            generation=self._generation,
            revision=self.goal_revision,
            deadline=time.monotonic() + _GOAL_PROMPT_CANDIDATE_TTL_SECONDS,
        )

    def _refresh_goal_prompt_candidate(self, objective: Any) -> None:
        candidate = self._goal_prompt_candidate
        if candidate is None:
            return
        if (
            candidate.generation != self._generation
            or candidate.deadline < time.monotonic()
            or candidate.objective != objective
        ):
            self._goal_prompt_candidate = None
            return
        candidate.revision = self.goal_revision

    def _claim_goal_prompt_candidate(self) -> Optional[str]:
        candidate = self._goal_prompt_candidate
        self._goal_prompt_candidate = None
        if candidate is None:
            return None
        if (
            candidate.generation != self._generation
            or candidate.revision != self.goal_revision
            or candidate.deadline < time.monotonic()
        ):
            return None
        return candidate.objective

    async def set_goal(self, *, objective: Optional[str] = None,
                       status: Optional[str] = None,
                       token_budget: Optional[int] = None) -> dict:
        assert self.thread_id, "connect() first"
        await self._release_managed_compaction_continuation()
        if (
            (objective is not None or status == "active")
            and not self._goal_baseline_loaded
        ):
            try:
                await self.get_goal()
            except Exception as exc:
                # The explicit mutation can still succeed. Keep the command's
                # objective as correlation evidence instead of turning a
                # read-only baseline failure into a false set failure.
                log.warning(
                    "codex goal baseline unavailable before mutation",
                    error_type=type(exc).__name__,
                )
        params = {"threadId": self.thread_id}
        if objective is not None:
            params["objective"] = objective
        if status is not None:
            params["status"] = status
        if token_budget is not None:
            params["tokenBudget"] = token_budget
        candidate_objective: Optional[str] = None
        if (
            isinstance(objective, str)
            and objective
            and objective != self._goal_objective_baseline
            and status in (None, "active")
        ):
            candidate_objective = objective
        elif (
            status == "active"
            and self._goal_status_baseline == "paused"
            and isinstance(objective or self._goal_objective_baseline, str)
            and bool(objective or self._goal_objective_baseline)
        ):
            candidate_objective = objective or self._goal_objective_baseline
        if candidate_objective is not None:
            # thread/goal/set may synchronously emit turn/started before its RPC
            # response. Record the replacement and seed the prompt candidate
            # before sending so both early notification orders stay correlated.
            previous_objective = self._goal_objective_baseline
            previous_turn_ids = {
                turn_id for turn_id in (
                    self.last_goal_turn_id,
                    self.turn_id if self.turn_active else None,
                )
                if isinstance(turn_id, str) and turn_id
            }
            current_fence = self._current_goal_replacement_fence()
            if (
                current_fence is None
                or current_fence.objective != candidate_objective
            ):
                self._rotate_goal_replacement_fence(
                    candidate_objective,
                    previous_objective=previous_objective,
                    previous_turn_ids=previous_turn_ids,
                    authoritative=False,
                )
            self._seed_goal_prompt_candidate(candidate_objective)
        try:
            result = await self._request("thread/goal/set", params)
        except BaseException:
            self._goal_prompt_candidate = None
            raise
        goal = (result or {}).get("goal")
        if not isinstance(goal, dict):
            self._goal_prompt_candidate = None
            raise RuntimeError("codex app-server did not return a goal")
        response_previous_objective = self._goal_objective_baseline
        response_previous_turn_id = self.last_goal_turn_id
        self.last_goal = _sanitize_thread_goal(goal, self.thread_id)
        self._goal_objective_baseline = self.last_goal.get("objective")
        self._goal_status_baseline = self.last_goal.get("status")
        self._goal_baseline_loaded = True
        self._observe_goal_objective(
            self.last_goal.get("objective"),
            previous_objective=response_previous_objective,
            previous_turn_ids=(
                {response_previous_turn_id}
                if response_previous_turn_id is not None else set()
            ),
            authoritative=True,
        )
        if self._goal_objective_baseline != response_previous_objective:
            # The RPC response itself is not tied to an automatic turn. An
            # earlier matching notification already changed the baseline and
            # therefore keeps its turn id; response-first ordering clears the
            # previous objective's attribution until a notification arrives.
            self.last_goal_turn_id = None
        if (
            self.last_goal.get("status") != "active"
        ):
            self._goal_prompt_candidate = None
        elif self._goal_prompt_candidate is not None:
            self._refresh_goal_prompt_candidate(
                self.last_goal.get("objective"))
        return self.last_goal

    async def clear_goal(self) -> bool:
        assert self.thread_id, "connect() first"
        await self._release_managed_compaction_continuation()
        result = await self._request("thread/goal/clear", {"threadId": self.thread_id})
        cleared = bool((result or {}).get("cleared"))
        if cleared:
            self.last_goal = None
            self._goal_objective_baseline = None
            self._goal_status_baseline = None
            self._goal_baseline_loaded = True
            self._goal_prompt_pending.clear()
            self._goal_prompt_candidate = None
            self._goal_replacement_fence = None
        return cleared

    async def start_review(self, target: dict[str, Any]) -> dict[str, str]:
        """Start an official inline review on this resident app-server.

        The resident process is required: review/start creates a real turn and
        its reasoning/tool notifications must flow through the same stdout
        reader as ordinary turns instead of disappearing in a one-shot RPC.
        """
        assert self.thread_id, "connect() first"
        await self._release_managed_compaction_continuation()
        if self.turn_active:
            raise RuntimeError("codex thread is busy")
        self._open_managed_stream()
        queue = self._turn_q
        assert queue is not None
        # review/start creates a normal inline turn. Claim it before awaiting the
        # RPC exactly like turn/start: app-server can emit enteredReviewMode and
        # even turn/completed before the response coroutine is scheduled again.
        # Without this queue those frames are classified as orphan/spontaneous,
        # and the UI can never observe the review's terminal event.
        self.turn_id = None
        self.turn_active = True
        self.turn_start_pending = True
        self._begin_review_tracking()
        try:
            result = await self._request("review/start", {
                "threadId": self.thread_id,
                "target": target,
                "delivery": "inline",
            })
            review_thread_id = (result or {}).get("reviewThreadId")
            turn = (result or {}).get("turn")
            turn_id = turn.get("id") if isinstance(turn, dict) else None
            if not isinstance(review_thread_id, str) or not review_thread_id:
                raise RuntimeError(
                    "codex app-server did not return a review thread")
            if not isinstance(turn_id, str) or not turn_id:
                raise RuntimeError(
                    "codex app-server did not return a review turn")
            self.remember_owned_turn_id(turn_id)
            if self._review_active:
                if (self._review_outer_turn_id is not None
                        and self._review_outer_turn_id != turn_id):
                    raise RuntimeError(
                        "codex app-server returned mismatched review turns")
                self._review_outer_turn_id = turn_id
                # A revision which reports turn/started for the outer lifecycle
                # before answering review/start can provisionally look like the
                # nested executor. The RPC response is authoritative; reopen the
                # nested-id attribution window for the actual reviewer turn.
                if self._review_execution_turn_id == turn_id:
                    self._review_execution_turn_id = None
                    self._review_execution_ready = asyncio.Event()
            # A fast review may already have queued its terminal event. Do not
            # resurrect it as interruptible after turn/completed cleared the flag.
            if self.turn_active:
                self.turn_id = turn_id
            else:
                # turn/completed can precede the RPC response, when the outer id
                # is not known yet and _dispatch therefore cannot clear Review
                # tracking. The completed state is authoritative here.
                self._clear_review_tracking()
            return {"thread_id": review_thread_id, "turn_id": turn_id}
        except BaseException:
            self.turn_active = False
            self.turn_id = None
            self._clear_review_tracking()
            if self._turn_q is queue:
                self._turn_q = None
            raise
        finally:
            self.turn_start_pending = False

    async def compact_thread(self) -> None:
        assert self.thread_id, "connect() first"
        await self._release_managed_compaction_continuation()
        if self.turn_active:
            raise RuntimeError("codex thread is busy")
        accepted = asyncio.get_running_loop().create_future()
        self._manual_compact_request = accepted
        self._manual_compact_candidate = None
        self._manual_compact_generation = self._generation
        try:
            await self._request("thread/compact/start", {"threadId": self.thread_id})
        except BaseException:
            accepted.set_result(False)
            if self._manual_compact_request is accepted:
                self._manual_compact_request = None
            raise
        else:
            accepted.set_result(True)

    async def manual_compact_for_turn(self, turn_id: str) -> bool:
        """Called by the consumer only after native compaction output proves it.

        The stdout reader must never await the RPC response it itself delivers.
        Keep early notifications queued until the control request is accepted.
        """
        request = self._manual_compact_request
        if (request is None or self._manual_compact_candidate != turn_id
                or self._manual_compact_generation != self._generation):
            return False
        accepted = await asyncio.shield(request)
        if (self._manual_compact_request is not request
                or self._manual_compact_generation != self._generation):
            return False
        self._manual_compact_request = None
        return accepted

    async def rollback_thread(self, num_turns: int) -> dict[str, Any]:
        assert self.thread_id, "connect() first"
        await self._release_managed_compaction_continuation()
        if self.turn_active:
            raise RuntimeError("codex thread is busy")
        if not isinstance(num_turns, int) or isinstance(num_turns, bool) \
                or not 1 <= num_turns <= 1000:
            raise ValueError("num_turns must be between 1 and 1000")
        thread_id = self.thread_id
        version = _semantic_version(self.app_server_version)
        if (0,) <= version < _THREAD_REVERT_MIN_VERSION:
            # Older App Servers already support count-based rollback. Choose the
            # RPC before mutating history and never replay a rejected revert.
            result = await self._request("thread/rollback", {
                "threadId": thread_id, "numTurns": num_turns,
            })
        else:
            target = await self._find_revert_boundary(thread_id, num_turns)
            result = await self._request("thread/revert", {
                "threadId": thread_id, "beforeTurnId": target,
            })
        thread = (result or {}).get("thread")
        if not isinstance(thread, dict):
            raise RuntimeError("codex app-server did not return the rolled back thread")
        return thread

    async def _find_revert_boundary(self, thread_id: str, num_turns: int) -> str:
        cursor = None
        remaining = num_turns
        while True:
            page = await self._request("thread/turns/list", {
                "threadId": thread_id,
                "cursor": cursor,
                "limit": min(remaining, 50),
                "sortDirection": "desc",
                "itemsView": "notLoaded",
            })
            turns = page.get("data") if isinstance(page, dict) else None
            if not isinstance(turns, list) or not turns:
                raise RuntimeError("Codex rollback target is no longer available")
            if (self.thread_id != thread_id or self.turn_active
                    or any(not isinstance(turn, dict) or turn.get("status") == "inProgress"
                           for turn in turns)):
                raise RuntimeError("Codex thread changed before rollback")
            if len(turns) >= remaining:
                target = turns[remaining - 1].get("id")
                if not isinstance(target, str) or not target:
                    raise RuntimeError("Codex rollback target has no native turn ID")
                return target
            remaining -= len(turns)
            next_cursor = page.get("nextCursor")
            if not isinstance(next_cursor, str) or not next_cursor or next_cursor == cursor:
                raise RuntimeError("Codex rollback target is no longer available")
            cursor = next_cursor

    async def _publish_goal(self, goal: Optional[dict[str, Any]]) -> None:
        """Forward one sanitized goal notification without killing the reader."""
        callback = self.goal_callback
        if callback is None:
            return
        try:
            await callback(goal)
        except Exception as exc:
            # The app-server stdout reader owns every outstanding RPC response.
            # A UI transport failure must not terminate it, and raw exception text
            # may contain relay/provider details.
            log.warning(
                "codex goal callback failed",
                error_type=type(exc).__name__,
            )

    async def _publish_turn_lifecycle(self, phase: str, turn_id: str) -> None:
        """Forward a spontaneous app-server turn without killing stdout reader."""
        callback = self.turn_lifecycle_callback
        if callback is None:
            return
        try:
            await callback(phase, turn_id)
        except Exception as exc:
            log.warning(
                "codex spontaneous turn callback failed",
                phase=phase,
                error_type=type(exc).__name__,
            )

    def _publish_thread_started_hint(self, thread_id: str) -> None:
        """Schedule-only catalog hint; never await relay work on stdout reader."""
        callback = self.thread_started_callback
        if callback is None:
            return
        try:
            callback(thread_id)
        except Exception as exc:
            log.warning(
                "codex thread catalog callback failed",
                error_type=type(exc).__name__,
            )

    async def get_context_usage(self) -> dict:
        configured_capacity = (
            self.context_settings.applied_model is not None
            and self.context_settings.applied_model == self.model)
        # Real shape (verified, gpt-5.5): tokenUsage = {last:{totalTokens,…},
        # total:{totalTokens,…}, modelContextWindow}. `last.totalTokens` is the most
        # recent model response's usage, not the native compaction estimator.
        # Read the native estimate separately, matched to this sample. Never
        # substitute the cumulative session sum in `total` for context depth.
        if (self.thread_id and self.last_token_usage is None
                and not self._rollout_context_recovery_attempted):
            recovery_thread_id = self.thread_id
            recovery_generation = self._generation
            self._rollout_context_recovery_attempted = True
            recovered = await asyncio.to_thread(
                recover_codex_context_usage,
                recovery_thread_id,
                codex_home=self.codex_home,
            )
            # The stdout reader may have installed a live notification while
            # the bounded file read was in flight. A reconnect/resume can also
            # replace the handle's thread; never install that old file sample
            # into a new app-server generation or native session.
            if (self.last_token_usage is None
                    and self.thread_id == recovery_thread_id
                    and self._generation == recovery_generation
                    and isinstance(recovered, dict)):
                self.last_token_usage = recovered
                window = recovered.get("modelContextWindow")
                if (isinstance(window, int) and not isinstance(window, bool)
                        and self.context_window is None
                        and not configured_capacity):
                    self.context_window = window
            elif (self.last_token_usage is None
                    and self.thread_id == recovery_thread_id
                    and self._generation == recovery_generation):
                # Missing/replaced/truncated rollouts are transient while Codex
                # is flushing or rotating the file. Let a later explicit
                # context read retry; a successful recovery or live
                # tokenUsage notification still permanently ends cold reads
                # for this process generation.
                self._rollout_context_recovery_attempted = False
        u = self.last_token_usage if isinstance(self.last_token_usage, dict) else {}
        last = u.get("last") if isinstance(u.get("last"), dict) else {}
        used = _nonnegative_int(last.get("totalTokens"))
        # server value (captured in _dispatch) wins; else the config-declared window.
        win = _nonnegative_int(self.context_window)
        if not win and not configured_capacity:
            win = _nonnegative_int(u.get("modelContextWindow"))
        win = win or (0 if configured_capacity else (
            codex_context_window() if self.codex_home is None
            else codex_context_window(codex_home=self.codex_home)
        ))
        source = "recent_turn"
        threshold = None
        if self.thread_id and used is not None and win:
            identity = (self._generation, self.thread_id, self.model, self.context_window)
            estimate = await asyncio.to_thread(
                read_codex_context_estimate, self.thread_id,
                codex_home=self.codex_home, last=last, window=win,
                turn_id=self._context_usage_turn_id,
            )
            if (identity != (self._generation, self.thread_id, self.model, self.context_window)
                    or self.last_token_usage is not u):
                # A newer sample, compaction or reconnect won the read. Do not
                # publish either old counter into that new context generation.
                return {"used_tokens": None, "context_window": self.context_window or 0,
                        "raw": {}, "source": "recent_turn"}
            if estimate is not None:
                used, threshold = estimate.used_tokens, estimate.threshold_tokens
                source = "native_estimate"
                await self.context_settings.observe_native_usage(
                    self, capacity=win, threshold=threshold,
                    observed_at=estimate.observed_at, usage=u)
                if (identity != (self._generation, self.thread_id, self.model, self.context_window)
                        or self.last_token_usage is not u):
                    return {"used_tokens": None, "context_window": self.context_window or 0,
                            "raw": {}, "source": "recent_turn"}
        return {"used_tokens": used, "context_window": win, "raw": u,
                "source": source, "auto_compact_threshold_tokens": threshold}

    async def reconcile_turn_start(
        self,
        client_message_id: str,
        *,
        native_turn_id: Optional[str] = None,
        native_message_id: Optional[str] = None,
    ) -> CodexTurnStartReconciliation:
        """Resolve a lost ``turn/start`` response without replaying its input.

        The replacement shared connection supplies two independent facts: the
        thread's current liveness and a bounded newest-turn page.  Only exact
        native user identity can attribute a turn to the interrupted request;
        a merely active thread remains unowned and must stay write-blocked.
        """
        if (
            not isinstance(client_message_id, str)
            or not _STATUS_WIRE_ID.fullmatch(client_message_id)
            or not isinstance(self.thread_id, str)
        ):
            raise ValueError("invalid Codex turn/start reconciliation identity")
        for value in (native_turn_id, native_message_id):
            if value is not None and (
                not isinstance(value, str)
                or not _STATUS_WIRE_ID.fullmatch(value)
            ):
                raise ValueError(
                    "invalid Codex turn/start reconciliation identity"
                )

        response = await self._request("thread/read", {
            "threadId": self.thread_id,
            "includeTurns": False,
        })
        thread = response.get("thread") if isinstance(response, dict) else None
        raw_status = thread.get("status") if isinstance(thread, dict) else None
        if (
            not isinstance(thread, dict)
            or thread.get("id") not in {None, self.thread_id}
            or not isinstance(raw_status, dict)
            or raw_status.get("type") not in _THREAD_STATUSES
        ):
            raise RuntimeError(
                "codex thread/read returned an invalid reconciliation state"
            )
        read_reports_active = raw_status.get("type") == "active"

        page = await self._request("thread/turns/list", {
            "threadId": self.thread_id,
            "cursor": None,
            "limit": _TURN_START_RECONCILE_PAGE_SIZE,
            "sortDirection": "desc",
            "itemsView": "summary",
        })
        turns = page.get("data") if isinstance(page, dict) else None
        if not isinstance(turns, list):
            raise RuntimeError(
                "codex latest-turn read returned an invalid reconciliation page"
            )

        active_turn_id: Optional[str] = None
        latest_turn_id: Optional[str] = None
        if turns:
            latest = turns[0]
            latest_id = latest.get("id") if isinstance(latest, dict) else None
            if (
                isinstance(latest_id, str)
                and _STATUS_WIRE_ID.fullmatch(latest_id)
            ):
                latest_turn_id = latest_id
                # thread/turns/list is issued after thread/read. A turn may
                # start between those requests, so its newer inProgress row is
                # authoritative active evidence even when the older read said
                # idle. The opposite disagreement stays conservatively active
                # until a later ordered probe agrees it is idle.
                if latest.get("status") == "inProgress":
                    active_turn_id = latest_id
        thread_active = bool(read_reports_active or active_turn_id is not None)

        matches: set[str] = set()
        match_indexes: dict[str, int] = {}
        for index, turn in enumerate(
            turns[:_TURN_START_RECONCILE_PAGE_SIZE]
        ):
            if not isinstance(turn, dict):
                continue
            turn_id = turn.get("id")
            if (
                not isinstance(turn_id, str)
                or not _STATUS_WIRE_ID.fullmatch(turn_id)
            ):
                continue
            # An exact notification proof can expose the same task id as the
            # control turn even when this app-server's summary omits items.
            if (
                native_message_id is not None
                and native_turn_id is not None
                and turn_id == native_turn_id
            ):
                matches.add(turn_id)
                match_indexes.setdefault(turn_id, index)
            items = turn.get("items")
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict) or item.get("type") != "userMessage":
                    continue
                item_id = item.get("id")
                item_client_id = item.get("clientId")
                client_match = item_client_id == client_message_id
                native_match = (
                    native_message_id is not None
                    and item_id == native_message_id
                )
                if not (client_match or native_match):
                    continue
                if (
                    client_match
                    and native_message_id is not None
                    and item_id != native_message_id
                ) or (
                    native_match
                    and isinstance(item_client_id, str)
                    and item_client_id != client_message_id
                ):
                    raise RuntimeError(
                        "conflicting Codex turn/start reconciliation identity"
                    )
                matches.add(turn_id)
                match_indexes.setdefault(turn_id, index)

        if len(matches) > 1:
            raise RuntimeError(
                "ambiguous Codex turn/start reconciliation identity"
            )
        matched_turn_id = next(iter(matches), None)
        matched_index = (
            match_indexes.get(matched_turn_id)
            if matched_turn_id is not None else None
        )
        next_cursor = page.get("nextCursor") if isinstance(page, dict) else None
        if next_cursor not in (None, "") and not isinstance(next_cursor, str):
            raise RuntimeError(
                "codex latest-turn read returned an invalid cursor"
            )
        return CodexTurnStartReconciliation(
            thread_active=thread_active,
            active_turn_id=active_turn_id,
            matched_turn_id=matched_turn_id,
            matched_turn_active=bool(
                matched_turn_id is not None
                and matched_turn_id == active_turn_id
            ),
            latest_turn_id=latest_turn_id,
            matched_turn_is_latest=matched_index == 0,
            newer_turns_present=bool(
                matched_index is not None and matched_index > 0
            ),
            page_truncated=bool(next_cursor),
        )

    async def probe_owned_turn(
        self, turn_id: str,
    ) -> Optional[CodexOwnedTurnProbe]:
        """Read an active control turn without claiming or changing lifecycle."""
        if (
            not isinstance(turn_id, str)
            or not _STATUS_WIRE_ID.fullmatch(turn_id)
            or not isinstance(self.thread_id, str)
        ):
            return None
        response = await self._request("thread/read", {
            "threadId": self.thread_id,
            "includeTurns": False,
        })
        thread = response.get("thread") if isinstance(response, dict) else None
        raw_status = thread.get("status") if isinstance(thread, dict) else None
        if (
            not isinstance(raw_status, dict)
            or raw_status.get("type") != "active"
        ):
            return None
        page = await self._request("thread/turns/list", {
            "threadId": self.thread_id,
            "cursor": None,
            "limit": 1,
            "sortDirection": "desc",
            "itemsView": "summary",
        })
        turns = page.get("data") if isinstance(page, dict) else None
        if not isinstance(turns, list) or len(turns) != 1:
            return None
        latest = turns[0]
        if (
            not isinstance(latest, dict)
            or latest.get("id") != turn_id
            or latest.get("status") != "inProgress"
        ):
            return None
        items = latest.get("items")
        native_user_message_ids: list[str] = []
        if isinstance(items, list):
            for item in reversed(
                items[-_PENDING_STEER_USER_IDENTITIES_MAX:]
            ):
                if not isinstance(item, dict) or item.get("type") != "userMessage":
                    continue
                native_message_id = item.get("id")
                if (
                    isinstance(native_message_id, str)
                    and _STATUS_WIRE_ID.fullmatch(native_message_id)
                    and native_message_id not in native_user_message_ids
                ):
                    native_user_message_ids.append(native_message_id)
                    if len(native_user_message_ids) >= 64:
                        break
        return CodexOwnedTurnProbe(
            turn_id=turn_id,
            native_user_message_ids=tuple(native_user_message_ids),
        )

    async def recover_owned_turn(
        self,
        turn_id: str,
        *,
        stream_turn_ids: tuple[str, ...] = (),
    ) -> bool:
        """Reattach one durably attributed turn after a wrapper restart.

        Arm the bounded stream before the status reads so a terminal notification
        racing either RPC is captured rather than leaving a false running state.
        Machine has matched this id against a private lease or an explicitly
        rooted Goal continuation, plus an exact source-bound rollout witness;
        the bounded latest-turn page
        revalidates that the official control turn is still active.
        """
        if not isinstance(turn_id, str) or not turn_id:
            raise ValueError("invalid Codex turn id")
        if not isinstance(stream_turn_ids, tuple):
            raise ValueError("invalid Codex stream turn ids")
        stream_ids: set[str] = set()
        for value in stream_turn_ids:
            if (
                not isinstance(value, str)
                or not _STATUS_WIRE_ID.fullmatch(value)
            ):
                raise ValueError("invalid Codex stream turn ids")
            if value != turn_id:
                stream_ids.add(value)
        if len(stream_ids) > _ACTIVE_STREAM_TURN_IDS_MAX:
            raise ValueError("invalid Codex stream turn ids")
        if self.turn_active or self._spontaneous_turn_id is not None:
            recovered = (
                self.turn_id == turn_id
                and self._spontaneous_turn_id == turn_id
            )
            if recovered:
                for stream_turn_id in stream_ids:
                    self.bind_owned_turn_stream(turn_id, stream_turn_id)
            return recovered

        self.turn_id = turn_id
        self.turn_active = True
        self._active_stream_turn_ids.clear()
        self.remember_owned_turn_id(turn_id)
        for stream_turn_id in stream_ids:
            if not self.bind_owned_turn_stream(turn_id, stream_turn_id):
                self.turn_id = None
                self.turn_active = False
                self._active_stream_turn_ids.clear()
                return False
        self._spontaneous_turn_id = turn_id
        self._open_spontaneous_stream(turn_id)
        try:
            response = await self._request("thread/read", {
                "threadId": self.thread_id,
                "includeTurns": False,
            })
            thread = (
                response.get("thread")
                if isinstance(response, dict) else None
            )
            raw_status = (
                thread.get("status")
                if isinstance(thread, dict) else None
            )
            if (
                not isinstance(raw_status, dict)
                or raw_status.get("type") not in _THREAD_STATUSES
            ):
                raise RuntimeError(
                    "codex thread/read returned an invalid thread status")
            self.last_thread_status = _copy_thread_status(raw_status)
            active = raw_status.get("type") == "active"
            latest_turn = None
            if (
                active
                and self.turn_id == turn_id
                and self._spontaneous_turn_id == turn_id
            ):
                page = await self._request("thread/turns/list", {
                    "threadId": self.thread_id,
                    "cursor": None,
                    "limit": 1,
                    "sortDirection": "desc",
                    "itemsView": "notLoaded",
                })
                turns = page.get("data") if isinstance(page, dict) else None
                if not isinstance(turns, list) or len(turns) != 1:
                    raise RuntimeError(
                        "codex latest-turn read returned an invalid page")
                latest_turn = turns[0]
        except BaseException:
            if self._spontaneous_turn_id == turn_id:
                self._spontaneous_turn_id = None
            self._discard_spontaneous_stream(turn_id)
            if self.turn_id == turn_id:
                self.turn_id = None
            self.turn_active = False
            self._active_stream_turn_ids.clear()
            raise

        # turn/completed may have been dispatched while the read response was
        # waking this coroutine.  Its cleared id overrides a stale active result.
        if (
            active
            and isinstance(latest_turn, dict)
            and latest_turn.get("id") == turn_id
            and latest_turn.get("status") == "inProgress"
            and self.turn_id == turn_id
            and self._spontaneous_turn_id == turn_id
        ):
            await self._publish_turn_lifecycle("started", turn_id)
            return True

        if self._spontaneous_turn_id == turn_id:
            self._spontaneous_turn_id = None
        self._discard_spontaneous_stream(turn_id)
        if self.turn_id == turn_id:
            self.turn_id = None
        self.turn_active = False
        self._active_stream_turn_ids.clear()
        return False

    async def get_status(self) -> dict:
        """Return a sanitized status composed from official app-server RPCs.

        Thread, config and account are read concurrently first. ChatGPT-only
        account statistics are then skipped for explicit API key/Bedrock auth;
        unknown or failed account reads still attempt them for forward
        compatibility. A missing or unsupported account endpoint must not
        suppress thread/config/context state. Raw responses never leave this
        method: every returned field is copied through a small allow-list and
        raw errors become generic labels.
        """
        assert self.thread_id, "connect() first"
        config_params: dict[str, Any] = {"includeLayers": False}
        if self._cwd:
            config_params["cwd"] = self._cwd
        specs = (
            ("thread", "thread/read", {
                "threadId": self.thread_id, "includeTurns": False}),
            ("config", "config/read", config_params),
            ("account", "account/read", {"refreshToken": False}),
        )
        results = await asyncio.gather(*(
            self._request(method, params) if params is not None
            else self._request(method)
            for _component, method, params in specs
        ), return_exceptions=True)

        responses: dict[str, dict] = {}
        errors: list[str] = []
        for (component, _method, _params), result in zip(specs, results):
            if isinstance(result, BaseException):
                errors.append(f"{component}: {_status_error_message(result)}")
            elif isinstance(result, dict):
                responses[component] = result
            else:
                errors.append(f"{component}: app-server returned an invalid response")

        account_response = responses.get("account")
        raw_account_for_auth = (
            account_response.get("account")
            if isinstance(account_response, dict) else None
        )
        account_auth_type = (
            raw_account_for_auth.get("type")
            if isinstance(raw_account_for_auth, dict) else None
        )
        skip_chatgpt_stats = account_auth_type in {"apiKey", "amazonBedrock"}
        if not skip_chatgpt_stats:
            stats_specs = (
                ("rate_limits", "account/rateLimits/read", None),
                ("usage", "account/usage/read", None),
            )
            stats_results = await asyncio.gather(*(
                self._request(method, params) if params is not None
                else self._request(method)
                for _component, method, params in stats_specs
            ), return_exceptions=True)
            for (component, _method, _params), result in zip(
                    stats_specs, stats_results):
                if isinstance(result, BaseException):
                    errors.append(f"{component}: {_status_error_message(result)}")
                elif isinstance(result, dict):
                    responses[component] = result
                else:
                    errors.append(
                        f"{component}: app-server returned an invalid response")

        thread_response = responses.get("thread") or {}
        raw_thread = thread_response.get("thread")
        if not isinstance(raw_thread, dict):
            raw_thread = {}
            _append_status_error(errors, "thread", "app-server returned an invalid response")
        raw_status = raw_thread.get("status")
        if isinstance(raw_status, dict):
            self.last_thread_status = _copy_thread_status(raw_status)
        thread = _sanitize_thread(
            raw_thread,
            fallback_id=self.thread_id,
            fallback_cwd=self._cwd,
            fallback_status=self.last_thread_status,
        )

        config_response = responses.get("config") or {}
        raw_config = config_response.get("config")
        if not isinstance(raw_config, dict):
            raw_config = {}
            _append_status_error(errors, "config", "app-server returned an invalid response")

        context_usage = await self.get_context_usage()
        used_tokens = _nonnegative_int(context_usage.get("used_tokens"))
        max_tokens = _nonnegative_int(context_usage.get("context_window"))
        context = {
            "used_tokens": used_tokens,
            "max_tokens": max_tokens,
            "percentage": (
                used_tokens / max_tokens * 100.0
                if used_tokens is not None and max_tokens else None
            ),
        }

        runtime = {
            "app_server_version": _bounded_string(self.app_server_version, 128),
            "model": _bounded_string(self.model or raw_config.get("model"), 256),
            "model_provider": _bounded_string(
                raw_thread.get("modelProvider") or raw_config.get("model_provider"), 256),
            "reasoning_effort": _bounded_string(
                self.effort or raw_config.get("model_reasoning_effort"), 64),
            "service_tier": _bounded_string(
                self.service_tier, 64),
            "approval_policy": _approval_policy_name(
                self.approval_policy if self.approval_policy
                else raw_config.get("approval_policy")),
            "permission_profile": _bounded_string(
                self.permission_profile, 256),
            "sandbox_mode": _bounded_string(raw_config.get("sandbox_mode"), 64),
            "web_search": _bounded_string(self.web_search, 64),
        }

        account = None
        if account_response is not None:
            raw_account = account_response.get("account")
            if raw_account is not None and not isinstance(raw_account, dict):
                _append_status_error(errors, "account", "app-server returned an invalid response")
            else:
                raw_account = raw_account or {}
                auth_type = raw_account.get("type")
                if auth_type not in {"apiKey", "chatgpt", "amazonBedrock"}:
                    auth_type = "unknown"
                account = {
                    "auth_type": auth_type,
                    "plan_type": _bounded_string(raw_account.get("planType"), 128),
                    "requires_openai_auth": bool(account_response.get("requiresOpenaiAuth")),
                }

        rate_response = responses.get("rate_limits")
        if rate_response is not None:
            if isinstance(rate_response.get("rateLimits"), dict):
                self._remember_rate_limits(rate_response)
            else:
                _append_status_error(
                    errors, "rate_limits", "app-server returned an invalid response")
        rate_limits = [] if skip_chatgpt_stats else _sanitize_rate_limits(
            rate_response if rate_response is not None else {
                "rateLimits": self.last_rate_limits,
                "rateLimitsByLimitId": self.last_rate_limits_by_id,
            })
        reset_credits = None
        if (
            not skip_chatgpt_stats
            and rate_response is not None
            and "rateLimitResetCredits" in rate_response
        ):
            raw_reset_credits = rate_response.get("rateLimitResetCredits")
            reset_credits = _sanitize_rate_limit_reset_credits(
                raw_reset_credits)
            if raw_reset_credits is not None and reset_credits is None:
                _append_status_error(
                    errors,
                    "reset_credits",
                    "app-server returned an invalid response",
                )

        usage = None
        usage_response = responses.get("usage")
        if usage_response is not None:
            summary = usage_response.get("summary")
            if not isinstance(summary, dict):
                _append_status_error(errors, "usage", "app-server returned an invalid response")
            else:
                usage = {
                    "lifetime_tokens": _nonnegative_int(summary.get("lifetimeTokens")),
                    "peak_daily_tokens": _nonnegative_int(summary.get("peakDailyTokens")),
                    "current_streak_days": _nonnegative_int(summary.get("currentStreakDays")),
                    "longest_streak_days": _nonnegative_int(summary.get("longestStreakDays")),
                    "longest_running_turn_sec": _nonnegative_int(
                        summary.get("longestRunningTurnSec")),
                    "daily_usage_buckets": _sanitize_daily_usage_buckets(
                        usage_response.get("dailyUsageBuckets")),
                }

        return {
            "thread": thread,
            "runtime": runtime,
            "context": context,
            "account": account,
            "rate_limits": rate_limits,
            "reset_credits": reset_credits,
            "usage": usage,
            "component_errors": errors[:5],
        }

    async def consume_rate_limit_reset_credit(
        self,
        *,
        credit_id: Optional[str],
        idempotency_key: str,
    ) -> str:
        """Redeem one native Codex reset credit with caller-owned idempotency."""
        params = {"idempotencyKey": idempotency_key}
        if credit_id is not None:
            params["creditId"] = credit_id
        response = await self._request(
            "account/rateLimitResetCredit/consume", params)
        outcome = response.get("outcome") if isinstance(response, dict) else None
        if not isinstance(outcome, str) or not outcome:
            raise RuntimeError(
                "codex reset-credit consume returned an invalid response")
        if outcome not in {
            "reset", "nothingToReset", "noCredit", "alreadyRedeemed",
        }:
            return "unknown"
        return outcome

    def _remember_rate_limits(self, response: dict) -> None:
        single = response.get("rateLimits")
        self.last_rate_limits = (
            _copy_rate_limit_snapshot(single) if isinstance(single, dict) else None)
        raw_by_id = response.get("rateLimitsByLimitId")
        remembered: dict[str, dict] = {}
        if isinstance(raw_by_id, dict):
            for key, value in list(raw_by_id.items())[:_STATUS_RATE_LIMIT_MAX]:
                if isinstance(key, str) and isinstance(value, dict):
                    remembered[key[:128]] = _copy_rate_limit_snapshot(value)
        self.last_rate_limits_by_id = remembered

    # ---- internals ----
    async def _request(
        self,
        method: str,
        params: Optional[dict] = None,
        *,
        response_boundary: Optional[
            _CodexSteerResponseBoundary | _CodexTurnStartResponseBoundary
        ] = None,
    ):
        self._id += 1
        rid = self._id
        fut: asyncio.Future = asyncio.get_event_loop().create_future()
        self._pending[rid] = fut
        if response_boundary is not None:
            self._pending_response_boundaries[rid] = response_boundary
        obj = {"jsonrpc": "2.0", "id": rid, "method": method}
        if params is not None:
            obj["params"] = params
        completed = False
        try:
            await self._send(obj)
            result = await asyncio.wait_for(fut, timeout=_REQ_TIMEOUT)
            if method in _HTTP_PROVIDER_PERSISTING_METHODS:
                await self._restore_http_provider_state()
            completed = True
            return result
        finally:
            release_reply(self._pending, rid, fut)
            boundary = self._pending_response_boundaries.pop(rid, None)
            if boundary is not None and not completed:
                boundary.release()

    async def _restore_http_provider_state(
        self,
        *,
        include_descendants: bool = False,
        strict: bool = False,
    ) -> None:
        root_id = self._http_provider_root_id
        if root_id is None:
            return
        include_ids = {
            value for value in (root_id, self.thread_id)
            if isinstance(value, str) and value
        }
        roots = {root_id} if include_descendants else set()
        async with self._http_provider_repair_lock:
            try:
                repair_kwargs: dict[str, Any] = {}
                restored_kwargs: dict[str, Any] = {}
                if self.codex_home is not None:
                    repair_kwargs = {
                        "codex_home": self.codex_home,
                        "journal_dir": str(
                            Path(self.codex_home)
                            / ".cc-remote-provider-repair-journal"
                        ),
                    }
                    restored_kwargs = {"codex_home": self.codex_home}
                report = await asyncio.to_thread(
                    repair_http_provider_records,
                    apply=True,
                    roots=roots,
                    include_thread_ids=include_ids,
                    **repair_kwargs,
                )
                restored = await asyncio.to_thread(
                    canonical_thread_provider_is_restored,
                    root_id,
                    **restored_kwargs,
                )
                if strict and not restored:
                    raise RuntimeError(
                        "Codex HTTP compatibility provider was not restored")
                if report.changed_db_thread_ids or report.changed_rollout_thread_ids:
                    log.info(
                        "Codex HTTP provider durable state canonicalized",
                        db_rows=len(report.changed_db_thread_ids),
                        rollout_rows=len(report.changed_rollout_thread_ids),
                    )
                if report.deferred_thread_ids:
                    log.info(
                        "Codex HTTP provider child repair deferred",
                        rows=len(report.deferred_thread_ids),
                    )
            except Exception as exc:
                log.warning(
                    "Codex HTTP provider durable state repair failed",
                    error_type=type(exc).__name__,
                )
                if strict:
                    raise

    def _schedule_http_provider_descendant_repair(self) -> None:
        root_id = self._http_provider_root_id
        if root_id is None:
            return
        # Codex can flush/archive subagent rollouts after the parent terminal.
        # Retry in the background without delaying the visible TurnEnd.  A later
        # disconnect performs one final synchronous pass before clearing root_id.
        live = {
            task for task in self._http_provider_repair_tasks
            if not task.done()
        }
        self._http_provider_repair_tasks = live
        if live:
            return
        for delay in (1.0, 5.0, 20.0):
            task = asyncio.create_task(
                self._delayed_http_provider_descendant_repair(
                    root_id, delay),
            )
            self._http_provider_repair_tasks.add(task)
            task.add_done_callback(self._http_provider_repair_done)

    async def _delayed_http_provider_descendant_repair(
        self,
        root_id: str,
        delay: float,
    ) -> None:
        try:
            await asyncio.wait_for(
                self._http_provider_repair_stop.wait(),
                timeout=delay,
            )
            return
        except asyncio.TimeoutError:
            pass
        if self._http_provider_root_id != root_id:
            return
        await self._restore_http_provider_state(include_descendants=True)

    def _http_provider_repair_done(self, task: asyncio.Task) -> None:
        self._http_provider_repair_tasks.discard(task)
        if task.cancelled():
            return
        try:
            error = task.exception()
        except asyncio.CancelledError:
            return
        if error is not None:
            log.warning(
                "delayed Codex HTTP provider repair failed",
                error_type=type(error).__name__,
            )

    async def _notify(self, method: str, params: Optional[dict] = None) -> None:
        obj = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            obj["params"] = params
        await self._send(obj)

    async def _respond(self, rid, result) -> None:
        await self._send({"jsonrpc": "2.0", "id": rid, "result": result})

    async def _respond_error(self, rid, code: int, message: str) -> None:
        await self._send({
            "jsonrpc": "2.0",
            "id": rid,
            "error": {"code": code, "message": message},
        })

    async def _approval_decision(
        self, method: str, params: dict,
    ) -> Optional[ApprovalDecision]:
        """Return a decision, or stay silent for a shared pending request."""
        if self.approval == "never":
            return "decline"
        if self.approval not in {"on-request", "untrusted"}:
            log.warning("invalid codex approval policy; denying", approval=self.approval)
            return None if self._using_daemon_proxy else "decline"
        callback = self.approval_callback
        if callback is None:
            log.warning("codex approval requested without a client callback", method=method)
            return None if self._using_daemon_proxy else "decline"
        try:
            decision = await asyncio.wait_for(
                callback(method, params), timeout=_APPROVAL_TIMEOUT)
        except asyncio.TimeoutError:
            log.warning("codex approval timed out", method=method)
            return None if self._using_daemon_proxy else "decline"
        except Exception as exc:
            log.warning(
                "codex approval callback failed",
                method=method,
                error_type=type(exc).__name__,
            )
            return None if self._using_daemon_proxy else "decline"
        if not valid_approval_decision(method, params, decision):
            log.warning("invalid codex approval decision",
                        method=method)
            return None if self._using_daemon_proxy else "decline"
        return decision

    async def _handle_server_request(self, message: dict) -> None:
        rid = message.get("id")
        method = message.get("method")
        params = message.get("params")
        if not isinstance(method, str):
            await self._respond_error(rid, -32600, "invalid server request")
            return
        supported_methods = (
            _NEW_APPROVAL_METHODS
            | _LEGACY_APPROVAL_METHODS
            | _INTERACTION_METHODS
        )
        if method not in supported_methods:
            log.warning("unsupported codex server request; rejecting", method=method)
            await self._respond_error(rid, -32601, f"unsupported server request: {method}")
            return
        if not isinstance(params, dict):
            await self._respond_error(rid, -32602, f"invalid params for {method}")
            return

        if method in _INTERACTION_METHODS:
            callback = self.interaction_callback
            if callback is None:
                if self._using_daemon_proxy:
                    return
                await self._respond_error(rid, -32000, "remote interaction callback unavailable")
                return
            # A native question remains answerable while app-server owns the
            # request. Its resolution or disconnect cancels this callback.
            timeout = None if method == "item/tool/requestUserInput" else _APPROVAL_TIMEOUT
            try:
                result = await asyncio.wait_for(callback(method, params), timeout=timeout)
            except asyncio.TimeoutError:
                if self._using_daemon_proxy:
                    return
                await self._respond_error(rid, -32001, "remote user input timed out")
                return
            except Exception as exc:
                log.warning(
                    "codex interaction callback failed",
                    method=method,
                    error_type=type(exc).__name__,
                )
                if self._using_daemon_proxy:
                    return
                await self._respond_error(rid, -32000, "remote user input failed")
                return
            await self._respond(rid, result)
            return

        decision = await self._approval_decision(method, params)
        if decision is None:
            return
        if method in _LEGACY_APPROVAL_METHODS:
            decision = _LEGACY_DECISIONS[decision]
        await self._respond(rid, {"decision": decision})

    def _server_request_done(self, task: asyncio.Task) -> None:
        """Observe a detached server-request task and keep the set bounded."""
        self._server_request_tasks.discard(task)
        for request_id, owner in list(self._server_request_tasks_by_id.items()):
            if owner is task:
                self._server_request_tasks_by_id.pop(request_id, None)
                self._pending_server_request_ids.discard(request_id)
        if task.cancelled():
            return
        try:
            error = task.exception()
        except asyncio.CancelledError:
            return
        if error is not None:
            log.warning(
                "codex server request handler failed",
                error_type=type(error).__name__,
            )

    async def _proxy_read_exact(
        self, proc: asyncio.subprocess.Process, size: int,
    ) -> bytes:
        if proc.stdout is None:
            raise CodexProxyProtocolError("proxy stdout unavailable")
        while len(self._proxy_read_buffer) < size:
            chunk = await proc.stdout.read(size - len(self._proxy_read_buffer))
            if not chunk:
                raise EOFError("Codex daemon proxy closed")
            self._proxy_read_buffer.extend(chunk)
        data = bytes(self._proxy_read_buffer[:size])
        del self._proxy_read_buffer[:size]
        return data

    async def _proxy_read_frame(
        self, proc: asyncio.subprocess.Process,
    ) -> tuple[bool, int, bytes]:
        header = await self._proxy_read_exact(proc, 2)
        first, second = header
        fin = bool(first & 0x80)
        if first & 0x70:
            raise CodexProxyProtocolError("unsupported WebSocket extension")
        opcode = first & 0x0F
        if opcode not in {0x0, 0x1, 0x2, 0x8, 0x9, 0xA}:
            raise CodexProxyProtocolError("invalid WebSocket opcode")
        # Servers never mask frames.  Accepting a masked local stream would hide
        # a direction/protocol mixup and risks feeding arbitrary bytes to JSON.
        if second & 0x80:
            raise CodexProxyProtocolError("masked WebSocket server frame")
        length_marker = second & 0x7F
        if length_marker == 126:
            length = int.from_bytes(
                await self._proxy_read_exact(proc, 2), "big")
            if length <= 125:
                raise CodexProxyProtocolError("non-canonical WebSocket length")
        elif length_marker == 127:
            raw_length = await self._proxy_read_exact(proc, 8)
            if raw_length[0] & 0x80:
                raise CodexProxyProtocolError("invalid WebSocket length")
            length = int.from_bytes(raw_length, "big")
            if length <= 0xFFFF:
                raise CodexProxyProtocolError("non-canonical WebSocket length")
        else:
            length = length_marker
        if length > _PROXY_MESSAGE_MAX:
            raise CodexProxyProtocolError("WebSocket frame exceeds limit")
        if opcode >= 0x8 and (not fin or length > 125):
            raise CodexProxyProtocolError("invalid WebSocket control frame")
        return fin, opcode, await self._proxy_read_exact(proc, length)

    async def _send_proxy_frame(self, payload: bytes, opcode: int) -> None:
        if not self._using_daemon_proxy:
            raise CodexProxyProtocolError("proxy transport is not active")
        frame = _websocket_client_frame(payload, opcode=opcode)
        async with self._send_lock:
            proc = self.proc
            if (
                proc is None
                or proc.stdin is None
                or self._dead
                or proc.returncode is not None
            ):
                raise CodexAppServerDisconnected(
                    self.app_server_version,
                    self._generation,
                )
            proc.stdin.write(frame)
            await proc.stdin.drain()

    async def _proxy_read_message(
        self, proc: asyncio.subprocess.Process,
    ) -> Optional[bytes]:
        fragments: Optional[bytearray] = None
        while True:
            fin, opcode, payload = await self._proxy_read_frame(proc)
            if opcode == 0x8:  # close
                if len(payload) == 1:
                    raise CodexProxyProtocolError("invalid WebSocket close frame")
                if len(payload) >= 2:
                    code = int.from_bytes(payload[:2], "big")
                    defined = code in {
                        1000, 1001, 1002, 1003, 1007, 1008,
                        1009, 1010, 1011, 1012, 1013, 1014,
                    }
                    if not defined and not 3000 <= code < 5000:
                        raise CodexProxyProtocolError("invalid WebSocket close code")
                    try:
                        payload[2:].decode("utf-8")
                    except UnicodeDecodeError as exc:
                        raise CodexProxyProtocolError(
                            "invalid WebSocket close reason") from exc
                if not self._proxy_close_sent:
                    self._proxy_close_sent = True
                    await self._send_proxy_frame(payload, 0x8)
                return None
            if opcode == 0x9:  # ping
                await self._send_proxy_frame(payload, 0xA)
                continue
            if opcode == 0xA:  # pong
                continue
            if opcode == 0x2:
                raise CodexProxyProtocolError(
                    "binary app-server WebSocket message")
            if opcode == 0x1:
                if fragments is not None:
                    raise CodexProxyProtocolError(
                        "interleaved WebSocket data messages")
                if fin:
                    try:
                        payload.decode("utf-8")
                    except UnicodeDecodeError as exc:
                        raise CodexProxyProtocolError(
                            "invalid WebSocket text") from exc
                    return payload
                fragments = bytearray(payload)
                continue
            # continuation
            if fragments is None:
                raise CodexProxyProtocolError(
                    "unexpected WebSocket continuation")
            if len(fragments) + len(payload) > _PROXY_MESSAGE_MAX:
                raise CodexProxyProtocolError(
                    "WebSocket message exceeds limit")
            fragments.extend(payload)
            if fin:
                complete = bytes(fragments)
                try:
                    complete.decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise CodexProxyProtocolError(
                        "invalid fragmented WebSocket text") from exc
                return complete

    async def _send(self, obj: dict) -> None:
        payload = json.dumps(obj).encode("utf-8")
        if self._using_daemon_proxy:
            await self._send_proxy_frame(payload, 0x1)
            return
        async with self._send_lock:
            proc = self.proc
            assert proc and proc.stdin
            proc.stdin.write(payload + b"\n")
            await proc.stdin.drain()

    async def _read_loop(self, proc: asyncio.subprocess.Process,
                         generation: int) -> None:
        assert proc.stdout
        daemon_proxy = self._using_daemon_proxy
        proxy_close: Optional[CodexDaemonProxyClosed] = None
        try:
            while True:
                if daemon_proxy:
                    line = await self._proxy_read_message(proc)
                    if line is None:
                        proxy_close = CodexDaemonProxyClosed(
                            self.app_server_version,
                            generation,
                            close_kind="eof",
                        )
                        break
                else:
                    line = await proc.stdout.readline()
                    if not line:
                        break
                    line = line.strip()
                    if not line:
                        continue
                try:
                    m = json.loads(line)
                except Exception as exc:
                    if daemon_proxy:
                        raise CodexProxyProtocolError(
                            "invalid app-server JSON message") from exc
                    continue
                if not isinstance(m, dict):
                    if daemon_proxy:
                        raise CodexProxyProtocolError(
                            "non-object app-server WebSocket message")
                    continue
                if generation != self._generation:
                    return
                await self._dispatch(m, raw_size=len(line))
                if self._turn_q is not None or self._spontaneous_q is not None:
                    # StreamReader can satisfy many buffered readline() calls
                    # without yielding. Give the independent bridge consumer one
                    # scheduling opportunity per frame; never wait for its relay
                    # I/O or for queue capacity. Managed bridges are fail-fast too,
                    # so they need the same fairness once their consumer exists.
                    await asyncio.sleep(0)
        except asyncio.CancelledError:
            pass
        except Exception as e:
            log.warning("codex read loop ended", error=str(e))
            if daemon_proxy and generation == self._generation:
                proxy_close = CodexDaemonProxyClosed(
                    self.app_server_version,
                    generation,
                    close_kind=(
                        "eof" if isinstance(e, EOFError) else "protocol"
                    ),
                )
                if self._turn_q is not None:
                    self._force_turn_sentinel(
                        self._turn_q, proxy_close)
                self.daemon_manager.invalidate()
                await self.disconnect()
        finally:
            # A stale reader belongs to an app-server generation already replaced
            # by disconnect/reconnect.  Leave the new generation alone, but do not
            # `return` from finally: that would suppress cancellation or an active
            # exception from this reader task.
            if generation == self._generation:
                self._dead = True
                if daemon_proxy:
                    self.daemon_manager.invalidate()
                    self._using_daemon_proxy = False
                    self._proxy_read_buffer.clear()
                self._compaction_continuation_turn_id = None
                self._goal_prompt_candidate = None
                self._goal_replacement_fence = None
                self._discard_managed_compaction_continuation()
                self._clear_review_tracking()
                spontaneous_turn_id = self._spontaneous_turn_id
                self._spontaneous_turn_id = None
                self._close_spontaneous_stream(spontaneous_turn_id)
                self.turn_active = False
                # The process can no longer receive approval responses.  Release
                # any AskUser callbacks tied to this generation immediately.
                for task in list(self._server_request_tasks):
                    task.cancel()
                # unblock any waiting turn/request
                if self._turn_q is not None:
                    self._force_turn_sentinel(
                        self._turn_q,
                        proxy_close if daemon_proxy else None,
                    )
                self._managed_overflow = False
                for fut in self._pending.values():
                    if not fut.done():
                        fut.set_exception(
                            CodexAppServerDisconnected(
                                self.app_server_version,
                                generation,
                            )
                            if daemon_proxy else
                            RuntimeError("codex app-server closed")
                        )
                self._clear_steer_user_identities()
                if spontaneous_turn_id is not None:
                    await self._publish_turn_lifecycle(
                        "completed", spontaneous_turn_id)

    def _notification_is_current(self, message: dict) -> bool:
        """Fail closed for app-server notifications owned by another turn.

        One app-server process can report delayed activity for a thread/turn that
        is not the response currently consumed by ``Machine._run_turn``. Filter
        before state updates and queueing so those frames cannot reset the idle
        watchdog, close the active queue, or appear in the wrong conversation.
        """
        method = message.get("method")
        target_thread_id = _notification_thread_id(message)
        binding_thread_id = (
            self._shared_resume_binding_thread_id
            if self._using_daemon_proxy else None
        )
        current_thread_id = binding_thread_id or self.thread_id
        target_turn_id = _notification_turn_id(message)
        exact_unattributed_managed_turn = bool(
            self._using_daemon_proxy
            and target_thread_id is None
            and target_turn_id is not None
            and (
                target_turn_id == self.turn_id
                or target_turn_id in self._active_stream_turn_ids
            )
            and self.turn_active
            and self._turn_q is not None
            and self._spontaneous_turn_id is None
            and not self._review_active
        )
        if (method in _MODEL_TURN_METHODS
                and (current_thread_id is None
                     or (target_thread_id is None
                         and not exact_unattributed_managed_turn))):
            # These 0.144.1 notifications require both threadId and turnId.
            # Unlike legacy error/hook frames, there is no valid thread-scoped
            # form, so a partial payload must never be guessed into this session.
            log.warning("unattributed codex model notification dropped",
                        method=method)
            return False
        if (self._using_daemon_proxy
                and (_is_turn_notification(method)
                     or method == "thread/compacted")
                and target_thread_id is None
                and not exact_unattributed_managed_turn):
            # Private one-session app-servers historically omit threadId on
            # legitimate spontaneous turns. A shared daemon has no such safe
            # inference at any point in its connection lifetime: after resume
            # binds, another subscribed thread can still emit an unattributed
            # lifecycle frame.
            log.warning(
                "unattributed shared Codex notification dropped",
                method=method,
            )
            return False
        if (target_thread_id is not None and current_thread_id is not None
                and target_thread_id != current_thread_id):
            log.warning("foreign codex thread notification dropped", method=method)
            return False
        if (not _is_turn_notification(method)
                and method not in {"error", "thread/compacted"}):
            return True

        if self._review_active and target_turn_id is not None:
            # ``review/start`` owns an outer visible turn plus one nested reviewer
            # execution turn.  The nested turn is authoritative for interrupt and
            # rollout attribution, while outer items/completion remain the public
            # managed stream. There is exactly one nested executor; a third id is
            # foreign and must not be allowed to hijack cancellation.
            if method == "turn/started":
                if target_turn_id != self._review_outer_turn_id:
                    if (self._review_execution_turn_id is not None
                            and self._review_execution_turn_id != target_turn_id):
                        log.warning(
                            "foreign codex review execution notification dropped",
                            method=method,
                        )
                        return False
                    self._review_execution_turn_id = target_turn_id
                    self.remember_owned_turn_id(target_turn_id)
                    self._review_execution_ready.set()
                return True
            if target_turn_id in {
                self._review_outer_turn_id,
                self._review_execution_turn_id,
                self.turn_id,
            }:
                return True

        if (
            self.turn_active
            and target_turn_id is not None
            and target_turn_id in self._active_stream_turn_ids
        ):
            if self._notification_is_user_message(message):
                # The one Remote user item which established this alias was
                # consumed by _capture_steer_user_identity above. A different
                # user boundary on the same native task is not ours merely
                # because later assistant frames share its task id.
                log.warning(
                    "unproven Codex stream user notification dropped",
                    method=method,
                )
                return False
            return True

        if method == "turn/started":
            if target_turn_id is None:
                log.warning("unattributed codex turn notification dropped",
                            method=method)
                return False
            if self._can_stage_managed_compaction_replacement(
                message, target_thread_id, target_turn_id,
            ):
                return True
            if (self.turn_active and self.turn_id is not None
                    and self.turn_id != target_turn_id):
                log.warning("foreign codex turn notification dropped",
                            method=method)
                return False
            self.turn_id = target_turn_id
            self.remember_owned_turn_id(target_turn_id)
            return True

        if target_turn_id is not None:
            if self._managed_compaction_candidate_matches(message):
                return True
            if self.turn_id is None:
                if not (self.turn_active or self.turn_start_pending):
                    log.warning("orphan codex turn notification dropped",
                                method=method)
                    return False
                # app-server may deliver item/completed before the turn/start RPC
                # response is scheduled. The first attributed frame claims it.
                self.turn_id = target_turn_id
                self.remember_owned_turn_id(target_turn_id)
            if target_turn_id != self.turn_id:
                log.warning("foreign codex turn notification dropped",
                            method=method)
                return False
            return True

        # Thread-scoped hooks legitimately use turnId=null. All other item/turn
        # notifications in the v2 schema are attributable; dropping a malformed
        # one is safer than guessing which active reply owns it.
        if method == "error":
            if self._using_daemon_proxy:
                # Shared app-server provider errors currently carry neither a
                # thread nor a turn id.  The daemon can emit one while another
                # subscribed thread is active; accepting it merely because this
                # handle also has a live turn renders a foreign retry/failure in
                # the wrong conversation.  Terminal turn/completed remains the
                # authoritative, attributable result for this handle.
                log.warning(
                    "unattributed shared Codex provider error dropped",
                    active_thread_id=self.thread_id,
                    active_turn_id=self.turn_id,
                )
                return False
            return self.turn_active
        if isinstance(method, str) and method.startswith("hook/"):
            return self.turn_active
        log.warning("unattributed codex turn notification dropped", method=method)
        return False

    def _install_steer_response_boundary(
        self,
        boundary: _CodexSteerResponseBoundary,
        response: dict,
    ) -> None:
        """Insert the steer fence at the exact JSON-RPC response boundary."""
        if "error" in response or boundary.fence is not None:
            return
        result = response.get("result")
        returned_turn_id = (
            result.get("turnId") if isinstance(result, dict) else None
        )
        if returned_turn_id != boundary.turn_id:
            return
        if (
            self.thread_id != boundary.thread_id
            or self.turn_id != boundary.turn_id
            or not self.turn_active
            or boundary.turn_id not in self._owned_turn_ids
        ):
            return
        queue = (
            self._turn_q
            if isinstance(self._turn_q, _SpontaneousNotificationQueue)
            else self._spontaneous_q
            if (
                self._spontaneous_queue_turn_id == boundary.turn_id
                and isinstance(
                    self._spontaneous_q, _SpontaneousNotificationQueue
                )
            )
            else None
        )
        if queue is None or queue.end_delivered:
            return
        pending = self._pending_steer_user_identities.get(
            boundary.client_message_id)
        if pending is not None:
            pending.queue = queue
        fence = CodexSteerFence()
        queue.put_control_nowait(fence)
        boundary.fence = fence
        self._accept_steer_user_identity(boundary.client_message_id)

    def _install_turn_start_response_boundary(
        self,
        boundary: _CodexTurnStartResponseBoundary,
        response: dict,
    ) -> None:
        """Attach an exact client id before post-response frames are routed."""
        if "error" in response or self.thread_id != boundary.thread_id:
            return
        result = response.get("result")
        turn = result.get("turn") if isinstance(result, dict) else None
        control_turn_id = turn.get("id") if isinstance(turn, dict) else None
        if (
            not isinstance(control_turn_id, str)
            or not _STATUS_WIRE_ID.fullmatch(control_turn_id)
        ):
            return
        pending = self._pending_steer_user_identities.get(
            boundary.client_message_id)
        if (
            pending is None
            or pending.kind != "query"
            or pending.thread_id != boundary.thread_id
            or pending.generation != self._generation
        ):
            return
        self.remember_owned_turn_id(control_turn_id)
        if self.turn_active:
            self.turn_id = control_turn_id
        self._accept_query_user_identity(
            boundary.client_message_id,
            control_turn_id,
        )

    def _capture_thread_deleted_notification(self, message: dict) -> bool:
        """Collect the target and its descendants until the target arrives."""
        if message.get("method") != "thread/deleted":
            return False
        thread_id = _notification_thread_id(message)
        deleted_ids = self._thread_deleted_ids
        if deleted_ids is None or self._thread_delete_target is None:
            return False
        if (
            isinstance(thread_id, str)
            and _STATUS_WIRE_ID.fullmatch(thread_id)
        ):
            if thread_id not in deleted_ids:
                if len(deleted_ids) < _THREAD_DELETE_NOTIFY_MAX:
                    deleted_ids.append(thread_id)
                else:
                    self.thread_delete_notifications_overflowed = True
            if thread_id == self._thread_delete_target:
                self._thread_delete_done.set()
        return True

    def _capture_thread_archived_notification(self, message: dict) -> bool:
        """Collect actually archived roots/descendants until the target arrives."""
        if message.get("method") != "thread/archived":
            return False
        thread_id = _notification_thread_id(message)
        archived_ids = self._thread_archived_ids
        if archived_ids is None or self._thread_archive_target is None:
            return False
        if (
            isinstance(thread_id, str)
            and _STATUS_WIRE_ID.fullmatch(thread_id)
        ):
            if thread_id not in archived_ids:
                if len(archived_ids) < _THREAD_ARCHIVE_NOTIFY_MAX:
                    archived_ids.append(thread_id)
                else:
                    self.thread_archive_notifications_overflowed = True
            if thread_id == self._thread_archive_target:
                self._thread_archive_done.set()
        return True

    async def _dispatch(self, m: dict, raw_size: Optional[int] = None) -> None:
        has_id = "id" in m
        has_method = "method" in m
        if has_id and not has_method:                       # response to our request
            fut = self._pending.get(m["id"])
            if fut and not fut.done():
                boundary = self._pending_response_boundaries.get(m["id"])
                if isinstance(boundary, _CodexSteerResponseBoundary):
                    self._install_steer_response_boundary(boundary, m)
                elif isinstance(boundary, _CodexTurnStartResponseBoundary):
                    self._install_turn_start_response_boundary(boundary, m)
                if "error" in m:
                    fut.set_exception(CodexAppServerError(m["error"]))
                else:
                    fut.set_result(m.get("result"))
            return
        if has_id and has_method:                            # server -> client request
            method = m.get("method")
            if self._control_only_connection:
                # This proxy has no thread or interaction owner. A shared
                # daemon can broadcast a sibling's approval request here;
                # silence leaves it available to that thread's real client.
                log.warning(
                    "Codex control connection left server request pending",
                    method=method,
                )
                return
            request_id = _server_request_key(m.get("id"))
            missing_callback = isinstance(method, str) and ((
                method in _NEW_APPROVAL_METHODS | _LEGACY_APPROVAL_METHODS
                and self.approval != "never"
                and self.approval_callback is None
            ) or (
                method in _INTERACTION_METHODS
                and self.interaction_callback is None
            ))
            if self._using_daemon_proxy and missing_callback:
                # A shared app-server can deliver the same prompt to another
                # subscribed client.  Silence means "still pending"; replying
                # decline/error here would win the race and reject it globally.
                if (request_id is not None
                        and len(self._pending_server_request_ids)
                        < _MAX_SERVER_REQUEST_TASKS):
                    self._pending_server_request_ids.add(request_id)
                log.warning(
                    "Codex shared server request left pending without callback",
                    method=method,
                )
                return
            if len(self._server_request_tasks) >= _MAX_SERVER_REQUEST_TASKS:
                rid = m.get("id")
                supported = isinstance(method, str) and method in (
                    _NEW_APPROVAL_METHODS
                    | _LEGACY_APPROVAL_METHODS
                    | _INTERACTION_METHODS
                )
                if self._using_daemon_proxy and supported:
                    # Do not let this saturated connection reject a prompt which
                    # another subscribed official client can still resolve.
                    log.warning(
                        "Codex shared server request cap reached; left pending",
                        method=method,
                    )
                    return
                log.warning(
                    "codex server request cap reached; rejecting", method=method)
                if method in _NEW_APPROVAL_METHODS:
                    await self._respond(rid, {"decision": "decline"})
                elif method in _LEGACY_APPROVAL_METHODS:
                    await self._respond(rid, {"decision": "denied"})
                else:
                    await self._respond_error(
                        rid, -32000, "too many pending server requests")
                return
            task = asyncio.create_task(self._handle_server_request(m))
            self._server_request_tasks.add(task)
            if request_id is not None:
                self._server_request_tasks_by_id[request_id] = task
                self._pending_server_request_ids.add(request_id)
            task.add_done_callback(self._server_request_done)
            return
        # notification
        method = m.get("method")
        if (
            self._capture_thread_deleted_notification(m)
            or self._capture_thread_archived_notification(m)
        ):
            return
        if self._control_only_connection:
            # Responses are handled above and lifecycle collectors are the only
            # notifications used by this connection. In particular, never let
            # shared-daemon sibling lifecycle bind or mutate this handle.
            return
        if method in {
            "thread/readState/changed", "thread/section/changed",
            "thread/archived", "thread/unarchived", "thread/deleted",
        }:
            target = _notification_thread_id(m)
            callback = self.metadata_changed_callback
            if (self._using_daemon_proxy and isinstance(target, str)
                    and _STATUS_WIRE_ID.fullmatch(target) and callback is not None):
                # Content-free, account-bound catalog invalidation. These are
                # not turn events and must never enter chat/history queues.
                try:
                    callback(target)
                except Exception as exc:
                    log.warning("Codex metadata hint failed", error_type=type(exc).__name__)
            return
        if method == "thread/started" and self._using_daemon_proxy:
            target_thread_id = _notification_thread_id(m)
            params = m.get("params")
            thread = params.get("thread") if isinstance(params, dict) else None
            source = thread.get("source") if isinstance(thread, dict) else None
            current_thread_id = (
                self._shared_resume_binding_thread_id or self.thread_id
            )
            if (
                isinstance(target_thread_id, str)
                and _STATUS_WIRE_ID.fullmatch(target_thread_id)
                and source in _EXTERNAL_THREAD_STARTED_SOURCES
                and isinstance(current_thread_id, str)
                and target_thread_id != current_thread_id
            ):
                # A shared daemon publishes sibling thread creation to every
                # subscribed handle. Preserve the strict foreign-frame drop below;
                # expose only this content-free catalog hint to Machine.
                self._publish_thread_started_hint(target_thread_id)
        if method == "serverRequest/resolved":
            params = m.get("params")
            request_id = _server_request_key(
                params.get("requestId") if isinstance(params, dict) else None)
            if request_id is not None:
                self._pending_server_request_ids.discard(request_id)
                task = self._server_request_tasks_by_id.pop(request_id, None)
                if task is not None and not task.done():
                    task.cancel()
        # A registered user item can be consumed by identity capture below.
        # Revoke receipt-only ownership before that happens.
        self._observe_spontaneous_origin(m)
        # Preserve the strict ownership filter below. The only pre-filter
        # exception is a content-free identity proof for a client id registered
        # by this exact handle generation.
        if self._capture_steer_user_identity(m):
            return
        if not self._notification_is_current(m):
            return
        if (method in {"turn/started", "turn/completed", "thread/status/changed",
                       "thread/goal/updated", "thread/goal/cleared", "thread/queue/changed"}
                and _notification_thread_id(m) == self.thread_id):
            self.idle_activity = object()
        logical_stream_message = self._logicalize_active_stream_notification(m)
        if logical_stream_message is not m:
            m = logical_stream_message
            raw_size = self._notification_wire_size(m)
        if self._stage_managed_compaction_replacement(m, raw_size):
            # ``turn/started`` alone is ambiguous: app-server may be announcing
            # the compact replacement or an independent user/Goal turn. Hold it
            # until the first attributable item settles that distinction.
            return
        candidate_frame = self._managed_compaction_candidate_matches(m)
        candidate_user_boundary = candidate_frame and (
            self._notification_is_user_message(m)
            or method in {"thread/goal/updated", "thread/goal/cleared"}
        )
        candidate_terminal = candidate_frame and method in {
            "turn/completed", "error",
        }
        if (
            self._managed_compaction_continuation is not None
            and (candidate_user_boundary or candidate_terminal)
        ):
            # Ownership has already been checked above. Close the old managed
            # turn, replay a provisional replacement as spontaneous, then
            # revalidate this frame against the resulting state.
            await self._release_managed_compaction_continuation()
            if not self._notification_is_current(m):
                return
        elif candidate_frame:
            await self._confirm_managed_compaction_replacement(m)
        self._confirm_same_id_compaction_continuation(m)
        if method == "error":
            diagnostic = _provider_error_diagnostic(m.get("params"))
            logger_method = log.info if diagnostic["will_retry"] else log.warning
            logger_method("codex provider error", **diagnostic)
        target_turn_id = _notification_turn_id(m)
        review_execution_frame = bool(
            self._review_active
            and target_turn_id is not None
            and target_turn_id == self._review_execution_turn_id
            and target_turn_id != self._review_outer_turn_id
        )
        managed_queue_message = self._logicalize_managed_compaction_notification(
            m)
        usage = self._turn_usage.feed(managed_queue_message)
        if usage is not None:
            # Keep accounting on the same logical owner across a native
            # compaction continuation, just like the narrative stream.
            fields = {"_cc_remote_usage": usage.usage.model_dump()}
            m = {**m, **fields}
            managed_queue_message = {**managed_queue_message, **fields}
            raw_size = self._notification_wire_size(m)
        managed_queue_raw_size = (
            raw_size
            if managed_queue_message is m
            else self._notification_wire_size(managed_queue_message)
        )
        # Some app-server revisions may report a nested terminal before the
        # outer Review finishes its exitedReviewMode/agentMessage lifecycle.  It
        # is not the managed turn's terminal and must not close the queue.
        if method == "turn/completed" and review_execution_frame:
            self._review_execution_turn_id = None
            return
        if (
            method == "thread/compacted"
            or self._notification_is_context_compaction(m)
        ):
            self.last_token_usage = None
            self._context_usage_turn_id = None
            # Wait for a post-compaction notification. The rollout can still
            # be flushing, and recovering its old tail would revive the high
            # pre-compaction gauge immediately after the context was reset.
            self._rollout_context_recovery_attempted = True
            # This notification has already passed exact thread/turn routing.
            # Freeze its native owner now; a later different turn cannot inherit
            # the continuation right.
            compacted_turn_id = target_turn_id or self.turn_id
            if (
                self.turn_active
                and compacted_turn_id is not None
                and compacted_turn_id == self.turn_id
            ):
                self._compaction_continuation_turn_id = compacted_turn_id
                self._arm_managed_compaction_continuation(
                    compacted_turn_id)
        compact_continuation_boundary = False
        if method == "turn/completed":
            params = m.get("params")
            raw_turn = (
                params.get("turn") if isinstance(params, dict) else None
            )
            compact_continuation_boundary = bool(
                isinstance(raw_turn, dict)
                and raw_turn.get("status") == "interrupted"
                and target_turn_id is not None
                and target_turn_id == self._compaction_continuation_turn_id
                and target_turn_id == self.turn_id
                and self.turn_active
                and self._explicit_interrupt_turn != (self._generation, target_turn_id)
            )
            if compact_continuation_boundary:
                self._compaction_continuation_turn_id = None
                fence = self._managed_compaction_continuation
                if (
                    fence is not None
                    and fence.suppression_enabled
                    and not fence.interruption_consumed
                    and self._managed_compaction_fence_current(
                        fence, check_deadline=False)
                    and target_turn_id == fence.native_turn_id
                ):
                    # Delay this otherwise-authoritative terminal briefly. A
                    # same-id item or exact replacement turn confirms compact
                    # continuation; silence releases the real interrupt instead
                    # of leaving the UI permanently running.
                    fence.interruption_consumed = True
                    fence.awaiting_replacement = True
                    fence.deadline = (
                        asyncio.get_running_loop().time()
                        + _COMPACTION_CONTINUATION_GRACE_SECONDS
                    )
                    fence.suppressed_terminal = m
                    fence.suppressed_size = raw_size
                    fence.settled.clear()
                    fence.expiry_task = asyncio.create_task(
                        self._expire_managed_compaction_continuation(fence)
                    )
                    return
                # Existing private/spontaneous behavior: compact is the only
                # proof that one interrupted boundary is non-terminal.
                if fence is None:
                    return
        completed_spontaneous_turn_id: Optional[str] = None
        if method == "thread/started" and not self.thread_id:
            self.thread_id = _thread_id_of_notif(m)
        elif method in _NOTICE_METHODS:
            notice = _notice_from_notification(
                method, m.get("params"), self.thread_id)
            if notice is not None:
                await self._publish_runtime_event(notice)
        elif method == "turn/started":
            # Automatic continuations can start without a new local turn/start
            # response.  Remember the authoritative notification id so delayed
            # rollout flushes are still attributed to this app-server.
            was_active = self.turn_active
            turn = (m.get("params") or {}).get("turn") or {}
            turn_id = turn.get("id")
            if (not was_active and not review_execution_frame
                    and isinstance(turn_id, str) and turn_id
                    and self._manual_compact_request is not None
                    and self._manual_compact_candidate is None):
                self._manual_compact_candidate = turn_id
            if (isinstance(turn_id, str) and turn_id
                    and not review_execution_frame):
                if self._compaction_continuation_turn_id not in {
                    None, turn_id,
                }:
                    self._compaction_continuation_turn_id = None
                self.turn_id = turn_id
                self.remember_owned_turn_id(turn_id)
            if (
                isinstance(turn_id, str)
                and turn_id
                and self._goal_prompt_candidate is not None
            ):
                if not was_active and not review_execution_frame:
                    objective = self._claim_goal_prompt_candidate()
                    if objective is not None:
                        self._goal_prompt_pending[turn_id] = objective
                        self._goal_prompt_pending.move_to_end(turn_id)
                        while len(self._goal_prompt_pending) > 8:
                            self._goal_prompt_pending.popitem(last=False)
                        self._observe_goal_objective(
                            objective,
                            turn_id=turn_id,
                        )
                # Managed query/review turns have their own authoritative user
                # boundary. Never let a stale Goal candidate steal one.
                self._goal_prompt_candidate = None
            self.turn_active = True
            if (not was_active and isinstance(turn_id, str) and turn_id
                    and not review_execution_frame):
                # A goal loop/automatic continuation is not backed by query().
                # The previous managed turn's receive_response() may still hold
                # its local queue after consuming completed+sentinel. Detach the
                # handle reference so this new turn cannot fill that orphaned
                # bounded queue and deadlock the sole stdout reader.
                self._turn_q = None
                self._spontaneous_turn_id = turn_id
                self._open_spontaneous_stream(
                    turn_id,
                    observe_origin=(
                        not turn.get("items")
                        and self._manual_compact_candidate != turn_id
                        and turn_id not in self._goal_prompt_pending
                    ),
                )
                # The machine callback only claims state and schedules its raw
                # consumer; it deliberately performs no relay I/O on this reader.
                await self._publish_turn_lifecycle("started", turn_id)
        elif method == "thread/tokenUsage/updated":
            tu = (m.get("params") or {}).get("tokenUsage")
            if isinstance(tu, dict):
                self.last_token_usage = tu
                self._context_usage_turn_id = _notification_turn_id(m)
                # modelContextWindow is the SERVER-authoritative window (e.g. 258400);
                # keep the last non-null value so get_context_usage always has it.
                mcw = tu.get("modelContextWindow")
                if mcw:
                    self.context_window = mcw
        elif method == "thread/settings/updated":
            params = m.get("params") or {}
            settings = params.get("threadSettings")
            if (params.get("threadId") == self.thread_id
                    and isinstance(settings, dict)):
                self._apply_thread_settings(settings)
                self._thread_settings_updated.set()
                if "serviceTier" in settings:
                    tier = normalize_service_tier(self.service_tier)
                    await self._publish_runtime_event(Fast(
                        on=tier != "default", tier=tier))
        elif method == "thread/status/changed":
            params = m.get("params") or {}
            status = params.get("status")
            if params.get("threadId") == self.thread_id and isinstance(status, dict):
                self.last_thread_status = _copy_thread_status(status)
                if self.last_thread_status["type"] in {"notLoaded", "systemError"}:
                    self._invalidate_direct_input()
        elif method == "account/rateLimits/updated":
            snapshot = (m.get("params") or {}).get("rateLimits")
            if isinstance(snapshot, dict):
                update = _copy_rate_limit_snapshot(snapshot)
                limit_id = update.get("limitId")
                merged = update
                if isinstance(limit_id, str) and limit_id:
                    previous = self.last_rate_limits_by_id.get(limit_id, {})
                    merged = _merge_rate_limit_snapshot(previous, update)
                    self.last_rate_limits_by_id[limit_id] = merged
                    while len(self.last_rate_limits_by_id) > _STATUS_RATE_LIMIT_MAX:
                        self.last_rate_limits_by_id.pop(next(iter(self.last_rate_limits_by_id)))
                current_id = (
                    self.last_rate_limits.get("limitId")
                    if isinstance(self.last_rate_limits, dict) else None)
                if self.last_rate_limits is None or not limit_id or current_id == limit_id:
                    self.last_rate_limits = _merge_rate_limit_snapshot(
                        self.last_rate_limits or {}, update)
                    merged = self.last_rate_limits
                event = _rate_limit_update_from_snapshot(merged)
                if event is not None:
                    await self._publish_runtime_event(event)
                    reached = _rate_limit_notice(event, self.thread_id)
                    if reached is not None:
                        await self._publish_runtime_event(reached)
        elif method == "thread/goal/updated":
            params = m.get("params") or {}
            if params.get("threadId") == self.thread_id:
                try:
                    goal = _sanitize_thread_goal(params.get("goal"), self.thread_id)
                except Exception as exc:
                    log.warning(
                        "invalid codex goal notification dropped",
                        error_type=type(exc).__name__,
                    )
                else:
                    raw_turn_id = params.get("turnId")
                    explicit_goal_update = (
                        "turnId" in params and raw_turn_id is None
                    )
                    turn_id = (
                        raw_turn_id
                        if isinstance(raw_turn_id, str) and raw_turn_id
                        else None
                    )
                    if self._is_superseded_goal_update(goal, turn_id):
                        log.warning(
                            "superseded codex goal notification ignored",
                            thread_id=self.thread_id,
                            incoming_status=goal.get("status"),
                        )
                        return
                    previous_objective = self._goal_objective_baseline
                    previous_goal_turn_id = self.last_goal_turn_id
                    objective = goal.get("objective")
                    created_at = goal.get("createdAt")
                    updated_at = goal.get("updatedAt")
                    objective_changed = bool(
                        isinstance(objective, str)
                        and objective
                        and objective != previous_objective
                        and (
                            self._goal_baseline_loaded
                            or (
                                isinstance(created_at, (int, float))
                                and not isinstance(created_at, bool)
                                and created_at == updated_at
                            )
                        )
                    )
                    self.last_goal = goal
                    if isinstance(objective, str) and objective:
                        self._goal_objective_baseline = objective
                        self._goal_baseline_loaded = True
                    self.goal_revision += 1
                    self._goal_status_baseline = goal.get("status")
                    self.last_goal_turn_id = turn_id
                    self._observe_goal_objective(
                        objective,
                        previous_objective=previous_objective,
                        turn_id=turn_id,
                        previous_turn_ids=(
                            {previous_goal_turn_id}
                            if previous_goal_turn_id is not None else set()
                        ),
                        authoritative=(
                            explicit_goal_update
                            or (
                                isinstance(previous_objective, str)
                                and isinstance(objective, str)
                                and previous_objective != objective
                            )
                        ),
                    )
                    if goal.get("status") != "active":
                        self._goal_prompt_candidate = None
                    else:
                        self._refresh_goal_prompt_candidate(objective)
                    if objective_changed and goal.get("status") == "active":
                        if self.last_goal_turn_id is not None:
                            self._goal_prompt_pending[
                                self.last_goal_turn_id
                            ] = objective
                            self._goal_prompt_pending.move_to_end(
                                self.last_goal_turn_id
                            )
                            while len(self._goal_prompt_pending) > 8:
                                self._goal_prompt_pending.popitem(last=False)
                            self._goal_prompt_candidate = None
                        else:
                            candidate = self._goal_prompt_candidate
                            if (
                                candidate is None
                                or candidate.objective != objective
                            ):
                                self._seed_goal_prompt_candidate(objective)
                    await self._publish_goal(goal)
        elif method == "thread/goal/cleared":
            params = m.get("params") or {}
            if params.get("threadId") == self.thread_id:
                self.last_goal = None
                self._goal_objective_baseline = None
                self._goal_status_baseline = None
                self._goal_baseline_loaded = True
                self._goal_prompt_pending.clear()
                self._goal_prompt_candidate = None
                self._goal_replacement_fence = None
                self.goal_revision += 1
                self.last_goal_turn_id = None
                await self._publish_goal(None)
        if method == "turn/completed":
            self._compaction_continuation_turn_id = None
            self.turn_active = False
            turn = (m.get("params") or {}).get("turn") or {}
            completed_turn_id = turn.get("id")
            if isinstance(completed_turn_id, str):
                self._goal_prompt_pending.pop(completed_turn_id, None)
            spontaneous_turn_id = self._spontaneous_turn_id
            if (
                spontaneous_turn_id is not None
                and (not completed_turn_id
                     or completed_turn_id == spontaneous_turn_id)
            ):
                completed_spontaneous_turn_id = spontaneous_turn_id
        if method in _HTTP_PROVIDER_PERSISTING_NOTIFICATIONS:
            await self._restore_http_provider_state()
        if self._turn_q is not None and _is_turn_queue_notification(method):
            queue = self._turn_q
            if not self._queue_managed_notification(
                managed_queue_message, managed_queue_raw_size,
            ):
                # Compatibility for narrow unit tests which inject an
                # asyncio.Queue directly instead of opening the live bridge.
                await queue.put(managed_queue_message)
                if method == "turn/completed":
                    await queue.put(None)
        elif (_is_turn_queue_notification(method)
              and self._spontaneous_turn_id is not None):
            self._queue_spontaneous_notification(m, raw_size)
        if completed_spontaneous_turn_id is not None:
            self._spontaneous_turn_id = None
            await self._publish_turn_lifecycle(
                "completed", completed_spontaneous_turn_id)
        if method == "turn/completed":
            completed_turn_id = _notification_turn_id(m)
            if completed_turn_id == self.turn_id:
                self.turn_id = None
            self._discard_managed_compaction_continuation()
            if (self._review_active
                    and completed_turn_id == self._review_outer_turn_id):
                self._clear_review_tracking()
            if completed_turn_id is not None:
                self._active_stream_turn_ids.clear()

    @staticmethod
    def _force_turn_sentinel(queue: Any, item: object = None) -> None:
        """Wake a consumer during disconnect even when the bounded queue is full."""
        if isinstance(queue, _SpontaneousNotificationQueue):
            # The reserved end slot never competes with live frames. An existing
            # authoritative terminal wins over EOF; otherwise one sentinel wakes
            # the consumer after its retained live tail drains.
            if queue.has_turn_completed():
                return
            queue.put_end_nowait(item)
            return
        try:
            offered = queue.put_nowait(item)
            if offered is False:
                clear = getattr(queue, "clear", None)
                if clear is not None:
                    clear()
                    queue.put_nowait(item)
        except asyncio.QueueFull:
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
            try:
                queue.put_nowait(item)
            except asyncio.QueueFull:
                pass

    async def _drain_stderr(self, proc: asyncio.subprocess.Process,
                            generation: int) -> None:
        try:
            while generation == self._generation and proc.stderr:
                line = await proc.stderr.readline()
                if not line:
                    break
                # Stderr can contain one frame-sized line. Its content is already
                # intentionally suppressed by the formatter, so avoid a redundant
                # multi-megabyte decode/copy just to redact it again.
                log.debug("codex stderr", bytes=len(line))
        except asyncio.CancelledError:
            pass


def _to_input(prompt, images=None, audio=None) -> list:
    """Build codex turn input: a text item + one localImage item per attached
    image path (verified codex reads localImage). `images` is a list of /tmp paths."""
    out = [{"type": "text", "text": prompt if isinstance(prompt, str) else str(prompt)}]
    for path in (images or []):
        out.append({"type": "localImage", "path": path})
    for path in (audio or []):
        out.append({"type": "localAudio", "path": path})
    return out


def _thread_id_of(res) -> Optional[str]:
    if isinstance(res, dict):
        th = res.get("thread")
        if isinstance(th, dict):
            return th.get("id") or th.get("sessionId")
        return res.get("threadId") or res.get("thread_id")
    return None


def _thread_id_of_notif(m: dict) -> Optional[str]:
    th = (m.get("params") or {}).get("thread")
    if isinstance(th, dict):
        return th.get("id") or th.get("sessionId")
    return None


_STATUS_WIRE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}$")
_THREAD_STATUSES = frozenset({"notLoaded", "idle", "systemError", "active"})
_THREAD_ACTIVE_FLAGS = frozenset({"waitingOnApproval", "waitingOnUserInput"})
_SESSION_SOURCES = frozenset({"cli", "vscode", "exec", "appServer", "unknown"})
_RATE_SCALAR_KEYS = (
    "limitId", "limitName", "planType", "rateLimitReachedType",
)
_RATE_WINDOW_KEYS = ("usedPercent", "resetsAt", "windowDurationMins")
_NOTICE_METHODS = frozenset({
    "warning",
    "guardianWarning",
    "configWarning",
    "deprecationNotice",
    "windows/worldWritableWarning",
})


def _sanitize_thread_goal(raw: Any, fallback_thread_id: Optional[str]) -> dict:
    """Copy the stable public goal contract and reject every unknown field.

    The app-server's experimental response may grow over time.  Constructing a
    fresh payload here (instead of returning ``raw``) ensures new fields never
    cross the remote boundary accidentally; ``ThreadGoal`` then enforces types,
    bounds, and the shared Claude/Codex contract.
    """
    if not isinstance(raw, dict):
        raise ValueError("goal must be an object")
    raw_thread_id = raw.get("threadId")
    thread_id = raw_thread_id if raw_thread_id is not None else fallback_thread_id
    if (not isinstance(thread_id, str)
            or not _STATUS_WIRE_ID.fullmatch(thread_id)
            or (fallback_thread_id is not None and thread_id != fallback_thread_id)):
        raise ValueError("goal thread id does not match the active thread")

    payload: dict[str, Any] = {
        "threadId": thread_id,
        "objective": raw.get("objective"),
        "status": raw.get("status"),
        "engine": "codex",
        "tokensUsed": raw.get("tokensUsed"),
        "timeUsedSeconds": raw.get("timeUsedSeconds"),
    }
    for key in ("tokenBudget", "createdAt", "updatedAt"):
        if key in raw:
            payload[key] = raw[key]
    return ThreadGoal.model_validate(payload).model_dump()


def _app_server_version(initialized: Any) -> Optional[str]:
    """Extract only the semantic version, never the full user-agent/codexHome."""
    if not isinstance(initialized, dict):
        return None
    user_agent = initialized.get("userAgent")
    if not isinstance(user_agent, str):
        return None
    match = re.search(r"(?<!\d)(\d+\.\d+\.\d+(?:[-+][A-Za-z0-9.-]+)?)", user_agent)
    return match.group(1)[:128] if match else None


def _bounded_string(value: Any, limit: int) -> Optional[str]:
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value[:limit] if value else None


def _safe_notice_thread_id(value: Any) -> Optional[str]:
    if isinstance(value, str) and _STATUS_WIRE_ID.fullmatch(value):
        return value
    return None


def _stable_notice_id(
    method: str, payload: dict[str, Any], *, recognized: bool = False,
) -> str:
    # Routing metadata may be unknown during initialize and appear on the same
    # warning later. Keep identity tied to user-visible content so that timing
    # difference cannot create a duplicate bar after thread/start.
    identity_payload = {
        key: value for key, value in payload.items() if key != "thread_id"
    }
    canonical = json.dumps(
        {"method": method, **identity_payload},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    prefix = "codex-notice-diagnostic-" if recognized else "codex-notice-"
    return f"{prefix}{hashlib.sha256(canonical).hexdigest()[:24]}"


def _recognized_notice(method: str, message: str) -> tuple[str, str] | None:
    """Map known native diagnostics to fixed public copy, never native text."""
    if method == "warning" and re.match(
        r"^This session was recorded with model `[^`\r\n]+`"
        r" but is resuming with `[^`\r\n]+`\.",
        message,
    ):
        return "恢复会话时更换了模型", "当前模型与此前记录的模型不同，可在模型选择器中确认。"
    if method == "configWarning":
        keys, separator, _hint = message.partition(
            ". If you want these settings to apply,",
        )
        if (separator
                and keys.startswith("Ignored unsupported project-local config keys in ")
                and "notify" in keys.rsplit(": ", 1)[-1].split(", ")):
            return "项目通知配置被忽略", "notify 需要配置在当前账号的用户级 config.toml。"
        if (message.startswith("Codex is ignoring ")
                and any(line.strip().endswith(": `mcp_servers.codex.type` is ignored.")
                        for line in message.splitlines()[1:])):
            return "MCP 配置项未识别", "Codex 忽略了 mcp_servers.codex.type，请核对当前版本的 MCP 配置。"
    return None


def _notice_from_notification(
    method: Any, params: Any, fallback_thread_id: Optional[str],
) -> Optional[Notice]:
    """Convert only the five official user-notice notifications.

    Each branch constructs a fresh allow-listed payload.  In particular,
    configWarning.details/range never leave this function, and the Windows
    warning samples only three bounded paths.
    """
    if method not in _NOTICE_METHODS or not isinstance(params, dict):
        return None
    raw_thread_id = params.get("threadId")
    thread_id = _safe_notice_thread_id(
        fallback_thread_id if raw_thread_id is None else raw_thread_id)
    severity = "warning"
    detail: Optional[str] = None

    if method == "warning":
        category = "runtime"
        title = "Codex 运行警告"
        message = _bounded_string(params.get("message"), _NOTICE_MESSAGE_MAX)
    elif method == "guardianWarning":
        category = "guardian"
        title = "Codex 安全守护提示"
        message = _bounded_string(params.get("message"), _NOTICE_MESSAGE_MAX)
    elif method == "configWarning":
        category = "config"
        title = "Codex 配置警告"
        message = _bounded_string(params.get("summary"), _NOTICE_MESSAGE_MAX)
        # Deliberately ignore details and range.  Only the bounded path joins the
        # public summary, as required by the remote privacy boundary.
        detail = _bounded_string(params.get("path"), _NOTICE_PATH_MAX)
    elif method == "deprecationNotice":
        category = "deprecation"
        severity = "info"
        title = "Codex 兼容性提示"
        message = _bounded_string(params.get("summary"), _NOTICE_MESSAGE_MAX)
        detail = _bounded_string(params.get("details"), _NOTICE_DETAIL_MAX)
    else:
        category = "security"
        title = "Codex 目录权限警告"
        samples = params.get("samplePaths")
        safe_paths: list[str] = []
        if isinstance(samples, list):
            for path in samples[:_NOTICE_PATH_SAMPLE_MAX]:
                safe_path = _bounded_string(path, _NOTICE_PATH_MAX)
                if safe_path is not None:
                    safe_paths.append(safe_path)
        extra = _nonnegative_int(params.get("extraCount")) or 0
        failed = params.get("failedScan") is True
        total = len(safe_paths) + extra
        if failed:
            message = "Codex 未能完整扫描可被所有用户写入的目录"
        elif total:
            message = f"Codex 检测到 {total} 个可被所有用户写入的目录"
        else:
            message = "Codex 检测到可被所有用户写入的目录"
        if safe_paths:
            detail = "\n".join(safe_paths)[:_NOTICE_DETAIL_MAX]

    if message is None:
        return None
    recognized = _recognized_notice(str(method), message)
    if recognized is not None:
        title, message = recognized
        detail = None
    public = {
        "severity": severity,
        "category": category,
        "title": title,
        "message": message,
        "detail": detail,
        "thread_id": thread_id,
    }
    return Notice(
        notice_id=_stable_notice_id(str(method), public, recognized=recognized is not None),
        **public,
    )


def _rate_limit_update_from_snapshot(snapshot: Any) -> Optional[RateLimitUpdate]:
    if not isinstance(snapshot, dict):
        return None
    sanitized = _sanitize_rate_limits({"rateLimits": snapshot})
    if not sanitized:
        return None
    limit = sanitized[0]
    payload = {
        "limit_id": limit.get("limit_id"),
        "name": limit.get("limit_name"),
        "plan_type": limit.get("plan_type"),
        "reached_type": limit.get("rate_limit_reached_type"),
        "primary": limit.get("primary"),
        "secondary": limit.get("secondary"),
    }
    if all(value is None for value in payload.values()):
        return None
    return RateLimitUpdate(**payload)


def _rate_limit_notice(
    update: RateLimitUpdate, thread_id: Optional[str],
) -> Optional[Notice]:
    if not update.reached_type:
        return None
    name = update.name or update.limit_id or "Codex"
    message = _bounded_string(f"{name} 已达到使用限额", _NOTICE_MESSAGE_MAX)
    assert message is not None
    public = {
        "severity": "warning",
        "category": "rate_limit",
        "title": "Codex 使用限额已达到",
        "message": message,
        "detail": update.reached_type,
        "thread_id": _safe_notice_thread_id(thread_id),
    }
    return Notice(
        notice_id=_stable_notice_id("rate_limit", public),
        **public,
    )


def _runtime_event_key(event: RuntimeEvent) -> str:
    if isinstance(event, Notice):
        return f"notice:{event.notice_id}"
    payload = event.model_dump(exclude={
        "v", "ts", "sid", "seq", "to", "route_id",
    })
    canonical = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")
    return f"rate:{hashlib.sha256(canonical).hexdigest()[:32]}"


def _nonnegative_int(value: Any) -> Optional[int]:
    if (isinstance(value, bool) or not isinstance(value, int) or value < 0
            or value > MAX_SAFE_WIRE_INTEGER):
        return None
    return value


def _sanitize_daily_usage_buckets(
    value: Any,
    *,
    today: Optional[date] = None,
) -> list[dict[str, Any]]:
    """Return the latest bounded, canonical Codex token-activity calendar.

    The service response is account data and may be absent on unsupported auth.
    Copy only real ISO calendar dates and JavaScript-safe nonnegative token
    counts. Duplicate dates collapse to the largest observed total so response
    ordering cannot make a newer aggregate regress.
    """
    if not isinstance(value, list):
        return []
    window_end = today or date.today()
    window_start = window_end - timedelta(days=MAX_STATUS_USAGE_BUCKETS - 1)
    if len(value) > _STATUS_USAGE_BUCKET_SCAN_MAX:
        half = _STATUS_USAGE_BUCKET_SCAN_MAX // 2
        candidates = [*value[:half], *value[-half:]]
    else:
        candidates = value

    by_date: dict[str, int] = {}
    for raw in candidates:
        if not isinstance(raw, dict):
            continue
        start_date = raw.get("startDate")
        tokens = _nonnegative_int(raw.get("tokens"))
        if (
            not isinstance(start_date, str)
            or len(start_date) != 10
            or tokens is None
            or tokens > MAX_SAFE_WIRE_INTEGER
        ):
            continue
        try:
            parsed = date.fromisoformat(start_date)
        except ValueError:
            continue
        if (
            parsed.isoformat() != start_date
            or parsed < window_start
            or parsed > window_end
        ):
            continue
        by_date[start_date] = max(tokens, by_date.get(start_date, 0))

    dates = sorted(by_date)[-MAX_STATUS_USAGE_BUCKETS:]
    return [
        {"start_date": start_date, "tokens": by_date[start_date]}
        for start_date in dates
    ]


def _status_error_message(error: BaseException) -> str:
    """Map arbitrary provider/app-server errors to a bounded non-sensitive label."""
    if isinstance(error, (asyncio.TimeoutError, TimeoutError)):
        return "app-server request timed out"
    text = str(error)[:1024].lower()
    if "-32601" in text or "method not found" in text or "unsupported" in text:
        return "unsupported by this Codex app-server"
    if (
        "chatgpt authentication required" in text
        or any(token in text for token in ("401", "403", "unauthorized", "not logged"))
    ):
        return "unavailable for the current account"
    return "app-server request failed"


def _provider_error_diagnostic(params: Any) -> dict[str, Any]:
    """Extract non-sensitive provider failure fields for operator logs.

    The full app-server error can contain account, endpoint or connector data.
    Keep only retry state, an HTTP status and a coarse failure class so future
    upstream incidents are attributable without copying provider text to disk.
    """
    public = params if isinstance(params, dict) else {}
    error = public.get("error") if isinstance(public.get("error"), dict) else {}
    message = error.get("message") if isinstance(error.get("message"), str) else ""
    details = (error.get("additionalDetails")
               if isinstance(error.get("additionalDetails"), str) else "")
    combined = (message + " " + details)[:8192].lower()
    status_match = re.search(r"\b([45]\d\d)\b", combined)
    status = int(status_match.group(1)) if status_match else None
    info = error.get("codexErrorInfo")
    if isinstance(info, dict):
        disconnected = info.get("responseStreamDisconnected")
        if isinstance(disconnected, dict):
            candidate = disconnected.get("httpStatusCode")
            if isinstance(candidate, int) and 400 <= candidate <= 599:
                status = candidate
    if status in {401, 403}:
        category = "authentication"
    elif status == 429:
        category = "rate_limit"
    elif isinstance(status, int) and status >= 500:
        category = "upstream_server"
    elif "timeout" in combined or "timed out" in combined:
        category = "timeout"
    elif any(token in combined for token in (
        "connect", "network", "dns", "tls", "stream disconnected",
    )):
        category = "connection"
    else:
        category = "provider"
    return {
        "will_retry": bool(public.get("willRetry")),
        "category": category,
        "http_status": status,
    }


def _append_status_error(errors: list[str], component: str,
                         message: str) -> None:
    prefix = f"{component}:"
    if not any(item.startswith(prefix) for item in errors):
        errors.append(f"{component}: {message}")


def _copy_thread_status(status: dict) -> dict:
    status_type = status.get("type")
    if status_type not in _THREAD_STATUSES:
        return {"type": "unknown", "activeFlags": []}
    flags = status.get("activeFlags") if status_type == "active" else []
    return {
        "type": status_type,
        "activeFlags": [
            flag for flag in (flags if isinstance(flags, list) else [])
            if flag in _THREAD_ACTIVE_FLAGS
        ][:8],
    }


def _sanitize_thread(raw: dict, *, fallback_id: str,
                     fallback_cwd: Optional[str], fallback_status: Optional[dict]) -> dict:
    raw_id = raw.get("id")
    thread_id = raw_id if (
        isinstance(raw_id, str) and _STATUS_WIRE_ID.fullmatch(raw_id)
    ) else fallback_id
    raw_session_id = raw.get("sessionId")
    session_id = raw_session_id if (
        isinstance(raw_session_id, str) and _STATUS_WIRE_ID.fullmatch(raw_session_id)
    ) else None
    raw_status = raw.get("status")
    status = _copy_thread_status(raw_status) if isinstance(raw_status, dict) else (
        fallback_status or {"type": "unknown", "activeFlags": []})

    source = raw.get("source")
    if isinstance(source, str):
        source = source if source in _SESSION_SOURCES else "unknown"
    elif isinstance(source, dict) and "custom" in source:
        source = "custom"
    elif isinstance(source, dict) and "subAgent" in source:
        source = "subAgent"
    else:
        source = None

    cwd = _bounded_string(raw.get("cwd") or fallback_cwd, 4096)
    return {
        "thread_id": thread_id,
        "session_id": session_id,
        "cwd": cwd,
        "source": source,
        "cli_version": _bounded_string(raw.get("cliVersion"), 128),
        "status": status.get("type", "unknown"),
        "active_flags": status.get("activeFlags", []),
        "ephemeral": raw.get("ephemeral") if isinstance(raw.get("ephemeral"), bool) else None,
        "created_at": _nonnegative_int(raw.get("createdAt")),
        "updated_at": _nonnegative_int(raw.get("updatedAt")),
    }


def _approval_policy_name(value: Any) -> Optional[str]:
    if isinstance(value, str):
        return _bounded_string(value, 64)
    if isinstance(value, dict) and isinstance(value.get("granular"), dict):
        return "granular"
    return None


def _copy_granular_approval(value: Any) -> Optional[dict[str, Any]]:
    """Copy the bounded 0.144.1 granular approval shape, or reject it."""
    if not isinstance(value, dict) or not isinstance(value.get("granular"), dict):
        return None
    raw = value["granular"]
    required = ("mcp_elicitations", "rules", "sandbox_approval")
    if any(not isinstance(raw.get(key), bool) for key in required):
        return None
    copied = {key: raw[key] for key in required}
    for key in ("request_permissions", "skill_approval"):
        if isinstance(raw.get(key), bool):
            copied[key] = raw[key]
    return {"granular": copied}


def _copy_rate_limit_snapshot(snapshot: dict) -> dict:
    """Copy only display-safe rate fields used by StatusReport."""
    copied: dict[str, Any] = {}
    for key in _RATE_SCALAR_KEYS:
        value = snapshot.get(key)
        if isinstance(value, str):
            copied[key] = value[:256]
    for key in ("primary", "secondary"):
        window = snapshot.get(key)
        if not isinstance(window, dict):
            continue
        safe_window: dict[str, int] = {}
        for window_key in _RATE_WINDOW_KEYS:
            value = _nonnegative_int(window.get(window_key))
            if value is not None:
                safe_window[window_key] = value
        if safe_window:
            copied[key] = safe_window
    return copied


def _merge_rate_limit_snapshot(previous: dict, update: dict) -> dict:
    """Merge a sparse notification without treating null as field deletion."""
    merged = _copy_rate_limit_snapshot(previous)
    for key, value in _copy_rate_limit_snapshot(update).items():
        if key in {"primary", "secondary"} and isinstance(value, dict):
            window = merged.get(key)
            merged[key] = {
                **(window if isinstance(window, dict) else {}),
                **value,
            }
        elif value is not None:
            merged[key] = value
    return merged


def _sanitize_rate_window(window: Any) -> Optional[dict]:
    if not isinstance(window, dict):
        return None
    out = {
        "used_percent": _nonnegative_int(window.get("usedPercent")),
        "resets_at": _nonnegative_int(window.get("resetsAt")),
        "window_duration_mins": _nonnegative_int(window.get("windowDurationMins")),
    }
    return out if any(value is not None for value in out.values()) else None


def _sanitize_rate_limits(response: dict) -> list[dict]:
    entries: list[dict] = []
    seen: set[str] = set()
    raw_by_id = response.get("rateLimitsByLimitId")
    if isinstance(raw_by_id, dict):
        for map_id, snapshot in list(raw_by_id.items())[:_STATUS_RATE_LIMIT_MAX]:
            if not isinstance(snapshot, dict):
                continue
            copied = _copy_rate_limit_snapshot(snapshot)
            if not copied.get("limitId") and isinstance(map_id, str):
                copied["limitId"] = map_id[:128]
            limit_id = copied.get("limitId")
            if isinstance(limit_id, str):
                seen.add(limit_id)
            entries.append(copied)
    single = response.get("rateLimits")
    if isinstance(single, dict):
        copied = _copy_rate_limit_snapshot(single)
        limit_id = copied.get("limitId")
        if not isinstance(limit_id, str) or limit_id not in seen:
            entries.append(copied)

    out: list[dict] = []
    for snapshot in entries[:_STATUS_RATE_LIMIT_MAX]:
        out.append({
            "limit_id": _bounded_string(snapshot.get("limitId"), 128),
            "limit_name": _bounded_string(snapshot.get("limitName"), 256),
            "plan_type": _bounded_string(snapshot.get("planType"), 128),
            "rate_limit_reached_type": _bounded_string(
                snapshot.get("rateLimitReachedType"), 128),
            "primary": _sanitize_rate_window(snapshot.get("primary")),
            "secondary": _sanitize_rate_window(snapshot.get("secondary")),
        })
    return out


def _sanitize_rate_limit_reset_credits(value: Any) -> Optional[dict]:
    """Copy only the bounded earned-reset-credit account surface.

    Paid credit balances and spend controls live beside this payload upstream
    and are deliberately not inspected here. Opaque ids are never truncated:
    an oversized id drops its detail row so it cannot redeem a different item.
    """
    if not isinstance(value, dict):
        return None
    available_count = _nonnegative_int(value.get("availableCount"))
    if available_count is None:
        return None
    raw_credits = value.get("credits")
    if raw_credits is not None and not isinstance(raw_credits, list):
        return None
    credits = None
    if isinstance(raw_credits, list):
        credits = []
        for raw in raw_credits[:MAX_STATUS_RESET_CREDITS]:
            if not isinstance(raw, dict):
                continue
            credit_id = raw.get("id")
            granted_at = _nonnegative_int(raw.get("grantedAt"))
            if (
                not isinstance(credit_id, str)
                or not 1 <= len(credit_id) <= 512
                or granted_at is None
                or granted_at > MAX_SAFE_WIRE_TIMESTAMP_SECONDS
            ):
                continue
            expires_at = raw.get("expiresAt")
            if expires_at is not None:
                expires_at = _nonnegative_int(expires_at)
                if (
                    expires_at is None
                    or expires_at > MAX_SAFE_WIRE_TIMESTAMP_SECONDS
                ):
                    continue
            reset_type = raw.get("resetType")
            if reset_type not in {"codexRateLimits", "unknown"}:
                reset_type = "unknown"
            status = raw.get("status")
            if status not in {
                "available", "redeeming", "redeemed", "unknown",
            }:
                status = "unknown"
            credits.append({
                "id": credit_id,
                "granted_at": granted_at,
                "expires_at": expires_at,
                "reset_type": reset_type,
                "status": status,
                "title": _bounded_string(raw.get("title"), 256),
                "description": _bounded_string(
                    raw.get("description"), 2048),
            })
    return {"available_count": available_count, "credits": credits}
