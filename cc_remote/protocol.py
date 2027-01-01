"""Wire protocol between client <-> relay <-> wrapper.

One JSON object per WebSocket text frame. Common envelope fields on every
message: `v` (protocol version), `type`, `ts`, optional `sid` (cc session id
once known), optional `seq` (monotonic per-session int assigned by the wrapper
to every downstream event; absent on command messages). Auth is NOT in the
envelope: wrappers use a Bearer header and browser clients use an HttpOnly
cookie at WS upgrade; neither credential is logged.

Discriminated by `type`. `extra="forbid"` so unknown fields fail fast.
"""
from __future__ import annotations

import json
import re
import time
from typing import Annotated, Any, Literal, Optional, Union

from typing_extensions import NotRequired, TypedDict

from pydantic import (
    AfterValidator, BaseModel, ConfigDict, Field, StringConstraints, ValidationError,
    PrivateAttr, model_validator,
)

from cc_remote.attachments import (
    ARTIFACT_PREVIEW_MAX_BYTES,
    MAX_ATTACHMENT_COUNT,
    MAX_FILENAME_BYTES,
    MAX_SINGLE_ATTACHMENT_BYTES,
)

PROTOCOL_VERSION = 109

# Codex Desktop renders a 53-week daily token-activity calendar. Keep the wire
# payload to that same bounded window so an account response can never turn a
# one-shot status frame into an unbounded relay/browser allocation.
MAX_STATUS_USAGE_BUCKETS = 53 * 7
MAX_STATUS_RESET_CREDITS = 32
MAX_SAFE_WIRE_INTEGER = 9_007_199_254_740_991
MAX_SAFE_WIRE_TIMESTAMP_SECONDS = MAX_SAFE_WIRE_INTEGER // 1000
MAX_BACKGROUND_PROCESS_ITEMS = 64
MAX_BACKGROUND_PROCESS_SUMMARY_CHARS = 8 * 1024
MAX_BACKGROUND_PROCESS_COMMAND_CHARS = 16 * 1024
MAX_BACKGROUND_PROCESS_CWD_CHARS = 4 * 1024

State = Literal["idle", "running", "interrupting", "draining"]
Engine = Literal["claude", "codex", "dsh", "antigravity"]
Space = Literal["code", "work"]
RestoreMode = Literal["conversation", "files", "both"]
RestoreOutcome = Literal["succeeded", "failed", "skipped"]
AssistantChannel = Literal["unknown", "thinking", "commentary", "final"]
ToolCategory = Literal[
    "tool", "command", "file", "mcp", "agent", "server_tool", "web_search",
]
ProcessKind = Literal[
    "reasoning", "plan", "command", "file_change", "mcp", "agent", "hook",
    "server_tool", "web_search", "task", "terminal", "model", "safety",
    "diff", "compaction",
]
ProcessPhase = Literal["start", "update", "end", "snapshot"]
ProcessStatus = Literal[
    "pending", "running", "succeeded", "failed", "declined", "cancelled",
    "interrupted", "unknown",
]
ProcessAppendTarget = Literal["summary", "detail", "output", "diff", "progress"]
CodexThreadStatus = Literal["notLoaded", "idle", "systemError", "active"]
EffortLevel = Literal[
    "none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra", "persistent",
]
AutoCompactMode = Literal["inherit", "auto", "custom"]
AutoCompactPhase = Literal[
    "stable", "waiting_terminal", "compacting", "reconnecting", "blocked",
]
PermissionMode = Literal[
    "default", "acceptEdits", "plan", "auto", "bypassPermissions",
    "never", "on-request", "untrusted",
]
CollaborationModeName = Literal["default", "plan"]
WebSearchMode = Literal["cached", "live"]
ControlMode = Literal[
    "remote", "codex_shared", "claude_broker", "external_cli",
    "agent_view", "desktop",
]
WriteState = Literal[
    "writable", "read_only", "takeover_pending", "input_busy",
]
ModelName = Annotated[str, StringConstraints(min_length=1, max_length=256)]
PermissionProfileId = Annotated[
    str, StringConstraints(min_length=1, max_length=256),
]
WireId = Annotated[
    str,
    StringConstraints(
        min_length=1,
        max_length=128,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._:@-]*$",
    ),
]
ResetCreditId = Annotated[
    str, StringConstraints(min_length=1, max_length=512),
]
RateLimitResetOutcome = Literal[
    "reset", "nothingToReset", "noCredit", "alreadyRedeemed", "unknown",
]

MAX_ENCODED_ATTACHMENT_CHARS = ((MAX_SINGLE_ATTACHMENT_BYTES + 2) // 3) * 4
MAX_QUERY_QUEUE_ITEMS = 32
MAX_QUERY_QUEUE_BYTES = 64 * 1024 * 1024
MAX_QUERY_QUEUE_PREVIEW_CHARS = 512
MIN_AUTO_COMPACT_TOKENS = 100_000
MAX_AUTO_COMPACT_TOKENS = 1_000_000
ASK_QUESTION_MAX_CHARS = 16 * 1024
ASK_OPTION_LABEL_MAX_CHARS = 512
ASK_OPTION_DESCRIPTION_MAX_CHARS = 2 * 1024
ASK_ANSWER_MAX_CHARS = 4 * 1024
ASK_OPTION_MIN_COUNT = 2
ASK_OPTION_MAX_COUNT = 5
ASK_QUESTION_MAX_COUNT = 4
FILE_PREVIEW_MAX_BYTES = 512 * 1024
PREVIEW_ASSET_MAX_BYTES = 4 * 1024 * 1024
MAX_ENCODED_PREVIEW_ASSET_CHARS = ((PREVIEW_ASSET_MAX_BYTES + 2) // 3) * 4
MAX_ENCODED_ARTIFACT_PREVIEW_CHARS = ((ARTIFACT_PREVIEW_MAX_BYTES + 2) // 3) * 4


def _valid_attachment_filename(value: str) -> str:
    try:
        encoded = value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError("attachment filename must be valid UTF-8") from exc
    if len(encoded) > MAX_FILENAME_BYTES:
        raise ValueError(
            f"attachment filename exceeds {MAX_FILENAME_BYTES} UTF-8 bytes")
    return value


def _valid_preview_content(value: str) -> str:
    try:
        encoded = value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError("file content must be valid UTF-8") from exc
    if len(encoded) > FILE_PREVIEW_MAX_BYTES:
        raise ValueError(
            f"file content exceeds {FILE_PREVIEW_MAX_BYTES} UTF-8 bytes")
    return value


AttachmentFilename = Annotated[
    str,
    StringConstraints(min_length=1, max_length=MAX_FILENAME_BYTES),
    AfterValidator(_valid_attachment_filename),
]
AttachmentData = Annotated[
    str,
    StringConstraints(min_length=1, max_length=MAX_ENCODED_ATTACHMENT_CHARS),
]
AskQuestionText = Annotated[
    str, StringConstraints(min_length=1, max_length=ASK_QUESTION_MAX_CHARS),
]
AskOptionLabel = Annotated[
    str, StringConstraints(min_length=1, max_length=ASK_OPTION_LABEL_MAX_CHARS),
]
AskOptionDescription = Annotated[
    str, StringConstraints(max_length=ASK_OPTION_DESCRIPTION_MAX_CHARS),
]
AskAnswerText = Annotated[
    str, StringConstraints(min_length=1, max_length=ASK_ANSWER_MAX_CHARS),
]
AskAnswer = Union[
    AskAnswerText,
    Annotated[
        list[AskAnswerText],
        Field(min_length=1, max_length=ASK_OPTION_MAX_COUNT),
    ],
]
PreviewPath = Annotated[
    str, StringConstraints(min_length=1, max_length=4096),
]
PreviewContent = Annotated[
    str,
    StringConstraints(max_length=FILE_PREVIEW_MAX_BYTES),
    AfterValidator(_valid_preview_content),
]
FileRevision = Annotated[
    str, StringConstraints(min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$"),
]
FileMtimeNs = Annotated[
    str, StringConstraints(min_length=1, max_length=20, pattern=r"^[0-9]+$"),
]
PreviewAssetData = Annotated[
    str, StringConstraints(min_length=1, max_length=MAX_ENCODED_PREVIEW_ASSET_CHARS),
]
ArtifactPreviewData = Annotated[
    str, StringConstraints(min_length=1, max_length=MAX_ENCODED_ARTIFACT_PREVIEW_CHARS),
]
StatusErrorText = Annotated[
    str, StringConstraints(min_length=1, max_length=384),
]
NoticeTitle = Annotated[
    str, StringConstraints(min_length=1, max_length=256),
]
NoticeMessage = Annotated[
    str, StringConstraints(min_length=1, max_length=2 * 1024),
]
NoticeDetail = Annotated[
    str, StringConstraints(min_length=1, max_length=4 * 1024),
]
NoticeSeverity = Literal["info", "warning"]
NoticeCategory = Literal[
    "runtime", "guardian", "config", "deprecation", "security", "rate_limit",
]
GoalStatus = Literal[
    "active", "paused", "blocked", "usageLimited", "budgetLimited", "complete",
]


class QueryImage(TypedDict):
    """Strict image attachment shape; validation returns a plain ``dict``."""

    __pydantic_config__ = ConfigDict(extra="forbid")
    media_type: Literal["image/png", "image/jpeg", "image/jpg", "image/webp"]
    data: AttachmentData


class ConversationImageRef(TypedDict):
    """Payload-free locator for one user image in materialized history."""

    __pydantic_config__ = ConfigDict(extra="forbid")
    image_id: WireId
    media_type: Literal["image/png", "image/jpeg", "image/jpg", "image/webp"]
    width: int
    height: int
    byte_size: int


class QueryFile(TypedDict):
    """Strict uploaded-file shape; validation returns a plain ``dict``."""

    __pydantic_config__ = ConfigDict(extra="forbid")
    filename: AttachmentFilename
    data: AttachmentData


ChatMediaType = Literal[
    "audio/wav", "audio/mpeg", "audio/mp4", "audio/ogg", "audio/webm", "video/mp4", "video/webm",
    "video/quicktime",
]
ChatMediaId = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")]
ChatMediaSize = Annotated[int, Field(ge=1, le=512 * 1024 * 1024)]


class _ChatAttachment(TypedDict):
    __pydantic_config__ = ConfigDict(extra="forbid")
    filename: AttachmentFilename
    data: NotRequired[AttachmentData]
    upload_id: NotRequired[ChatMediaId]
    media_type: NotRequired[ChatMediaType]
    size: NotRequired[ChatMediaSize]


def _check_chat_attachment(file: _ChatAttachment) -> _ChatAttachment:
    inline = "data" in file
    if inline == ("upload_id" in file) or inline and ("media_type" in file or "size" in file):
        raise ValueError("expected inline data or one uploaded media reference")
    return file


ChatAttachment = Annotated[_ChatAttachment, AfterValidator(_check_chat_attachment)]


class UserFileMeta(TypedDict):
    __pydantic_config__ = ConfigDict(extra="forbid")
    filename: AttachmentFilename
    media_id: NotRequired[ChatMediaId]
    media_type: NotRequired[ChatMediaType]
    size: NotRequired[ChatMediaSize]


class AskOption(TypedDict):
    __pydantic_config__ = ConfigDict(extra="forbid")
    label: AskOptionLabel
    ds: NotRequired[AskOptionDescription]


class PlanEntry(TypedDict):
    __pydantic_config__ = ConfigDict(extra="forbid")
    step: Annotated[str, StringConstraints(min_length=1, max_length=16 * 1024)]
    status: Literal["pending", "inProgress", "completed"]


def _attachment_count(images, files) -> int:
    return len(images or ()) + len(files or ())

# Error codes
ERR_BUSY = "busy"
ERR_NOT_RUNNING = "not_running"
ERR_DRAIN_TIMEOUT = "drain_timeout"
ERR_CC_CRASH = "cc_crash"
ERR_BAD_PROMPT = "bad_prompt"
ERR_PROTOCOL = "protocol"
ERR_INTERNAL = "internal"
ERR_INVALID_CWD = "invalid_cwd"
ERR_WRAPPER_OFFLINE = "wrapper_offline"
ERR_WRAPPER_ALREADY_CONNECTED = "wrapper_already_connected"
ERR_AUTH = "auth"
ERR_FORK_RECONCILING = "fork_reconciling"
ERR_NOT_STEERABLE = "not_steerable"
ERR_STEER_UNKNOWN = "steer_outcome_unknown"
ERR_QUEUE_FULL = "queue_full"


class _Base(BaseModel):
    model_config = ConfigDict(extra="forbid")
    v: int = PROTOCOL_VERSION
    ts: float = Field(default_factory=time.time)
    sid: Optional[WireId] = None
    seq: Optional[int] = None
    # `to` routes a frame to a single client (by client_id) instead of
    # broadcasting. Used for per-client replay frames; null = broadcast.
    to: Optional[WireId] = None
    # Relay-generated WebSocket generation for connection-bound reads. The
    # relay drops echoes after the client has reconnected onto another socket.
    route_id: Optional[WireId] = None
    # Relay-authenticated browser-account identity. Unlike ``client_id`` this
    # survives page reloads and is shared by independent tabs signed in as the
    # same relay user. The relay always replaces client-supplied values.
    owner_id: Optional[WireId] = None


class _Command(_Base):
    """Reliable client command envelope (hello and heartbeat are excluded).

    The relay overwrites ``client_id`` with the identity bound by client hello;
    ``cmd_id`` remains stable across WebSocket reconnect retries.
    """
    cmd_id: Optional[WireId] = None
    client_id: Optional[WireId] = None


# ---- client -> wrapper (via relay); no seq ----

# Reserved on client Hello/Ping only. Old clients omit sid, and the relay
# normalizes missing and null fields alike. Keep this a valid WireId so
# existing relays can forward an explicitly empty view without a new field.
EMPTY_VIEW_SID = "view:none"


class Hello(_Base):
    """First frame after upgrade. `role` distinguishes client vs wrapper.

    Client role sends `client_id` (for routed frames). A session with no supplied
    cursor gets one lightweight Snapshot; a named `cursors[sid]` receives only
    the missing live ring tail (`seq > cursor`). `last_seq` is the legacy focused-
    session form. Authoritative history remains an on-demand GetHistory transcript
    read. Wrapper role announces its cc session id, current state, and ring bounds.
    """
    type: Literal["hello"] = "hello"
    role: Literal["client", "wrapper"]
    client_id: Optional[WireId] = None  # client
    machine_id: Optional[WireId] = None  # relay route; wrapper identity
    last_seq: Optional[int] = None  # client (legacy: focused session only)
    discover_engines: Optional[bool] = Field(default=None, exclude_if=lambda value: value is None)  # client
    cursors: Optional[dict[WireId, int]] = None  # client: per-session last_seq for multi-session catch-up
    generations: Optional[dict[WireId, WireId]] = None  # client: wrapper generation paired with each cursor
    cc_session_id: Optional[WireId] = None  # wrapper
    wrapper_generation: Optional[WireId] = None  # wrapper process lifetime id
    state: Optional[State] = None  # wrapper
    buffer_head_seq: Optional[int] = None  # wrapper
    buffer_tail_seq: Optional[int] = None  # wrapper

    @model_validator(mode="after")
    def bounded_cursors(self):
        if self.cursors is not None:
            if len(self.cursors) > 128:
                raise ValueError("hello cursors exceed 128 sessions")
            if any(seq < 0 for seq in self.cursors.values()):
                raise ValueError("hello cursors must be non-negative")
        if self.generations is not None and len(self.generations) > 128:
            raise ValueError("hello generations exceed 128 sessions")
        return self


class Query(_Command):
    type: Literal["query"] = "query"
    prompt: str = Field(max_length=2 * 1024 * 1024)
    msg_id: WireId
    images: Optional[list[QueryImage]] = Field(default=None, max_length=MAX_ATTACHMENT_COUNT)
    files: Optional[list[ChatAttachment]] = Field(default=None, max_length=MAX_ATTACHMENT_COUNT)
    # `queue` and `replace` transfer ownership to the always-on wrapper
    # immediately. The wrapper starts them after the active turn reaches its
    # authoritative terminal boundary, even if every browser has disconnected.
    delivery: Literal["immediate", "queue", "replace"] = "immediate"

    @model_validator(mode="after")
    def bounded_attachment_count(self):
        if _attachment_count(self.images, self.files) > MAX_ATTACHMENT_COUNT:
            raise ValueError(
                f"query attachments exceed {MAX_ATTACHMENT_COUNT} items")
        if self.delivery != "immediate" and (
            not self.sid or not self.cmd_id or not self.client_id
        ):
            raise ValueError(
                "deferred query requires sid, cmd_id, and client_id")
        return self


class CancelQueuedQuery(_Command):
    """Cancel one wrapper-owned query before it starts."""

    type: Literal["cancel_queued_query"] = "cancel_queued_query"
    sid: WireId
    msg_id: WireId
    cmd_id: WireId
    client_id: WireId


class ReorderQueuedQueries(_Command):
    """Compare-and-swap the server queue order without resubmitting prompts."""

    type: Literal["reorder_queued_queries"] = "reorder_queued_queries"
    sid: WireId
    cmd_id: WireId
    client_id: WireId
    expected: list[WireId] = Field(max_length=MAX_QUERY_QUEUE_ITEMS)
    order: list[WireId] = Field(max_length=MAX_QUERY_QUEUE_ITEMS)

    @model_validator(mode="after")
    def permutation(self):
        if (len(set(self.expected)) != len(self.expected)
                or len(set(self.order)) != len(self.order)
                or set(self.expected) != set(self.order)):
            raise ValueError("queue order must be a unique permutation")
        return self


class GetQueuedQuery(_Command):
    """Read one wrapper-owned query without putting its payload in the ring."""

    type: Literal["get_queued_query"] = "get_queued_query"
    sid: WireId
    msg_id: WireId
    cmd_id: WireId
    client_id: WireId


class QueuedQueryDetail(_Base):
    """Private, on-demand full prompt for one queued query."""

    type: Literal["queued_query_detail"] = "queued_query_detail"
    sid: WireId
    msg_id: WireId
    request_id: WireId
    prompt: Optional[str] = Field(default=None, max_length=2 * 1024 * 1024)
    kind: Optional[Literal["queue", "replace"]] = None
    image_count: int = Field(default=0, ge=0, le=MAX_ATTACHMENT_COUNT)
    file_count: int = Field(default=0, ge=0, le=MAX_ATTACHMENT_COUNT)
    error: Optional[str] = Field(default=None, max_length=4096)


class UpdateQueuedQuery(_Command):
    """Replace only the prompt of one queued query, preserving attachments."""

    type: Literal["update_queued_query"] = "update_queued_query"
    sid: WireId
    msg_id: WireId
    prompt: str = Field(max_length=2 * 1024 * 1024)
    cmd_id: WireId
    client_id: WireId


class QueuedQueryUpdated(_Base):
    """Private result for one atomic queued-query edit."""

    type: Literal["queued_query_updated"] = "queued_query_updated"
    sid: WireId
    msg_id: WireId
    request_id: WireId
    updated: bool
    error: Optional[str] = Field(default=None, max_length=4096)


class QueuedQueryInfo(BaseModel):
    """Payload-bounded queue projection safe to replay to browsers."""

    model_config = ConfigDict(extra="forbid")
    msg_id: WireId
    kind: Literal["queue", "replace"]
    prompt_preview: str = Field(max_length=MAX_QUERY_QUEUE_PREVIEW_CHARS)
    image_count: int = Field(ge=0, le=MAX_ATTACHMENT_COUNT)
    file_count: int = Field(ge=0, le=MAX_ATTACHMENT_COUNT)
    retained_bytes: int = Field(ge=0, le=MAX_QUERY_QUEUE_BYTES)
    error: Optional[str] = Field(default=None, max_length=4096)


QueuedQueryWaitReason = Literal["claude_background_tasks"]


class QueryQueueState(_Base):
    """Authoritative per-session wrapper queue in execution order."""

    type: Literal["query_queue"] = "query_queue"
    items: list[QueuedQueryInfo] = Field(
        default_factory=list, max_length=MAX_QUERY_QUEUE_ITEMS)
    wait_reason: Optional[QueuedQueryWaitReason] = Field(
        default=None, exclude_if=lambda value: value is None)
    # The queue bound is wrapper-global, not per session.  Browsers need the
    # authoritative aggregate because prompt previews intentionally omit almost
    # all retained bytes (especially base64 attachment bodies).
    total_count: int = Field(ge=0, le=MAX_QUERY_QUEUE_ITEMS)
    total_bytes: int = Field(ge=0, le=MAX_QUERY_QUEUE_BYTES)


class Steer(_Command):
    """Append input to the active engine turn without interrupting it."""
    type: Literal["steer"] = "steer"
    # Steer has no pre-v21 compatibility form. Requiring the reliable identity
    # prevents an ACK-lost retry from appending the same instruction twice.
    cmd_id: WireId
    client_id: WireId
    # Steer is new in v21 and has no legacy focused-session form. Requiring the
    # target prevents a delayed command from falling through to a newer focus.
    sid: WireId
    prompt: str = Field(max_length=2 * 1024 * 1024)
    msg_id: WireId
    images: Optional[list[QueryImage]] = Field(
        default=None, max_length=MAX_ATTACHMENT_COUNT)
    files: Optional[list[ChatAttachment]] = Field(
        default=None, max_length=MAX_ATTACHMENT_COUNT)

    @model_validator(mode="after")
    def bounded_attachment_count(self):
        if _attachment_count(self.images, self.files) > MAX_ATTACHMENT_COUNT:
            raise ValueError(
                f"steer attachments exceed {MAX_ATTACHMENT_COUNT} items")
        return self


class Interrupt(_Command):
    type: Literal["interrupt"] = "interrupt"


class StopBackgroundAgent(_Command):
    """One specific live Claude child. Never fall back to session interrupt."""
    type: Literal["stop_background_agent"] = "stop_background_agent"
    sid: WireId
    cmd_id: WireId
    run_id: WireId
    stop_id: WireId


class Takeover(_Command):
    """client -> wrapper: explicitly release a terminal read-only lock."""
    type: Literal["takeover"] = "takeover"
    sid: WireId
    # v5 introduced takeover as an at-most-once ownership mutation. Unlike
    # legacy commands, it has no compatibility reason to allow an unreliable
    # envelope that can bypass wrapper deduplication.
    cmd_id: WireId


class TakeoverState(_Base):
    """wrapper -> clients: transient status for an active-turn takeover intent.

    This is a control frame, not transcript narrative, so it is never seq'd or
    replayed after the intent has completed or been cancelled.
    """
    type: Literal["takeover_state"] = "takeover_state"
    pending: bool
    message: Optional[str] = Field(default=None, max_length=4096)


class SessionControl(_Base):
    """Authoritative, revisioned control state for one session.

    ``control_mode`` says which surface currently coordinates the session;
    ``write_state`` independently says whether the Web composer may write.
    Consumers must accept only increasing revisions. An equal revision is
    idempotent only when every control field is unchanged.

    ``can_takeover`` advertises that a migration action can be shown. It is a
    capability hint, not proof that a takeover command has already been
    authorized or completed.
    """

    type: Literal["session_control"] = "session_control"
    control_mode: ControlMode
    write_state: WriteState
    terminal_attached: bool
    reason: Optional[str] = Field(default=None, max_length=4096)
    # Wrapper lifetime that owns the numeric revision. A new generation starts
    # a fresh revision epoch; generation-less values exist only for the short
    # v15 migration window and never overwrite generation-bound control.
    generation: Optional[WireId] = None
    revision: int = Field(ge=0, le=9_007_199_254_740_991)
    can_takeover: Optional[bool] = None


class SetModel(_Command):
    type: Literal["set_model"] = "set_model"
    model: ModelName


class SetEffort(_Command):
    """client -> wrapper: set the session's reasoning effort (thinking strength).
    Unlike set_model, effort is a spawn-time CLI flag (--effort), so applying it
    respawns the cc subprocess with resume — done lazily at the next turn."""
    type: Literal["set_effort"] = "set_effort"
    effort: EffortLevel


class SetCodexContext(_Command):
    """Set usable context capacity for one Codex session; derive compaction."""

    type: Literal["set_codex_context"] = "set_codex_context"
    max_context_tokens: Optional[int] = Field(default=None, ge=1, le=100_000_000, strict=True)


class CodexContext(_Base):
    type: Literal["codex_context"] = "codex_context"
    model: str = ""
    max_context_tokens: Optional[int] = None
    applied_max_context_tokens: Optional[int] = None
    applied_threshold_tokens: Optional[int] = None
    model_max_tokens: Optional[int] = None
    limit_tokens: Optional[int] = None
    context_window_tokens: Optional[int] = None
    pending: bool = False
    mutable: bool = True
    error: Optional[str] = None


class SetAutoCompact(_Command):
    """Set one Claude session's spawn-time automatic compaction threshold.

    ``inherit`` omits Claude's CLI flag, ``auto`` asks Claude to choose its
    recommended threshold, and ``custom`` carries an exact bounded token count.
    The wrapper may defer the reconnect until the active turn reaches its real
    terminal boundary; it never interrupts a turn to apply this command.
    """

    type: Literal["set_auto_compact"] = "set_auto_compact"
    mode: AutoCompactMode
    threshold_tokens: Optional[int] = Field(
        default=None,
        ge=MIN_AUTO_COMPACT_TOKENS,
        le=MAX_AUTO_COMPACT_TOKENS,
    )

    @model_validator(mode="after")
    def threshold_matches_mode(self):
        if self.mode == "custom" and self.threshold_tokens is None:
            raise ValueError("custom autocompact requires threshold_tokens")
        if self.mode != "custom" and self.threshold_tokens is not None:
            raise ValueError("threshold_tokens is only valid for custom autocompact")
        return self


class SetServiceTier(_Command):
    """client -> wrapper: set the Codex service tier (codex only). "fast" maps to
    app-server's persisted per-thread service tier; "" / "default" clears the
    override. 0.144.1 reports the applied Fast tier as ``priority``."""
    type: Literal["set_service_tier"] = "set_service_tier"
    # Native model/list is the allowlist, scoped to the account and model.
    service_tier: str = Field(max_length=64, pattern=r"^(?:[a-z][a-z0-9_-]*)?$")


class SetCollaborationMode(_Command):
    """client -> wrapper: select Codex's real collaboration mode.

    This is deliberately separate from SetPerm: collaboration mode controls how
    Codex approaches the next turn (default vs plan), while approvalPolicy controls
    whether tools require confirmation.
    """
    type: Literal["set_collaboration_mode"] = "set_collaboration_mode"
    mode: CollaborationModeName


class OpenBtw(_Command):
    """client -> wrapper: open a /btw ephemeral side-fork of `sid` (the parent
    session). The wrapper forks it (inherits context) and replies BtwOpened
    routed to=<client_id> (only the requester opens the panel)."""
    type: Literal["open_btw"] = "open_btw"
    request_id: WireId
    client_id: Optional[WireId] = None  # requester, for routing BtwOpened back
    # `sid` (inherited) = the parent session to fork.


class CloseBtw(_Command):
    """client -> wrapper: discard the /btw fork `sid` (tear down, never persisted)."""
    type: Literal["close_btw"] = "close_btw"
    # `sid` (inherited) = the btw fork to close.


class SyncBtw(_Command):
    """Hydrate one visible resident BTW from its bounded replay ring."""

    type: Literal["sync_btw"] = "sync_btw"
    cursor: Optional[int] = Field(default=None, ge=0)
    generation: Optional[WireId] = None


class Ping(_Base):
    type: Literal["ping"] = "ping"
    n: int = Field(ge=0, le=2_147_483_647)


class Pong(_Base):
    type: Literal["pong"] = "pong"
    n: int = Field(ge=0, le=2_147_483_647)


class CommandAck(_Base):
    """Wrapper -> originating client after a reliable handler returns.

    Routed with ``to=client_id`` and intentionally not sequenced or buffered.
    Duplicate processed commands receive this again without re-execution.
    """
    type: Literal["command_ack"] = "command_ack"
    cmd_id: WireId
    client_id: WireId

    @model_validator(mode="after")
    def must_be_routed_to_origin(self):
        if self.to != self.client_id:
            raise ValueError("command_ack.to must equal client_id")
        return self


# ---- wrapper -> client (via relay); all carry seq ----

class TokenUsage(BaseModel):
    """Native token counts. Input includes cache reads/writes; null is unknown."""
    model_config = ConfigDict(extra="forbid")
    input_tokens: Optional[int] = Field(default=None, ge=0, le=MAX_SAFE_WIRE_INTEGER, strict=True)
    output_tokens: Optional[int] = Field(default=None, ge=0, le=MAX_SAFE_WIRE_INTEGER, strict=True)
    cache_read_tokens: Optional[int] = Field(default=None, ge=0, le=MAX_SAFE_WIRE_INTEGER, strict=True)
    cache_write_tokens: Optional[int] = Field(default=None, ge=0, le=MAX_SAFE_WIRE_INTEGER, strict=True)
    thought_tokens: Optional[int] = Field(default=None, ge=0, le=MAX_SAFE_WIRE_INTEGER, strict=True)


class TurnUsage(_Base):
    """Replace-only totals for one exact native/logical turn, never a delta."""
    type: Literal["turn_usage"] = "turn_usage"
    turn_id: WireId
    usage: TokenUsage


class ReplayStart(_Base):
    type: Literal["replay_start"] = "replay_start"
    from_seq: int
    to_seq: int
    truncated: bool
    # rebuild=True: the client's last_seq was from a previous wrapper lifetime
    # (seq reset on restart), so it must discard its IndexedDB cache and rebuild
    # from this full-buffer replay. Distinct from `truncated` (which means the
    # buffer evicted events the client wanted -> data may be lost -> show banner).
    rebuild: bool = False
    generation: Optional[WireId] = None


class ReplayEnd(_Base):
    type: Literal["replay_end"] = "replay_end"
    to_seq: int
    truncated: bool
    turn_usage: list[TurnUsage] = Field(default_factory=list, max_length=8)


class Snapshot(_Base):
    type: Literal["snapshot"] = "snapshot"
    cc_session_id: Optional[WireId] = None
    state: State
    tail_text: str = ""
    cwd: Optional[str] = None  # active cc cwd, so the client knows the current project
    generation: Optional[WireId] = None
    # Latest authoritative control value. It is intentionally also available as
    # a live SessionControl event; embedding it here closes reconnect races when
    # the corresponding control event has already fallen out of the ring.
    control: Optional[SessionControl] = None
    turn_usage: list[TurnUsage] = Field(default_factory=list, max_length=8)


class StateEvent(_Base):
    type: Literal["state"] = "state"
    state: State
    # Optional non-terminal activity for the current turn. Additive on protocol
    # v4: older clients still consume `state`, while newer clients replace the
    # generic spinner with retry/wait detail without treating it as an Error.
    phase: Optional[Literal["retrying", "waiting"]] = None
    detail: Optional[str] = Field(default=None, max_length=4096)
    msg_id: Optional[WireId] = None
    # A native main-agent continuation may extend an already-completed human
    # row. Ordinary late progress must never revive that row's activity.
    continuation: bool = False


class Model(_Base):
    """The cc session's current model (from SystemMessage init / after set_model).
    Downstream so a reconnecting client restores the model readout."""
    type: Literal["model"] = "model"
    model: str


class Effort(_Base):
    """The session's current reasoning effort. Downstream so a reconnecting
    client restores the effort readout."""
    type: Literal["effort"] = "effort"
    effort: str


class AutoCompact(_Base):
    """Claude session-level automatic compaction control state.

    Desired and applied values are separate because this is a process-start
    option. ``pending`` remains true until a safe resume reconnect succeeds.
    ``mutable`` is false while an official terminal/broker owns the session;
    those surfaces are observed but never controlled through Web commands.
    """

    type: Literal["auto_compact"] = "auto_compact"
    mode: AutoCompactMode = "inherit"
    threshold_tokens: Optional[int] = Field(
        default=None,
        ge=MIN_AUTO_COMPACT_TOKENS,
        le=MAX_AUTO_COMPACT_TOKENS,
    )
    applied_mode: Optional[AutoCompactMode] = None
    applied_threshold_tokens: Optional[int] = Field(
        default=None,
        ge=MIN_AUTO_COMPACT_TOKENS,
        le=MAX_AUTO_COMPACT_TOKENS,
    )
    pending: bool = False
    phase: AutoCompactPhase = "stable"
    mutable: bool = True
    error: Optional[str] = Field(default=None, max_length=4096)

    @model_validator(mode="after")
    def thresholds_match_modes(self):
        if self.mode == "custom" and self.threshold_tokens is None:
            raise ValueError("custom autocompact requires threshold_tokens")
        if self.mode != "custom" and self.threshold_tokens is not None:
            raise ValueError("threshold_tokens is only valid for custom autocompact")
        if self.applied_mode == "custom" and self.applied_threshold_tokens is None:
            raise ValueError(
                "applied custom autocompact requires applied_threshold_tokens")
        if (self.applied_mode != "custom"
                and self.applied_threshold_tokens is not None):
            raise ValueError(
                "applied_threshold_tokens is only valid for applied custom autocompact")
        return self


class Fast(_Base):
    """Codex Fast-mode (service_tier) state, downstream. Emitted after a /fast
    toggle and on each codex turn so the client shows whether the next reply is on
    the fast tier or standard — not just that it was 'toggled'."""
    type: Literal["fast"] = "fast"
    on: bool
    tier: Optional[str] = Field(default=None, max_length=64)


class CollaborationMode(_Base):
    """The Codex session's collaboration mode, restored across reconnects."""
    type: Literal["collaboration_mode"] = "collaboration_mode"
    mode: CollaborationModeName


class BtwOpened(_Base):
    """wrapper -> client: a /btw fork is ready. `btw_sid` is the stable routing key
    for the side panel (send Query{sid=btw_sid} for its turns, CloseBtw to end)."""
    type: Literal["btw_opened"] = "btw_opened"
    request_id: WireId
    btw_sid: WireId
    parent_sid: WireId
    engine: Engine
    created_at: float = Field(ge=0)
    revision: int = Field(ge=0, le=9_007_199_254_740_991)


class BtwSessionInfo(BaseModel):
    """One owner-scoped resident side chat in an authoritative BTW catalog."""

    model_config = ConfigDict(extra="forbid")
    btw_sid: WireId
    parent_sid: WireId
    engine: Engine
    created_at: float = Field(ge=0)
    state: State = "idle"


BTW_CATALOG_LIMIT = 64


class BtwSync(_Base):
    """Wrapper -> client: complete resident BTW catalog for this client.

    This reconnect baseline is intentionally independent of the narrative ring:
    an idle fork still exists even when no recent event mentions it.
    """

    type: Literal["btw_sync"] = "btw_sync"
    generation: WireId
    revision: int = Field(ge=0, le=9_007_199_254_740_991)
    sessions: list[BtwSessionInfo] = Field(max_length=BTW_CATALOG_LIMIT)


class BtwClosed(_Base):
    """Wrapper -> owner: one resident side chat was explicitly discarded."""

    type: Literal["btw_closed"] = "btw_closed"
    btw_sid: WireId
    parent_sid: WireId
    revision: int = Field(ge=0, le=9_007_199_254_740_991)


class TimedMessage(BaseModel):
    """Explicit local scheduler receipt, never inferred from message text."""
    model_config = ConfigDict(extra="forbid")
    task_id: WireId
    title: str = Field(min_length=1, max_length=120)
    scheduled_at: float = Field(ge=0, le=MAX_SAFE_WIRE_TIMESTAMP_SECONDS)


class TimedTaskInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")
    task_id: WireId
    title: str = Field(min_length=1, max_length=120)
    next_message_at: float = Field(ge=0, le=MAX_SAFE_WIRE_TIMESTAMP_SECONDS)
    interval_seconds: float = Field(ge=1, le=31_536_000)
    sent_count: int = Field(ge=0, le=1000)
    total_count: int = Field(ge=1, le=1000)
    valid_until: float = Field(ge=0, le=MAX_SAFE_WIRE_TIMESTAMP_SECONDS)


class UserMsg(_Base):
    """A user's query, broadcast to all clients so every device sees the full
    conversation (prompt + response). The originating client dedups by msg_id
    (it already created the turn optimistically on send). Carries images so
    other devices / fresh replays render the attachment."""
    type: Literal["user_msg"] = "user_msg"
    msg_id: WireId
    # Codex persists turn/steer's clientUserMessageId on the legacy
    # event_msg/user_message record, while its history pagination cursor remains
    # a source-derived id. Carry both so a history-first race can deduplicate
    # the later live echo.
    client_msg_id: Optional[WireId] = None
    timed_task: Optional[TimedMessage] = None
    source_thread_id: Optional[WireId] = None
    prompt: str
    images: Optional[list[QueryImage]] = Field(default=None, max_length=MAX_ATTACHMENT_COUNT)
    # Metadata only: file bodies stay out of replay/cache, while names remain
    # visible across devices and after transcript history reload.
    files: Optional[list[UserFileMeta]] = Field(default=None, max_length=MAX_ATTACHMENT_COUNT)


class TurnSteered(_Base):
    """A user message accepted by the active engine turn."""
    type: Literal["turn_steered"] = "turn_steered"
    msg_id: WireId
    turn_id: WireId
    source_thread_id: Optional[WireId] = None
    preserve_open_tools: bool = Field(default=False, exclude_if=lambda value: not value)
    prompt: str
    images: Optional[list[QueryImage]] = Field(
        default=None, max_length=MAX_ATTACHMENT_COUNT)
    files: Optional[list[UserFileMeta]] = Field(
        default=None, max_length=MAX_ATTACHMENT_COUNT)


class AssistantMsgStart(_Base):
    type: Literal["assistant_msg_start"] = "assistant_msg_start"
    message_id: WireId
    turn_id: Optional[WireId] = None
    background: Optional[bool] = None
    channel: AssistantChannel = "unknown"


class Delta(_Base):
    # Replace a replayed message prefix with its authoritative text.
    replace: bool = False
    type: Literal["delta"] = "delta"
    message_id: WireId
    turn_id: Optional[WireId] = None
    background: Optional[bool] = None
    text: str
    # Some engines only reveal whether text is commentary or final on the
    # assembled message. Repeating the channel on deltas/end lets the client
    # promote a provisional block without duplicating it.
    channel: AssistantChannel = "unknown"


class ToolUse(_Base):
    _claude_plan_input: Optional[dict] = PrivateAttr(default=None)
    # Native file evidence is consumed locally before entering the replay ring.
    _turn_change_source: Optional[dict] = PrivateAttr(default=None)
    type: Literal["tool_use"] = "tool_use"
    message_id: WireId
    tool_use_id: WireId
    turn_id: Optional[WireId] = None
    background: Optional[bool] = None
    tool: str
    input: dict[str, Any]
    category: ToolCategory = "tool"
    title: Optional[str] = Field(default=None, max_length=1024)
    parent_id: Optional[WireId] = None
    server: Optional[str] = Field(default=None, max_length=1024)


class ToolDelta(_Base):
    """Incremental progress/output for a previously-started tool call."""
    type: Literal["tool_delta"] = "tool_delta"
    tool_use_id: WireId
    turn_id: Optional[WireId] = None
    background: Optional[bool] = None
    stream: Literal["progress", "output", "diff", "summary", "terminal"]
    delta: str = Field(max_length=512 * 1024)


class ToolResult(_Base):
    _claude_task_id: Optional[str] = PrivateAttr(default=None)
    _turn_change_source: Optional[dict] = PrivateAttr(default=None)
    type: Literal["tool_result"] = "tool_result"
    tool_use_id: WireId
    turn_id: Optional[WireId] = None
    background: Optional[bool] = None
    content: str
    is_error: bool
    truncated: Optional[bool] = None
    status: Optional[ProcessStatus] = None
    summary: Optional[str] = Field(default=None, max_length=64 * 1024)
    diff: Optional[str] = Field(default=None, max_length=2 * 1024 * 1024)
    diff_source: Optional[Literal["native", "fragment"]] = None
    diff_truncated: Optional[bool] = None
    exit_code: Optional[int] = None
    duration_ms: Optional[int] = Field(default=None, ge=0)


class AsyncQuestionSpec(BaseModel):
    """Native non-blocking question; a reply is ordinary user input, not approval."""
    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=1, max_length=8192)
    options: Optional[list[Annotated[str, Field(min_length=1, max_length=1024)]]] = Field(
        default=None, max_length=16)


class AssistantMsgEnd(_Base):
    type: Literal["assistant_msg_end"] = "assistant_msg_end"
    message_id: WireId
    # Claude stream envelopes and persisted assistant records have different
    # UUIDs. Bind the provisional stream item to its exact transcript identity.
    canonical_message_id: Optional[WireId] = None
    turn_id: Optional[WireId] = None
    background: Optional[bool] = None
    channel: AssistantChannel = "unknown"
    # These are message content, not pending AskUser/Future state. They survive
    # history/reconnect and may be answered while the native turn keeps running.
    delivery: Optional[Literal["async"]] = None
    questions: Optional[list[AsyncQuestionSpec]] = Field(default=None, max_length=16)
    notification_context: Optional[TurnNotificationContext] = None

    @model_validator(mode="after")
    def bounded_async_questions(self):
        if self.questions is not None:
            if self.delivery != "async":
                raise ValueError("questions require async delivery")
            if len(json.dumps([q.model_dump() for q in self.questions],
                              ensure_ascii=False)) > 16 * 1024:
                raise ValueError("async question metadata exceeds 16 KiB")
        return self


class ProcessEvent(_Base):
    """Engine-neutral lifecycle event rendered inside one turn's process UI.

    Tool calls retain ToolUse/ToolDelta/ToolResult for compatibility. This event
    carries non-tool rich-client activities such as plans, hooks, collaboration,
    compaction, and structured app-server lifecycle updates.
    """
    type: Literal["process"] = "process"
    item_id: WireId
    kind: ProcessKind
    phase: ProcessPhase
    status: ProcessStatus = "unknown"
    turn_id: Optional[WireId] = None
    parent_id: Optional[WireId] = None
    title: str = Field(min_length=1, max_length=1024)
    summary: Optional[str] = Field(default=None, max_length=64 * 1024)
    detail: Optional[str] = Field(default=None, max_length=256 * 1024)
    input: Optional[dict[str, Any]] = None
    output: Optional[str] = Field(default=None, max_length=2 * 1024 * 1024)
    diff: Optional[str] = Field(default=None, max_length=2 * 1024 * 1024)
    progress: Optional[str] = Field(default=None, max_length=64 * 1024)
    append_to: Optional[ProcessAppendTarget] = None
    delta: Optional[str] = Field(default=None, max_length=512 * 1024)
    server: Optional[str] = Field(default=None, max_length=1024)
    tool: Optional[str] = Field(default=None, max_length=1024)
    command: Optional[str] = Field(default=None, max_length=256 * 1024)
    cwd: Optional[str] = Field(default=None, max_length=16 * 1024)
    exit_code: Optional[int] = None
    duration_ms: Optional[int] = Field(default=None, ge=0)
    truncated: Optional[bool] = None
    # Claude Agent work may outlive the parent ResultMessage. It remains visible
    # in that turn's collaboration card, but must not re-open the session-wide
    # running indicator after the parent turn has authoritatively completed.
    background: Optional[bool] = None


class BackgroundProcessItem(BaseModel):
    """Bounded public snapshot of one currently-live detached process.

    The native engine owns membership.  This shape intentionally mirrors the
    presentation subset of ``ProcessEvent`` without carrying routing/sequence
    fields, raw task output, or private environment data.
    """

    model_config = ConfigDict(extra="forbid")
    item_id: WireId
    kind: Literal["agent", "task"]
    stop_id: Optional[WireId] = None
    status: ProcessStatus = "running"
    # A command can finish before its notification reaches Codex.
    task_notification: Optional[Literal["pending", "accepted"]] = None
    turn_id: Optional[WireId] = None
    parent_id: Optional[WireId] = None
    title: str = Field(min_length=1, max_length=1024)
    summary: Optional[str] = Field(
        default=None, max_length=MAX_BACKGROUND_PROCESS_SUMMARY_CHARS)
    progress: Optional[str] = Field(
        default=None, max_length=MAX_BACKGROUND_PROCESS_SUMMARY_CHARS)
    command: Optional[str] = Field(
        default=None, max_length=MAX_BACKGROUND_PROCESS_COMMAND_CHARS)
    cwd: Optional[str] = Field(
        default=None, max_length=MAX_BACKGROUND_PROCESS_CWD_CHARS)
    started_at: Optional[float] = Field(
        default=None, ge=0, le=MAX_SAFE_WIRE_TIMESTAMP_SECONDS)
    updated_at: Optional[float] = Field(
        default=None, ge=0, le=MAX_SAFE_WIRE_TIMESTAMP_SECONDS)


class BackgroundProcessSync(_Base):
    """Authoritative full replacement for one session's live background work.

    Unlike replayable edge events, an empty snapshot is meaningful: it clears
    stale browser/IndexedDB cards after a missed terminal or process restart.
    """

    type: Literal["background_process_sync"] = "background_process_sync"
    generation: Optional[WireId] = None
    items: list[BackgroundProcessItem] = Field(
        default_factory=list, max_length=MAX_BACKGROUND_PROCESS_ITEMS)


class TurnPlan(_Base):
    type: Literal["turn_plan"] = "turn_plan"
    item_id: WireId
    turn_id: Optional[WireId] = None
    explanation: Optional[str] = Field(default=None, max_length=64 * 1024)
    plan: list[PlanEntry] = Field(max_length=128)


class ClaudePlan(BaseModel):
    """Current root plan, independent of turn completion and permission mode."""

    model_config = ConfigDict(extra="forbid")
    id: WireId
    revision: int = Field(default=1, ge=1)
    turn_id: Optional[WireId] = None
    document: str = Field(default="", max_length=64 * 1024)
    phase: Literal["draft", "pending", "approved", "changes_requested", "ready"] = "draft"
    steps: list[PlanEntry] = Field(default_factory=list, max_length=128)
    dismissed: bool = False


class ClaudePlanState(_Base):
    type: Literal["claude_plan_state"] = "claude_plan_state"
    plan: Optional[ClaudePlan] = None


class GetClaudePlan(_Command):
    type: Literal["get_claude_plan"] = "get_claude_plan"


class DismissClaudePlan(_Command):
    type: Literal["dismiss_claude_plan"] = "dismiss_claude_plan"
    plan_id: WireId
    revision: int = Field(ge=1)


class TurnDiff(_Base):
    type: Literal["turn_diff"] = "turn_diff"
    item_id: WireId
    turn_id: Optional[WireId] = None
    diff: str = Field(max_length=2 * 1024 * 1024)
    truncated: Optional[bool] = None


class TurnFileChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str = Field(min_length=1, max_length=4096)
    state: Literal["pending", "available", "unavailable"]
    additions: Optional[int] = Field(default=None, ge=0)
    deletions: Optional[int] = Field(default=None, ge=0)
    reason: Optional[str] = Field(default=None, max_length=256)


class TurnChangeSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: str = Field(min_length=1, max_length=64)
    files: list[TurnFileChange] = Field(max_length=64)
    total_files: Optional[int] = Field(default=None, ge=0, le=4096)
    total_additions: Optional[int] = Field(default=None, ge=0)
    total_deletions: Optional[int] = Field(default=None, ge=0)
    next_offset: Optional[int] = Field(default=None, ge=1, le=4096)
    truncated: Optional[bool] = None


class TurnFileChanges(_Base):
    type: Literal["turn_file_changes"] = "turn_file_changes"
    turn_id: WireId
    changes: TurnChangeSummary


class TurnBinding(_Base):
    """Bind one browser optimistic message id to Codex's native turn id.

    Codex persists the native id in rollout history, while the browser creates
    ``msg_id`` before ``turn/start``.  The mapping is authoritative and lets a
    history refresh reconcile the same turn without timestamp heuristics.
    """
    type: Literal["turn_binding"] = "turn_binding"
    msg_id: WireId
    turn_id: WireId
    # A native autonomous round has no human/optimistic prompt row.
    autonomous: bool = False
    # Presentation only; the native turn identity and terminal remain separate.
    continuation: Optional[Literal["subagent"]] = None


class TurnResult(BaseModel):
    """Subset of ResultMessage forwarded to clients."""
    model_config = ConfigDict(extra="allow")
    subtype: str
    duration_ms: int
    is_error: bool
    antigravity_fork_point: Optional[WireId] = Field(default=None, exclude_if=lambda v: v is None)
    total_cost_usd: Optional[float] = None
    num_turns: Optional[int] = None
    background_tool_ids: Optional[list[WireId]] = Field(default=None, max_length=MAX_BACKGROUND_PROCESS_ITEMS)


class TurnNotificationContext(BaseModel):
    """Realtime-only presentation metadata for completion and question notifications.

    The wrapper strips this field before buffering completion or question
    events, so reconnect and history replay cannot notify for an old event.
    """
    model_config = ConfigDict(extra="forbid")
    engine: Engine
    space: Space
    display_name: Optional[str] = Field(default=None, max_length=160)
    # A private /btw runtime routes under its ephemeral sid, but a notification
    # opens the durable parent conversation that owns the side panel.
    parent_session_id: Optional[WireId] = None


class TurnEnd(_Base):
    type: Literal["turn_end"] = "turn_end"
    result: TurnResult
    # Engine-specific authoritative fork point. Codex sends app-server's turn
    # id; Claude sends the final assistant transcript UUID in this user turn.
    # Synthetic/legacy boundaries without a real engine id leave it unset.
    # The legacy wire name stays stable for protocol-v5 browser compatibility.
    turn_id: Optional[WireId] = None
    # Claude's file-checkpoint API targets the top-level user transcript UUID,
    # not the assistant UUID above or the browser's optimistic message id.
    checkpoint_id: Optional[WireId] = None
    notification_context: Optional[TurnNotificationContext] = None
    # Wrapper-internal provenance.  This is deliberately a Pydantic private
    # attribute so it never crosses the wire or changes protocol validation.
    # Only a real Codex app-server ``turn/completed`` may set it; locally
    # synthesized TurnEnd frames must not become durable lifecycle facts.
    _codex_authoritative_terminal: bool = PrivateAttr(default=False)
    # Claude's final assistant UUID is a fork point, not the logical owner of
    # its tool events. Keep their exact translator owner off the wire.
    _changes_turn_id: Optional[str] = PrivateAttr(default=None)


class Error(_Base):
    type: Literal["error"] = "error"
    code: str = Field(min_length=1, max_length=128)
    message: str = Field(max_length=64 * 1024)
    # Optional correlation for terminal command rejection. NewSession uses
    # request_id so the draft stays open on failure; Query uses msg_id so the
    # exact optimistic turn can be marked done instead of leaving a spinner.
    request_id: Optional[WireId] = None
    msg_id: Optional[WireId] = None


# ---- relay -> client (control); no seq ----

class WrapperDisconnected(_Base):
    type: Literal["wrapper_disconnected"] = "wrapper_disconnected"


class WrapperReconnected(_Base):
    type: Literal["wrapper_reconnected"] = "wrapper_reconnected"
    cc_session_id: Optional[WireId] = None
    state: State
    generation: Optional[WireId] = None


# ---- sessions (list / switch / new) ----

class CodexProfileInfo(BaseModel):
    """Public account metadata. CODEX_HOME paths never cross the wire."""
    model_config = ConfigDict(extra="forbid")
    id: WireId
    label: str = Field(min_length=1, max_length=48)
    error: Optional[str] = Field(default=None, min_length=1, max_length=384)


class ClaudeProfileInfo(BaseModel):
    """Public account metadata. CLAUDE_CONFIG_DIR never crosses the wire."""
    model_config = ConfigDict(extra="forbid")
    id: WireId
    label: str = Field(min_length=1, max_length=48)
    error: Optional[str] = Field(default=None, min_length=1, max_length=384)


class AntigravityProfileInfo(BaseModel):
    """Public label only. Gateway credentials and native homes stay on the device."""
    model_config = ConfigDict(extra="forbid")
    id: WireId
    label: str = Field(min_length=1, max_length=48)
    error: Optional[str] = Field(default=None, max_length=384)


class SessionInfo(BaseModel):
    """A row in the sessions sidebar (subset of SDK SDKSessionInfo)."""
    model_config = ConfigDict(extra="forbid")
    session_id: WireId
    timed_tasks: list[TimedTaskInfo] = Field(default_factory=list, max_length=32)
    summary: Optional[str] = None
    last_modified: Optional[str] = None
    first_prompt: Optional[str] = None
    git_branch: Optional[str] = None
    cwd: Optional[str] = None
    tag: Optional[str] = None  # SDK session tag; "archived" hides the card in the sidebar
    pinned: bool = False  # cc-remote sidebar preference; engine transcripts stay untouched
    state: Optional[State] = None  # if resident: this session's idle/running/... (sidebar status dot)
    engine: Optional[str] = None  # "claude" | "codex"; None = claude (legacy sidebar badge)
    forked_from_id: Optional[WireId] = None  # Codex thread/fork parent, when present
    codex_status: Optional[CodexThreadStatus] = None  # authoritative app-server status
    space: Space = "code"
    work_id: Optional[WireId] = None
    # ``session_id`` is the routing id. Multi-profile engines namespace it;
    # copy/resume surfaces should use the native id below.
    native_session_id: Optional[WireId] = None
    antigravity_profile_id: Optional[WireId] = Field(default=None, exclude_if=lambda v: v is None)
    antigravity_can_fork: Optional[bool] = Field(default=None, exclude_if=lambda v: v is None)
    antigravity_can_fork_turn: Optional[bool] = Field(default=None, exclude_if=lambda v: v is None)
    claude_profile_id: Optional[WireId] = None
    claude_profile_label: Optional[str] = Field(default=None, max_length=48)
    codex_profile_id: Optional[WireId] = None
    codex_profile_label: Optional[str] = Field(default=None, max_length=48)
    # A catalog read also repairs completion receipts for cold/evicted sessions
    # which have no resident Snapshot on reconnect.
    completion_id: Optional[WireId] = None
    completion_unread: Optional[bool] = None
    completion_revision: Optional[int] = Field(default=None, ge=0)


class ListSessions(_Command):
    """client -> wrapper: request the session list. `engine` picks the backend's
    session store (Claude ~/.claude/projects vs Codex ~/.codex/sessions);
    optional, default claude."""
    type: Literal["list_sessions"] = "list_sessions"
    engine: Engine = "claude"
    space: Space = "code"


class SessionList(_Base):
    """wrapper -> client: the sessions (downstream so a reconnect restores it)."""
    type: Literal["session_list"] = "session_list"
    engine: Engine
    space: Space = "code"
    # Exact ListSessions.cmd_id. A single Codex read may paint a cached list and
    # then a refreshed list, so both responses intentionally carry the same id.
    request_id: Optional[WireId] = None
    sessions: list[SessionInfo]
    claude_profiles: list[ClaudeProfileInfo] = Field(
        default_factory=list, max_length=32)
    default_claude_profile_id: Optional[WireId] = None
    codex_profiles: list[CodexProfileInfo] = Field(default_factory=list, max_length=32)
    default_codex_profile_id: Optional[WireId] = None
    antigravity_profiles: list[AntigravityProfileInfo] = Field(
        default_factory=list, max_length=8, exclude_if=lambda v: not v)


class SessionListInvalidated(_Base):
    """wrapper -> clients: request a fresh, correlated catalog read.

    This is intentionally an unbuffered control hint. Each visible browser
    freezes its own socket/surface ownership when it answers the hint with
    ListSessions; the wrapper never broadcasts an uncorrelated SessionList.
    """
    type: Literal["session_list_invalidated"] = "session_list_invalidated"
    engine: Engine
    space: Space = "code"


class SessionActivity(_Base):
    """Lightweight sidebar lifecycle for a session that need not be resident.

    Native Codex App turns can update a rollout owned by another app-server, so
    the wrapper may know that a cold session is running without having a live
    conversation runtime for it.  Keep this separate from ``StateEvent``: the
    latter controls the composer/runtime, while this event only updates catalog
    presentation.
    """
    type: Literal["session_activity"] = "session_activity"
    engine: Engine
    session_id: WireId
    state: State


class SwitchSession(_Command):
    """client -> wrapper: resume a different existing session. `engine` tells the
    wrapper which backend to resume it with (codex threads resume differently)."""
    type: Literal["switch_session"] = "switch_session"
    session_id: WireId
    engine: Optional[Engine] = None
    space: Space = "code"


class NewSession(_Command):
    """client -> wrapper: start a fresh session (no resume). Optional `cwd`
    spawns it in that directory (default = the wrapper's current cc_cwd).
    `engine` selects the backend — Claude Code (default) or Codex. Optional
    `model`/`effort` pre-select the model and reasoning strength AT SPAWN — so
    the very first turn already uses them (effort especially: applying it at
    spawn avoids the respawn-with-resume that a post-spawn set_effort forces).
    The command can carry the first query atomically. The wrapper starts it on
    the newly-created context rather than waiting for a later SessionFocus and
    a separately-routed Query. Omitting query fields still creates a blank
    session, preserving the existing new-session command."""
    type: Literal["new_session"] = "new_session"
    request_id: Optional[WireId] = None
    cwd: Optional[str] = Field(default=None, max_length=4096)
    engine: Engine = "claude"
    claude_profile_id: Optional[WireId] = None
    codex_profile_id: Optional[WireId] = None
    dsh_permission: Optional[str] = Field(default=None, min_length=1, max_length=256)
    dsh_agent_preset: Optional[str] = Field(default=None, min_length=1, max_length=256)
    dsh_workspace_id: Optional[WireId] = Field(default=None, exclude_if=lambda value: value is None)
    dsh_effort: Optional[str] = Field(default=None, min_length=1, max_length=64)
    antigravity_profile_id: Optional[WireId] = Field(default=None, exclude_if=lambda v: v is None)
    antigravity_mode: Optional[str] = Field(default=None, min_length=1, max_length=256)
    antigravity_effort: Optional[str] = Field(default=None, min_length=1, max_length=256)
    space: Space = "code"
    project_id: Optional[WireId] = None
    model: Optional[ModelName] = None    # None -> engine default (settings.json / codex config)
    effort: Optional[EffortLevel] = None  # None -> engine default
    # Claude only. None delegates to Claude Code's model/provider default.
    auto_compact_mode: Optional[AutoCompactMode] = None
    auto_compact_threshold_tokens: Optional[int] = Field(
        default=None,
        ge=MIN_AUTO_COMPACT_TOKENS,
        le=MAX_AUTO_COMPACT_TOKENS,
    )
    collaboration_mode: Optional[CollaborationModeName] = None  # Codex only; first turn included
    permission_mode: Optional[PermissionMode] = None  # Engine-specific; applied before connect
    permission_profile: Optional[PermissionProfileId] = None  # Codex only
    web_search: Optional[WebSearchMode] = None  # Codex only
    service_tier: Optional[str] = Field(
        default=None, min_length=1, max_length=64,
        pattern=r"^[a-z][a-z0-9_-]*$")  # Codex only, native catalog validated
    prompt: Optional[str] = Field(default=None, max_length=2 * 1024 * 1024)
    msg_id: Optional[WireId] = None
    images: Optional[list[QueryImage]] = Field(default=None, max_length=MAX_ATTACHMENT_COUNT)
    files: Optional[list[ChatAttachment]] = Field(default=None, max_length=MAX_ATTACHMENT_COUNT)

    @model_validator(mode="after")
    def initial_query_requires_message_id(self):
        if self.service_tier == "toggle":
            raise ValueError("a new session requires an explicit service tier")
        if self.engine == "dsh" and self.space != "code":
            raise ValueError("DSH supports Code sessions")
        if self.engine != "dsh" and (self.dsh_agent_preset or self.dsh_effort or self.dsh_permission or self.dsh_workspace_id):
            raise ValueError("DSH controls require the DSH engine")
        if self.engine == "antigravity" and self.space != "code":
            raise ValueError("Gemini supports Code sessions")
        if self.engine != "antigravity" and (
                self.antigravity_profile_id or self.antigravity_mode or self.antigravity_effort):
            raise ValueError("ACP controls require the Antigravity engine")
        if _attachment_count(self.images, self.files) > MAX_ATTACHMENT_COUNT:
            raise ValueError(
                f"new_session attachments exceed {MAX_ATTACHMENT_COUNT} items")
        if (self.prompt is not None or self.images or self.files) and not self.msg_id:
            raise ValueError("msg_id is required when new_session carries a query")
        codex_only = {
            "codex_profile_id": self.codex_profile_id,
            "collaboration_mode": self.collaboration_mode,
            "permission_profile": self.permission_profile,
            "web_search": self.web_search,
            "service_tier": self.service_tier,
        }
        invalid = [name for name, value in codex_only.items()
                   if value is not None and self.engine != "codex"]
        if invalid:
            raise ValueError(
                f"{', '.join(invalid)} only supported for Codex sessions")
        if self.permission_mode is not None:
            codex_modes = {"never", "on-request", "untrusted"}
            if ((self.permission_mode in codex_modes)
                    != (self.engine == "codex")):
                raise ValueError("permission_mode does not match the selected engine")
        if self.claude_profile_id is not None and self.engine != "claude":
            raise ValueError(
                "claude_profile_id only supported for Claude sessions")
        if (self.auto_compact_mode is not None
                or self.auto_compact_threshold_tokens is not None):
            if self.engine != "claude":
                raise ValueError("autocompact only supported for Claude sessions")
            if (self.auto_compact_mode == "custom"
                    and self.auto_compact_threshold_tokens is None):
                raise ValueError(
                    "custom autocompact requires auto_compact_threshold_tokens")
            if (self.auto_compact_mode != "custom"
                    and self.auto_compact_threshold_tokens is not None):
                raise ValueError(
                    "auto_compact_threshold_tokens is only valid for custom autocompact")
        if self.space == "work" and self.cwd is not None:
            raise ValueError("Work session cwd is assigned by the wrapper")
        if self.space == "code" and self.project_id is not None:
            raise ValueError("project_id is only supported for Work sessions")
        return self


class DeleteWorkSession(_Command):
    """Permanently delete one registered Work chat and its owned files."""
    type: Literal["delete_work_session"] = "delete_work_session"
    session_id: WireId
    engine: Engine
    space: Literal["work"] = "work"


class DeleteSession(_Command):
    """Permanently delete a native Code session or a registered Work session."""
    type: Literal["delete_session"] = "delete_session"
    session_id: WireId
    engine: Engine
    space: Space = "code"


class PrepareDirectoryAction(_Command):
    """Build a bounded, account-scoped confirmation snapshot for Code only."""
    type: Literal["prepare_directory_action"] = "prepare_directory_action"
    engine: Literal["claude", "codex"]
    cwd: str = Field(min_length=1, max_length=4096)
    profile_id: Optional[WireId] = None  # None means all configured accounts.
    action: Literal["archive", "delete"]


class RunDirectoryAction(_Command):
    type: Literal["run_directory_action"] = "run_directory_action"
    plan_id: WireId


class DirectoryActionPlan(_Base):
    type: Literal["directory_action_plan"] = "directory_action_plan"
    request_id: WireId
    plan_id: WireId
    engine: Literal["claude", "codex"]
    cwd: str = Field(min_length=1, max_length=4096)
    action: Literal["archive", "delete"]
    profiles: list[str] = Field(max_length=32)
    total: int = Field(ge=0, le=1000)
    eligible: int = Field(ge=0, le=1000)
    archived: int = Field(ge=0, le=1000)
    skipped: int = Field(ge=0, le=1000)
    expires_at: float


class DirectoryActionProgress(_Base):
    type: Literal["directory_action_progress"] = "directory_action_progress"
    request_id: WireId
    plan_id: WireId
    engine: Literal["claude", "codex"]
    total: int = Field(ge=0, le=1000)
    succeeded: int = Field(default=0, ge=0, le=1000)
    skipped: int = Field(default=0, ge=0, le=1000)
    failed: int = Field(default=0, ge=0, le=1000)
    done: bool = False
    errors: list[str] = Field(default_factory=list, max_length=5)


class GetRewindPreview(_Command):
    """Check a Claude rewind target without changing files or conversation."""
    type: Literal["get_rewind_preview"] = "get_rewind_preview"
    session_id: WireId
    checkpoint_id: WireId


class RewindPreview(_Base):
    type: Literal["rewind_preview"] = "rewind_preview"
    request_id: Optional[WireId] = None
    session_id: WireId
    checkpoint_id: WireId
    available: bool = False
    files_available: bool = False
    latest_user_message_id: Optional[WireId] = None
    num_turns: int = Field(default=1, ge=1, le=1000)
    prompt: str = Field(default="", max_length=2 * 1024 * 1024)
    detail: Optional[str] = Field(default=None, max_length=4096)


class RollbackSession(_Command):
    """Restore conversation state, files, or both for one Code session.

    Claude targets an authoritative user-message checkpoint. Codex targets the
    latest ``num_turns`` because app-server's rollback RPC is count-based.
    Conversation and file restore deliberately report separate outcomes: the
    two engines do not expose an atomic transaction spanning both operations.
    """
    type: Literal["rollback_session"] = "rollback_session"
    session_id: WireId
    engine: Engine
    space: Literal["code"] = "code"
    restore: RestoreMode = "conversation"
    num_turns: int = Field(default=1, ge=1, le=1000)
    checkpoint_id: Optional[WireId] = None
    latest_user_message_id: Optional[WireId] = None

    @model_validator(mode="after")
    def target_matches_engine(self):
        if self.engine == "claude" and self.checkpoint_id is None:
            raise ValueError("Claude rewind requires checkpoint_id")
        if self.engine == "codex" and self.checkpoint_id is not None:
            raise ValueError("Codex rollback is count-based")
        return self


class RollbackResult(_Base):
    """Structured, non-atomic restore result for the confirmation UI."""
    type: Literal["rollback_result"] = "rollback_result"
    request_id: Optional[WireId] = None
    session_id: WireId
    engine: Engine
    restore: RestoreMode
    conversation: RestoreOutcome
    files: RestoreOutcome
    restored_turns: int = Field(default=0, ge=0, le=1000)
    conflicts: list[str] = Field(default_factory=list, max_length=128)
    prefill_text: Optional[str] = Field(default=None, max_length=2 * 1024 * 1024)
    detail: Optional[str] = Field(default=None, max_length=4 * 1024)


class CompactSession(_Command):
    type: Literal["compact_session"] = "compact_session"
    session_id: WireId
    engine: Engine = "codex"
    space: Literal["code"] = "code"


class StartReview(_Command):
    type: Literal["start_review"] = "start_review"
    session_id: WireId
    engine: Literal["codex"] = "codex"
    space: Literal["code"] = "code"
    target: Literal["uncommittedChanges", "baseBranch", "commit", "custom"]
    value: Optional[str] = Field(default=None, max_length=16 * 1024)

    @model_validator(mode="after")
    def target_value_matches(self):
        value = (self.value or "").strip()
        if self.target == "uncommittedChanges":
            if value:
                raise ValueError("uncommittedChanges does not accept a value")
            self.value = None
        elif not value:
            raise ValueError(f"{self.target} requires a value")
        else:
            self.value = value
        return self


class WorkProjectInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project_id: WireId
    name: str = Field(max_length=200)
    description: str = Field(max_length=16 * 1024)
    created_at: float = Field(ge=0)
    updated_at: float = Field(ge=0)


class WorkSourceInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_id: WireId
    project_id: WireId
    kind: Literal["file", "link", "note"]
    title: str = Field(max_length=500)
    uri: Optional[str] = Field(default=None, max_length=16 * 1024)
    created_at: float = Field(ge=0)


class WorkPluginInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")
    plugin_id: WireId
    project_id: Optional[WireId] = None
    name: str = Field(max_length=200)
    instructions: str = Field(max_length=64 * 1024)
    enabled: bool
    created_at: float = Field(ge=0)
    updated_at: float = Field(ge=0)


class WorkScheduleInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schedule_id: WireId
    project_id: Optional[WireId] = None
    claude_profile_id: Optional[WireId] = None
    codex_profile_id: Optional[WireId] = None
    title: str = Field(max_length=200)
    prompt: str = Field(max_length=64 * 1024)
    next_run_at: float = Field(ge=0)
    repeat_seconds: Optional[int] = Field(default=None, ge=60, le=31_536_000)
    enabled: bool
    last_run_at: Optional[float] = Field(default=None, ge=0)
    last_session_id: Optional[WireId] = None
    last_error: Optional[str] = Field(default=None, max_length=2000)
    last_run_id: Optional[WireId] = None
    last_run_status: Optional[
        Literal["queued", "claimed", "running", "succeeded", "failed"]
    ] = None
    last_run_attempt: Optional[int] = Field(default=None, ge=0, le=100)
    created_at: float = Field(ge=0)
    updated_at: float = Field(ge=0)


class WorkDashboard(_Base):
    type: Literal["work_dashboard"] = "work_dashboard"
    engine: Engine
    projects: list[WorkProjectInfo] = Field(max_length=500)
    sources: list[WorkSourceInfo] = Field(max_length=5000)
    plugins: list[WorkPluginInfo] = Field(max_length=500)
    schedules: list[WorkScheduleInfo] = Field(max_length=500)


class GetWorkDashboard(_Command):
    type: Literal["get_work_dashboard"] = "get_work_dashboard"
    engine: Engine = "claude"


class CreateWorkProject(_Command):
    type: Literal["create_work_project"] = "create_work_project"
    engine: Engine = "claude"
    name: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=16 * 1024)


class DeleteWorkProject(_Command):
    type: Literal["delete_work_project"] = "delete_work_project"
    engine: Engine = "claude"
    project_id: WireId


class AddWorkSource(_Command):
    type: Literal["add_work_source"] = "add_work_source"
    engine: Engine = "claude"
    project_id: WireId
    kind: Literal["file", "link", "note"]
    title: str = Field(min_length=1, max_length=500)
    uri: Optional[str] = Field(default=None, max_length=16 * 1024)
    file: Optional[QueryFile] = None

    @model_validator(mode="after")
    def source_payload_matches_kind(self):
        if self.kind == "file" and self.file is None:
            raise ValueError("file Work source requires file")
        if self.kind != "file" and self.file is not None:
            raise ValueError("non-file Work source cannot contain file")
        if self.kind in {"link", "note"} and not (self.uri or "").strip():
            raise ValueError("Work source requires uri or note content")
        return self


class DeleteWorkSource(_Command):
    type: Literal["delete_work_source"] = "delete_work_source"
    engine: Engine = "claude"
    source_id: WireId


class CreateWorkPlugin(_Command):
    type: Literal["create_work_plugin"] = "create_work_plugin"
    engine: Engine = "claude"
    project_id: Optional[WireId] = None
    name: str = Field(min_length=1, max_length=200)
    instructions: str = Field(min_length=1, max_length=64 * 1024)


class DeleteWorkPlugin(_Command):
    type: Literal["delete_work_plugin"] = "delete_work_plugin"
    engine: Engine = "claude"
    plugin_id: WireId


class CreateWorkSchedule(_Command):
    type: Literal["create_work_schedule"] = "create_work_schedule"
    engine: Engine = "claude"
    project_id: Optional[WireId] = None
    claude_profile_id: Optional[WireId] = None
    codex_profile_id: Optional[WireId] = None
    title: str = Field(min_length=1, max_length=200)
    prompt: str = Field(min_length=1, max_length=64 * 1024)
    next_run_at: float = Field(ge=0)
    repeat_seconds: Optional[int] = Field(default=None, ge=60, le=31_536_000)

    @model_validator(mode="after")
    def profile_matches_engine(self):
        if self.engine != "codex" and self.codex_profile_id is not None:
            raise ValueError("Codex profile is only valid for Codex schedules")
        if self.engine != "claude" and self.claude_profile_id is not None:
            raise ValueError(
                "Claude profile is only valid for Claude schedules")
        return self


class DeleteWorkSchedule(_Command):
    type: Literal["delete_work_schedule"] = "delete_work_schedule"
    engine: Engine = "claude"
    schedule_id: WireId


class GetWorkArtifacts(_Command):
    type: Literal["get_work_artifacts"] = "get_work_artifacts"
    engine: Engine = "claude"
    session_id: WireId


class WorkArtifactInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: PreviewPath
    size: int = Field(ge=0)
    modified_at: float = Field(ge=0)
    kind: Literal["document", "spreadsheet", "presentation", "image", "pdf", "file"]
    previewable: bool = False


class WorkArtifacts(_Base):
    type: Literal["work_artifacts"] = "work_artifacts"
    engine: Engine
    session_id: WireId
    artifacts: list[WorkArtifactInfo] = Field(max_length=200)


class SessionFocus(_Base):
    """wrapper -> client: NON-destructive view change — the user switched which
    resident session they're viewing. The client just swaps its view to this
    session; turns are NOT cleared (they're already in memory).

    Focus-moving ONLY: sending this switches the client's view. A brand-new
    session captures its real cc id mid-turn — that is a re-key, NOT a focus
    change, so it uses SessionRekey (below), else a background session capturing
    its id would yank the user's view (focus-steal)."""
    type: Literal["session_focus"] = "session_focus"
    session_id: WireId
    cwd: Optional[str] = None
    # Echoed from NewSession so clients accept only the focus belonging to the
    # create request they initiated; ordinary switch confirmations leave it null.
    request_id: Optional[WireId] = None


class SessionRekey(_Base):
    """wrapper -> client: a resident session's pool key changed from a temp key
    (`tmp-<uuid>`, assigned to a brand-new session before its id is known) to
    its real cc session id, captured from the first ResultMessage/init. The
    client renames its runtime entry old_key -> session_id and migrates that
    session's replay cursor. This does NOT move focus — focus only follows if
    the client was already viewing old_key. Splitting this out from
    SessionFocus is what prevents focus-steal when a *background* new session
    captures its id."""
    type: Literal["session_rekey"] = "session_rekey"
    old_key: WireId
    session_id: WireId
    cwd: Optional[str] = None


class RenameSession(_Command):
    """client -> wrapper: set a session's custom title."""
    type: Literal["rename_session"] = "rename_session"
    session_id: WireId
    title: str = Field(min_length=1, max_length=200)
    engine: Optional[Engine] = None
    space: Space = "code"


class ArchiveSession(_Command):
    """client -> wrapper: toggle the "archived" tag on a session."""
    type: Literal["archive_session"] = "archive_session"
    session_id: WireId
    archived: bool
    engine: Optional[Engine] = None
    space: Space = "code"


class PinSession(_Command):
    """client -> wrapper: persist a cross-client sidebar pin preference."""
    type: Literal["pin_session"] = "pin_session"
    session_id: WireId
    pinned: bool
    engine: Optional[Engine] = None
    space: Space = "code"


class ForkSession(_Command):
    """Fork at a completed turn, or copy a whole Gemini conversation.

    The child inherits the source working directory. ``last_turn_id`` is the
    selected engine boundary. Gemini uses an opaque, session-scoped reply
    reference because its visible turn IDs can change across replays.
    """
    type: Literal["fork_session"] = "fork_session"
    session_id: WireId
    request_id: WireId
    last_turn_id: Optional[WireId] = Field(default=None, exclude_if=lambda v: v is None)

    @model_validator(mode="after")
    def validate_fork_scope(self):
        if self.session_id.startswith("agy@"):
            if self.last_turn_id is not None and not re.fullmatch(r"agy-point-[0-9a-f]{32}", self.last_turn_id):
                raise ValueError("Expected a Gemini reply reference")
        elif self.last_turn_id is None:
            raise ValueError("Only Gemini accepts a whole-session fork")
        return self


class ForkSessionWorktree(_Command):
    """client -> wrapper: persistently fork a Codex thread into a new Git worktree.

    The wrapper chooses the target path and branch. ``request_id`` is stable
    across transport retries and therefore also keys deterministic worktree
    recovery.
    """
    type: Literal["fork_session_worktree"] = "fork_session_worktree"
    session_id: WireId
    request_id: WireId
    name: Optional[str] = Field(default=None, max_length=80)
    # Present for a message-level action. Omitted by the session menu, whose
    # historical behavior remains "fork the complete current thread".
    last_turn_id: Optional[WireId] = None


class SessionForked(_Base):
    """wrapper -> requesting client: a persistent engine fork is ready."""
    type: Literal["session_forked"] = "session_forked"
    parent_session_id: WireId
    session_id: WireId
    cwd: str = Field(min_length=1, max_length=4096)
    target: Literal["same_cwd", "worktree"]
    git_branch: Optional[str] = Field(default=None, min_length=1, max_length=500)
    last_turn_id: Optional[WireId] = None
    request_id: WireId


class MigrateSession(_Command):
    """client -> wrapper: continue a Codex thread in another cwd."""
    type: Literal["migrate_session"] = "migrate_session"
    session_id: WireId
    cwd: str = Field(min_length=1, max_length=4096)
    request_id: WireId


class SessionMigrated(_Base):
    """wrapper -> clients: the same session now uses a different cwd."""
    type: Literal["session_migrated"] = "session_migrated"
    session_id: WireId
    previous_cwd: str = Field(min_length=1, max_length=4096)
    cwd: str = Field(min_length=1, max_length=4096)
    request_id: WireId


# ---- directory picker (for creating a session in an arbitrary cwd) ----

class ListDir(_Command):
    """client -> wrapper: list subdirectories of a path on the wrapper host.
    Used by the directory picker when creating a session in an arbitrary cwd.
    path=None starts at $HOME."""
    type: Literal["list_dir"] = "list_dir"
    path: Optional[str] = Field(default=None, max_length=4096)


class DirList(_Base):
    """wrapper -> client: subdirectories of the requested path. One-shot like
    SessionList (not buffered/replayed). `parent` is the parent dir for the
    "go up" button; null at filesystem root. Hidden dirs (dotfiles) are omitted."""
    type: Literal["dir_list"] = "dir_list"
    path: str
    parent: Optional[str] = None
    dirs: list[dict[str, str]] = []  # each: {name, path}
    request_id: Optional[WireId] = None


# ---- model catalog (the engine is the source of truth, not the client) ----

class GetModels(_Command):
    """client -> wrapper: what models does this engine actually offer?

    Codex answers with app-server's model/list. A sid selects that thread's
    provider; no sid selects the account's current default provider.
    Claude reads the native picker
    from a prompt-free initialization and resolves no-override settings for cwd.
    """
    type: Literal["get_models"] = "get_models"
    engine: Optional[Literal["cc", "claude", "codex", "dsh", "antigravity"]] = None
    antigravity_profile_id: Optional[WireId] = Field(default=None, exclude_if=lambda v: v is None)
    antigravity_model: Optional[ModelName] = None
    client_id: Optional[WireId] = None  # requester, so the wrapper routes Models back to=<client_id>
    # Legacy Claude defaults can depend on project/local settings, so resolve
    # them in the prospective cwd. Explicit account profiles remain user-scoped.
    cwd: Optional[str] = Field(default=None, max_length=4096)
    claude_profile_id: Optional[WireId] = None
    codex_profile_id: Optional[WireId] = None


class DshPreset(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(min_length=1, max_length=256)
    name: str = Field(max_length=256)
    description: str = Field(default="", max_length=4096)
    is_default: bool = False
    available: bool = True


class NativeCommandInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=128)
    description: str = Field(default="", max_length=4096)
    input_hint: Optional[str] = Field(default=None, max_length=1024)
    attachments: bool = False


DshCommandInfo = NativeCommandInfo


class DshPermissionOption(BaseModel):
    model_config = ConfigDict(extra="forbid")
    value: str = Field(min_length=1, max_length=256)
    name: str = Field(max_length=256)
    description: str = Field(default="", max_length=4096)


class DshGoal(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(min_length=1, max_length=256)
    revision: int = Field(ge=0)
    objective: str = Field(max_length=65536)
    phase: Literal["active", "paused", "blocked", "complete"]
    rounds: int = Field(ge=0)
    max_rounds: int = Field(ge=1)
    blocked_reason: Optional[str] = Field(default=None, max_length=4096)
    activation: Optional[Literal["armed", "disarmed"]] = None


class DshJob(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(max_length=256)
    label: str = Field(max_length=2048)
    status: Literal["running", "stopping", "completed", "killed", "failed"]
    detail: str = Field(default="", max_length=4096)


class DshItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(max_length=256)
    title: str = Field(default="", max_length=2048)
    detail: str = Field(default="", max_length=65536)
    sid: Optional[WireId] = None
    path: Optional[str] = Field(default=None, max_length=4096)
    mention: Optional[str] = Field(default=None, max_length=8192)
    state: str = Field(default="", max_length=128)
    mode: Optional[Literal["one-shot", "continuable"]] = None
    has_children: bool = False
    controllable: bool = False
    data: Optional[dict[str, Any]] = None

    @model_validator(mode="after")
    def bounded_data(self):
        if self.data is not None and len(json.dumps(self.data).encode()) > 128 * 1024:
            raise ValueError("DSH item exceeds the private read bound")
        return self


DshReadKind = Literal["search", "references", "subagents", "conversation", "deliverables", "diagnostics", "plugins", "job_output", "workflows", "trajectory", "schedules", "schedule_history", "settings", "presets", "bundles", "terminals", "terminal_output"]


class ReadDsh(_Command):
    cmd_id: WireId
    type: Literal["read_dsh"] = "read_dsh"
    sid: WireId
    kind: DshReadKind
    job_id: Optional[str] = Field(default=None, min_length=1, max_length=256)
    query: str = Field(default="", max_length=1000)
    target_sid: Optional[WireId] = None
    search_match: Optional[str] = Field(default=None, pattern=r"^(prompt|response|thinking|tool-call):[a-f0-9]{64}$",
                                        exclude_if=lambda v: v is None)
    before_seq: Optional[int] = Field(default=None, ge=0)


class DshReadResult(_Base):
    """Private, bounded feature reads. Never part of chat replay or history."""
    type: Literal["dsh_read_result"] = "dsh_read_result"
    request_id: WireId
    kind: DshReadKind
    items: list[DshItem] = Field(default_factory=list, max_length=256)
    new_session_interval_seconds: Optional[int] = Field(default=None, gt=0, exclude_if=lambda v: v is None)
    next_seq: Optional[int] = Field(default=None, ge=0)
    has_more: bool = False
    available: bool = True
    error: Optional[str] = Field(default=None, max_length=512)


class ActDshSubagent(_Command):
    cmd_id: WireId
    type: Literal["act_dsh_subagent"] = "act_dsh_subagent"
    sid: WireId
    target_sid: WireId
    action: Literal["queue", "steer", "stop"]
    prompt: str = Field(default="", max_length=65536)


class ActDshGoal(_Command):
    """Native mutations use the exact Goal revision displayed by the client."""
    type: Literal["act_dsh_goal"] = "act_dsh_goal"
    cmd_id: WireId
    sid: WireId
    action: Literal["create", "edit", "pause", "resume", "complete", "clear"]
    goal_id: Optional[WireId] = None
    revision: Optional[int] = Field(default=None, ge=0, strict=True)
    objective: Optional[str] = Field(default=None, min_length=1, max_length=16384)
    max_rounds: Optional[int] = Field(default=None, ge=1, le=9007199254740991, strict=True)

    @model_validator(mode="after")
    def mutation_shape(self):
        if self.action == "create":
            if self.goal_id is not None or self.revision is not None or not self.objective or not self.objective.strip():
                raise ValueError("Goal creation requires an objective and no previous ref")
        elif self.goal_id is None or self.revision is None:
            raise ValueError("Goal mutation requires an exact ref")
        if self.action == "edit" and self.objective is None and self.max_rounds is None:
            raise ValueError("Goal edit requires an objective or round cap")
        if self.action not in {"create", "edit"} and (self.objective is not None or self.max_rounds is not None):
            raise ValueError("Goal transition cannot edit the goal")
        if self.objective is not None and not self.objective.strip():
            raise ValueError("Goal objective must not be blank")
        return self


class DownloadDsh(_Command):
    cmd_id: WireId
    type: Literal["download_dsh"] = "download_dsh"
    sid: WireId
    export_id: Optional[WireId] = None
    offset: int = Field(default=0, ge=0, le=134217728)
    cancel: bool = False


class DshDownloadChunk(_Base):
    """Pull-driven export bytes for one requester; never sequenced/replayed."""
    type: Literal["dsh_download_chunk"] = "dsh_download_chunk"
    request_id: WireId
    export_id: Optional[WireId] = None
    offset: int = Field(default=0, ge=0)
    total: int = Field(default=0, ge=0, le=134217728)
    data: str = Field(default="", max_length=349528)
    done: bool = False
    error: Optional[str] = Field(default=None, max_length=512)


class DshState(_Base):
    """Native DSH controls. Replaced as a whole, never merged across sessions."""
    type: Literal["dsh_state"] = "dsh_state"
    connected: bool = True
    error: Optional[str] = Field(default=None, max_length=4096)
    agent_preset: Optional[str] = Field(default=None, max_length=256)
    commands: list[DshCommandInfo] = Field(default_factory=list, max_length=256)
    permissions: list[DshPermissionOption] = Field(default_factory=list, max_length=64)
    permission: Optional[str] = Field(default=None, max_length=256)
    goal: Optional[DshGoal] = None
    plan_active: Optional[bool] = None
    plan_pending: bool = False
    jobs: list[DshJob] = Field(default_factory=list, max_length=64)


class DshCommandResult(_Base):
    """Requester-only native command result; not a model answer or replay item."""
    type: Literal["dsh_command_result"] = "dsh_command_result"
    request_id: WireId
    status: Literal["success", "error", "unknown"]
    text: str = Field(default="", max_length=16384)


class SetDshControl(_Command):
    type: Literal["set_dsh_control"] = "set_dsh_control"
    sid: WireId
    kind: Literal["permission", "effort", "command", "job_stop", "plugin_enable", "plugin_disable", "manage", "terminal"]
    value: str = Field(min_length=1, max_length=65536)
    images: Optional[list[QueryImage]] = Field(default=None, max_length=MAX_ATTACHMENT_COUNT)
    files: Optional[list[QueryFile]] = Field(default=None, max_length=MAX_ATTACHMENT_COUNT)

    @model_validator(mode="after")
    def command_attachments(self):
        count = _attachment_count(self.images, self.files)
        if count > MAX_ATTACHMENT_COUNT or (count and self.kind != "command"):
            raise ValueError("DSH attachments require a bounded native command")
        return self


AntigravityConfigCategory = Literal["model", "thought_level", "mode"]


class AntigravityChoice(BaseModel):
    model_config = ConfigDict(extra="forbid")
    value: str = Field(min_length=1, max_length=256)
    name: str = Field(min_length=1, max_length=512)
    description: str = Field(default="", max_length=4096)


class AntigravityOption(BaseModel):
    model_config = ConfigDict(extra="forbid")
    category: AntigravityConfigCategory
    current: str = Field(max_length=256)
    choices: list[AntigravityChoice] = Field(max_length=256)


class AntigravityState(_Base):
    """Complete ACP control projection for one resident session."""

    type: Literal["antigravity_state"] = "antigravity_state"
    connected: bool
    options: list[AntigravityOption] = Field(default_factory=list, max_length=3)
    commands: list[NativeCommandInfo] = Field(default_factory=list, max_length=256)


class AntigravityAvailability(_Base):
    """Device-local opt-in and binary discovery, without starting the agent."""

    type: Literal["antigravity_availability"] = "antigravity_availability"
    profile_warning: Optional[str] = Field(default=None, max_length=384, exclude_if=lambda v: v is None)
    antigravity_profiles: list[AntigravityProfileInfo] = Field(
        default_factory=list, max_length=8, exclude_if=lambda v: not v)
    enabled: bool


class SetAntigravityOption(_Command):
    type: Literal["set_antigravity_option"] = "set_antigravity_option"
    sid: WireId
    category: AntigravityConfigCategory
    value: str = Field(min_length=1, max_length=256)


AntigravityAuthMethod = Literal["oauth-personal", "oauth-business"]


class AntigravityAuth(_Command):
    """Read native OAuth choices or start sign-in on the Wrapper host."""
    type: Literal["antigravity_auth"] = "antigravity_auth"
    engine: Literal["antigravity"] = "antigravity"
    method: Optional[AntigravityAuthMethod] = None


class AntigravityAuthResult(_Base):
    type: Literal["antigravity_auth_result"] = "antigravity_auth_result"
    request_id: Optional[WireId] = None
    methods: list[AntigravityAuthMethod] = Field(default_factory=list, max_length=2)
    signed_in: bool = False
    error: Optional[str] = Field(default=None, max_length=4096)


class GetAntigravityQuota(_Command):
    """Read the device's native Antigravity account quota."""

    type: Literal["get_antigravity_quota"] = "get_antigravity_quota"
    engine: Literal["antigravity"] = "antigravity"
    sid: None = None


class AntigravityQuotaBucket(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: WireId
    window: str = Field(min_length=1, max_length=32)
    name: str = Field(min_length=1, max_length=128)
    remaining_fraction: float = Field(ge=0, le=1)
    resets_at: Optional[int] = Field(default=None, gt=0, le=MAX_SAFE_WIRE_TIMESTAMP_SECONDS)


class AntigravityQuotaGroup(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=128)
    models: list[Annotated[str, StringConstraints(min_length=1, max_length=128)]] = Field(
        default_factory=list, max_length=64)
    buckets: list[AntigravityQuotaBucket] = Field(min_length=1, max_length=8)


class AntigravityQuota(_Base):
    """A request-scoped account reading containing only public display fields."""

    type: Literal["antigravity_quota"] = "antigravity_quota"
    request_id: Optional[WireId] = None
    observed_at: Optional[int] = Field(default=None, gt=0, le=MAX_SAFE_WIRE_TIMESTAMP_SECONDS)
    plan: Optional[str] = Field(default=None, min_length=1, max_length=96)
    groups: list[AntigravityQuotaGroup] = Field(default_factory=list, max_length=16)
    error: Optional[Literal["unavailable", "refresh_failed"]] = None


class Models(_Base):
    """wrapper -> client: the engine's model catalog (one-shot, like DirList — not
    seq'd/buffered). Each entry: {id, display_name, description, efforts,
    default_effort, is_default}. `efforts` is authoritative: turn/start does NOT
    validate the level (it accepts `bogus-zzz`), so offering one the model lacks
    only fails later inside the model API. `effort_descriptions` preserves the
    native per-level descriptions. An unavailable Codex catalog retains the
    client's last native catalog or shows a retry action before first discovery.

    For Codex, sid echoes a thread-scoped provider catalog and its catalog
    defaults. Without sid, `default_model`/`default_effort` describe a NEW
    no-override session. Neither replaces the focused thread's controls.
    """
    type: Literal["models"] = "models"
    antigravity_profile_id: Optional[WireId] = Field(default=None, exclude_if=lambda v: v is None)
    antigravity_model: Optional[ModelName] = None
    antigravity_options: list[AntigravityOption] = Field(default_factory=list, max_length=3)
    antigravity_commands: list[NativeCommandInfo] = Field(default_factory=list, max_length=256)
    dsh_permissions: list[DshPermissionOption] = Field(default_factory=list, max_length=256)
    dsh_presets: list[DshPreset] = Field(default_factory=list, max_length=256)
    dsh_workspaces: list[DshItem] = Field(default_factory=list, max_length=256, exclude_if=lambda value: not value)
    error: Optional[str] = Field(default=None, max_length=4096)
    engine: str
    models: list[dict[str, Any]] = []
    default_model: Optional[str] = Field(default=None, max_length=256)
    default_effort: Optional[str] = Field(default=None, max_length=64)
    # Echoes GetModels.cwd for cwd-sensitive Claude defaults so a late response
    # can never be rendered against a different directory in the new-chat form.
    cwd: Optional[str] = Field(default=None, max_length=4096)
    claude_profile_id: Optional[WireId] = None
    codex_profile_id: Optional[WireId] = None


class GetEngineCapabilities(_Command):
    """Read the engine's real skill/plugin/app/MCP inventory on demand."""
    type: Literal["get_engine_capabilities"] = "get_engine_capabilities"
    antigravity_profile_id: Optional[WireId] = Field(default=None, exclude_if=lambda v: v is None)
    dsh_agent_preset: Optional[str] = Field(default=None, max_length=256)
    engine: Engine
    space: Space = "code"
    client_id: Optional[WireId] = None
    cwd: Optional[str] = Field(default=None, max_length=4096)
    skills_only: bool = False
    claude_profile_id: Optional[WireId] = None
    codex_profile_id: Optional[WireId] = None


class ManageEnginePlugin(_Command):
    """Install or uninstall one plugin through the engine's native manager."""
    type: Literal["manage_engine_plugin"] = "manage_engine_plugin"
    engine: Engine
    action: Literal["install", "uninstall"]
    plugin_id: str = Field(min_length=1, max_length=512)
    space: Space = "code"
    client_id: Optional[WireId] = None
    cwd: Optional[str] = Field(default=None, max_length=4096)
    claude_profile_id: Optional[WireId] = None
    codex_profile_id: Optional[WireId] = None


class ManageEngineSkill(_Command):
    """Create/remove a local skill, or toggle it through a native engine API."""
    type: Literal["manage_engine_skill"] = "manage_engine_skill"
    engine: Engine
    action: Literal["create", "remove", "enable", "disable"]
    skill_id: Optional[str] = Field(default=None, min_length=1, max_length=512)
    name: Optional[str] = Field(default=None, min_length=1, max_length=128)
    description: Optional[str] = Field(default=None, max_length=4096)
    instructions: Optional[str] = Field(default=None, max_length=128 * 1024)
    scope: Literal["user", "project"] = "user"
    space: Space = "code"
    client_id: Optional[WireId] = None
    cwd: Optional[str] = Field(default=None, max_length=4096)
    claude_profile_id: Optional[WireId] = None
    codex_profile_id: Optional[WireId] = None


class ManageEngineHook(_Command):
    """Create/remove a Claude command hook. Codex hooks are read-only today."""
    type: Literal["manage_engine_hook"] = "manage_engine_hook"
    engine: Engine
    action: Literal["create", "remove"]
    hook_id: Optional[str] = Field(default=None, min_length=1, max_length=512)
    event: Optional[str] = Field(default=None, min_length=1, max_length=128)
    matcher: Optional[str] = Field(default=None, max_length=2048)
    command: Optional[str] = Field(default=None, max_length=16 * 1024)
    timeout: Optional[int] = Field(default=None, ge=1, le=3600)
    scope: Literal["user", "project"] = "user"
    space: Space = "code"
    client_id: Optional[WireId] = None
    cwd: Optional[str] = Field(default=None, max_length=4096)
    claude_profile_id: Optional[WireId] = None
    codex_profile_id: Optional[WireId] = None


class EngineCapabilityItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["skill", "plugin", "app", "mcp", "hook"]
    id: str = Field(max_length=512)
    name: str = Field(max_length=512)
    description: Optional[str] = Field(default=None, max_length=16 * 1024)
    enabled: Optional[bool] = None
    installed: Optional[bool] = None
    status: Optional[str] = Field(default=None, max_length=256)
    scope: Optional[str] = Field(default=None, max_length=256)
    source: Optional[str] = Field(default=None, max_length=256)
    tool_count: Optional[int] = Field(default=None, ge=0, le=100_000)
    resource_count: Optional[int] = Field(default=None, ge=0, le=100_000)
    install_url: Optional[str] = Field(default=None, max_length=4096)
    actions: list[Literal["install", "uninstall", "enable", "disable", "remove"]] = Field(
        default_factory=list, max_length=8)
    event: Optional[str] = Field(default=None, max_length=128)
    matcher: Optional[str] = Field(default=None, max_length=2048)
    handler_type: Optional[str] = Field(default=None, max_length=128)
    detail: Optional[str] = Field(default=None, max_length=4096)


class EngineCapabilities(_Base):
    antigravity_profile_id: Optional[WireId] = Field(default=None, exclude_if=lambda v: v is None)
    dsh_commands: list[DshCommandInfo] = Field(default_factory=list, max_length=256)
    type: Literal["engine_capabilities"] = "engine_capabilities"
    engine: Engine
    space: Space
    request_id: Optional[WireId] = None
    cwd: str = Field(max_length=4096)
    items: list[EngineCapabilityItem] = Field(max_length=2000)
    errors: list[str] = Field(default_factory=list, max_length=32)
    notes: list[str] = Field(default_factory=list, max_length=32)
    skills_only: bool = False
    claude_profile_id: Optional[WireId] = None
    codex_profile_id: Optional[WireId] = None


def antigravity_catalog_error(
    cmd: GetModels | GetEngineCapabilities, message: str, *, to: str | None, default_cwd: str = "",
) -> Models | EngineCapabilities:
    """Echo the read scope even when an older peer cannot accept the request."""
    target = dict(engine="antigravity", sid=cmd.sid, to=to, antigravity_profile_id=cmd.antigravity_profile_id)
    if cmd.type == "get_models":
        return Models(cwd=cmd.cwd, antigravity_model=cmd.antigravity_model, error=message, **target)
    return EngineCapabilities(
        space=cmd.space, request_id=cmd.cmd_id, cwd=cmd.cwd or default_cwd,
        skills_only=cmd.skills_only, items=[], errors=[message], **target,
    )


class SetPerm(_Command):
    """client -> wrapper: switch the cc session's permission mode (runtime, no reconnect)."""
    type: Literal["set_perm"] = "set_perm"
    mode: PermissionMode


class Perm(_Base):
    """The cc session's current permission mode. Downstream so a reconnecting
    client restores the readout."""
    type: Literal["perm"] = "perm"
    mode: str


class PermissionProfileInfo(BaseModel):
    """One cwd-aware named Codex permission profile from app-server."""
    model_config = ConfigDict(extra="forbid")

    id: PermissionProfileId
    description: Optional[str] = Field(default=None, max_length=2048)
    allowed: bool


class GetPermissionProfiles(_Command):
    """List profiles for a session, or for a prospective new-session cwd."""
    type: Literal["get_permission_profiles"] = "get_permission_profiles"
    client_id: Optional[WireId] = None
    cwd: Optional[str] = Field(default=None, max_length=4096)
    codex_profile_id: Optional[WireId] = None


class PermissionProfiles(_Base):
    """wrapper -> requesting client: bounded cwd-aware profile catalog."""
    type: Literal["permission_profiles"] = "permission_profiles"
    profiles: list[PermissionProfileInfo] = Field(max_length=128)
    request_id: Optional[WireId] = None
    cwd: Optional[str] = Field(default=None, max_length=4096)
    codex_profile_id: Optional[WireId] = None


class SetPermissionProfile(_Command):
    """client -> wrapper: select a named Codex permission profile."""
    type: Literal["set_permission_profile"] = "set_permission_profile"
    profile: PermissionProfileId


class PermissionProfile(_Base):
    """The Codex session's active named permission profile."""
    type: Literal["permission_profile"] = "permission_profile"
    profile: Optional[PermissionProfileId] = None


class SetWebSearch(_Command):
    """Select cached or live Codex search for the next turn."""
    type: Literal["set_web_search"] = "set_web_search"
    mode: WebSearchMode


class WebSearch(_Base):
    """The effective per-session Codex search mode."""
    type: Literal["web_search"] = "web_search"
    mode: WebSearchMode


class GetContext(_Command):
    """client -> wrapper: request current context window usage."""
    type: Literal["get_context"] = "get_context"
    # Automatic reads use cached totals. The Wrapper can confirm a provisional
    # Claude window with a local summary after the first reply. Opening
    # /context explicitly asks for a fresh native reading.
    refresh: bool = False


class ContextReport(_Base):
    """wrapper -> client: context window usage (one-shot response to GetContext,
    like SessionList — not buffered)."""
    type: Literal["context_report"] = "context_report"
    # Correlate one-shot reports with their GetContext command. Internal
    # wrapper-owned refreshes omit this field; browsers may still consume their
    # value but must not let them settle a newer explicit request.
    request_id: Optional[WireId] = None
    total_tokens: int
    max_tokens: int
    percentage: float
    # Codex does not expose tokenUsage immediately after an excludeTurns resume.
    # Keep the numeric fields for wire compatibility, but mark the reading as
    # unavailable instead of presenting a fabricated 0% to the user.  ``None``
    # is omitted so older Code reports retain their exact historical shape.
    available: Optional[bool] = None
    # Native Codex compaction estimates and recent model usage are distinct.
    # Claude may also fall back to cached control or recent assistant usage.
    source: Optional[
        Literal["control", "cached_control", "recent_turn", "native_estimate"]
    ] = None
    # Work reports keep the engine's real context usage above for honest
    # remaining-capacity calculations, while exposing the fresh-session startup
    # zero point separately so Work shows later conversation growth.
    # Code omits these fields and retains the historical wire contract.
    session_tokens: Optional[int] = None
    fixed_tokens: Optional[int] = None
    session_percentage: Optional[float] = None
    model: Optional[str] = None
    is_auto_compact_enabled: Optional[bool] = None
    # Native automatic-compaction boundary and physical context capacity.
    # These observations are not substitutes
    # for the desired/applied session control carried by AutoCompact.
    auto_compact_threshold_tokens: Optional[int] = Field(default=None, ge=0)
    raw_max_tokens: Optional[int] = Field(default=None, ge=0)
    model_max_tokens: Optional[int] = Field(default=None, gt=0)
    categories: list[dict[str, Any]] = []


class GetStatus(_Command):
    """client -> wrapper: read the authoritative Codex app-server status.

    Unlike GetContext this is a composed, one-shot control response. It never
    enters transcript history and is safe for the reliable command layer to
    re-run when a response/ACK is lost.
    """
    type: Literal["get_status"] = "get_status"


class ConsumeRateLimitResetCredit(_Command):
    """client -> wrapper: redeem one Codex account reset credit.

    ``cmd_id`` is also the native app-server idempotency key, so a transport
    retry or wrapper restart cannot redeem the same logical action twice.
    Omitting ``credit_id`` lets the account backend select the next available
    reset credit.
    """
    type: Literal[
        "consume_rate_limit_reset_credit"
    ] = "consume_rate_limit_reset_credit"
    sid: WireId
    cmd_id: WireId
    client_id: WireId
    credit_id: Optional[ResetCreditId] = None


class _StatusPart(BaseModel):
    """Strict nested payload shared by StatusReport's allow-listed sections."""
    model_config = ConfigDict(extra="forbid")


class StatusThread(_StatusPart):
    thread_id: WireId
    session_id: Optional[WireId] = None
    cwd: Optional[str] = Field(default=None, max_length=4096)
    source: Optional[Literal[
        "cli", "vscode", "exec", "appServer", "unknown", "custom", "subAgent",
    ]] = None
    cli_version: Optional[str] = Field(default=None, max_length=128)
    status: Literal["notLoaded", "idle", "systemError", "active", "unknown"] = "unknown"
    active_flags: list[Literal[
        "waitingOnApproval", "waitingOnUserInput",
    ]] = Field(default_factory=list, max_length=8)
    ephemeral: Optional[bool] = None
    created_at: Optional[int] = Field(default=None, ge=0)
    updated_at: Optional[int] = Field(default=None, ge=0)


class StatusRuntime(_StatusPart):
    app_server_version: Optional[str] = Field(default=None, max_length=128)
    model: Optional[str] = Field(default=None, max_length=256)
    model_provider: Optional[str] = Field(default=None, max_length=256)
    reasoning_effort: Optional[str] = Field(default=None, max_length=64)
    service_tier: Optional[str] = Field(default=None, max_length=64)
    approval_policy: Optional[str] = Field(default=None, max_length=64)
    permission_profile: Optional[str] = Field(default=None, max_length=256)
    sandbox_mode: Optional[str] = Field(default=None, max_length=64)
    web_search: Optional[str] = Field(default=None, max_length=64)


class StatusContext(_StatusPart):
    used_tokens: Optional[int] = Field(default=None, ge=0)
    max_tokens: Optional[int] = Field(default=None, ge=0)
    percentage: Optional[float] = Field(default=None, ge=0)


class StatusAccount(_StatusPart):
    auth_type: Literal["apiKey", "chatgpt", "amazonBedrock", "unknown"]
    plan_type: Optional[str] = Field(default=None, max_length=128)
    requires_openai_auth: bool


class StatusRateLimitWindow(_StatusPart):
    used_percent: Optional[int] = Field(default=None, ge=0)
    resets_at: Optional[int] = Field(default=None, ge=0)
    window_duration_mins: Optional[int] = Field(default=None, ge=0)


class StatusRateLimit(_StatusPart):
    limit_id: Optional[str] = Field(default=None, max_length=128)
    limit_name: Optional[str] = Field(default=None, max_length=256)
    plan_type: Optional[str] = Field(default=None, max_length=128)
    rate_limit_reached_type: Optional[str] = Field(default=None, max_length=128)
    primary: Optional[StatusRateLimitWindow] = None
    secondary: Optional[StatusRateLimitWindow] = None
    # A subscription month is a named cycle, not a fixed number of minutes.
    monthly: Optional[StatusRateLimitWindow] = None


class StatusRateLimitResetCredit(_StatusPart):
    id: ResetCreditId
    granted_at: int = Field(ge=0, le=MAX_SAFE_WIRE_TIMESTAMP_SECONDS)
    expires_at: Optional[int] = Field(
        default=None, ge=0, le=MAX_SAFE_WIRE_TIMESTAMP_SECONDS,
    )
    reset_type: Literal["codexRateLimits", "unknown"]
    status: Literal["available", "redeeming", "redeemed", "unknown"]
    title: Optional[str] = Field(default=None, max_length=256)
    description: Optional[str] = Field(default=None, max_length=2048)


class StatusRateLimitResetCredits(_StatusPart):
    available_count: int = Field(ge=0, le=MAX_SAFE_WIRE_INTEGER)
    # ``None`` means the backend exposed only the count. An empty list means it
    # did return detail rows and none were available. The list may be capped.
    credits: Optional[list[StatusRateLimitResetCredit]] = Field(
        default=None, max_length=MAX_STATUS_RESET_CREDITS,
    )


class StatusDailyUsageBucket(_StatusPart):
    start_date: Annotated[
        str, StringConstraints(pattern=r"^\d{4}-\d{2}-\d{2}$")
    ]
    tokens: int = Field(ge=0, le=MAX_SAFE_WIRE_INTEGER)


class StatusUsage(_StatusPart):
    lifetime_tokens: Optional[int] = Field(default=None, ge=0)
    peak_daily_tokens: Optional[int] = Field(default=None, ge=0)
    current_streak_days: Optional[int] = Field(default=None, ge=0)
    longest_streak_days: Optional[int] = Field(default=None, ge=0)
    longest_running_turn_sec: Optional[int] = Field(default=None, ge=0)
    daily_usage_buckets: list[StatusDailyUsageBucket] = Field(
        default_factory=list, max_length=MAX_STATUS_USAGE_BUCKETS,
    )


class StatusReport(_Base):
    """wrapper -> client: sanitized Codex app-server status snapshot.

    Every nested model forbids extras. The wrapper copies only explicitly
    approved display fields; account email, credentials, config instructions,
    rollout paths/previews and paid credit balances never cross the wire.
    Earned rate-limit reset credits are a separate, explicitly allow-listed
    control surface. Daily activity is limited to validated date/token pairs
    for the latest 53 weeks.
    ``component_errors`` makes partial RPC failure visible without hiding the
    successful sections.
    """
    type: Literal["status_report"] = "status_report"
    # Correlates this snapshot with the reliable GetStatus command that
    # requested it.  Optional for unsolicited/legacy reports.
    request_id: Optional[WireId] = None
    thread: StatusThread
    runtime: StatusRuntime
    context: StatusContext
    account: Optional[StatusAccount] = None
    rate_limits: list[StatusRateLimit] = Field(default_factory=list, max_length=16)
    quota_query_state: Optional[Literal["disabled", "unconfigured", "enabled"]] = None
    reset_credits: Optional[StatusRateLimitResetCredits] = None
    usage: Optional[StatusUsage] = None
    # Entries are ``<component>: <generic reason>``. Raw RPC error text is never
    # allowed, because it may contain provider or account details.
    component_errors: list[StatusErrorText] = Field(default_factory=list, max_length=5)


class RateLimitResetResult(_Base):
    """Private result of one idempotent reset-credit redemption attempt."""
    type: Literal["rate_limit_reset_result"] = "rate_limit_reset_result"
    sid: WireId
    to: WireId
    request_id: WireId
    outcome: RateLimitResetOutcome
    credit_id: Optional[ResetCreditId] = None


class Notice(_Base):
    """Ephemeral, per-session app-server notice.

    Notices are control-plane UI state rather than transcript narrative: the
    wrapper routes them to one resident session but never puts them in history
    or its replay ring.  Every text field is deliberately bounded before it can
    reach a browser.
    """
    type: Literal["notice"] = "notice"
    notice_id: WireId
    severity: NoticeSeverity
    category: NoticeCategory
    title: NoticeTitle
    message: NoticeMessage
    detail: Optional[NoticeDetail] = None
    thread_id: Optional[WireId] = None


class RateLimitUpdate(_Base):
    """Sparse-safe, sanitized rolling engine rate-limit state.

    Codex app-server credits/spend controls and Claude SDK raw/account fields
    are intentionally absent. Names differ slightly from StatusReport so the
    live event remains concise; the Web reducer projects both engines into the
    shared StatusRateLimit view model.
    """
    type: Literal["rate_limit_update"] = "rate_limit_update"
    limit_id: Optional[str] = Field(default=None, max_length=128)
    name: Optional[str] = Field(default=None, max_length=256)
    plan_type: Optional[str] = Field(default=None, max_length=128)
    reached_type: Optional[str] = Field(default=None, max_length=128)
    primary: Optional[StatusRateLimitWindow] = None
    secondary: Optional[StatusRateLimitWindow] = None
    monthly: Optional[StatusRateLimitWindow] = None

    @model_validator(mode="after")
    def has_public_field(self):
        if all(getattr(self, field) is None for field in (
            "limit_id", "name", "plan_type", "reached_type", "primary", "secondary",
            "monthly",
        )):
            raise ValueError("rate_limit_update requires a public field")
        return self


class GetDiff(_Command):
    """client -> wrapper: request a git diff (context + line numbers) for a file.
    `theme` picks delta's light/dark rendering so the panel matches the app."""
    type: Literal["get_diff"] = "get_diff"
    file: str = Field(max_length=4096)
    theme: Literal["light", "dark"] = "light"
    turn_id: Optional[WireId] = None
    revision: Optional[str] = Field(default=None, min_length=1, max_length=64)
    engine: Optional[Engine] = None

    @model_validator(mode="after")
    def require_complete_archive_identity(self):
        fields = (self.turn_id, self.revision, self.engine)
        if any(value is not None for value in fields) and not all(value is not None for value in fields):
            raise ValueError("historical diff requires turn_id, revision and engine together")
        return self


class GetTurnFileChanges(_Command):
    """Read an immutable file-index page without resuming the engine."""
    type: Literal["get_turn_file_changes"] = "get_turn_file_changes"
    sid: WireId
    engine: Engine
    turn_id: WireId
    revision: str = Field(min_length=1, max_length=64)
    offset: int = Field(default=0, ge=0, le=4096, strict=True)
    limit: int = Field(default=64, ge=1, le=64, strict=True)


class TurnFileChangesPage(_Base):
    """Private one-shot response; never retained in the live replay ring."""
    type: Literal["turn_file_changes_page"] = "turn_file_changes_page"
    engine: Engine
    turn_id: WireId
    revision: str = Field(min_length=1, max_length=64)
    offset: int = Field(ge=0, le=4096)
    files: list[TurnFileChange] = Field(max_length=64)
    total_files: int = Field(ge=0, le=4096)
    next_offset: Optional[int] = Field(default=None, ge=1, le=4096)
    request_id: Optional[WireId] = None


class DiffReport(_Base):
    """wrapper -> client: git diff text (one-shot, like ContextReport)."""
    type: Literal["diff_report"] = "diff_report"
    file: str
    diff: str
    request_id: Optional[WireId] = None


class BrowseFiles(_Command):
    """List one session directory without starting or resuming an engine."""

    type: Literal["browse_files"] = "browse_files"
    path: str = Field(default=".", max_length=4096)
    request_id: str = Field(min_length=1, max_length=128)
    offset: int = Field(default=0, ge=0, le=20_000)
    limit: int = Field(default=100, ge=1, le=100)
    hidden: bool = False
    revision: Optional[str] = Field(default=None, max_length=128)


class WorkspaceEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(max_length=1024)
    path: str = Field(max_length=4096)
    kind: Literal["directory", "file", "unsupported"]


class FilesListed(_Base):
    type: Literal["files_listed"] = "files_listed"
    request_id: str
    root: str = ""
    path: str = ""
    kind: Literal["directory", "file"] = "directory"
    parent: Optional[str] = None
    entries: list[WorkspaceEntry] = Field(default_factory=list, max_length=100)
    revision: Optional[str] = None
    next_offset: Optional[int] = None
    error: Optional[str] = None


class GetSessionArtifacts(_Command):
    type: Literal["get_session_artifacts"] = "get_session_artifacts"
    engine: Engine
    space: Space = "code"
    request_id: WireId
    before: Optional[int] = Field(default=None, ge=1, le=MAX_SAFE_WIRE_INTEGER)
    scan_history: bool = False
    history_before: Optional[WireId] = None


class GetSessionArtifactPreview(_Command):
    type: Literal["get_session_artifact_preview"] = "get_session_artifact_preview"
    engine: Engine
    space: Space = "code"
    artifact_id: WireId
    request_id: WireId
    variant: Literal["full", "thumbnail"] = "full"


class SessionArtifactInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: WireId
    name: str = Field(max_length=1024)
    path: PreviewPath
    source: Literal["upload", "delivered"]
    kind: Literal["image", "document", "file"]
    created_at: float = Field(ge=0)
    size: int = Field(ge=0)
    available: bool


class SessionArtifacts(_Base):
    type: Literal["session_artifacts"] = "session_artifacts"
    request_id: WireId
    entries: list[SessionArtifactInfo] = Field(default_factory=list, max_length=40)
    next_before: Optional[int] = None
    has_more: bool = False
    history_before: Optional[WireId] = None
    history_more: bool = False
    error: Optional[str] = Field(default=None, max_length=512)


class GetFilePreview(_Command):
    """client -> wrapper: read one authorized, bounded file preview."""
    type: Literal["get_file_preview"] = "get_file_preview"
    path: PreviewPath
    request_id: WireId


FilePreviewFormat = Literal[
    "markdown", "text", "html", "image", "pdf", "audio", "video",
    "spreadsheet", "presentation", "document", "stl",
]


class FilePreview(_Base):
    """wrapper -> requesting client: bounded source or locally-rendered artifact.

    Binary previews are transported directly through the authenticated relay;
    the relay never writes them to disk. An owner-bound media_id streams video,
    STL or an original download through the Viewer channel.
    When preview bytes differ from the source, ``converted_from`` records its extension.
    """
    type: Literal["file_preview"] = "file_preview"
    directory: bool = False
    path: PreviewPath
    request_id: WireId
    format: FilePreviewFormat = "text"
    content: PreviewContent = ""
    media_type: Optional[Literal[
        "image/png", "image/jpeg", "image/gif", "image/webp", "image/avif",
        "image/svg+xml", "application/pdf", "video/mp4", "video/webm", "model/stl",
        "audio/wav", "audio/mpeg", "audio/mp4", "audio/aac", "audio/flac",
        "audio/ogg", "audio/webm",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ]] = None
    media_id: Optional[str] = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    data: Optional[ArtifactPreviewData] = None
    converted_from: Optional[str] = Field(default=None, max_length=16)
    size: int = Field(default=0, ge=0)
    truncated: bool = False
    mtime_ns: FileMtimeNs = "0"
    revision: Optional[FileRevision] = None
    writable: bool = True
    error: Optional[str] = Field(default=None, max_length=512)


class SaveMarkdown(_Command):
    """client -> wrapper: atomically replace one existing Markdown file.

    The three expected fields form an optimistic concurrency guard. A stale
    editor receives ``conflict`` and never overwrites the newer file.
    """
    type: Literal["save_markdown"] = "save_markdown"
    path: PreviewPath
    request_id: WireId
    content: PreviewContent
    expected_size: int = Field(ge=0, le=FILE_PREVIEW_MAX_BYTES)
    expected_mtime_ns: FileMtimeNs
    expected_revision: FileRevision


class FileSaveResult(_Base):
    """wrapper -> requesting client: correlated Markdown save outcome."""
    type: Literal["file_save_result"] = "file_save_result"
    path: PreviewPath
    request_id: WireId
    status: Literal["saved", "conflict", "error"]
    size: int = Field(default=0, ge=0)
    mtime_ns: FileMtimeNs = "0"
    revision: Optional[FileRevision] = None
    error: Optional[str] = Field(default=None, max_length=512)


class GetPreviewAsset(_Command):
    """client -> wrapper: load a referenced preview image or an HTML result thumbnail."""
    type: Literal["get_preview_asset"] = "get_preview_asset"
    path: PreviewPath
    preview_id: WireId
    request_id: WireId


class PreviewAsset(_Base):
    """wrapper -> requesting client: bounded base64 image for one preview."""
    type: Literal["preview_asset"] = "preview_asset"
    path: PreviewPath
    preview_id: WireId
    request_id: WireId
    media_type: Optional[Literal[
        "image/png", "image/jpeg", "image/gif", "image/webp", "image/avif",
        "image/svg+xml",
    ]] = None
    data: Optional[PreviewAssetData] = None
    error: Optional[str] = Field(default=None, max_length=512)


class PreviewAuthorizationRequired(_Base):
    """One external file needs an explicit requester-local user gesture."""
    type: Literal[
        "preview_authorization_required"
    ] = "preview_authorization_required"
    authorization_id: WireId
    request_id: WireId
    operation: Literal["file_preview", "preview_asset"]
    path: PreviewPath
    resolved_path: PreviewPath
    format: FilePreviewFormat = "text"
    preview_id: Optional[WireId] = None


class AuthorizePreview(_Command):
    """Answer one exact, short-lived external preview challenge."""
    type: Literal["authorize_preview"] = "authorize_preview"
    authorization_id: WireId
    request_id: WireId
    decision: Literal["allow", "deny"]


class PreviewAuthorizationResult(_Base):
    """Small result; after a grant the browser recreates the bounded read."""
    type: Literal[
        "preview_authorization_result"
    ] = "preview_authorization_result"
    authorization_id: WireId
    request_id: WireId
    operation: Optional[Literal["file_preview", "preview_asset"]] = None
    path: Optional[PreviewPath] = None
    status: Literal["granted", "denied", "expired", "changed", "error"]
    preview_id: Optional[WireId] = None
    error: Optional[str] = Field(default=None, max_length=512)


class GetHistory(_Command):
    """client -> wrapper: request a source-bound materialized history page.

    This never uses the live ring and never requires a resident engine. Web
    clients request the lightweight canonical summary; compatibility clients
    may still request the translated full event page. ``before``/``limit`` page
    older turns.
    """
    type: Literal["get_history"] = "get_history"
    session_id: WireId
    client_id: Optional[WireId] = None  # requester, so the wrapper routes History back to=<client_id>
    cwd: Optional[str] = Field(default=None, max_length=4096)
    # Stable cursor for the oldest loaded turn: a user msg_id normally, or the
    # authoritative engine turn_id for an assistant-only automatic continuation.
    before: Optional[WireId] = None
    limit: Optional[int] = Field(default=None, ge=1, le=200)
    detail: Literal["summary", "full"] = "full"


SESSION_SEARCH_HEADER = "X-CC-Remote-Session-Search"


class SearchSessions(_Command):
    """One bounded read of a single sidebar catalog. Empty query cancels this read."""
    type: Literal["search_sessions"] = "search_sessions"
    engine: Literal["claude", "codex", "antigravity"]
    space: Space
    request_id: WireId
    query: str = Field(max_length=128)
    session_ids: list[WireId] = Field(max_length=24)
    include_archived: bool = False


class SessionSearchHit(BaseModel):
    model_config = ConfigDict(extra="forbid")
    turn_id: str = Field(min_length=1, max_length=512)
    client_msg_id: Optional[str] = Field(default=None, max_length=512)
    question: str = Field(max_length=512)
    answer: str = Field(max_length=512)


class SessionSearchResult(_Base):
    type: Literal["session_search_result"] = "session_search_result"
    request_id: WireId
    engine: Engine
    space: Space
    status: Literal["match", "complete", "unsupported", "busy"]
    session_id: Optional[WireId] = None
    hits: list[SessionSearchHit] = Field(default_factory=list, max_length=8)
    scanned: int = Field(default=0, ge=0, le=24)
    incomplete: int = Field(default=0, ge=0, le=24)
    catalog_stale: bool = Field(default=False, exclude_if=lambda v: not v)


TURN_NAVIGATION_HEADER = "X-CC-Remote-Turn-Navigation"
HISTORY_ARCHIVE_HEADER = "X-CC-Remote-History-Archive"


class GetTurnNavigation(_Command):
    """Requester-scoped navigation read. Archive mode uses ``before`` as an overlap proof."""
    type: Literal["get_turn_navigation"] = "get_turn_navigation"
    session_id: WireId
    request_id: WireId
    revision: WireId
    before: WireId
    cwd: Optional[str] = Field(default=None, max_length=4096)
    limit: Optional[int] = Field(default=None, ge=1, le=200)  # seek one indexed page
    archive: bool = Field(default=False, exclude_if=lambda value: not value)
    archive_ack: Optional[int] = Field(
        default=None, ge=1, exclude_if=lambda value: value is None)


class TurnNavigationEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: WireId
    client_msg_id: Optional[WireId] = None
    question: str = Field(max_length=180)
    answer: str = Field(max_length=320)


class TurnNavigationPage(BaseModel):
    model_config = ConfigDict(extra="forbid")
    before: WireId
    limit: int = Field(ge=1, le=200)
    entries: list[TurnNavigationEntry] = Field(max_length=256)


class TurnNavigation(_Base):
    """A bounded index page or chronological archive chunk, outside replay."""
    type: Literal["turn_navigation"] = "turn_navigation"
    session_id: WireId
    request_id: WireId
    revision: WireId
    generation: Optional[WireId] = None
    page: Optional[TurnNavigationPage] = None
    history: Optional[History] = None
    archive_turns: Optional[list[NavigationTurn]] = Field(
        default=None, max_length=512, exclude_if=lambda value: value is None)
    archive_wait: bool = Field(default=False, exclude_if=lambda value: not value)
    archive_total: Optional[int] = Field(
        default=None, ge=0, exclude_if=lambda value: value is None)
    status: Literal["page", "archive", "complete", "history", "unsupported", "error"]


class SessionMessageReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid")
    itemId: WireId
    threadId: WireId
    status: Literal["sending", "queued", "sent", "failed"]


class ClaudeQuestionSummary(BaseModel):
    """Searchable question text and bounded answer, never the full tool input."""
    model_config = ConfigDict(extra="forbid")
    toolUseId: WireId
    kind: Literal["single", "batch", "native"]
    questions: list[AskQuestionText] = Field(min_length=1, max_length=4)
    # Aligned by the Wrapper using exact, unabridged question text.
    answers: Optional[list[list[str]]] = Field(default=None, max_length=4)
    startedTs: Optional[int] = Field(default=None, ge=0)
    reply: Optional[str] = Field(default=None, max_length=8192)
    failed: bool = False
    truncated: bool = False

    @model_validator(mode="after")
    def _check_answers(self):
        if self.answers is not None and (
                len(self.answers) != len(self.questions)
                or sum(len(value) + 1 for row in self.answers for value in row) > 8192):
            raise ValueError("invalid question answers")
        return self


class ResponseProcessSummary(BaseModel):
    """Source-bound process header; its payload remains in GetTurnDetail."""
    model_config = ConfigDict(extra="forbid")
    id: WireId
    background: bool
    answerId: Optional[WireId] = None
    questionToolIds: Optional[list[WireId]] = Field(default=None, max_length=16)
    itemCount: int = Field(ge=0)
    startedTs: Optional[int] = Field(default=None, ge=0)
    doneTs: Optional[int] = Field(default=None, ge=0)


class ConversationTurn(BaseModel):
    """Canonical lightweight turn rendered without replaying raw events."""
    model_config = ConfigDict(extra="forbid")
    id: WireId
    clientMsgId: Optional[WireId] = None
    timedTask: Optional[TimedMessage] = None
    sourceThreadId: Optional[WireId] = None
    sessionMessages: Optional[list[SessionMessageReceipt]] = Field(default=None, max_length=16)
    claudeQuestions: Optional[list[ClaudeQuestionSummary]] = Field(default=None, max_length=16)
    claudeLastCommentary: Optional[str] = Field(default=None, max_length=2048)
    prompt: str = Field(default="", max_length=128 * 1024)
    blocks: list[dict[str, Any]] = Field(default_factory=list, max_length=32)
    done: bool = False
    continuation: Optional[Literal["subagent"]] = None
    forkPointId: Optional[WireId] = None
    checkpointId: Optional[WireId] = None
    interrupted: Optional[bool] = None
    error: Optional[str] = Field(default=None, max_length=64 * 1024)
    images: Optional[list[QueryImage]] = Field(
        default=None, max_length=MAX_ATTACHMENT_COUNT)
    imageRefs: Optional[list[ConversationImageRef]] = Field(
        default=None, max_length=MAX_ATTACHMENT_COUNT)
    files: Optional[list[UserFileMeta]] = Field(
        default=None, max_length=MAX_ATTACHMENT_COUNT)
    ts: Optional[int] = Field(default=None, ge=0)
    doneTs: Optional[int] = Field(default=None, ge=0)
    durationMs: Optional[int] = Field(default=None, ge=0)
    dshTurn: Optional[int] = Field(default=None, ge=0, exclude_if=lambda value: value is None)
    tokenUsage: Optional[TokenUsage] = None
    # Detail size and process visibility are deliberately separate. A deferred
    # payload may contain only a truncated prompt/final answer (or an image),
    # while an official Codex summary may not reveal whether process items
    # exist at all. The browser must never turn either case into a fake
    # "processed" row.
    processDetailState: Literal["none", "present", "unknown"] = "none"
    detailReasons: list[Literal[
        "process", "prompt_truncated", "answer_truncated", "image_deferred",
    ]] = Field(default_factory=list, max_length=4)
    processStartedTs: Optional[int] = Field(default=None, ge=0)
    processDoneTs: Optional[int] = Field(default=None, ge=0)
    detailEventCount: int = Field(default=0, ge=0)
    detailLoaded: bool = False
    responseProcesses: Optional[list[ResponseProcessSummary]] = Field(default=None, max_length=33)
    fileChanges: Optional[TurnChangeSummary] = None


class NavigationTurn(ConversationTurn):
    """An original visible question and its final text, independent of detail."""
    prompt: str = Field(default="", max_length=2 * 1024 * 1024)
    blocks: list[dict[str, Any]] = Field(default_factory=list, max_length=256)


class CodexTerminalFence(BaseModel):
    """Source-bound Codex lifecycle fact independent of History content.

    App-server's terminal notification is authoritative, but a large rollout's
    materialized History page can briefly lag behind it.  A newest-page History
    carries these small exact-turn fences so a reconnect can close the already
    painted row without rescanning or guessing from the last open turn.
    """
    model_config = ConfigDict(extra="forbid")
    turn_id: WireId
    status: Literal["completed", "interrupted", "failed"]
    duration_ms: Optional[int] = Field(
        default=None, ge=0, le=MAX_SAFE_WIRE_INTEGER)
    completed_at: Optional[float] = Field(
        default=None, ge=0, le=MAX_SAFE_WIRE_TIMESTAMP_SECONDS)


class History(_Base):
    """wrapper -> client: one summary or compatibility event page.

    The frame is one-shot and requester-routed, not seq'd/buffered. Summary
    pages carry canonical ``turns`` plus small control rows; full pages carry
    translated ``events``. Live incomplete turns are reconciled client-side.
    """
    type: Literal["history"] = "history"
    session_id: WireId
    # Boot-scoped authoritative transcript revision.  Browsers persist this
    # beside cached turns. A change replaces completed cache state unless an
    # explicit same-generation continuity boundary proves only aliases changed.
    # Wrapper restart and destructive rewind never preserve that continuity.
    revision: WireId
    # Wrapper lifetime that owns build_seq. It lets clients reject a pre-
    # rollback response across revision epochs while still accepting build_seq
    # restarting from one after a real wrapper restart.
    generation: Optional[WireId] = None
    # Stable only across additive message-ID alias updates. A source-family
    # switch, rollback or wrapper restart starts a new continuity boundary.
    # This is not a pagination/detail revision: those still use `revision`.
    continuity_revision: Optional[WireId] = None
    # Monotonic per-session sequence for newest-page builds. Pagination echoes
    # the sequence of the newest page it belongs to, so a browser can reject an
    # older first page without rejecting a valid older page from the same view.
    build_seq: int = Field(default=0, ge=0)
    # Resident-session downstream sequence captured before transcript I/O.
    # When the browser has already consumed a newer live event, this History is
    # still useful for merging older rows but cannot delete the newer live tail.
    live_seq: Optional[int] = Field(default=None, ge=0)
    # False means this frame cannot replace the canonical transcript projection:
    # either `error` describes a parse/read failure, or its populated page is a
    # sampled/changed-during-read preview while an exact refresh runs in background.
    authoritative: bool = True
    error: Optional[str] = Field(default=None, max_length=4096)
    events: list[dict[str, Any]] = Field(default_factory=list)
    turns: list[ConversationTurn] = []
    detail: Literal["summary", "full"] = "full"
    has_more: bool = False            # older turns exist beyond what's returned (pagination)
    oldest_id: Optional[str] = None   # first returned stable turn cursor
    newest_id: Optional[str] = None   # last returned stable turn cursor
    before: Optional[str] = None      # echoes the request's `before`: set => this is an OLDER page (client prepends)
    # Control is revisioned independently from transcript history/build_seq.
    # Browsers may accept a newer control snapshot even when this History's
    # narrative page is stale or non-authoritative.
    control: Optional[SessionControl] = None
    # True => this session's transcript is being appended to by an EXTERNAL process
    # (a native `claude`/`codex` in the user's terminal), not by us. The wrapper
    # mirrors those appends by broadcasting a fresh History; the client renders the
    # session READ-ONLY, since a cc session has a single owner and typing here would
    # fork the conversation.
    external: bool = False
    # Authoritative current takeover intent. Unlike TakeoverState this survives
    # a GetHistory refresh without becoming replayable transcript narrative.
    takeover_pending: bool = False
    # True while the resident wrapper context is running/interrupting. Claude's
    # transcript has no ResultMessage, so the final History TurnEnd is synthetic;
    # clients must not let it close their matching live tail while this is true.
    in_progress: bool = False
    # Exact native/logical Codex ids whose persisted interrupted terminal is a
    # context-compaction boundary for the currently resident managed turn. This
    # is deliberately narrower than ``in_progress``/active turn ownership: a
    # real user interrupt or crash must stay terminal on a cold browser.
    compaction_continuation_turn_ids: list[WireId] = Field(
        default_factory=list, max_length=4)
    # Exact native terminal facts are a separate lifecycle projection.  They
    # may close a stale/incomplete narrative page, but never identify a target
    # by array position and never replace live TurnEnd notifications.
    terminal_fences: list[CodexTerminalFence] = Field(
        default_factory=list, max_length=16)
    # Authoritative replacement after a destructive history mutation such as
    # Codex rollback. Ordinary loads merge with a live tail; reset loads must
    # discard turns that the engine has just removed.
    reset: bool = False


class GetTurnDetail(_Command):
    """client -> wrapper: fetch heavyweight records for one visible turn."""
    type: Literal["get_turn_detail"] = "get_turn_detail"
    session_id: WireId
    turn_id: WireId
    client_id: Optional[WireId] = None
    revision: Optional[WireId] = None
    # Opaque, revision-bound cursor returned by a newer TurnDetail page.
    before: Optional[WireId] = None
    limit: int = Field(default=192, ge=1, le=256)


class TurnDetail(_Base):
    """wrapper -> requester: one translated event page for a visible turn."""
    type: Literal["turn_detail"] = "turn_detail"
    session_id: WireId
    turn_id: WireId
    revision: WireId
    authoritative: bool = True
    error: Optional[str] = Field(default=None, max_length=4096)
    # The requested opaque page no longer has its immutable backing snapshot.
    # Browsers must restart this turn at before=None rather than retrying the
    # same cursor or treating a silently substituted newest page as older.
    reset_required: bool = False
    events: list[dict[str, Any]] = Field(default_factory=list)
    has_more: bool = False
    oldest_cursor: Optional[WireId] = None
    has_newer: bool = False
    newer_cursor: Optional[WireId] = None
    before: Optional[WireId] = None


ResourceMode = Literal["performance", "balanced", "low_memory"]


class GetResourceProfile(_Command):
    type: Literal["get_resource_profile"] = "get_resource_profile"
    request_id: WireId


class SetResourceProfile(_Command):
    type: Literal["set_resource_profile"] = "set_resource_profile"
    request_id: WireId
    mode: ResourceMode
    claude_idle_reclaim: Optional[bool] = Field(default=None, strict=True)


class ResourceProfile(_Base):
    """Machine-scoped budgets. A change notification has no request id."""
    type: Literal["resource_profile"] = "resource_profile"
    request_id: Optional[WireId] = None
    mode: Optional[ResourceMode] = None
    replay_bytes: Optional[int] = None
    detail_bytes: Optional[int] = None
    prefetch: Optional[bool] = None
    claude_idle_reclaim: Optional[bool] = None
    claude_idle_seconds: Optional[int] = None
    claude_sleeping: Optional[int] = None
    claude_unconfirmed: Optional[int] = None
    error: Optional[str] = None


class GetAgentSettings(_Command):
    """Read only observed child settings for the visible cards in one session."""
    type: Literal["get_agent_settings"] = "get_agent_settings"
    session_id: WireId
    request_id: WireId
    run_ids: list[WireId] = Field(min_length=1, max_length=32)


class AgentRuntimeSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    model: str | None = Field(default=None, max_length=128)
    effort: str | None = Field(default=None, max_length=32)


class AgentSettings(_Base):
    type: Literal["agent_settings"] = "agent_settings"
    session_id: WireId
    request_id: WireId
    items: dict[WireId, AgentRuntimeSettings] = Field(default_factory=dict, max_length=32)
    # Only the Relay emits this to its Web client for pre-v104 devices.
    unsupported: bool = Field(default=False, exclude_if=lambda value: not value)
    # Only budget-limited scans need another page. Missing observations do not.
    scanning: list[WireId] = Field(default_factory=list, max_length=32, exclude_if=lambda ids: not ids)


class GetAgentDetail(_Command):
    """client -> wrapper: fetch one subagent or detached task detail page."""
    type: Literal["get_agent_detail"] = "get_agent_detail"
    session_id: WireId
    run_id: WireId
    request_id: WireId
    client_id: Optional[WireId] = None
    revision: Optional[WireId] = None
    detail_revision: Optional[WireId] = None
    before: Optional[WireId] = None
    limit: int = Field(default=192, ge=1, le=256)


class AgentDetail(_Base):
    """wrapper -> requester: one read-only page from a subagent run or task.

    For Claude, ``run_id`` is a stable public hash of the spawning Agent tool call. Raw
    Claude agent ids, delegated prompts and output-file paths never cross this
    boundary. Live batches are unbuffered hints; a normal response is always a
    source-backed or resident authoritative snapshot. Codex cards resolve a
    native child only after verifying account-local ancestry to this session.
    An async-task run id returns its sanitized launch parameters for this session.
    """
    type: Literal["agent_detail"] = "agent_detail"
    session_id: WireId
    run_id: WireId
    request_id: Optional[WireId] = None
    revision: WireId
    detail_revision: WireId
    authoritative: bool = True
    live: bool = False
    title: str = Field(default="协作代理", min_length=1, max_length=1024)
    parent_run_id: Optional[WireId] = None
    status: ProcessStatus = "unknown"
    error: Optional[str] = Field(default=None, max_length=4096)
    events: list[dict[str, Any]] = Field(default_factory=list)
    through_seq: int = Field(default=0, ge=0)
    has_more: bool = False
    oldest_cursor: Optional[WireId] = None
    has_newer: bool = False
    newer_cursor: Optional[WireId] = None
    before: Optional[WireId] = None


class GetHistoryImage(_Command):
    """client -> wrapper: fetch one indexed historical user image."""
    type: Literal["get_history_image"] = "get_history_image"
    session_id: WireId
    turn_id: WireId
    image_id: WireId
    variant: Literal["thumbnail", "full"]
    request_id: WireId
    client_id: Optional[WireId] = None
    revision: Optional[WireId] = None


class HistoryImage(_Base):
    """wrapper -> requester: correlated thumbnail or full historical image."""
    type: Literal["history_image"] = "history_image"
    session_id: WireId
    turn_id: WireId
    image_id: WireId
    variant: Literal["thumbnail", "full"]
    request_id: WireId
    revision: WireId
    media_type: Optional[Literal[
        "image/png", "image/jpeg", "image/jpg", "image/webp",
    ]] = None
    width: Optional[int] = Field(default=None, ge=1, le=8192)
    height: Optional[int] = Field(default=None, ge=1, le=8192)
    data: Optional[AttachmentData] = None
    error: Optional[str] = Field(default=None, max_length=512)


class HistoryInvalidated(_Base):
    """Small replayable barrier emitted before destructive history replacement.

    A complete History frame can exceed the bounded ring and is intentionally
    one-shot. This marker remains replayable, so an offline client always drops
    turns removed by rollback before its next transcript refresh is merged.
    """

    type: Literal["history_invalidated"] = "history_invalidated"
    session_id: WireId
    revision: WireId
    reason: Literal["rollback"] = "rollback"


class ArtifactInvalidated(_Base):
    """Replayable barrier for previews made stale by workspace mutations."""

    type: Literal["artifact_invalidated"] = "artifact_invalidated"
    session_id: WireId
    reason: Literal["rollback", "session_migration"] = "rollback"


class AskQuestion(BaseModel):
    """One bounded page of an interactive question batch."""

    model_config = ConfigDict(extra="forbid", strict=True)
    question: AskQuestionText
    header: Optional[str] = Field(default=None, max_length=512)
    options: list[AskOption] = Field(default_factory=list, max_length=ASK_OPTION_MAX_COUNT)
    allow_text: bool = False
    secret: bool = False
    multi_select: bool = False
    plan_document: Optional[str] = Field(default=None, max_length=64 * 1024)

    @model_validator(mode="after")
    def choices_or_text(self):
        if not self.allow_text and len(self.options) < ASK_OPTION_MIN_COUNT:
            raise ValueError("ask_user requires 2-5 options unless text input is enabled")
        if self.multi_select and len(self.options) < ASK_OPTION_MIN_COUNT:
            raise ValueError("multi-select ask_user requires 2-5 options")
        return self


class ModelFallbackPrompt(BaseModel):
    """Native Claude confirmation, kept only with the pending interaction."""

    model_config = ConfigDict(extra="forbid", strict=True)
    original_model: str = Field(max_length=128, pattern=r"^claude-[a-zA-Z0-9._-]{1,100}(?:\[1m\])?$")
    fallback_model: str = Field(max_length=128, pattern=r"^claude-[a-zA-Z0-9._-]{1,100}(?:\[1m\])?$")
    turn_id: Optional[WireId] = None
    original_prompt: Optional[str] = Field(default=None, max_length=2 * 1024 * 1024)


class AskUser(_Base, AskQuestion):
    """One pending interaction. A batch is answered atomically in page order.

    Top-level fields describe its first question for summary surfaces; they
    never authorize submitting only that page when ``questions`` is present.
    """

    type: Literal["ask_user"] = "ask_user"
    # Live-only, stripped before journal/ring storage and pending-question sync.
    notification_context: Optional[TurnNotificationContext] = None
    ask_id: WireId
    approval_diff: Optional[str] = Field(default=None, max_length=64 * 1024, exclude_if=lambda value: value is None)
    model_fallback: Optional[ModelFallbackPrompt] = None
    dismiss_actions: Optional[list[Literal["decline", "cancel"]]] = Field(default=None, max_length=2)
    questions: Optional[list[AskQuestion]] = Field(
        default=None, min_length=1, max_length=ASK_QUESTION_MAX_COUNT)

    @model_validator(mode="after")
    def first_question_matches(self):
        if self.questions is not None:
            first = self.questions[0].model_dump()
            if any(getattr(self, key) != value for key, value in first.items()):
                raise ValueError("ask_user summary must match its first question")
        return self


class AskUserSync(_Base):
    """Wrapper -> one client: authoritative pending-question baseline.

    This unsequenced Hello frame means that every AskUser immediately following
    it for the same ``sid`` is the complete set visible to that client. It is
    deliberately independent of the replay ring: a retained historical ask is
    not evidence that the question is still open.
    """
    type: Literal["ask_user_sync"] = "ask_user_sync"


class AskUserClosed(_Base):
    """wrapper -> client: replayable terminal boundary for an AskUser card."""
    type: Literal["ask_user_closed"] = "ask_user_closed"
    ask_id: WireId
    reason: Literal["answered", "cancelled", "declined", "timeout", "superseded"]


class AnswerQuestion(_Command):
    """client -> wrapper: the user's answer to an AskUser prompt. answer is the
    selected option's label (or free text if the agent allowed it)."""
    type: Literal["answer_question"] = "answer_question"
    ask_id: WireId
    action: Optional[Literal["decline", "cancel"]] = None
    answer: Optional[AskAnswer] = None
    answers: Optional[list[AskAnswer]] = Field(
        default=None, min_length=1, max_length=ASK_QUESTION_MAX_COUNT)

    @model_validator(mode="after")
    def exactly_one_answer_shape(self):
        if sum(value is not None for value in (self.answer, self.answers, self.action)) != 1:
            raise ValueError("provide one of answer, answers, or action")
        return self


class GetGoal(_Command):
    type: Literal["get_goal"] = "get_goal"


class SetGoal(_Command):
    type: Literal["set_goal"] = "set_goal"
    objective: Optional[str] = Field(default=None, max_length=16 * 1024)
    status: Optional[GoalStatus] = None
    token_budget: Optional[int] = Field(default=None, ge=1)


class ClearGoal(_Command):
    type: Literal["clear_goal"] = "clear_goal"


class DismissGoal(_Command):
    """Hide one exact Goal generation on every connected client."""

    type: Literal["dismiss_goal"] = "dismiss_goal"
    goal_id: WireId


class AcknowledgeCompletion(_Command):
    """Mark one exact main-session completion as seen across clients."""

    type: Literal["acknowledge_completion"] = "acknowledge_completion"
    completion_id: WireId


class ThreadGoal(BaseModel):
    """Display-safe goal state shared by the Codex and Claude engines.

    Keep this model explicit and extra-forbidden: Codex's app-server goal API is
    experimental, so blindly forwarding its response would make every future
    server field part of cc-remote's public wire protocol.  Claude's transcript
    bridge uses the same base fields and only the four lifecycle extensions
    below.
    """

    model_config = ConfigDict(extra="forbid", strict=True)

    threadId: WireId
    objective: str = Field(min_length=1, max_length=16 * 1024)
    status: GoalStatus
    engine: Engine
    tokenBudget: Optional[int] = Field(default=None, ge=1)
    tokensUsed: int = Field(ge=0)
    timeUsedSeconds: int = Field(ge=0)
    # Codex emits integer epoch seconds; Claude's transcript bridge preserves
    # sub-second timestamps. Both are safe wire numbers and intentionally
    # accepted without coercing strings/bools under strict mode.
    createdAt: Optional[Union[int, float]] = Field(default=None, ge=0)
    updatedAt: Optional[Union[int, float]] = Field(default=None, ge=0)
    # Claude Code native /goal lifecycle extensions.
    iterations: Optional[int] = Field(default=None, ge=0)
    lastReason: Optional[str] = Field(default=None, max_length=16 * 1024)
    setAt: Optional[float] = Field(default=None, ge=0)
    tokensAtStart: Optional[int] = Field(default=None, ge=0)


class GoalState(_Base):
    """Authoritative engine goal. goal=None means no active goal.

    Both engines expose the common camelCase fields used by Codex
    (threadId/objective/status/tokensUsed/timeUsedSeconds). Claude may add
    iterations, lastReason, setAt, and tokensAtStart.
    """
    type: Literal["goal_state"] = "goal_state"
    goal: Optional[ThreadGoal] = None
    # Opaque identity for the exact objective generation. DismissGoal echoes it
    # so a delayed click can never hide a replacement Goal.
    goal_id: Optional[WireId] = None
    dismissed: bool = False
    # Present only on the one-shot GetGoal response. Broadcast mutations omit
    # it, so clients can freeze request-time surface ownership without changing
    # the normal per-session Goal stream.
    request_id: Optional[WireId] = None


class CompletionState(_Base):
    """Authoritative cross-client unread state for a main-session turn."""

    type: Literal["completion_state"] = "completion_state"
    completion_id: Optional[WireId] = None
    unread: bool = False
    revision: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def unread_requires_identity(self):
        if self.unread and self.completion_id is None:
            raise ValueError("unread completion state requires completion_id")
        return self


AnyMessage = Union[
    PrepareDirectoryAction, RunDirectoryAction, DirectoryActionPlan, DirectoryActionProgress,
    GetRewindPreview, RewindPreview,
    ReorderQueuedQueries,
    GetSessionArtifacts, GetSessionArtifactPreview, SessionArtifacts,
    ReadDsh, DshReadResult, ActDshSubagent, ActDshGoal, DownloadDsh, DshDownloadChunk,
    DshState, DshCommandResult, SetDshControl,
    AntigravityAvailability, AntigravityState, SetAntigravityOption, AntigravityAuth, AntigravityAuthResult,
    GetAntigravityQuota, AntigravityQuota,
    BrowseFiles, FilesListed, SetCodexContext, CodexContext,
    GetResourceProfile, SetResourceProfile, ResourceProfile,
    GetAgentSettings, AgentSettings,
    GetTurnFileChanges, TurnFileChangesPage,
    Hello, Query, CancelQueuedQuery, GetQueuedQuery, QueuedQueryDetail, UpdateQueuedQuery, QueuedQueryUpdated, QueryQueueState, Steer, Interrupt, StopBackgroundAgent, Takeover, TakeoverState, SessionControl, SetModel, SetEffort, SetAutoCompact, SetServiceTier, SetCollaborationMode, SetPerm, GetPermissionProfiles, SetPermissionProfile, SetWebSearch, Fast, CollaborationMode, OpenBtw, CloseBtw, SyncBtw, BtwOpened, BtwSync, BtwClosed, GetContext, GetStatus, ConsumeRateLimitResetCredit, GetDiff, GetFilePreview, SaveMarkdown, GetPreviewAsset, AuthorizePreview, GetHistory, GetTurnDetail, GetAgentDetail, GetHistoryImage, GetModels, GetEngineCapabilities, ManageEnginePlugin, ManageEngineSkill, ManageEngineHook, ListSessions, SwitchSession, NewSession, DeleteWorkSession, DeleteSession, RollbackSession, RollbackResult, CompactSession, StartReview, GetWorkDashboard, CreateWorkProject, DeleteWorkProject, AddWorkSource, DeleteWorkSource, CreateWorkPlugin, DeleteWorkPlugin, CreateWorkSchedule, DeleteWorkSchedule, GetWorkArtifacts, ListDir, Ping, Pong, CommandAck,
    ReplayStart, ReplayEnd, Snapshot, StateEvent, Model, Effort, AutoCompact, Perm, PermissionProfiles, PermissionProfile, WebSearch, ContextReport, StatusReport, RateLimitResetResult, Notice, RateLimitUpdate, DiffReport, FilePreview, FileSaveResult, PreviewAsset, PreviewAuthorizationRequired, PreviewAuthorizationResult, History, TurnDetail, AgentDetail, HistoryImage, HistoryInvalidated, ArtifactInvalidated, Models, EngineCapabilities, AskUser, AskUserSync, AskUserClosed, AnswerQuestion, BackgroundProcessSync,
    SessionList, SessionListInvalidated, SessionActivity, SessionFocus, SessionRekey, RenameSession, ArchiveSession, PinSession, WorkDashboard, WorkArtifacts,
    ForkSession, ForkSessionWorktree, SessionForked, MigrateSession, SessionMigrated, DirList,
    GetGoal, SetGoal, ClearGoal, DismissGoal, GoalState,
    ClaudePlanState, GetClaudePlan, DismissClaudePlan,
    AcknowledgeCompletion, CompletionState,
    UserMsg, TurnSteered, AssistantMsgStart, Delta, ToolUse, ToolDelta, ToolResult,
    AssistantMsgEnd, ProcessEvent, TurnPlan, TurnDiff, TurnFileChanges, TurnBinding,
    TurnUsage, TurnEnd, Error, WrapperDisconnected, WrapperReconnected,
]

# Session-narrative events the wrapper seqs and buffers. Replay/snapshot/
# control frames (replay_start, replay_end, snapshot, ask_user_sync,
# background_process_sync,
# wrapper_disconnected, wrapper_reconnected) are synthesized per-reconnect and
# are NOT seq'd/buffered.
DOWNSTREAM_TYPES = frozenset({
    "user_msg", "turn_steered", "state", "model", "effort", "auto_compact", "perm", "dsh_state", "antigravity_state",
    "permission_profile", "web_search", "fast", "codex_context",
    "collaboration_mode", "session_control", "query_queue", "btw_opened",
    "assistant_msg_start", "delta", "tool_use", "tool_delta", "tool_result",
    "assistant_msg_end", "process", "turn_plan", "turn_diff", "turn_file_changes", "turn_binding",
    "turn_usage", "turn_end", "completion_state", "claude_plan_state",
    "error", "ask_user", "ask_user_closed", "history_invalidated", "artifact_invalidated",
})

_TYPE_MAP: dict[str, type[BaseModel]] = {
    "prepare_directory_action": PrepareDirectoryAction,
    "run_directory_action": RunDirectoryAction,
    "directory_action_plan": DirectoryActionPlan,
    "directory_action_progress": DirectoryActionProgress,
    "get_session_artifacts": GetSessionArtifacts,
    "get_session_artifact_preview": GetSessionArtifactPreview,
    "session_artifacts": SessionArtifacts,
    "browse_files": BrowseFiles,
    "files_listed": FilesListed,
    "set_codex_context": SetCodexContext,
    "codex_context": CodexContext,
    "hello": Hello,
    "query": Query,
    "cancel_queued_query": CancelQueuedQuery,
    "reorder_queued_queries": ReorderQueuedQueries,
    "get_queued_query": GetQueuedQuery,
    "queued_query_detail": QueuedQueryDetail,
    "update_queued_query": UpdateQueuedQuery,
    "queued_query_updated": QueuedQueryUpdated,
    "query_queue": QueryQueueState,
    "steer": Steer,
    "interrupt": Interrupt,
    "stop_background_agent": StopBackgroundAgent,
    "takeover": Takeover,
    "takeover_state": TakeoverState,
    "session_control": SessionControl,
    "set_model": SetModel,
    "set_effort": SetEffort,
    "set_auto_compact": SetAutoCompact,
    "set_service_tier": SetServiceTier,
    "set_collaboration_mode": SetCollaborationMode,
    "open_btw": OpenBtw,
    "close_btw": CloseBtw,
    "sync_btw": SyncBtw,
    "btw_opened": BtwOpened,
    "btw_sync": BtwSync,
    "btw_closed": BtwClosed,
    "set_perm": SetPerm,
    "get_permission_profiles": GetPermissionProfiles,
    "permission_profiles": PermissionProfiles,
    "set_permission_profile": SetPermissionProfile,
    "permission_profile": PermissionProfile,
    "set_web_search": SetWebSearch,
    "web_search": WebSearch,
    "get_context": GetContext,
    "get_status": GetStatus,
    "consume_rate_limit_reset_credit": ConsumeRateLimitResetCredit,
    "get_diff": GetDiff,
    "get_turn_file_changes": GetTurnFileChanges,
    "turn_file_changes_page": TurnFileChangesPage,
    "get_file_preview": GetFilePreview,
    "save_markdown": SaveMarkdown,
    "get_preview_asset": GetPreviewAsset,
    "authorize_preview": AuthorizePreview,
    "get_history": GetHistory,
    "search_sessions": SearchSessions,
    "session_search_result": SessionSearchResult,
    "get_turn_navigation": GetTurnNavigation,
    "turn_navigation": TurnNavigation,
    "get_turn_detail": GetTurnDetail,
    "get_resource_profile": GetResourceProfile,
    "set_resource_profile": SetResourceProfile,
    "resource_profile": ResourceProfile,
    "get_agent_settings": GetAgentSettings,
    "agent_settings": AgentSettings,
    "get_agent_detail": GetAgentDetail,
    "get_history_image": GetHistoryImage,
    "get_models": GetModels,
    "models": Models,
    "read_dsh": ReadDsh,
    "dsh_read_result": DshReadResult,
    "act_dsh_subagent": ActDshSubagent,
    "act_dsh_goal": ActDshGoal,
    "download_dsh": DownloadDsh,
    "dsh_download_chunk": DshDownloadChunk,
    "dsh_state": DshState,
    "antigravity_state": AntigravityState,
    "antigravity_availability": AntigravityAvailability,
    "set_antigravity_option": SetAntigravityOption,
    "antigravity_auth": AntigravityAuth,
    "antigravity_auth_result": AntigravityAuthResult,
    "get_antigravity_quota": GetAntigravityQuota,
    "antigravity_quota": AntigravityQuota,
    "dsh_command_result": DshCommandResult,
    "set_dsh_control": SetDshControl,
    "get_engine_capabilities": GetEngineCapabilities,
    "engine_capabilities": EngineCapabilities,
    "manage_engine_plugin": ManageEnginePlugin,
    "manage_engine_skill": ManageEngineSkill,
    "manage_engine_hook": ManageEngineHook,
    "list_sessions": ListSessions,
    "switch_session": SwitchSession,
    "new_session": NewSession,
    "delete_work_session": DeleteWorkSession,
    "delete_session": DeleteSession,
    "rollback_session": RollbackSession,
    "rollback_result": RollbackResult,
    "get_rewind_preview": GetRewindPreview,
    "rewind_preview": RewindPreview,
    "compact_session": CompactSession,
    "start_review": StartReview,
    "get_work_dashboard": GetWorkDashboard,
    "create_work_project": CreateWorkProject,
    "delete_work_project": DeleteWorkProject,
    "add_work_source": AddWorkSource,
    "delete_work_source": DeleteWorkSource,
    "create_work_plugin": CreateWorkPlugin,
    "delete_work_plugin": DeleteWorkPlugin,
    "create_work_schedule": CreateWorkSchedule,
    "delete_work_schedule": DeleteWorkSchedule,
    "get_work_artifacts": GetWorkArtifacts,
    "rename_session": RenameSession,
    "archive_session": ArchiveSession,
    "pin_session": PinSession,
    "fork_session": ForkSession,
    "fork_session_worktree": ForkSessionWorktree,
    "session_forked": SessionForked,
    "migrate_session": MigrateSession,
    "session_migrated": SessionMigrated,
    "list_dir": ListDir,
    "dir_list": DirList,
    "ping": Ping,
    "pong": Pong,
    "command_ack": CommandAck,
    "replay_start": ReplayStart,
    "replay_end": ReplayEnd,
    "snapshot": Snapshot,
    "state": StateEvent,
    "model": Model,
    "effort": Effort,
    "auto_compact": AutoCompact,
    "fast": Fast,
    "collaboration_mode": CollaborationMode,
    "perm": Perm,
    "context_report": ContextReport,
    "status_report": StatusReport,
    "rate_limit_reset_result": RateLimitResetResult,
    "notice": Notice,
    "rate_limit_update": RateLimitUpdate,
    "diff_report": DiffReport,
    "file_preview": FilePreview,
    "file_save_result": FileSaveResult,
    "preview_asset": PreviewAsset,
    "preview_authorization_required": PreviewAuthorizationRequired,
    "preview_authorization_result": PreviewAuthorizationResult,
    "work_artifacts": WorkArtifacts,
    "history": History,
    "turn_detail": TurnDetail,
    "agent_detail": AgentDetail,
    "history_image": HistoryImage,
    "history_invalidated": HistoryInvalidated,
    "artifact_invalidated": ArtifactInvalidated,
    "ask_user": AskUser,
    "ask_user_sync": AskUserSync,
    "ask_user_closed": AskUserClosed,
    "answer_question": AnswerQuestion,
    "get_goal": GetGoal,
    "set_goal": SetGoal,
    "clear_goal": ClearGoal,
    "dismiss_goal": DismissGoal,
    "get_claude_plan": GetClaudePlan,
    "dismiss_claude_plan": DismissClaudePlan,
    "claude_plan_state": ClaudePlanState,
    "goal_state": GoalState,
    "acknowledge_completion": AcknowledgeCompletion,
    "completion_state": CompletionState,
    "session_list": SessionList,
    "session_list_invalidated": SessionListInvalidated,
    "session_activity": SessionActivity,
    "session_focus": SessionFocus,
    "session_rekey": SessionRekey,
    "work_dashboard": WorkDashboard,
    "user_msg": UserMsg,
    "turn_steered": TurnSteered,
    "assistant_msg_start": AssistantMsgStart,
    "delta": Delta,
    "tool_use": ToolUse,
    "tool_delta": ToolDelta,
    "tool_result": ToolResult,
    "assistant_msg_end": AssistantMsgEnd,
    "process": ProcessEvent,
    "background_process_sync": BackgroundProcessSync,
    "turn_plan": TurnPlan,
    "turn_diff": TurnDiff,
    "turn_file_changes": TurnFileChanges,
    "turn_binding": TurnBinding,
    "turn_end": TurnEnd,
    "turn_usage": TurnUsage,
    "error": Error,
    "wrapper_disconnected": WrapperDisconnected,
    "wrapper_reconnected": WrapperReconnected,
}


class ProtocolError(Exception):
    pass


def deserialize(
    raw: str | bytes, *,
    allow_additive_fields: bool = False,
    wire_protocol: int | None = None,
) -> AnyMessage:
    try:
        data = json.loads(raw)
    except (ValueError, UnicodeDecodeError, TypeError) as exc:
        raise ProtocolError("invalid JSON payload") from exc
    if not isinstance(data, dict):
        raise ProtocolError("payload must be a JSON object")
    if wire_protocol is None:
        wire_protocol = PROTOCOL_VERSION
    if data.get("v") != wire_protocol:
        raise ProtocolError(f"protocol version mismatch; expected v{wire_protocol}")
    t = data.get("type")
    cls = _TYPE_MAP.get(t)
    if cls is None:
        raise ProtocolError("unknown message type")
    try:
        return cls.model_validate(data, extra="ignore" if allow_additive_fields else None)  # type: ignore[return-value]
    except ValidationError as exc:
        # Pydantic's default string includes attacker-controlled input_value.
        # Keep only bounded field locations and stable error kinds so malformed
        # prompts/attachments can never be copied into relay or wrapper logs.
        summaries = []
        for error in exc.errors(
            include_url=False, include_context=False, include_input=False)[:8]:
            location = ".".join(str(part) for part in error.get("loc", ())) or "payload"
            summaries.append(f"{location}:{error.get('type', 'invalid')}")
        detail = ", ".join(summaries) or "validation failed"
        raise ProtocolError(f"invalid {t} message ({detail})") from exc


def serialize(msg: BaseModel) -> str:
    # ``owner_id`` is a relay-only routing envelope. Avoid adding a null field
    # to every ordinary event.
    common_exclude = ({"owner_id"}
                      if getattr(msg, "owner_id", None) is None else set())
    if isinstance(msg, SetResourceProfile) and msg.claude_idle_reclaim is None:
        common_exclude.add("claude_idle_reclaim")  # v107 rejects extra fields, including null.
    if isinstance(msg, ContextReport):
        exclude: set[str] = set(common_exclude)
        if all(value is None for value in (
                msg.session_tokens, msg.fixed_tokens,
                msg.session_percentage)):
            # Keep the existing Code wire shape byte-for-field compatible. The
            # optional breakdown exists only on Work reports that actually have
            # a trustworthy new-session baseline.
            exclude.update({
                "session_tokens", "fixed_tokens", "session_percentage",
            })
        if msg.available is None:
            exclude.add("available")
        if msg.auto_compact_threshold_tokens is None:
            exclude.add("auto_compact_threshold_tokens")
        if msg.raw_max_tokens is None:
            exclude.add("raw_max_tokens")
        if exclude:
            return msg.model_dump_json(exclude=exclude)
    return msg.model_dump_json(exclude=common_exclude)


def is_downstream(msg: BaseModel) -> bool:
    return msg.type in DOWNSTREAM_TYPES


def is_reliable_command(msg: BaseModel) -> bool:
    """True only for client commands that participate in cmd_id ACK/retry."""
    return isinstance(msg, _Command)


def is_client_message(msg: BaseModel) -> bool:
    """Whether a browser/TUI is allowed to originate this wire message.

    Deserialization covers both directions, so the relay must still enforce the
    role boundary. This prevents an authenticated client from feeding large
    wrapper-only History/tool/result frames into the wrapper's command queue.
    """
    return (
        isinstance(msg, _Command)
        or isinstance(msg, Ping)
        or (isinstance(msg, Hello) and msg.role == "client")
    )
