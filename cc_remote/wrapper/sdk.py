"""ClaudeSDKClient lifecycle: connect / query / interrupt / receive / resume.

Isolates the one version-sensitive call site (`include_partial_messages` on
ClaudeAgentOptions) so an SDK upgrade touches only this file. Code sessions use
Claude's ordinary setting sources. An explicit multi-account profile keeps the
real HOME, selects its native storage boundary with ``CLAUDE_CONFIG_DIR``, and
loads only that profile's user settings. Project/local settings cannot silently
replace the selected provider, and cc-remote never opens or promotes the
profile's credential-bearing file. Work sessions use one wrapper-owned settings
file containing only provider connectivity and the fail-closed sandbox; they
must never inherit user/project memory, hooks or skills. Permission mode is
explicit live session state and survives reconnects.
"""
from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager
from itertools import count
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Literal
from uuid import uuid4

from claude_agent_sdk import (
    ClaudeSDKClient, ClaudeAgentOptions, PermissionResultDeny,
    __version__ as SDK_VERSION,
)
from claude_agent_sdk._internal.message_parser import parse_message as _parse_sdk_message
from claude_agent_sdk.types import (
    AssistantMessage,
    ResultMessage,
    ServerToolResultBlock,
    SystemMessage,
    ToolResultBlock,
    UserMessage,
)
from mcp.server import Server

from cc_remote.config import WrapperConfig
from cc_remote.claude_paths import claude_config_dir
from cc_remote.wrapper.artifact_inspection import SERVER_NAME as ARTIFACT_PREVIEW_SERVER
from cc_remote.wrapper.artifact_inspection import FILE_LINK_GUIDANCE, UploadReader, make_artifact_server
from cc_remote.wrapper.claude_settings import save_user_defaults
from cc_remote.claude_permissions import CLAUDE_PERMISSION_MODES, native_permission_mode
from cc_remote.claude_process_work import ClaudeProcessWork
from cc_remote.claude_steering import (
    ClaudeSteerRejected, PendingSteers, background_end_ids, is_human_result, is_managed_input,
    is_synthetic_user, steer_message,
)
from cc_remote.log import logger
from cc_remote.protocol import MAX_SAFE_WIRE_INTEGER
from cc_remote.wrapper.child_env import claude_profile_child_env
from cc_remote.wrapper.claude_transport import account_isolated_transport
from cc_remote.wrapper.claude_rewind import (
    ClaudeConversationRewindCapability,
    ClaudeConversationRewindResult,
    ClaudeRewindError,
    classify_control_failure,
    is_unsupported_control_error,
    parse_conversation_rewind_response,
    response_proves_conversation_rewind,
    validate_rewind_target,
)
from cc_remote.wrapper.claude_runtime import inspect_claude_runtime
from cc_remote.wrapper.claude_model_fallback import model_fallback_event
from cc_remote.wrapper.claude_compaction import (
    ClaudeCompaction, compact_context_usage,
)
from cc_remote.wrapper.claude_steer import ClaudeResultBeforeSteer
from cc_remote.wrapper.claude_controls import (
    CLAUDE_DEFAULT_AUTO_COMPACT_MODE,
    claude_auto_compact_cli_value,
    valid_claude_auto_compact,
    validate_claude_auto_compact_window,
    valid_claude_model,
)
from cc_remote.wrapper.stream import claude_background_tasks, claude_task_is_active
from cc_remote.wrapper.work_prompt import WORK_SYSTEM_PROMPT
from cc_remote.wrapper.work_context import claude_recent_context_usage
from cc_remote.wrapper import claude_catalog
from cc_remote.wrapper.claude_goal import (
    NO_GOAL_EVENT,
    active_goal_from_message,
    current_goal,
    goal_message_update,
    make_claude_goal,
    read_claude_goal,
)

if TYPE_CHECKING:
    from cc_remote.claude_service.client import RemoteClient

log = logger("cc_remote.wrapper.sdk")

CLAUDE_DEFAULT_MODEL = "claude-opus-5[1m]"
CLAUDE_DEFAULT_EFFORT = None
CLAUDE_EFFORT_LEVELS = frozenset({"low", "medium", "high", "xhigh", "max"})
CLAUDE_MAX_BUFFER_SIZE = 16 * 1024 * 1024
_CLAUDE_1M_MODEL_PINS = {
    "opus": "opus[1m]",
    "opus[1m]": "opus[1m]",
    "claude-opus-5": CLAUDE_DEFAULT_MODEL,
    "claude-opus-5[1m]": CLAUDE_DEFAULT_MODEL,
    "claude-fable-5-1": "claude-fable-5-1[1m]",
    "claude-fable-5-1[1m]": "claude-fable-5-1[1m]",
    "claude-mythos-5-1": "claude-mythos-5-1[1m]",
    "claude-mythos-5-1[1m]": "claude-mythos-5-1[1m]",
}
_CONVERSATION_REWIND_PROBE_UUID = "00000000-0000-0000-0000-000000000000"
_CONTEXT_CONTROL_TIMEOUT = 60.0
_CONTEXT_STARTUP_TIMEOUT = 5.0
_CURRENT_LAUNCH_VALUE = object()


def normalize_claude_model_selection(model: str | None) -> str | None:
    """Preserve long context without pinning native family aliases to a version."""
    if model is None:
        return None
    normalized = model.strip()
    return _CLAUDE_1M_MODEL_PINS.get(normalized.lower(), normalized)


def same_claude_model_selection(left: str | None, right: str | None) -> bool:
    """Do two ids name the same selection once curated pins are applied?

    Reconciliation reads a model from one of two places -- what Remote
    selected, and what a transcript or ``/context`` row reports -- and has to
    decide whether they agree. Comparing the raw strings would call a curated
    id and its pinned ``[1m]`` form different when they are the same
    selection, so both sides go through the same normalization first. Both
    must also be present: "no selection" never agrees with anything.
    """
    normalized_left = normalize_claude_model_selection(left)
    normalized_right = normalize_claude_model_selection(right)
    return (
        normalized_left is not None
        and normalized_left == normalized_right
    )

# Work keeps the file primitives needed for documents and other deliverables,
# plus first-party web research.  Deliberately omit Agent/Task, Skill,
# NotebookEdit and the coding-only planning tools: the private Work workspace
# can still generate DOCX/XLSX/PPTX/PDF through Bash without loading their
# schemas or any subagent definitions into every conversation.
CLAUDE_WORK_TOOLS = [
    "Read",
    "Write",
    "Edit",
    "Glob",
    "Grep",
    "Bash",
    "WebSearch",
    "WebFetch",
]


class _MessagePumpFailure:
    def __init__(self, error: BaseException):
        self.error = error


class ClaudeBackgroundBoundary:
    """Retire in-turn injections in callback order without duplicating Result."""

    def __init__(self, identities: tuple[str, ...], *, durable: bool = False):
        self.identities = identities
        self.durable = durable


_MESSAGE_PUMP_END = object()


class ClaudeAutonomousFollowupPending(RuntimeError):
    """A background Claude continuation owns the next response boundary."""


class ClaudeServiceReplayRequired(RuntimeError):
    """The controller must replay retained output before accepting more work."""

    def __init__(self):
        super().__init__(
            "Claude 后台消息同步失败，任务记录仍由会话服务保留。"
            "请重启 Wrapper 以恢复消息。"
        )


def _message_origin_kind(message: Any) -> str | None:
    """Return the SDK's authoritative turn provenance when one is present."""
    origin = getattr(message, "origin", None)
    if not isinstance(origin, dict):
        return None
    kind = origin.get("kind")
    return kind if isinstance(kind, str) and kind else None


def _explicit_cli_path(value: str) -> str | None:
    """Normalize an opt-in CLI path without changing blank/PATH behavior."""
    value = value.strip()
    if not value:
        return None
    path = os.path.expanduser(value)
    if not os.path.isabs(path):
        raise RuntimeError("CLAUDE_BIN must be an absolute path")
    return path


def _claude_profile_settings_path(
    config_dir: str | None,
) -> str | None:
    """Return the selected native settings path without reading its contents."""
    if config_dir is None:
        return None
    path = os.path.join(config_dir, "settings.json")
    return path if os.path.isfile(path) else None


def _is_control_request_timeout(
    error: BaseException,
    *,
    subtype: str,
) -> bool:
    """Recognize the pinned SDK's untyped control-timeout wrapper.

    The SDK currently raises a plain ``Exception`` and preserves the timeout
    only in its message. Walk the local exception chain as well so a narrow
    adapter can add context without hiding the poisoned-control signal.
    """
    marker = f"control request timeout: {subtype}".casefold()
    current: BaseException | None = error
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if marker in str(current).casefold():
            return True
        current = current.__cause__ or current.__context__
    return False


def _valid_context_summary(usage: dict) -> bool:
    total, maximum = usage.get("totalTokens"), usage.get("maxTokens")
    return (type(total) is int and 0 <= total <= MAX_SAFE_WIRE_INTEGER
            and type(maximum) is int and 0 < maximum <= MAX_SAFE_WIRE_INTEGER)


class SdkHandle:
    # Unique across handles too: a resident can replace its entire SDK
    # between two idle samples. Never keep the old native client alive.
    _client_generations = count(1)

    def __init__(
        self,
        cfg: WrapperConfig,
        ask_server: Server | None = None,
        *,
        claude_config_dir: str | None = None,
        isolate_account_env: bool = False,
    ):
        self.cfg = cfg
        self.ask_server = ask_server  # in-process MCP server exposing ask_user
        self.message_server = None
        self.artifact_uploads: UploadReader | None = None
        self.needs_message_tools_refresh = False
        self._message_tools_toggle_started: str | None = None
        self.claude_config_dir = claude_config_dir
        self.isolate_account_env = isolate_account_env
        self._client: ClaudeSDKClient | RemoteClient | None = None
        self.client_generation = 0
        self._process_work = ClaudeProcessWork()
        self.service_metadata: dict | None = None
        # None is an unmarked blank restored from an older Wrapper. It may
        # supply startup focus, but cannot authorize autonomous release.
        self.bootstrap_prewarm: bool | None = False
        self._prewarm_ready: asyncio.Event | None = None
        self.service_socket_override: str | None = None
        self._service_owner_identity = None
        self.service_recovery: dict | None = None
        self.service_turn_metadata: dict | None = None
        self.service_defer_events = False
        self._steers = PendingSteers()
        self._turn_root_id: str | None = None
        self._autonomous_steer_root: dict | None = None
        self.steer_adoption_callback: Callable[[dict], None] | None = None
        self._context_revision = 0
        # `effort` is the desired level; `applied_effort` is what the live client
        # runs. A child spawned without --effort leaves applied_effort None while
        # the CLI resolves its own level (see native_effort). set_effort only
        # records the desired level: the next turn applies it to the live child
        # (apply_effort_live) and falls back to a respawn only when the CLI
        # cannot confirm the change.
        # Omission delegates to Claude's per-model user default on new sessions
        # and resumes alike. A transcript's old effort is not a native override.
        self.effort: str | None = CLAUDE_DEFAULT_EFFORT
        self.display_effort: str = "model-default"
        self._native_effort_model: str | None = None
        self._native_settings_supported: bool | None = None
        self.applied_effort: str | None = None
        self._live_effort_unavailable = False
        # Automatic compaction is also a spawn-time CLI option. Keep desired and
        # applied values separate so a busy turn can drain to ResultMessage before
        # the wrapper reconnects this exact session with the new threshold.
        self.auto_compact_mode = CLAUDE_DEFAULT_AUTO_COMPACT_MODE
        self.auto_compact_threshold_tokens: int | None = None
        self.applied_auto_compact_mode: str | None = None
        self.applied_auto_compact_threshold_tokens: int | None = None
        self.effective_auto_compact_threshold_tokens: int | None = None
        self.raw_context_max_tokens: int | None = None
        self.model_context_max_tokens: int | None = None
        self._context_max_model: str | None = None
        # Authoritative selected Claude alias for this session.  The transcript
        # may expose a proxy's upstream model (for example glm-5.2), so recover
        # this from the SDK control plane and preserve it across reconnects.
        self.model: str | None = None
        # Private BTW forks reserve and tombstone this identity before the CLI
        # starts. A replacement fork needs a fresh reservation, even before its
        # first query: startup/shutdown may already have persisted the old id.
        self.fork_session_id: str | None = None
        self.fork_query_started = False
        self.private_reconnect_callback: (
            Callable[[], Awaitable[tuple[str | None, bool]]] | None
        ) = None
        # Desired and live Claude permission mode. Runtime changes update this
        # only after the CLI accepts them; every later reconnect passes the same
        # value back through ClaudeAgentOptions instead of silently reverting.
        self.permission_mode = "bypassPermissions"
        self._permission_revision = 0
        self._permission_service_seq = 0
        self._model_revision = 0
        self._model_service_seq = 0
        self.user_dialog_callback = None
        self.work_mode = False
        self.work_settings_path: str | None = None
        # Captured once, before the first Work turn.  The UI can subtract this
        # fixed engine/tool overhead without pretending those real tokens do not
        # exist.  Code sessions intentionally leave it unset.
        self.work_context_baseline_tokens: int | None = None
        # A SetPerm can arrive while a turn task is respawning Claude for effort
        # or stale history. Serialize those two control paths so a successful
        # runtime change cannot land on the old child after the new options were
        # already captured.
        self._permission_reconnect_lock = asyncio.Lock()
        # Context inspection and query acceptance both write the SDK's one
        # stdin control stream. Keep their acceptance windows ordered even
        # though the SDK can track multiple request ids: Claude Code may process
        # a slow context rebuild synchronously and otherwise strand a prompt
        # behind it.
        self._control_request_lock = asyncio.Lock()
        # A timed-out control request is not cancelled inside Claude Code by the
        # SDK. The current child is therefore unsafe to reuse even if its
        # process and stdout reader still look alive.
        self.control_plane_failed = False
        # Compatibility/public state for adapters which expose whether context
        # inspection is temporarily unavailable. After a hard timeout, keep the
        # replacement usable for normal work and pause optional inspection
        # until a successful turn proves normal traffic has resumed.
        self.context_probe_suppressed = False
        self._last_context_usage: dict[str, Any] | None = None
        # The CLI can report the model ceiling until its first reply settles
        # the conversation's automatic window. Never infer that window locally.
        self._context_window_check: Literal["waiting", "due", "done"] = "waiting"
        # Unlike the rich control response, the latest main-chain assistant
        # usage is session/transcript state and remains valid across a child
        # reconnect.  It keeps the UI useful when the optional control request
        # is quarantined or unavailable.
        self._last_recent_context_usage: dict[str, Any] | None = None
        self._conversation_rewind_probe_lock = asyncio.Lock()
        self._conversation_rewind_capability: (
            ClaudeConversationRewindCapability | None
        ) = None
        self.permission_callback: Callable[[str, dict[str, Any], Any], Awaitable[Any]] | None = None
        # Claude has no goal RPC.  This cache is reconstructed from native
        # goal_status transcript attachments on resume and updated by the live
        # /goal turn.  It is never persisted separately by cc-remote.
        self.goal: dict[str, Any] | None = None
        self.goal_session_id: str | None = None
        self._goal_message_tokens: dict[str, int] = {}
        # Claude's Query owns one anyio MemoryObjectReceiveStream.  Keep exactly
        # one session-long consumer of that stream, then route messages into a
        # bounded active-turn queue or a bounded idle/background queue.  This is
        # what lets task/hook notifications emitted after ResultMessage reach the
        # UI immediately without racing the next receive_response() consumer.
        self.background_message_callback: Callable[
            [Any, str | None], Awaitable[None]] | None = None
        # Query launch and background delivery share one ordered boundary.  The
        # machine guard is deliberately synchronous: it runs after every
        # already-routed background callback completed, while the pump cannot
        # classify another message, and immediately before the user prompt is
        # written to Claude Code.
        self.query_launch_guard: Callable[[], None] | None = None
        self.message_pump_failure_callback: Callable[
            [BaseException], Awaitable[None]] | None = None
        # Machine owns the connection-local task ledger because lifecycle
        # messages must be observed in delivery order. Disconnect nevertheless
        # invalidates that whole generation, so give it one synchronous reset
        # hook rather than leaving stale task ids on the resident context.
        self.lifecycle_reset_callback: Callable[[], None] | None = None
        # Release native resources only after confirmed close, never after a
        # lost control connection or ordinary persistent-service detach.
        self.native_close_callback: Callable[[], None] | None = None
        # Machine sets this immediately before query(). It is copied onto every
        # post-Result background envelope so even a parentless Stop hook or a
        # newly-announced task remains attached to the turn that spawned it.
        self.next_turn_id: str | None = None
        self._turn_origin_id: str | None = None
        self._message_pump_task: asyncio.Task | None = None
        self._background_task: asyncio.Task | None = None
        self._turn_messages: asyncio.Queue | None = None
        self._background_messages: asyncio.Queue | None = None
        # ``_turn_active`` means a wrapper-submitted prompt is still waiting for
        # its own ResultMessage. Claude may inject complete autonomous turns on
        # the same stream before that result; ``_message_route_owner`` follows
        # their UserMessage/ResultMessage ``origin`` instead of assigning every
        # frame to whichever browser query happened to write most recently.
        self._turn_active = False
        self._managed_input_seen = False
        self._turn_consumer_active = False
        self._message_route_owner: str | None = None
        self._turn_background_release: asyncio.Event | None = None
        self._pending_turn_background_release: asyncio.Event | None = None
        self._pending_turn_origin_id: str | None = None
        self._pending_compact = False
        self._message_pump_error: BaseException | None = None
        self._service_delivery_error: Exception | None = None
        self._service_pending_commit: dict | None = None
        self._service_ack_lock = asyncio.Lock()
        self._message_route_lock = asyncio.Lock()
        self._background_callbacks_pending = 0
        self._pending_task_starts: set[int] = set()
        self._background_callbacks_drained = asyncio.Event()
        self._background_callbacks_drained.set()

    @property
    def client(self) -> ClaudeSDKClient | RemoteClient | None:
        return self._client

    @client.setter
    def client(self, value: ClaudeSDKClient | RemoteClient | None) -> None:
        if value is not self._client:
            self._client = value
            self.client_generation = next(self._client_generations)
            self._process_work = ClaudeProcessWork()

    async def _can_use_tool(self, tool_name: str, tool_input: dict[str, Any], context: Any):
        callback = self.permission_callback
        if callback is None:
            log.warning("tool permission requested without client callback", tool=tool_name)
            return PermissionResultDeny(message="remote permission callback unavailable")
        return await callback(tool_name, tool_input, context)

    @staticmethod
    def preflight(cli_path: str = "") -> None:
        # WrapperConfig supplies the user's daily ~/.local/bin/claude by
        # default. Inspect that exact runtime (or an explicit override), and
        # reject any unverified SDK patch release exactly.
        runtime = inspect_claude_runtime(cli_path)
        log.info(
            "Claude runtime verified",
            sdk_version=runtime.sdk_version,
            cli_version=runtime.cli_version,
            cli_source=runtime.cli_source,
            cli_path=runtime.cli_path,
        )

    def _options(
        self,
        resume_id: str | None,
        cwd: str | None = None,
        fork: bool = False,
        model_override: str | None = None,
        *,
        auto_compact_override: tuple[str, int | None] | None = None,
        effort_override: object = _CURRENT_LAUNCH_VALUE,
    ) -> ClaudeAgentOptions:
        mcp_servers = {}
        if not self.work_mode:
            model_override = normalize_claude_model_selection(model_override)
            for name, instance in (
                ("cc-remote-ask", self.ask_server),
                ("cc_remote_messages", self.message_server),
                (ARTIFACT_PREVIEW_SERVER, make_artifact_server(cwd, uploads=self.artifact_uploads) if cwd else None),
            ):
                if instance is not None:
                    mcp_servers[name] = {"type": "sdk", "name": name, "instance": instance}
        code_prompt_append = (
            "You have two MCP tools on the cc-remote-ask server:\n"
            "- `ask_user(question, options)`: ask the user a clarifying question with "
            "suggested choices and a custom-text fallback (instead of plain text). "
            "Blocks until they answer.\n"
            "- `set_mode(mode)`: switch cc's permission mode yourself, in the middle of a "
            "turn. When the user expresses intent — 'plan first' / 'let's plan this' -> "
            "set_mode('plan'); 'just do it' / 'go ahead' -> set_mode('bypassPermissions') "
            "or 'acceptEdits'. The user has no Shift+Tab here, so calling this is how you "
            "enter plan mode for them.\n"
            "Modes: default, acceptEdits, plan, auto, bypassPermissions.\n\n"
            + FILE_LINK_GUIDANCE
        )
        # showThinkingSummaries is an interactive CLI preference. SDK sessions
        # must request the readable summary explicitly. Pass only display here:
        # setting thinking={type: adaptive, ...} would also override the user's
        # native thinking mode/budget instead of just making its output visible.
        extra_args = {
            "replay-user-messages": None,
            "thinking-display": "summarized",
        }
        auto_compact_mode, auto_compact_threshold = (
            auto_compact_override
            if auto_compact_override is not None
            else (
                self.auto_compact_mode,
                self.auto_compact_threshold_tokens,
            )
        )
        auto_compact = claude_auto_compact_cli_value(
            auto_compact_mode,
            auto_compact_threshold,
        )
        launch_effort = (
            self.effort
            if effort_override is _CURRENT_LAUNCH_VALUE
            else effort_override
        )
        if auto_compact is not None:
            # The SDK forwards the native threshold through extra_args.
            extra_args["autocompact"] = auto_compact
        if self.work_mode:
            # Safe mode suppresses user-installed agents/plugins/MCP and other
            # customizations while retaining ordinary OAuth/provider auth.  Do
            # not use --bare here: it intentionally disables OAuth/keychain
            # auth, which would break subscription-backed Work sessions.
            extra_args["safe-mode"] = None
        if self.permission_mode != "bypassPermissions":
            # A session restored while currently in a safer mode must still
            # retain Claude's native ability to cycle back to bypass later.
            extra_args["allow-dangerously-skip-permissions"] = None
        if (
            not self.work_mode
            and self.isolate_account_env
            and self.claude_config_dir is None
        ):
            raise ValueError(
                "isolated Claude profile requires a config directory")
        session_cwd = cwd or self.cfg.cc_cwd
        code_profile_settings = (
            None
            if self.isolate_account_env
            else _claude_profile_settings_path(self.claude_config_dir)
        )
        code_setting_sources = (
            ["user"]
            if self.isolate_account_env and not self.work_mode
            else None
        )
        code_child_env = claude_profile_child_env(
            self.claude_config_dir,
            isolate_account_env=self.isolate_account_env,
        )
        return ClaudeAgentOptions(
            tools=list(CLAUDE_WORK_TOOLS) if self.work_mode else None,
            include_partial_messages=True,        # StreamEvent with content_block_delta
            # Claude's Read result can carry image bytes as base64 in one NDJSON
            # record. The SDK defaults to 1 MiB, below cc-remote's bounded
            # attachment/image envelope, so an otherwise valid tool result can
            # kill the sole stdout reader while the Claude child keeps running.
            # This is an on-demand line limit, not a per-session preallocation.
            max_buffer_size=CLAUDE_MAX_BUFFER_SIZE,
            # Code exposes Claude-owned subagent output as a read-only process
            # projection. Work deliberately has no Agent tool or agent surface.
            forward_subagent_text=not self.work_mode,
            # Claude's public rewind_files() needs both checkpoint creation and
            # replayed UserMessage UUIDs.  The latter are also the stable UI
            # anchors used to choose a code-only rewind point.
            enable_file_checkpointing=True,
            extra_args=extra_args,
            # Emit hook lifecycle metadata into the SDK stream. StreamTranslator
            # forwards only the hook name/status/exit/duration; raw callback data,
            # output, commands, and environment values never cross the wire.
            include_hook_events=True,
            permission_mode=self.permission_mode,
            can_use_tool=self._can_use_tool,
            cwd=session_cwd,                      # dynamic: must match the resumed session's cwd
            cli_path=_explicit_cli_path(self.cfg.claude_bin),
            resume=resume_id or None,
            session_id=self.fork_session_id if fork else None,
            # fork_session=True resumes `resume_id`'s context but writes new turns to
            # a FRESH session id, leaving the original transcript untouched — used for
            # ephemeral /btw side-forks.
            fork_session=fork,
            model=model_override,
            # ``connect`` passes an immutable launch snapshot here.  The desired
            # value may change while the child is starting, but that later choice
            # must not be misreported as already applied to this generation.
            effort=launch_effort,                 # None -> CLI default (high)
            # The SDK otherwise copies the wrapper's complete environment into
            # Claude/tool subprocesses. Never expose relay login/bearer secrets.
            env=code_child_env,
            stderr=self._on_stderr,               # surface cc subprocess errors
            # Explicit Code profiles load only the selected native user source.
            # Project/local settings may contain provider env or helpers and
            # therefore cannot participate in an account-isolated process. Do
            # not promote the complete user file through --settings: that would
            # invert Claude's precedence for model, permissions and sandbox.
            # Work instead uses only a wrapper-owned policy that the writable
            # workspace cannot edit. [] plus safe mode is Work's complete
            # customization boundary.
            settings=(
                self.work_settings_path
                if self.work_mode else code_profile_settings
            ),
            setting_sources=(
                [] if self.work_mode else code_setting_sources
            ),
            skills=[] if self.work_mode else None,
            # The wrapper-owned Work settings file already contains the complete
            # fail-closed sandbox including its filesystem allowlist. Supplying
            # sandbox= too makes the SDK inline the merged settings in argv,
            # exposing provider credentials. Pass only the policy path.
            sandbox=None,
            # Work deliberately replaces Claude Code's coding-focused preset.
            # Code retains the official preset plus cc-remote's control tools.
            system_prompt=(
                WORK_SYSTEM_PROMPT if self.work_mode else {
                    "type": "preset",
                    "preset": "claude_code",
                    "append": code_prompt_append,
                }
            ),
            # Work asks ordinary clarifying questions in chat; it does not need
            # Code's ask/set-mode MCP schemas. Strict mode also prevents MCP
            # configured outside this explicit SDK invocation from leaking in.
            mcp_servers=mcp_servers,
            strict_mcp_config=self.work_mode,
            # Empty custom agents plus safe mode keeps installed/global agent
            # definitions out; the explicit tool allowlist also omits Agent.
            agents={} if self.work_mode else None,
        )

    @staticmethod
    def _on_stderr(line: str) -> None:
        # Child stderr may contain credentials or a pathological single line.
        # Preserve only its size; the raw text is never useful enough to justify
        # copying it into the control-plane logger.
        log.warning("cc stderr: ***", chars=len(line))

    async def connect(
        self,
        resume_id: str | None = None,
        cwd: str | None = None,
        fork: bool = False,
        model_override: str | None = None,
        _suppress_context_probe: bool = False,
        *,
        _launch_auto_compact: tuple[str, int | None] | None = None,
        _launch_effort: object = _CURRENT_LAUNCH_VALUE,
        _idle_resume: bool = False,
    ) -> None:
        # Capture every spawn-time option before the first await. A settings
        # command can run while disconnect/connect is in flight; that command is
        # the desired state for a later generation, not authority to rewrite the
        # exact argv of the child currently being launched.
        launch_auto_compact = valid_claude_auto_compact(*(
            _launch_auto_compact
            if _launch_auto_compact is not None
            else (
                self.auto_compact_mode,
                self.auto_compact_threshold_tokens,
            )
        ))
        launch_effort = (
            self.effort
            if _launch_effort is _CURRENT_LAUNCH_VALUE
            else _launch_effort
        )
        opts = self._options(
            resume_id,
            cwd,
            fork=fork,
            model_override=model_override,
            auto_compact_override=launch_auto_compact,
            effort_override=launch_effort,
        )
        if self.cfg.claude_service_socket and self.service_metadata is not None:
            from cc_remote.claude_service.client import RemoteClient

            self.client = RemoteClient(
                self.service_socket_override or self.cfg.claude_service_socket,
                options=opts,
                metadata={
                    **self.service_metadata, "session_id": resume_id,
                    "bootstrap_prewarm": self.bootstrap_prewarm is True and resume_id is None,
                    "applied_auto_compact": list(launch_auto_compact),
                    "applied_effort": launch_effort,
                },
                isolated=self.isolate_account_env,
                previous_owner_identity=self._service_owner_identity,
                user_dialog_callback=self.user_dialog_callback,
            )
            if _idle_resume:
                self.client.idle_resume = True
        elif self.user_dialog_callback is not None:
            from cc_remote.wrapper.claude_transport import user_dialog_transport

            self.client = ClaudeSDKClient(options=opts, transport=user_dialog_transport(
                opts, self.user_dialog_callback, isolated=self.isolate_account_env))
        elif self.isolate_account_env:
            self.client = ClaudeSDKClient(
                options=opts,
                transport=account_isolated_transport(opts),
            )
        else:
            self.client = ClaudeSDKClient(options=opts)
        self._conversation_rewind_capability = None
        await self.client.connect()
        await self._configure_model_fallback_policy()
        if self.service_metadata is not None and getattr(self.client, "id", None):
            # Retain both across failed closes/connects. A worker ID alone
            # cannot distinguish a restarted service from a lost live lease.
            self.service_metadata["service_id"] = self.client.id
            self._service_owner_identity = self.client.owner_identity
        self.service_recovery = getattr(self.client, "recovery", None)
        description = getattr(self.client, "description", {})
        attached = bool(description.get("attached"))
        if attached:
            self.bootstrap_prewarm = (
                description["metadata"].get("bootstrap_prewarm")
                if resume_id is None and description.get("head") == 0
                and self.service_recovery is None and not description.get("origin_id")
                else False)
        self._permission_service_seq = description.get("permission_state_seq", 0)
        self._model_service_seq = description.get("model_state_seq", 0)
        observed_permission = description.get("controls", {}).get("permission_mode")
        if (self._permission_service_seq and isinstance(observed_permission, str)
                and observed_permission in CLAUDE_PERMISSION_MODES):
            self.permission_mode = observed_permission
        self.needs_message_tools_refresh = bool(
            attached and self.ask_server is not None
            and not self.work_mode)
        self._message_tools_toggle_started = description.get("metadata", {}).get("message_tools_refresh")
        if attached:
            controls = description["controls"]
            self.model = controls.get("model")
            self.permission_mode = controls.get("permission_mode") or self.permission_mode
            metadata = description["metadata"]
            launch_effort = metadata.get("applied_effort")
            launch_auto_compact = tuple(metadata["applied_auto_compact"])
            await self._enable_attached_thinking_summaries()
        if fork:
            # A fork creates a new native conversation even though this handle
            # may be reused while a private BTW id is still being captured.
            self.invalidate_context_usage_cache()
        # The rich reading belongs to one concrete Claude child generation: a
        # reconnect can change effective autocompact capacity or model state.
        # The recent assistant total is conversation state and survives an
        # ordinary same-session reconnect; explicit transcript mutations and
        # fresh forks invalidate it through invalidate_context_usage_cache().
        self._last_context_usage = None
        self._context_window_check = "waiting"
        if self._last_recent_context_usage is not None:
            # Counts survive a same-session reconnect; the old capacity does
            # not (the reconnect may be applying a different native window).
            self._last_recent_context_usage = {
                "totalTokens": self._last_recent_context_usage["totalTokens"]}
        self.effective_auto_compact_threshold_tokens = None
        self.raw_context_max_tokens = None
        self.control_plane_failed = False
        self.context_probe_suppressed = False
        # Resuming an old/large transcript can spend longer rebuilding context
        # than the bounded control timeout. Never make that optional metadata
        # read part of ordinary resume/reconnect readiness. A genuinely fresh
        # non-forked session has no historical rebuild and still benefits from
        # learning its provider-selected model and (for Work) startup baseline.
        eager_context_probe = bool(
            not _suppress_context_probe and resume_id is None and not fork
            and self.service_recovery is None
        )
        if eager_context_probe:
            try:
                usage = await self._read_context_usage_control(
                    timeout=_CONTEXT_STARTUP_TIMEOUT)
            except Exception as exc:
                if _is_control_request_timeout(
                    exc, subtype="get_context_usage"
                ):
                    # The SDK forgets its waiter on timeout but sends no cancel
                    # frame to Claude Code. Destroy this generation immediately;
                    # otherwise its still-blocked control loop also swallows the
                    # first query and interrupt. The replacement skips only this
                    # eager read and is immediately safe for normal traffic.
                    self.control_plane_failed = True
                    log.warning(
                        "Claude startup context probe timed out; replacing child"
                    )
                    try:
                        await self.disconnect()
                    except Exception as disconnect_exc:
                        log.warning(
                            "disconnect after Claude context timeout failed",
                            error_type=type(disconnect_exc).__name__,
                        )
                    await self.connect(
                        resume_id=resume_id,
                        cwd=cwd,
                        fork=fork,
                        model_override=model_override,
                        _suppress_context_probe=True,
                        _launch_auto_compact=launch_auto_compact,
                        _launch_effort=launch_effort,
                    )
                    self.context_probe_suppressed = True
                    return
                # Model readout is useful control state, but a semantic or
                # capability failure does not poison an otherwise live child.
                log.warning(
                    "Claude model state unavailable",
                    error=type(exc).__name__,
                )
            else:
                self._record_context_usage(
                    usage,
                    update_model=True,
                    capture_work_baseline=not resume_id,
                )

        self.goal_session_id = None if fork else resume_id
        self.goal = None
        self._goal_message_tokens.clear()
        if resume_id and not fork:
            await self.refresh_goal(resume_id)
        self.applied_effort = launch_effort
        self._native_settings_supported = None
        self._live_effort_unavailable = False
        await self._refresh_native_effort()
        if attached:
            # A live change can outlast a failed metadata write. Prefer the
            # native readback for a restored override and keep explicit picks.
            native_effort = self.native_effort
            if (launch_effort is not None and native_effort is not None
                    and native_effort != launch_effort):
                self.applied_effort = native_effort
                await self._record_service_applied_effort(native_effort)
            if self.effort is None:
                self.effort = self.applied_effort
        self.applied_auto_compact_mode = launch_auto_compact[0]
        self.applied_auto_compact_threshold_tokens = (
            launch_auto_compact[1])
        # Keep unsolicited startup frames queued until the owner commits
        # this exact wake. Direct clients have no RemoteClient.ready barrier.
        if _idle_resume and resume_id is None:
            self._prewarm_ready = asyncio.Event()
        self._start_message_pump()
        if self.service_recovery is not None:
            self._turn_root_id = self.service_recovery["id"]
            if self.service_recovery.get("background_steer"):
                self._autonomous_steer_root = self.service_recovery
                self._turn_origin_id = self.service_recovery.get("previous_origin_id")
            else:
                self._turn_active = True
                if "previous_origin_id" in self.service_recovery:
                    # Replay from the accepted write, which can still precede
                    # buffered autonomous activity and the actual human echo.
                    self._turn_origin_id = self.service_recovery["previous_origin_id"]
                    self._pending_turn_origin_id = self.service_recovery["id"]
                    self._pending_turn_background_release = asyncio.Event()
                else:
                    self._turn_origin_id = self.service_recovery["id"]
                    self._message_route_owner = "managed"
        elif hasattr(self.client, "description"):
            self._turn_origin_id = self.client.description.get("origin_id")
        if hasattr(self.client, "description"):
            self._steers.pending = dict(self.client.description.get("pending_steers") or {})
        if not self.service_defer_events and self._prewarm_ready is None:
            self.start_service_events()
        log.info("sdk connected", resume=bool(resume_id), fork=fork, cwd=opts.cwd,
                 effort=self.applied_effort, permission_mode=self.permission_mode,
                 auto_compact=launch_auto_compact[0],
                 auto_compact_threshold=launch_auto_compact[1],
                 context_probe_suppressed=self.context_probe_suppressed,
                 sdk_version=SDK_VERSION)

    async def _enable_attached_thinking_summaries(self) -> None:
        """Opt a service-owned child into summaries without replacing its turn."""
        # Reattaching does not apply new launch options to the resident CLI.
        # The pinned SDK has no public setter, but its native control protocol
        # can update display. cc-remote never sets a runtime thinking-token
        # budget; omitting it retains the child's spawn-time default (including
        # disabled thinking) and leaves effort, model and permission untouched.
        # Claude Code 2.1.269 acknowledges this during a running turn, but that
        # agent loop keeps its original config. Summaries apply to the next
        # top-level query; steering does not restart the loop. Do not interrupt
        # an active turn just to make this display preference take effect.
        sender = getattr(getattr(self.client, "_query", None),
                         "_send_control_request", None)
        if not callable(sender):
            return
        try:
            async with self._control_request_lock:
                await sender({
                    "subtype": "set_max_thinking_tokens",
                    "thinking_display": "summarized",
                }, timeout=2.0)
        except Exception as exc:
            # Display is optional. Never interrupt, resubmit, replace the child,
            # or make stream recovery fail for an older/unresponsive control.
            # A later normal child launch still receives --thinking-display.
            log.warning("Claude thinking summary update unavailable",
                        error_type=type(exc).__name__)

    async def _read_context_usage_control(
        self, *, timeout: float = _CONTEXT_CONTROL_TIMEOUT,
        detail: str = "summary",
    ) -> dict:
        """Issue one bounded read on the pinned SDK control protocol."""
        async with self._control_request_lock:
            if self.control_plane_failed:
                raise RuntimeError("Claude SDK control plane is unhealthy")
            client = self.client
            if client is None:
                raise RuntimeError("Claude SDK is not connected")
            # The pinned Python helper omits detail and defaults to full,
            # which calls the provider's token-count API for each category.
            # The ring needs the CLI's local summary, with the SDK's normal
            # deadline. Keep a hard timeout guard for a truly stalled child.
            query = getattr(client, "_query", None)
            send_control = getattr(query, "_send_control_request", None)
            if not callable(send_control):
                raise RuntimeError("bounded model control request unavailable")
            # Only a read started after the result can confirm the window.
            # A failed read can try again on the next reply, not on every poll.
            confirm = self._context_window_check == "due"
            revision = self._context_revision
            if confirm:
                self._context_window_check = "waiting"
            try:
                usage = await send_control(
                    {"subtype": "get_context_usage", "detail": detail},
                    timeout=timeout,
                )
            except Exception as exc:
                if _is_control_request_timeout(
                    exc, subtype="get_context_usage"
                ):
                    self.control_plane_failed = True
                    self._conversation_rewind_capability = None
                raise
            if not isinstance(usage, dict):
                return {}
            if (confirm and self.client is client and revision == self._context_revision
                    and _valid_context_summary(usage)):
                self._context_window_check = "done"
            return usage

    async def refresh_message_tools(self) -> bool:
        """Refresh owned ask/message tools without replacing the native child.

        The caller owns query_lock and checks idle/background/permission state.
        MCP callbacks use their own bridge, not the conversation reader.
        """
        if not self.needs_message_tools_refresh:
            return True
        client = self.client
        if client is None or self.ask_server is None:
            return False
        if (self._turn_active or self._turn_consumer_active or self._autonomous_steer_root
                or self._background_callbacks_pending):
            return False
        send = client._query._send_control_request
        required = {"cc-remote-ask": {"ask_user", "set_mode"}}

        def ready(status, name):
            return any(row.get("name") == name and row.get("status") == "connected"
                       and required[name] <= {tool.get("name") for tool in row.get("tools", [])}
                       for row in status.get("mcpServers", []))

        async with self._control_request_lock:
            try:
                status = await send({"subtype": "mcp_status"}, timeout=10)
                if not isinstance(status.get("mcpServers"), list):
                    return False
                servers = {row.get("name"): row for row in status.get("mcpServers", [])}
                if self.message_server is not None:
                    name = "cc_remote_messages" if "cc_remote_messages" in servers else "cc-remote-ask"
                    required.setdefault(name, set()).update(
                        {"list_sessions", "send_message", "message_status"})
                    if name == "cc-remote-ask":
                        from cc_remote.wrapper.ask import add_message_tools

                        add_message_tools(self.ask_server, self.message_server)
                pending = self._message_tools_toggle_started
                if ("cc_remote_messages" in required
                        and servers.get("cc-remote-ask", {}).get("status") == "disabled"
                        and pending != "cc-remote-ask"):
                    # A user-disabled ask route is independent of a dedicated
                    # messaging route. Honor that opt-out without blocking
                    # message delivery; our own unfinished ask toggle still
                    # has to be restored before either path may proceed.
                    del required["cc-remote-ask"]
                names = list(required)
                marker = getattr(client, "mark_message_tools_refresh", None)
                if pending == "cc_remote_messages" and self.message_server is None:
                    # Messaging was opted out after an interrupted refresh.
                    # Retire its old route instead of enabling a callback the
                    # current controller no longer supplies. Clear durable
                    # intent only after native status confirms it is inactive.
                    row = servers.get(pending)
                    if row is not None and row.get("status") != "disabled":
                        await send({"subtype": "mcp_toggle", "serverName": pending, "enabled": False}, timeout=10)
                        status = await send({"subtype": "mcp_status"}, timeout=10)
                        if not isinstance(status.get("mcpServers"), list):
                            return False
                        servers = {row.get("name"): row for row in status["mcpServers"]}
                        row = servers.get(pending)
                        if row is not None and row.get("status") != "disabled":
                            return False
                    if marker is not None:
                        await marker(None)
                    self._message_tools_toggle_started = pending = None
                if pending is not None:
                    if pending not in required:
                        return False
                    # Restore an interrupted toggle before changing another
                    # route or overwriting the service's recovery marker.
                    names.remove(pending)
                    names.insert(0, pending)
                for name in names:
                    row = servers.get(name)
                    if row is None or (row.get("status") not in {"connected", "failed"}
                                       and self._message_tools_toggle_started != name):
                        # Never enable a route the user disabled. Only restore
                        # a disable whose intent we saved in the service.
                        return False
                    # reconnect_mcp_server rejects SDK transports. Official
                    # toggle off/on re-lists the existing SDK proxy. Save the
                    # intent first, and attempt on even if the off ack is lost.
                    if marker is not None:
                        await marker(name)
                    self._message_tools_toggle_started = name
                    try:
                        await send({"subtype": "mcp_toggle", "serverName": name, "enabled": False}, timeout=10)
                    finally:
                        await send({"subtype": "mcp_toggle", "serverName": name, "enabled": True}, timeout=10)
                    status = await send({"subtype": "mcp_status"}, timeout=10)
                    servers = {row.get("name"): row for row in status.get("mcpServers", [])}
                    if not ready(status, name):
                        return False
                    if marker is not None:
                        await marker(None)
                    self._message_tools_toggle_started = None
                if not all(ready(status, name) for name in required):
                    return False
                self.needs_message_tools_refresh = False
            except Exception as exc:
                log.warning("Claude message tools refresh deferred", error_type=type(exc).__name__)
                return False
        return not self.needs_message_tools_refresh

    @asynccontextmanager
    async def context_recovery_barrier(self):
        """Freeze old-generation background routing during timeout recovery.

        A ``get_context_usage`` timeout can race an autonomous task notification
        on the same Claude stream.  The machine must not inspect an idle-looking
        ``SessionContext`` and then disconnect a generation whose background
        callback has already been queued but has not yet updated that context.

        Holding the route lock prevents the old message pump from enqueueing a
        new callback between the machine's final lifecycle check and
        ``force_reconnect()``.  Do not wait for callbacks here: a Result callback
        may legitimately be waiting for the machine's query lock.  Instead yield
        whether every already-routed callback has completed; a false value tells
        the caller to leave the poisoned generation in place until its real
        lifecycle boundary settles.
        """
        route_lock = self._message_route_lock
        acquired = False
        try:
            # Never wait behind the pump while the machine owns query_lock: a
            # background Result callback may be waiting for that same lock. A
            # short failed acquisition is itself proof that this generation is
            # not quiescent enough to reconnect from the metadata path.
            await asyncio.wait_for(
                route_lock.acquire(), timeout=0.05)
            acquired = True
        except asyncio.TimeoutError:
            yield False
            return
        try:
            yield self._background_callbacks_pending == 0
        finally:
            if acquired:
                route_lock.release()

    def _record_context_usage(
        self,
        usage: dict,
        *,
        update_model: bool = False,
        capture_work_baseline: bool = False,
    ) -> None:
        """Cache one successful reading and update generation metadata."""
        total_tokens = usage.get("totalTokens")
        usable = (isinstance(total_tokens, int)
                  and not isinstance(total_tokens, bool)
                  and 0 <= total_tokens <= MAX_SAFE_WIRE_INTEGER)
        if usable:
            # Only a semantically usable exact response supersedes the latest
            # live/transcript fallback. A malformed successful control envelope
            # must not erase the last truthful reading.
            self._last_context_usage = dict(usage)
            self._last_recent_context_usage = None
        if update_model:
            model = usage.get("model") if isinstance(usage, dict) else None
            selected_model = valid_claude_model(model)
            if selected_model is not None:
                # Claude's context response commonly reports the base alias even
                # when this generation was explicitly selected with ``[1m]``.
                # Preserve that proven selection across reconnects, but do not
                # promote a merely observed native/Work base model: Code owns
                # explicit model selection while Work keeps Claude's policy.
                current_model = valid_claude_model(self.model)
                if (current_model is None
                        or same_claude_model_selection(current_model,
                                                       selected_model)):
                    if current_model is not None and current_model.lower(
                            ).endswith("[1m]"):
                        self.model = normalize_claude_model_selection(
                            current_model)
                    else:
                        self.model = selected_model
                # Otherwise a gateway reports its own upstream id here (e.g.
                # ``glm-5.2``) while the user selected a Claude alias. That
                # reading describes the provider, not this session's selection,
                # so it must not replace one: ``self.model`` stays untouched.
                # A session with no selection yet takes the branch above, which
                # is how a fresh session learns its provider-selected model.
        auto_threshold = usage.get("autoCompactThreshold")
        if (isinstance(auto_threshold, int)
                and not isinstance(auto_threshold, bool)
                and 0 <= auto_threshold <= MAX_SAFE_WIRE_INTEGER):
            self.effective_auto_compact_threshold_tokens = auto_threshold
        elif usable:
            self.effective_auto_compact_threshold_tokens = None
        raw_max = usage.get("rawMaxTokens")
        if (isinstance(raw_max, int) and not isinstance(raw_max, bool)
                and 0 <= raw_max <= MAX_SAFE_WIRE_INTEGER):
            self.raw_context_max_tokens = raw_max
        elif usable:
            self.raw_context_max_tokens = None
        if (capture_work_baseline and self.work_mode
                and self.work_context_baseline_tokens is None):
            total_tokens = usage.get("totalTokens")
            if (isinstance(total_tokens, int)
                    and not isinstance(total_tokens, bool)
                    and total_tokens >= 0):
                self.work_context_baseline_tokens = total_tokens

    def cached_context_usage(self) -> dict | None:
        """Return the last successful reading without touching the child."""
        if self._last_context_usage is None:
            return None
        return dict(self._last_context_usage)

    @property
    def context_revision(self) -> int:
        return self._context_revision

    @property
    def post_reply_context_due(self) -> bool:
        return self._context_window_check == "due" and not self._control_request_lock.locked()

    def invalidate_context_usage_cache(self) -> None:
        """Discard readings after the native transcript changes identity/depth.

        Ordinary same-session child reconnects deliberately keep the latest
        assistant total. External appends, rewinds and a fresh fork do not: in
        those cases the machine calls this at the mutation boundary so the next
        cache-only read must recover from the current transcript.
        """
        self._context_revision += 1
        self._last_context_usage = None
        self._context_window_check = "waiting"
        self._last_recent_context_usage = None
        self.effective_auto_compact_threshold_tokens = None
        self.raw_context_max_tokens = None

    def _observe_recent_context_usage(self, message: Any) -> None:
        if (not isinstance(message, AssistantMessage)
                or message.parent_tool_use_id is not None):
            return
        recovered = claude_recent_context_usage(message.usage)
        if recovered is not None:
            capacity = {
                key: value for key, value in (self._last_recent_context_usage or {}).items()
                if key in {"maxTokens", "rawMaxTokens", "autoCompactThreshold",
                           "isAutoCompactEnabled", "model"}
            }
            self._last_recent_context_usage = {**capacity, **recovered}

    def _observe_context_boundary(self, message: Any) -> None:
        """Track the first completed reply and replace pre-compact counts."""
        if isinstance(message, ResultMessage):
            if (self._context_window_check == "waiting"
                    and self.applied_auto_compact_mode != "custom"
                    and message.subtype == "success" and not message.is_error
                    and message.num_turns > 0):
                self._context_window_check = "due"
            return
        if (
            isinstance(message, SystemMessage)
            and message.subtype == "compact_boundary"
            and isinstance(message.data, dict)
            and message.data.get("parent_tool_use_id") is None
            and message.data.get("parentToolUseID") is None
            and message.data.get("isSidechain") is not True
        ):
            self._context_revision += 1
            self._context_window_check = "waiting"
            capacity = {
                key: value for key, value in {
                    **(self._last_context_usage or {}),
                    **(self._last_recent_context_usage or {}),
                }.items()
                if key in {"maxTokens", "rawMaxTokens", "autoCompactThreshold",
                           "isAutoCompactEnabled", "model"}
            }
            self._last_context_usage = None
            usage = compact_context_usage(message.data)
            self._last_recent_context_usage = (
                {**capacity, **usage} if usage is not None else None
            )

    def remember_recent_context_usage(self, usage: dict[str, Any]) -> None:
        """Seed a source-validated transcript fallback after cold resume."""
        total = usage.get("totalTokens") if isinstance(usage, dict) else None
        if (not isinstance(total, int) or isinstance(total, bool)
                or total < 0 or total > MAX_SAFE_WIRE_INTEGER):
            return
        self._last_recent_context_usage = dict(usage)

    def cached_recent_context_usage(self) -> dict | None:
        if self._last_recent_context_usage is None:
            return None
        return dict(self._last_recent_context_usage)

    def _activate_pending_turn_route(self) -> None:
        """Bind post-Result background frames to the submitted browser turn."""
        self._managed_input_seen = True
        release = self._pending_turn_background_release
        if release is None:
            return
        self._turn_background_release = release
        self._turn_origin_id = self._pending_turn_origin_id
        self._pending_turn_background_release = None
        self._pending_turn_origin_id = None

    def _discard_pending_turn_route(self) -> None:
        release = self._pending_turn_background_release
        if release is not None:
            release.set()
        self._pending_turn_background_release = None
        self._pending_turn_origin_id = None
        self._pending_compact = False

    async def query(self, prompt) -> None:
        """Send a request. `prompt` is a string, or an async iterable of user-
        message dicts (used for multimodal input — text + image blocks)."""
        async with self._control_request_lock:
            self.check_service_delivery()
            if self.control_plane_failed:
                raise RuntimeError("Claude SDK control plane is unhealthy")
            client = self.client
            if client is None:
                raise RuntimeError("Claude SDK is not connected")
            # Do not wait for the first native id. Even an ambiguous send
            # consumes the empty-worker privilege for this handle.
            self.bootstrap_prewarm = False
            if self._message_pump_task is not None:
                if self._message_pump_task.done():
                    raise RuntimeError("Claude SDK message pump is not running") from self._message_pump_error
                if self._turn_active or self._turn_consumer_active or self._autonomous_steer_root:
                    raise RuntimeError("Claude SDK already has an active response")
                # Do not let a Query overtake a task notification that the sole
                # reader already routed but whose machine callback has not yet
                # established the autonomous-follow-up latch.  Holding the route
                # lock through client.query() also prevents a same-tick message
                # from being classified against a half-started turn.
                async with self._message_route_lock:
                    if (
                        self._message_pump_error is not None
                        or self._message_pump_task.done()
                    ):
                        raise RuntimeError(
                            "Claude SDK message pump is not running"
                        ) from self._message_pump_error
                    await self._background_callbacks_drained.wait()
                    self.check_service_delivery()
                    if (
                        self._message_pump_error is not None
                        or self._message_pump_task.done()
                    ):
                        raise RuntimeError(
                            "Claude SDK message pump is not running"
                        ) from self._message_pump_error
                    guard = self.query_launch_guard
                    try:
                        if guard is not None:
                            guard()
                    except BaseException:
                        # This id belongs only to the rejected browser prompt.
                        # Keeping it would mis-attach later autonomous frames.
                        self.next_turn_id = None
                        raise
                    # Do not replace the current background barrier yet. An
                    # autonomous turn can already be present in the SDK's
                    # internal receive queue even though our sole pump has not
                    # been scheduled. Its origin-marked User/Result frames must
                    # keep the preceding turn's released barrier. The new one is
                    # activated only when the pump sees this submitted turn.
                    self._pending_turn_background_release = asyncio.Event()
                    self._pending_turn_origin_id = self.next_turn_id
                    self._turn_root_id = self.next_turn_id
                    if hasattr(client, "next_turn"):
                        client.next_turn = {
                            **(self.service_turn_metadata or {}),
                            "id": self.next_turn_id,
                        }
                    self._pending_compact = bool(
                        isinstance(prompt, str)
                        and prompt.split(maxsplit=1)[:1] == ["/compact"]
                    )
                    self.next_turn_id = None
                    self._turn_active = True
                    self._managed_input_seen = False
                    self._steers.begin_turn()
                    try:
                        if self.fork_session_id is not None:
                            self.fork_query_started = True
                        await client.query(prompt)
                    except BaseException:
                        self._turn_active = False
                        self._discard_pending_turn_route()
                        raise
                return
            # Compatibility for tests/custom clients that install a client without
            # going through connect(). Real SDK connections always use the sole pump.
            if self.fork_session_id is not None:
                self.fork_query_started = True
            await client.query(prompt)

    @property
    def autonomous_steer_pending(self) -> bool:
        return bool(self._autonomous_steer_root and not self._autonomous_steer_root.get("adopted"))

    @property
    def has_pending_steers(self) -> bool:
        return bool(self._steers.pending)

    async def steer(self, prompt, *, native_id: str, metadata: dict) -> None:
        """Write `priority=next` without interrupting or creating another reader."""
        async with self._control_request_lock:
            async with self._message_route_lock:
                self.check_service_delivery()
                client = self.client
                background_id = self._steers.background_id if not (
                    self._turn_active or self._autonomous_steer_root or self._turn_consumer_active) else None
                if (client is None or self.control_plane_failed
                        or self.message_pump_failed
                        or not (self._turn_active or self.autonomous_steer_pending or background_id)
                        or self._message_pump_task is None):
                    raise ClaudeSteerRejected("Claude has no active response")
                if not hasattr(client, "steer") or native_id not in self._steers.pending:
                    self._steers.add(native_id, metadata)
                if background_id:
                    self._autonomous_steer_root = {**metadata, "background_id": background_id,
                                                   "background_origin": self._steers.background_origin_data,
                                                   "previous_origin_id": self._turn_origin_id}
                    self._turn_root_id = metadata["id"]
                try:
                    if hasattr(client, "steer"):
                        await client.steer(prompt, native_id=native_id,
                                           metadata=metadata, turn_id=self._turn_root_id,
                                           **({"background_id": background_id} if background_id else {}))
                    else:

                        async def stream():
                            yield steer_message(prompt, native_id)

                        # Retain ownership on an uncertain write; never retry.
                        await client.query(stream())
                except ClaudeSteerRejected:
                    self._steers.pending.pop(native_id, None)
                    if background_id:
                        self._autonomous_steer_root = None
                    raise

    async def stop_task(self, task_id: str) -> None:
        # Use the existing SDK connection only. A stale stop must never spawn a
        # new process, interrupt the parent, or replay across a reconnect.
        client = self.client
        if client is None:
            raise RuntimeError("Claude is not connected")
        await client.stop_task(task_id)

    async def interrupt(self) -> None:
        assert self.client is not None
        await self.client.interrupt()

    async def set_model(self, model: str) -> None:
        """Switch the model for the live cc subprocess (takes effect next query,
        no reconnect)."""
        model = normalize_claude_model_selection(model)
        if model is None:
            raise ValueError("Claude model is required")
        async with self._control_request_lock:
            assert self.client is not None
            previous_model = self.model
            revision = self._model_revision
            result = await self.client.set_model(model)
            snapshot = (result or {}).get("cc_remote_model_state")
            if isinstance(snapshot, dict):
                if snapshot["seq"] >= self._model_service_seq:
                    self.model = snapshot["model"]
                    self._model_service_seq = snapshot["seq"]
                    self._model_revision += 1
            elif self._model_revision == revision:
                self.model = model
                self._model_revision += 1
            if previous_model != self.model:
                # Context tokenization, capacity and category composition are
                # model-specific. Serialize this boundary with an in-flight
                # get_context_usage request, then discard every reading from
                # the previous model only after Claude confirms the switch.
                self.invalidate_context_usage_cache()
            await self._refresh_native_effort()
        log.info("model set", model=model)

    async def allow_automatic_model_fallback(self) -> None:
        """Save the explicit opt-in in this account and apply it to the live CLI."""
        from cc_remote.wrapper.claude_settings import save_user_defaults

        root = self.claude_config_dir or claude_config_dir()
        async with self._control_request_lock:
            await asyncio.to_thread(save_user_defaults, root, switch_models_on_flag=True)
            await self.client._query._send_control_request({
                "subtype": "apply_flag_settings", "settings": {"switchModelsOnFlag": True},
            })

    async def _configure_model_fallback_policy(self) -> None:
        from cc_remote.wrapper.claude_settings import automatic_model_fallback
        from cc_remote.wrapper.claude_transport import UserDialogCLITransport

        if self.user_dialog_callback is None:
            return
        description = getattr(self.client, "description", {})
        transport = getattr(self.client, "_transport", None)
        supports_dialogs = isinstance(transport, UserDialogCLITransport) or (
            "refusal_fallback_prompt" in description.get("supported_dialog_kinds", []))
        if not supports_dialogs:
            # A pre-upgrade persistent worker retains its native initialization
            # capabilities until it drains and is deliberately replaced.
            return
        root = self.claude_config_dir or claude_config_dir()
        automatic = await asyncio.to_thread(automatic_model_fallback, root)
        await self.client._query._send_control_request({
            "subtype": "apply_flag_settings", "settings": {"switchModelsOnFlag": automatic},
        })

    async def _refresh_native_effort(self) -> None:
        """Read the CLI's applied value without changing launch preferences.

        get_settings also contains private configuration; retain only applied
        effort, never the effective/sources objects. Older CLIs may reject this
        optional read, in which case show model-default rather than stale data.
        """
        self.display_effort = "model-default"
        self._native_effort_model = None
        if self.client is None or self._native_settings_supported is False:
            return
        try:
            result = await self.client._query._send_control_request(
                {"subtype": "get_settings"}, timeout=5.0)
            applied = result.get("applied", {}) if isinstance(result, dict) else {}
            effort = applied.get("effort") if isinstance(applied, dict) else None
            if isinstance(applied, dict):
                self._native_effort_model = valid_claude_model(applied.get("model"))
            if effort in CLAUDE_EFFORT_LEVELS:
                self.display_effort = effort
            self._native_settings_supported = True
        except Exception as exc:
            self._native_settings_supported = False
            log.debug("Claude applied effort unavailable", error_type=type(exc).__name__)

    @property
    def native_effort(self) -> str | None:
        """Effort the live child reported at its last settings read, if known."""
        if (self._native_settings_supported is True
                and self.display_effort in CLAUDE_EFFORT_LEVELS):
            return self.display_effort
        return None

    @property
    def can_apply_effort_live(self) -> bool:
        """Whether a pending effort change can skip the respawn."""
        return (self.client is not None
                and self._native_settings_supported is True
                and not self._live_effort_unavailable)

    async def apply_effort_live(self, effort: str) -> bool:
        """Make the running child use ``effort`` without respawning it.

        ``--effort`` is only the launch default: ``apply_flag_settings`` changes
        the level of a live child, so a change needs neither a reconnect nor an
        end to background work. The result is confirmed against the child's own
        ``get_settings`` readout. Returns False when the CLI cannot read or
        change the level (older CLI, unsupported level for the model), so the
        caller keeps the respawn path for that case.
        """
        if (effort not in CLAUDE_EFFORT_LEVELS or self.client is None
                or self._native_settings_supported is False):
            return False
        async with self._control_request_lock:
            # A child launched without --effort already runs the user's saved
            # level; compare with the CLI's own readout instead of guessing.
            await self._refresh_native_effort()
            if self._native_settings_supported is not True:
                return False
            if self.display_effort != effort:
                try:
                    await self.client._query._send_control_request({
                        "subtype": "apply_flag_settings",
                        "settings": {"effortLevel": effort},
                    }, timeout=10.0)
                except Exception as exc:
                    # A timeout or transport error does not prove the child
                    # kept its level: forget the recorded one and the readout.
                    self.applied_effort = None
                    self.display_effort = "model-default"
                    self._live_effort_unavailable = True
                    log.info("Claude live effort change rejected",
                             error_type=type(exc).__name__)
                    return False
                await self._refresh_native_effort()
                if self.display_effort != effort:
                    # The request was sent and may have taken effect even
                    # though the read-back failed. The old recorded level is
                    # no longer trustworthy, so mark it unknown and let the
                    # pending check stay conservative.
                    self.applied_effort = None
                    self._live_effort_unavailable = True
                    log.info("Claude live effort change not confirmed")
                    return False
        self.applied_effort = effort
        await self._record_service_applied_effort(effort)
        return True

    async def _record_service_applied_effort(self, effort: str) -> None:
        """Keep a detached service's launch record in step with the live level."""
        call = getattr(self.client, "call", None)
        if call is None or self.service_metadata is None:
            return
        try:
            await call("metadata", {"value": {"applied_effort": effort}}, timeout=10)
        except Exception as exc:
            log.debug("Claude service effort record failed", error_type=type(exc).__name__)

    async def save_user_defaults(
        self, *, model: str | None = None, effort: str | None = None,
    ) -> None:
        """Save an explicit user action, never an observed/restored value."""
        if self.work_mode:
            return
        async with self._control_request_lock:
            await asyncio.to_thread(
                save_user_defaults,
                self.claude_config_dir or claude_config_dir(),
                model=model, effort=effort,
                effort_model=self._native_effort_model,
            )

    async def set_permission_mode(self, mode: str) -> None:
        """Switch the permission mode for the live cc subprocess (runtime, no reconnect)."""
        async with self._permission_reconnect_lock:
            assert self.client is not None
            revision = self._permission_revision
            response = await self.client.set_permission_mode(mode)
            snapshot = (response.get("cc_remote_permission_state")
                        if isinstance(response, dict) else None)
            if (isinstance(snapshot, dict)
                    and isinstance(snapshot.get("mode"), str)
                    and snapshot.get("mode") in CLAUDE_PERMISSION_MODES
                    and type(snapshot.get("seq")) is int):
                if snapshot["seq"] >= self._permission_service_seq:
                    self.permission_mode = snapshot["mode"]
                    self._permission_service_seq = snapshot["seq"]
                    self._permission_revision += 1
            elif self._permission_revision == revision:
                self.permission_mode = mode
                self._permission_revision += 1
        log.info("permission mode set", mode=mode)

    def set_auto_compact(
        self, mode: str, threshold_tokens: int | None = None,
    ) -> None:
        """Record a validated desired threshold; reconnect is machine-owned."""
        checked_mode, checked_threshold = valid_claude_auto_compact(
            mode, threshold_tokens)
        if checked_mode != mode or checked_threshold != threshold_tokens:
            raise ValueError("invalid Claude autocompact configuration")
        if self._context_max_model == self.model:
            validate_claude_auto_compact_window(mode, threshold_tokens, self.model_context_max_tokens)
        self.auto_compact_mode = checked_mode
        self.auto_compact_threshold_tokens = checked_threshold

    async def get_model_context_window(self, cwd: str) -> int | None:
        from cc_remote.wrapper.claude_models import claude_context_window

        model, revision = self.model, self._context_revision
        if not model:
            return None
        maximum = await claude_context_window(
            claude_bin=self.cfg.claude_bin, model=model, cwd=cwd,
            config_dir=self.claude_config_dir, isolate_account_env=self.isolate_account_env,
            work_only=self.work_mode)
        if maximum is None:
            raise ValueError("尚未读取到模型最大窗口，请稍后重试或跟随 Claude")
        if model != self.model or revision != self._context_revision:
            return None
        self.model_context_max_tokens = maximum
        self._context_max_model = model
        return maximum

    async def get_context_usage(self, *, detail: str = "summary") -> dict:
        """Return the cc session's context window usage (matches CLI /context)."""
        if detail not in {"summary", "full"}:
            raise ValueError("invalid Claude context detail")
        if self.context_probe_suppressed:
            raise RuntimeError("Claude context refresh is awaiting normal traffic")
        usage = await self._read_context_usage_control(detail=detail)
        self._record_context_usage(usage, update_model=True)
        return usage

    async def get_context_summary(self) -> dict:
        """Read the CLI's local summary without waiting for a model turn.

        Unlike the full category breakdown, summary uses local estimates and
        the last API usage; it never invokes the provider's token-count API.
        Keep this a separate capability so broker/older adapters cannot route a
        running read through their potentially expensive context operation.
        """
        if self.context_probe_suppressed:
            raise RuntimeError("Claude context refresh is awaiting normal traffic")
        if self._control_request_lock.locked():
            # Metadata must not queue behind a launch/setter that can itself be
            # waiting for a machine callback to finish accepting the next turn.
            raise RuntimeError("Claude control request is already in progress")
        client, revision = self.client, self._context_revision
        previous_recent = self._last_recent_context_usage
        usage = await self._read_context_usage_control(
            timeout=_CONTEXT_STARTUP_TIMEOUT, detail="summary")
        if self.client is not client or self._context_revision != revision:
            raise RuntimeError("Claude context changed during summary read")
        if not _valid_context_summary(usage):
            raise ValueError("Claude summary omitted a valid total or capacity")
        latest_recent = self._last_recent_context_usage
        self._record_context_usage(usage, update_model=True)
        if latest_recent is not previous_recent and latest_recent is not None:
            # The sole stream reader may have received a newer assistant while
            # the control response was in flight. Keep its total and only borrow
            # this generation's capacity, never the older category breakdown.
            total = latest_recent["totalTokens"]
            self._last_recent_context_usage = {"totalTokens": total}
            usage = {**usage, "totalTokens": total, "categories": [],
                     "percentage": total / usage["maxTokens"] * 100}
        return usage

    async def rewind_files(self, user_message_id: str) -> None:
        """Restore SDK-checkpointed files to a UserMessage UUID."""
        target = validate_rewind_target(
            user_message_id, operation="files")
        client = self.client
        if client is None:
            raise ClaudeRewindError("not_connected", operation="files")
        rewind = getattr(client, "rewind_files", None)
        if not callable(rewind):
            raise ClaudeRewindError(
                "capability_unavailable", operation="files")
        try:
            await rewind(target)
        except ClaudeRewindError:
            raise
        except Exception as exc:
            log.warning(
                "Claude file rewind failed", error_type=type(exc).__name__)
            classified = classify_control_failure(exc, operation="files")
            if classified.code in {"timeout", "capability_unavailable"}:
                raise classified from None
            raise ClaudeRewindError(
                "file_rewind_failed", operation="files") from None

    async def preview_file_rewind(self, user_message_id: str) -> bool:
        """Use the native non-mutating check; the Python SDK omits dry_run."""
        target = validate_rewind_target(user_message_id, operation="files")
        sender = self._conversation_rewind_sender()
        if sender is None:
            return False
        try:
            result = await sender({"subtype": "rewind_files",
                                   "user_message_id": target, "dry_run": True},
                                  timeout=10.0)
        except Exception:
            return False
        return isinstance(result, dict) and result.get("canRewind") is True

    def _conversation_rewind_sender(self):
        client = self.client
        if client is None:
            return None
        query = getattr(client, "_query", None)
        sender = getattr(query, "_send_control_request", None)
        return sender if callable(sender) else None

    async def conversation_rewind_capability(
        self,
        *,
        refresh: bool = False,
    ) -> ClaudeConversationRewindCapability:
        """Probe the private subtype with an impossible UUID and cache support.

        There is no public SDK/server-info feature bit for conversation rewind.
        A semantic rejection (for example ``target not found``) proves that the
        CLI understands the subtype without changing conversation state.
        """
        if self.client is None:
            raise ClaudeRewindError(
                "not_connected", operation="conversation")
        if not refresh and self._conversation_rewind_capability is not None:
            return self._conversation_rewind_capability
        async with self._conversation_rewind_probe_lock:
            if not refresh and self._conversation_rewind_capability is not None:
                return self._conversation_rewind_capability
            sender = self._conversation_rewind_sender()
            if sender is None:
                capability = ClaudeConversationRewindCapability(
                    supported=False,
                    reason="sdk_control_unavailable",
                )
                self._conversation_rewind_capability = capability
                return capability
            try:
                response = await sender(
                    {
                        "subtype": "rewind_conversation",
                        "target_message_uuid": _CONVERSATION_REWIND_PROBE_UUID,
                        "interrupt_if_running": False,
                    },
                    timeout=5.0,
                )
            except Exception as exc:
                if is_unsupported_control_error(exc):
                    capability = ClaudeConversationRewindCapability(
                        supported=False,
                        reason="unsupported_control_subtype",
                    )
                    self._conversation_rewind_capability = capability
                    return capability
                # Busy/state errors are semantic proof that the handler exists.
                classified = classify_control_failure(exc)
                if classified.code in {
                    "commands_queued",
                    "turn_running",
                    "target_not_found",
                    "stale_target",
                    "no_preceding_assistant",
                    "state_changed",
                }:
                    capability = ClaudeConversationRewindCapability(
                        supported=True)
                    self._conversation_rewind_capability = capability
                    return capability
                raise ClaudeRewindError(
                    "capability_probe_failed",
                    operation="conversation",
                    retryable=True,
                ) from None
            if not response_proves_conversation_rewind(response):
                raise ClaudeRewindError(
                    "capability_probe_failed",
                    operation="conversation",
                    retryable=True,
                )
            capability = ClaudeConversationRewindCapability(supported=True)
            self._conversation_rewind_capability = capability
            return capability

    async def supports_rewind_conversation(self) -> bool:
        return (await self.conversation_rewind_capability()).supported

    async def rewind_conversation(
        self,
        target_message_uuid: str,
        *,
        interrupt_if_running: bool = False,
        last_seen_user_message_uuid: str | None = None,
    ) -> ClaudeConversationRewindResult:
        """Apply Claude Code's guarded native conversation-only rewind."""
        target = validate_rewind_target(
            target_message_uuid, operation="conversation")
        capability = await self.conversation_rewind_capability()
        if not capability.supported:
            raise ClaudeRewindError(
                "capability_unavailable", operation="conversation")
        sender = self._conversation_rewind_sender()
        if sender is None:
            # The client may have disconnected after the cached probe.
            self._conversation_rewind_capability = None
            raise ClaudeRewindError(
                "not_connected", operation="conversation")
        try:
            response = await sender(
                {
                    "subtype": "rewind_conversation",
                    "target_message_uuid": target,
                    "interrupt_if_running": bool(interrupt_if_running),
                    **({"last_seen_user_message_uuid": validate_rewind_target(
                        last_seen_user_message_uuid, operation="conversation")}
                       if last_seen_user_message_uuid else {}),
                },
                timeout=30.0,
            )
        except Exception as exc:
            if is_unsupported_control_error(exc):
                self._conversation_rewind_capability = (
                    ClaudeConversationRewindCapability(
                        supported=False,
                        reason="unsupported_control_subtype",
                    )
                )
            raise classify_control_failure(exc) from None
        return parse_conversation_rewind_response(
            response, requested_target=target)

    async def prepare_conversation_rewind(
        self, *, resume_id: str, cwd: str | None,
    ) -> None:
        """Reload native state and prove rewind support before any file mutation.

        A long-lived SDK child may retain queued private-control state after
        terminal/broker ownership changes. Reconnect first so a combined
        restore never rewinds files using a runtime already unable to service
        the conversation half.
        """
        await self.force_reconnect(
            resume_id=resume_id,
            cwd=cwd,
            reason="prepare conversation rewind",
            preserve_model=True,
        )
        capability = await self.conversation_rewind_capability(refresh=True)
        if not capability.supported:
            raise ClaudeRewindError(
                "capability_unavailable", operation="conversation")

    async def prepare_goal(self, thread_id: str, objective: str) -> dict[str, Any]:
        """Install the immediate state for a soon-to-be-submitted native /goal.

        The machine submits the actual ``/goal <condition>`` through the normal
        turn path immediately after this call.  Capturing context usage first
        preserves the same baseline that Claude's in-memory activeGoal tracks.
        """
        tokens_at_start = None
        # Goal creation is not a user request to inspect /context. Reuse the
        # newest local reading so this optional accounting baseline can never
        # put a slow resumed conversation's control generation at risk.
        usage = self.cached_context_usage()
        if usage is None:
            usage = self.cached_recent_context_usage()
        value = usage.get("totalTokens") if isinstance(usage, dict) else None
        if isinstance(value, int) and not isinstance(value, bool):
            tokens_at_start = max(0, value)
        self.goal_session_id = thread_id
        self.goal = make_claude_goal(
            thread_id, objective, tokens_at_start=tokens_at_start)
        self._goal_message_tokens.clear()
        return current_goal(self.goal)

    def clear_goal_state(self) -> None:
        self.goal = None
        self._goal_message_tokens.clear()

    def restore_goal_state(self, goal: dict[str, Any] | None) -> None:
        self.goal = dict(goal) if goal is not None else None
        self.goal_session_id = (
            self.goal.get("threadId") if self.goal is not None else self.goal_session_id)
        self._goal_message_tokens.clear()

    def rekey_goal(self, session_id: str) -> None:
        self.goal_session_id = session_id
        if self.goal is not None:
            self.goal["threadId"] = session_id

    async def refresh_goal(self, session_id: str | None = None):
        """Refresh cached state from Claude's native transcript if it exists."""
        target = session_id or self.goal_session_id
        if target:
            if self.claude_config_dir is None:
                exists, goal = await asyncio.to_thread(
                    read_claude_goal, target)
            else:
                source = await asyncio.to_thread(
                    claude_catalog.find_session_file,
                    self.claude_config_dir,
                    target,
                )
                if source is None:
                    exists, goal = False, None
                else:
                    exists, goal = await asyncio.to_thread(
                        read_claude_goal, target, path=str(source))
            if exists:
                self.goal = goal
                self.goal_session_id = target
                self._goal_message_tokens.clear()
        return current_goal(self.goal)

    def observe_goal_message(self, msg: Any, thread_id: str):
        """Apply a native active_goal event or live Stop-hook feedback."""
        update = active_goal_from_message(msg, thread_id)
        if update is not NO_GOAL_EVENT:
            self.goal = update
            self.goal_session_id = thread_id
            self._goal_message_tokens.clear()
            return True, current_goal(self.goal)
        changed = goal_message_update(
            msg, self.goal, self._goal_message_tokens)
        return changed, current_goal(self.goal)

    @staticmethod
    def _parse_compat_message(data: Any):
        if isinstance(data, dict) and data.get("type") == "active_goal":
            return SystemMessage(subtype="active_goal", data=data)
        message = _parse_sdk_message(data)
        if isinstance(message, UserMessage) and is_synthetic_user(data):
            # The pinned parser drops native summary flags. Preserve them for
            # routing and transcript identity as well as raw Result receipts.
            message._cc_synthetic_user = True
        return message

    async def _receive_response_compat(self):
        """Preserve raw active_goal frames dropped by SDK <= 0.2.116.

        The SDK's public ``receive_response`` parses messages only after reading
        its private Query queue.  Its forward-compatible parser intentionally
        returns None for unknown top-level types, including ``active_goal``.
        Reading the same queue here and wrapping only that one known schema as a
        SystemMessage is the smallest compatibility layer; all other messages
        still use the SDK parser verbatim.
        """
        assert self.client is not None
        query = getattr(self.client, "_query", None)
        if query is None or not hasattr(query, "receive_messages"):
            async for message in self.client.receive_response():
                self._observe_permission_mode(message)
                self._observe_model_fallback(message)
                yield message
            return
        async for data in query.receive_messages():
            message = self._parse_compat_message(data)
            if message is None:
                continue
            self._observe_recent_context_usage(message)
            self._observe_context_boundary(message)
            self._observe_permission_mode(message)
            self._observe_model_fallback(message)
            if (isinstance(message, ResultMessage)
                    and not bool(getattr(message, "is_error", False))):
                # A complete successful turn proves that a no-probe replacement
                # can service normal conversation traffic. Context inspection
                # may be attempted again once the machine returns to idle.
                self.context_probe_suppressed = False
            yield message
            if isinstance(message, ResultMessage):
                return

    def _observe_permission_mode(self, message) -> None:
        if not isinstance(message, SystemMessage):
            return
        mode = native_permission_mode(message.data)
        if mode is None:
            return
        seq = getattr(message, "_cc_service_seq", None)
        if seq is not None:
            # A reattached worker's control snapshot already includes these
            # journal rows. Rebuild the transcript without reverting controls.
            if seq <= self._permission_service_seq:
                return
            self._permission_service_seq = seq
        self.permission_mode = mode
        self._permission_revision += 1
        message._cc_permission_revision = self._permission_revision

    def _observe_model_fallback(self, message) -> None:
        if isinstance(message, SystemMessage):
            fallback = model_fallback_event(message.data)
            if (fallback is not None and fallback.input
                    and fallback.input.get("scope") == "session"):
                seq = getattr(message, "_cc_service_seq", None)
                if seq is not None:
                    if seq <= self._model_service_seq:
                        return
                    self._model_service_seq = seq
                self.model = fallback.input["fallback_model"]
                self._model_revision += 1
                message._cc_model_revision = self._model_revision
                self.invalidate_context_usage_cache()

    def _start_message_pump(self) -> None:
        """Start the sole consumer of the SDK Query message stream."""
        if self._message_pump_task is not None:
            raise RuntimeError("Claude SDK message pump already started")
        cap = max(1, int(getattr(self.cfg, "turn_reader_queue_cap", 4)))
        self._turn_messages = asyncio.Queue(maxsize=cap)
        self._background_messages = asyncio.Queue(maxsize=cap)
        self._turn_active = False
        self._managed_input_seen = False
        self._turn_consumer_active = False
        self._steers = PendingSteers()
        self._turn_root_id = None
        self._autonomous_steer_root = None
        self._message_route_owner = None
        self._message_pump_error = None
        self._service_delivery_error = None
        self._service_pending_commit = None
        self._service_ack_lock = asyncio.Lock()
        self._message_route_lock = asyncio.Lock()
        self._background_callbacks_pending = 0
        self._pending_task_starts.clear()
        self._background_callbacks_drained = asyncio.Event()
        self._background_callbacks_drained.set()
        initial_release = asyncio.Event()
        initial_release.set()
        self._turn_background_release = initial_release
        self._pending_turn_background_release = None
        self._pending_turn_origin_id = None
        self._pending_compact = False
        client = self.client
        assert client is not None
        self._message_pump_task = asyncio.create_task(
            self._message_pump(client))
        self._background_task = asyncio.create_task(
            self._background_message_worker())

    async def _message_pump(self, client: ClaudeSDKClient) -> None:
        """Read the private SDK queue once for the complete client lifetime."""
        if self._prewarm_ready is not None:
            await self._prewarm_ready.wait()
        assert self._turn_messages is not None
        assert self._background_messages is not None
        compaction: ClaudeCompaction | None = None
        compaction_owner: str | None = None
        work = self._process_work
        try:
            query = getattr(client, "_query", None)
            if query is not None and hasattr(query, "receive_messages"):
                source = query.receive_messages()
                parse_raw = True
            else:
                source = client.receive_messages()
                parse_raw = False
            async for data in source:
                if self.client is client:
                    self.bootstrap_prewarm = False
                service_seed = bool(parse_raw and isinstance(data, dict)
                                    and "__cc_service_origin" in data)
                service_origin = data.pop("__cc_service_origin", None) if service_seed else None
                service_seq = (
                    data.pop("__cc_service_seq", None)
                    if parse_raw and isinstance(data, dict) else None
                )
                service_ts = (
                    data.pop("__cc_service_ts", None)
                    if parse_raw and isinstance(data, dict) else None
                )
                compact_claim = False
                if parse_raw and isinstance(data, dict):
                    if getattr(client, "process_work_pending", None) is None and not service_seed:
                        work.observe(data)
                    pending_compact = self._turn_active and self._pending_compact
                    compact_claim = pending_compact and self._steers.claims_pending_compaction(
                        data, unclaimed=self._message_route_owner != "background")
                    managed_active = self._turn_active and (
                        self._managed_input_seen or is_managed_input(data) or compact_claim)
                    data = self._steers.annotate(
                        data, managed_active=managed_active, pending_compact=pending_compact,
                        # An older service still owns its origin-only terminal
                        # ledger. Do not issue commits it cannot acknowledge.
                        result_receipts=(service_seq is None or getattr(
                            client, "description", {}).get("human_result_receipts") is True),
                    )
                steer = data.get("__cc_steer") if parse_raw else None
                intermediate = bool(parse_raw and data.get("__cc_steer_intermediate"))
                message = self._parse_compat_message(data) if parse_raw else data
                if message is None and service_seq is not None and data.get("type") == "command_lifecycle":
                    # CLI completion follows Result. Acknowledge the otherwise
                    # ignored journal row in order, after any earlier callbacks.
                    message = SystemMessage(subtype="cc_remote_command_lifecycle", data={})
                if message is None:
                    continue
                if service_seed:
                    message._cc_service_seed = True
                if service_seq is not None:
                    message._cc_service_seq = service_seq
                if service_ts is not None:
                    message._cc_service_ts = service_ts
                if steer is not None:
                    message._cc_steer = steer
                if parse_raw and data.get("__cc_steer_cancelled"):
                    message._cc_steer_cancelled = data["__cc_steer_cancelled"]
                if parse_raw:
                    message._cc_background_start = data.get("__cc_background_start")
                    message._cc_background_end = data.get("__cc_background_end")
                    message._cc_background_ends = background_end_ids(data)
                self._observe_recent_context_usage(message)
                self._observe_context_boundary(message)
                self._observe_permission_mode(message)
                self._observe_model_fallback(message)
                if (isinstance(message, ResultMessage)
                        and not bool(getattr(message, "is_error", False))):
                    self.context_probe_suppressed = False
                async with self._message_route_lock:
                    if steer is not None and self.autonomous_steer_pending:
                        # Drain only earlier autonomous frames before activating
                        # the new human route. Tools and Results before the exact
                        # echo must never acquire this user's identity.
                        await self._background_callbacks_drained.wait()
                        self._turn_active = True
                        self._autonomous_steer_root["adopted"] = True
                        self._pending_turn_background_release = asyncio.Event()
                        self._pending_turn_origin_id = steer["id"]
                        self._steers.handoff_background(self._autonomous_steer_root.get("background_id"))
                        if self.steer_adoption_callback:
                            self.steer_adoption_callback({**steer, "background_origin":
                                                          self._autonomous_steer_root.get("background_origin"),
                                                          "background_id": self._autonomous_steer_root.get("background_id")})
                    if (getattr(message, "_cc_steer_cancelled", None)
                            and not self._steers.pending and not self._turn_active):
                        self._autonomous_steer_root = None
                    origin_kind = _message_origin_kind(message)
                    top_level_user = bool(
                        isinstance(message, UserMessage)
                        and not getattr(message, "_cc_synthetic_user", False)
                        and not message.parent_tool_use_id
                        and not any(isinstance(block, (ToolResultBlock, ServerToolResultBlock))
                                    for block in (message.content if isinstance(message.content, list) else []))
                    )
                    if service_seed:
                        owner = "background"
                    elif (getattr(message, "_cc_background_start", None)
                          and not message._cc_background_start["managed"]):
                        owner = "background"
                        self._message_route_owner = owner
                    elif getattr(message, "_cc_steer_cancelled", None) and self._turn_active:
                        owner = "managed"
                        self._activate_pending_turn_route()
                        self._message_route_owner = owner
                    elif top_level_user:
                        if origin_kind is not None and origin_kind != "human":
                            # Code projects an absorbed queued_command attachment
                            # as a replayed UserMessage (uuid = source_uuid). Its
                            # source is non-human, but it does not start another
                            # response. Keep the current translator, message order
                            # and final-message identity through the real Result.
                            # Before the human echo, the same frame can belong to
                            # an older autonomous response already in the queue.
                            absorbed = bool(
                                origin_kind == "task-notification"
                                and parse_raw and data.get("isReplay") is True
                                and self._turn_active and self._managed_input_seen
                                and self._message_route_owner != "background"
                            )
                            owner = "managed" if absorbed else "background"
                        elif self._turn_active:
                            owner = "managed"
                            self._activate_pending_turn_route()
                        else:
                            owner = "background"
                        self._message_route_owner = owner
                    elif (
                        isinstance(message, SystemMessage)
                        and self._turn_active
                        and self._pending_compact
                        and (
                            compact_claim
                            or (not parse_raw and isinstance(message.data, dict)
                                and self._steers.claims_pending_compaction(
                                    {**message.data, "type": "system", "subtype": message.subtype},
                                    unclaimed=self._message_route_owner != "background"))
                        )
                    ):
                        # Native /compact can emit its boundary before replaying
                        # the submitted UserMessage. Only this pending command
                        # may claim it; ordinary prompts and autonomous turns
                        # keep their existing provenance-based routing.
                        owner = "managed"
                        self._activate_pending_turn_route()
                        self._message_route_owner = owner
                    elif isinstance(message, ResultMessage):
                        # Raw consumption receipts survive SDK parsing through
                        # the shared journal annotation. Without an exact match,
                        # an unrelated task Result cannot complete human work.
                        human_result = (is_human_result(data) if parse_raw
                                        else origin_kind in (None, "human"))
                        if not human_result:
                            owner = "background"
                        elif (getattr(message, "_cc_background_ends", ())
                              and not self._managed_input_seen):
                            # An unannounced response started before this query's
                            # human echo. Its unattributed terminal cannot consume
                            # the newly accepted browser input.
                            owner = "background"
                        elif self._turn_active:
                            owner = "managed"
                            self._activate_pending_turn_route()
                        else:
                            owner = self._message_route_owner or "background"
                    else:
                        owner = self._message_route_owner
                        if owner is None:
                            # While a newly submitted prompt is still waiting
                            # for its replayed human User/Result boundary, any
                            # already-buffered unattributed frame belongs to the
                            # preceding autonomous/background stream. This is
                            # the exact race where a task notification was in
                            # Claude Code's queue before client.query() wrote the
                            # browser prompt. The human boundary below remains
                            # the only authority that activates the new route.
                            owner = (
                                "background"
                                if self._pending_turn_background_release
                                is not None
                                else (
                                    "managed"
                                    if self._turn_active
                                    else "background"
                                )
                            )

                    # Compaction can start before the human echo and finish
                    # after it. Carry its exact identity across both queues
                    # without changing their conversation ownership.
                    if compaction is not None and owner == "managed" and top_level_user:
                        compaction_owner = "managed"
                    if isinstance(message, SystemMessage) and isinstance(message.data, dict) and not (
                        message.data.get("parent_tool_use_id")
                        or message.data.get("parentToolUseID")
                    ):
                        if message.subtype == "status":
                            if message.data.get("status") == "compacting":
                                if compaction is None:
                                    status_id = message.data.get("uuid")
                                    if not isinstance(status_id, str) or not status_id:
                                        status_id = str(uuid4())
                                    compaction = ClaudeCompaction(status_id)
                                    compaction_owner = (
                                        "managed" if owner == "managed"
                                        else self._steers.background_id)
                                message._cc_compaction = compaction
                            elif message.data.get("compact_error"):
                                message._cc_compaction = compaction
                                compaction = None
                                compaction_owner = None
                        elif message.subtype == "compact_boundary":
                            message._cc_compaction = compaction
                            compaction = None
                            compaction_owner = None
                    elif isinstance(message, ResultMessage):
                        # A task Result can interleave with the compacting
                        # response. Only that response's terminal may retire
                        # the shared operation, including after a human echo.
                        message._cc_compaction = None
                        child_result = parse_raw and (
                            data.get("parent_tool_use_id") or data.get("parentToolUseID"))
                        owns_compaction = (
                            owner == "managed" and compaction_owner == "managed"
                            or owner == "background" and compaction_owner != "managed" and (
                                compaction_owner in getattr(message, "_cc_background_ends", ())
                                if compaction_owner is not None
                                else origin_kind in (None, "human")))
                        if not child_result and owns_compaction:
                            message._cc_compaction = compaction
                            compaction = None
                            compaction_owner = None

                    if owner == "managed":
                        if isinstance(message, ResultMessage) and getattr(message, "_cc_background_ends", ()):
                            # The human Result may also settle task inputs that
                            # arrived during this response. Queue only their
                            # lifecycle boundary behind those callbacks; waiting
                            # here or projecting the Result twice breaks drain.
                            release = asyncio.Event()
                            release.set()
                            await self._queue_background_message(
                                ClaudeBackgroundBoundary(message._cc_background_ends,
                                                         durable=service_seq is not None),
                                release, self._turn_origin_id)
                        if isinstance(message, ResultMessage) and (
                                intermediate or self._steers.pending):
                            await self._turn_messages.put(ClaudeResultBeforeSteer(message))
                            # The original response ended just before an accepted
                            # input was consumed. Keep the same sole consumer,
                            # but another task replay is not absorbed by that
                            # ended response while the next human echo is pending.
                            self._managed_input_seen = False
                            continue
                        if steer is not None:
                            self._turn_origin_id = steer["id"]
                        await self._turn_messages.put(message)
                        if isinstance(message, ResultMessage):
                            self._turn_active = False
                            self._managed_input_seen = False
                            self._pending_compact = False
                            self._message_route_owner = None
                        continue
                    release = self._turn_background_release
                    # In-turn injections must drain before the pending human
                    # Result: waiting on its barrier fills the bounded queue
                    # and blocks the sole reader from ever reaching that Result.
                    # Only post-Result callbacks wait for managed projection.
                    if release is None or self._turn_active:
                        release = asyncio.Event()
                        release.set()
                    background_owner = service_origin if service_seed else self._turn_origin_id
                    if not service_seed and self._autonomous_steer_root:
                        from cc_remote.claude_steering import _origin_key

                        old_origin = self._autonomous_steer_root.get("background_origin")
                        origin = getattr(message, "origin", None)
                        if (isinstance(origin, dict) and isinstance(old_origin, dict)
                                and _origin_key(origin) == _origin_key(old_origin)):
                            background_owner = self._autonomous_steer_root.get("previous_origin_id")
                    await self._queue_background_message(message, release, background_owner)
                    if isinstance(message, ResultMessage):
                        self._message_route_owner = None
        except asyncio.CancelledError:
            raise
        except BaseException as exc:
            self._message_pump_error = exc
            if self._turn_active:
                self._turn_active = False
                self._discard_pending_turn_route()
                await self._turn_messages.put(_MessagePumpFailure(exc))
            else:
                log.warning(
                    "Claude SDK message pump stopped",
                    error_type=type(exc).__name__)
            await self._notify_message_pump_failure(exc)
        else:
            error = RuntimeError(
                "Claude SDK stream ended without a ResultMessage")
            self._message_pump_error = error
            if self._turn_active:
                self._turn_active = False
                self._discard_pending_turn_route()
                await self._turn_messages.put(_MESSAGE_PUMP_END)
            await self._notify_message_pump_failure(error)

    async def _notify_message_pump_failure(
        self, error: BaseException,
    ) -> None:
        callback = self.message_pump_failure_callback
        if callback is None:
            return
        try:
            await callback(error)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Failure recovery is advisory to the session state machine.  It
            # must never replace the pump's authoritative failure or strand
            # disconnect() while reporting a secondary UI problem.
            log.warning(
                "Claude message pump failure callback failed",
                error_type=type(exc).__name__,
            )

    @property
    def process_work_pending(self) -> bool:
        if self._process_work.pending:
            self._process_work.recheck_overdue(idle=not self._stream_busy())
        return self._process_work.pending or getattr(self.client, "process_work_pending", None) is True

    @property
    def idle_observation_blocked(self) -> bool:
        """A callback can be routed before the machine sees the corresponding task."""
        return self._message_route_lock.locked() or self.idle_activity_pending

    @property
    def idle_activity_pending(self) -> bool:
        return self.idle_controls_busy or self.idle_stream_pending

    @property
    def idle_stream_pending(self) -> bool:
        """Activity other than the control locks held during idle close."""
        return self._stream_busy() or self.process_work_pending

    def _stream_busy(self) -> bool:
        return bool(
            self.client is None or self._message_pump_task is None
            or self.message_pump_failed or self.control_plane_failed
            or self._service_delivery_error or self._service_pending_commit or self._service_ack_lock.locked()
            or self._turn_active or self._turn_consumer_active or self.has_pending_steers
            or self.autonomous_steer_pending or self._background_callbacks_pending
            or self.background_task_start_pending or self.service_recovery is not None
        )

    @property
    def idle_controls_busy(self) -> bool:
        return self._control_request_lock.locked() or self._permission_reconnect_lock.locked()

    @property
    def background_task_start_pending(self) -> bool:
        return bool(self._pending_task_starts)

    async def _queue_background_message(self, message, release, turn_id) -> None:
        # The managed Result may reach the machine before an earlier task
        # start on the independent background worker. Cover only that gap,
        # without waiting on a callback blocked behind the Result itself.
        if claude_task_is_active(message) or claude_background_tasks(message):
            self._pending_task_starts.add(id(message))
        self._background_callbacks_pending += 1
        self._background_callbacks_drained.clear()
        try:
            await self._background_messages.put((message, release, turn_id))
        except BaseException:
            self._background_callback_completed(message)
            raise

    def _background_callback_completed(self, message) -> None:
        self._pending_task_starts.discard(id(message))
        if self._background_callbacks_pending > 0:
            self._background_callbacks_pending -= 1
        if self._background_callbacks_pending == 0:
            self._background_callbacks_drained.set()

    async def _background_message_worker(self) -> None:
        """Deliver idle notifications in order with bounded backpressure."""
        assert self._background_messages is not None
        while True:
            message, release, turn_id = await self._background_messages.get()
            try:
                await release.wait()
                callback = self.background_message_callback
                if (
                    callback is not None
                    and self._message_pump_error is None
                    and self._service_delivery_error is None
                ):
                    await callback(message, turn_id)
                    await self.ack_service_message(message)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning(
                    "Claude background message callback failed",
                    error_type=type(exc).__name__)
                if (getattr(message, "_cc_service_seq", None) is not None
                        or getattr(message, "_cc_service_seed", False)
                        or isinstance(message, ClaudeBackgroundBoundary) and message.durable):
                    # ACK is cumulative. Keep reading (the native task is
                    # healthy), but do not project/ack past this hole. A fresh
                    # controller reconstructs state from the retained journal.
                    await self._fail_service_delivery(exc)
            finally:
                self._background_callback_completed(message)

    async def _receive_response_pumped(self):
        queue = self._turn_messages
        if queue is None:
            raise RuntimeError("Claude SDK message pump is unavailable")
        if self._turn_consumer_active:
            raise RuntimeError("Claude SDK response already has a consumer")
        self._turn_consumer_active = True
        try:
            while True:
                message = await queue.get()
                if message is _MESSAGE_PUMP_END:
                    raise RuntimeError(
                        "Claude SDK stream ended without a ResultMessage")
                if isinstance(message, _MessagePumpFailure):
                    raise message.error
                yield message
                if isinstance(message, ResultMessage):
                    self._autonomous_steer_root = None
                    return
        finally:
            self._turn_consumer_active = False

    @property
    def service_restart_required(self) -> bool:
        """A confirmed dead service may be resumed, never its accepted query."""
        from cc_remote.claude_service.client import service_owner_exited

        return self.service_metadata is not None and service_owner_exited(
            self._service_owner_identity)

    @property
    def message_pump_failed(self) -> bool:
        """Whether this client must be reconnected before another query."""
        task = self._message_pump_task
        return (
            self._message_pump_error is not None
            or (task is not None and task.done())
        )

    def release_background_messages(self) -> None:
        """Release notifications ordered after the processed ResultMessage."""
        if self._turn_background_release is not None:
            self._turn_background_release.set()

    def receive_response(self):
        assert self.client is not None
        if self._message_pump_task is not None:
            return self._receive_response_pumped()
        return self._receive_response_compat()

    def start_service_events(self) -> None:
        """Release native replay only after the machine installed its routing."""
        recovery = self.service_recovery
        if self._turn_active and recovery is not None:
            prompt = recovery.get("prompt")
            # Older internal compactions retained the preceding prompt. Their
            # reserved turn identity remains the command's recovery authority.
            self._pending_compact = bool(
                recovery["id"].startswith("compact-")
                or (isinstance(prompt, str) and prompt.split(maxsplit=1)[:1] == ["/compact"]))
        ready = getattr(self.client, "ready", None)
        if ready is not None:
            ready.set()
        if self._prewarm_ready is not None:
            self._prewarm_ready.set()
            self._prewarm_ready = None

    def check_service_delivery(self) -> None:
        if self._service_delivery_error is not None:
            raise ClaudeServiceReplayRequired() from self._service_delivery_error

    async def _fail_service_delivery(self, error: Exception) -> None:
        if self._service_delivery_error is None:
            self._service_delivery_error = error
            # Retire stale UI claims without poisoning the native reader: its
            # failure flag triggers a destructive reconnect before the next query.
            await self._notify_message_pump_failure(ClaudeServiceReplayRequired())

    async def ack_service_message(self, message, *, turn_id=None) -> None:
        seq = getattr(message, "_cc_service_seq", None)
        if not hasattr(self.client, "call"):
            return
        async with self._service_ack_lock:
            self.check_service_delivery()
            try:
                if turn_id is not None:
                    if seq is None:
                        return
                    self._service_pending_commit = {
                        "turn_id": self._turn_root_id or turn_id, "seq": seq}
                    # A Result can overtake an earlier background callback.
                    # Defer its cumulative commit instead of waiting here:
                    # callbacks may still need the managed Result's release.
                    if self._background_callbacks_pending:
                        return
                elif seq is not None:
                    await self.client.call("ack", {"seq": seq})
                # The background worker still counts the delivered callback
                # until this method returns (including replay seeds with no seq).
                remaining = self._background_callbacks_pending - (1 if turn_id is None else 0)
                if (self._service_pending_commit is not None
                        and remaining <= 0):
                    await self.client.call("commit", self._service_pending_commit)
                    self._service_pending_commit = None
                    self.service_recovery = None
            except Exception as exc:
                await self._fail_service_delivery(exc)
                self.check_service_delivery()

    async def detach_for_shutdown(self) -> None:
        detach = getattr(self.client, "detach", None)
        if detach is None:
            await self.disconnect()
            return
        await detach()
        await self._stop_message_pump()
        self.client = None

    @asynccontextmanager
    async def idle_disconnect_barrier(self):
        """Use the same control-before-route order as query and steer."""
        if self.idle_controls_busy:
            yield False
            return
        async with self._permission_reconnect_lock, self._control_request_lock:
            async with self.context_recovery_barrier() as quiet:
                yield quiet

    async def disconnect_if_idle(self, native_id: str | None, *, abort_open: bool = False) -> bool:
        """Caller holds query_lock and idle_disconnect_barrier throughout."""
        client = self.client
        if (client is None or (native_id is None and self.bootstrap_prewarm is not True)
                or not self._permission_reconnect_lock.locked()
                or not self._control_request_lock.locked() or not self._message_route_lock.locked()
                or (not abort_open and self.idle_stream_pending)):
            return False
        if self.service_metadata is not None:
            if abort_open:
                # connect() may fail between open and recording service_id.
                # An attached worker belongs to an earlier controller.
                if (not client.id or self.service_recovery is not None
                        or (client.ready.is_set() and self.idle_stream_pending)
                        or self.service_metadata.get("service_id") not in (None, client.id)
                        or not await client.close_if_idle(native_id, abort_open=True)):
                    return False
            elif (not client.id or client.id != self.service_metadata.get("service_id")
                  or not await client.close_if_idle(native_id)):
                return False
            if self.client is not client:
                raise RuntimeError("Claude client changed during conditional close")
        await self.disconnect()
        return True

    async def abort_idle_resume(
        self, native_id: str | None, *, retain_on_veto: Callable[[], bool] | None = None,
    ) -> bool:
        """Allow retry only after a confirmed close of our own new writer."""
        client = self.client
        if client is None:
            return True
        if (getattr(client, "idle_resume", False) and client.idle_open_id is None
                and client.id is None):
            # No open was sent, so there is nothing to chase on the service.
            await self.detach_for_shutdown()
            return True
        async with self.idle_disconnect_barrier() as quiet:
            if not quiet or client is not self.client:
                return False
            retained = False
            try:
                closed = await self.disconnect_if_idle(native_id, abort_open=True)
                if (not closed and self.service_metadata is not None and self.client is client
                        and self._prewarm_ready is not None and retain_on_veto is not None
                        and client.idle_close_vetoed):
                    retained = retain_on_veto()
                return closed
            finally:
                if not retained and self.service_metadata is not None and self.client is client:
                    # Preserve prior workers and unconfirmed closes, even on
                    # a lost close reply. Never fall through to a forced close.
                    await self.detach_for_shutdown()

    async def resume_from_idle(
        self, native_id: str | None, cwd: str, generation: int, *,
        prewarm_auto_compact: tuple[str, int | None] | None = None,
    ) -> bool:
        """Cold resume never falls back to a fresh conversation or replays a prompt."""
        async with self._permission_reconnect_lock:
            if self.client is not None or self.client_generation != generation:
                return False
            await self.connect(
                resume_id=native_id, cwd=cwd, model_override=self.model,
                _suppress_context_probe=True, _idle_resume=True,
                _launch_auto_compact=prewarm_auto_compact or (
                    (self.applied_auto_compact_mode, self.applied_auto_compact_threshold_tokens)
                    if self.applied_auto_compact_mode in {"inherit", "auto", "custom"} else None),
            )
            return True

    async def _stop_message_pump(self) -> None:
        release = self._turn_background_release
        if release is not None:
            release.set()
        pending_release = self._pending_turn_background_release
        if pending_release is not None:
            pending_release.set()
        tasks = [task for task in (
            self._message_pump_task, self._background_task) if task is not None]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._message_pump_task = None
        self._background_task = None
        self._prewarm_ready = None
        self._turn_messages = None
        self._background_messages = None
        self._turn_active = False
        self._managed_input_seen = False
        self._turn_consumer_active = False
        self._message_route_owner = None
        self._autonomous_steer_root = None
        self._turn_background_release = None
        self._pending_turn_background_release = None
        self._pending_turn_origin_id = None
        self._turn_origin_id = None
        self._background_callbacks_pending = 0
        self._pending_task_starts.clear()
        self._background_callbacks_drained.set()

    async def disconnect(self) -> None:
        closed = False
        try:
            if self.client is not None:
                await self._stop_message_pump()
                await self.client.disconnect()
                if self.service_metadata is not None:
                    # A deliberate reconnect may now create a new worker; a
                    # failed close must retain the original recovery identity.
                    self.service_metadata.pop("service_id", None)
                if self.native_close_callback is not None:
                    self.native_close_callback()
            closed = True
        finally:
            # A private fork cannot replace its identity while its old writer
            # may still be alive. Retain the client so a later close can retry.
            if closed or self.private_reconnect_callback is None:
                self.client = None
            self._conversation_rewind_capability = None
            callback = self.lifecycle_reset_callback
            if callback is not None:
                try:
                    callback()
                except Exception as exc:
                    # A lifecycle reset must never mask the real disconnect
                    # result or prevent a force_reconnect recovery.
                    log.warning(
                        "Claude lifecycle reset callback failed",
                        error_type=type(exc).__name__,
                    )

    async def force_reconnect(
        self,
        resume_id: str | None,
        cwd: str | None = None,
        reason: str = "drain timeout",
        preserve_model: bool = True,
        fork: bool = False,
        apply_pending_auto_compact: bool = False,
        launch_auto_compact: tuple[str, int | None] | None = None,
    ) -> None:
        """Tear down and reconnect with resume. Used after a drain timeout, and to
        apply a spawn-time option change (e.g. effort) to a live session."""
        async with self._permission_reconnect_lock:
            log.warning("force-reconnecting SDK client", reason=reason)
            launch_effort = self.effort
            desired_auto_compact = (
                self.auto_compact_mode,
                self.auto_compact_threshold_tokens,
            )
            if launch_auto_compact is not None:
                exact_auto_compact = valid_claude_auto_compact(
                    *launch_auto_compact)
            elif (
                not apply_pending_auto_compact
                and self.applied_auto_compact_mode
                    in {"inherit", "auto", "custom"}
            ):
                exact_auto_compact = valid_claude_auto_compact(
                    self.applied_auto_compact_mode,
                    self.applied_auto_compact_threshold_tokens,
                )
            else:
                exact_auto_compact = valid_claude_auto_compact(
                    *desired_auto_compact)
            model_override = self.model if preserve_model else None
            try:
                await self.disconnect()
            except Exception as e:
                log.warning("disconnect during force-reconnect failed", error=str(e))
                if self.private_reconnect_callback is not None:
                    raise
            if self.private_reconnect_callback is not None:
                # Resolve after shutdown: it may have flushed the reserved
                # transcript or delivered the fork's authoritative native id.
                resume_id, fork = await self.private_reconnect_callback()
            if not preserve_model:
                # An external terminal may have changed this session's model.
                # Let resume recover it instead of forcing our stale cache back.
                self.model = None
            await self.connect(
                resume_id=resume_id, cwd=cwd,
                model_override=model_override, fork=fork,
                # A reconnect is never a fresh-session metadata boundary. It
                # must become query-ready without synchronously rebuilding
                # /context, including after a poisoned control generation.
                _suppress_context_probe=True,
                _launch_auto_compact=exact_auto_compact,
                _launch_effort=launch_effort,
            )
