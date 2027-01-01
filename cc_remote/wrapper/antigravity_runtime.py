"""Route Gemini Code sessions to the device's native Antigravity ACP server."""
from __future__ import annotations

import asyncio
import json
import mimetypes
import os
import time
from collections import OrderedDict
from contextlib import AsyncExitStack, contextmanager, suppress
from dataclasses import dataclass, field
from datetime import datetime, timezone
from itertools import islice
from pathlib import Path
from urllib.parse import quote
from uuid import uuid4

from cc_remote.attachments import decode_attachment, validate_attachments
from cc_remote.log import logger
from cc_remote.update import UpdateError
from cc_remote.update_jobs import read_json, write_json
from cc_remote.protocol import (
    ASK_OPTION_MAX_COUNT, ASK_QUESTION_MAX_CHARS, ASK_QUESTION_MAX_COUNT, ERR_BAD_PROMPT, ERR_BUSY, ERR_NOT_STEERABLE,
    MAX_BACKGROUND_PROCESS_ITEMS, AgentDetail, AntigravityAuthResult, AntigravityAvailability, AntigravityOption, AntigravityProfileInfo, AntigravityState,
    AskQuestion, BackgroundProcessItem, ContextReport, Effort,
    EngineCapabilities, Error, History, HistoryImage, Model, Models, NativeCommandInfo, Notice, Perm,
    ProcessEvent, ProcessStatus, Query, SessionActivity,
    SessionFocus, SessionForked, SessionInfo, SessionList, SessionListInvalidated, StateEvent,
    TurnBinding, TurnDetail, TurnNavigation, TurnSteered, TurnUsage, UserMsg, antigravity_catalog_error,
)
from cc_remote.session_messages import reference
from cc_remote.wrapper.session_search import remember_catalog
from cc_remote.wrapper.antigravity_client import (
    AcpClient, AcpError, AntigravityLaunch, antigravity_opted_out, is_full_conversation_id, parse_trusted_workspaces,
)
from cc_remote.wrapper.antigravity_controls import CONTROL_CATEGORIES, AntigravityControlStore
from cc_remote.wrapper.antigravity_history import (
    NATIVE_HISTORY_REVISION, NativeHistory, apply_native_turn_times, read_native_history,
    read_native_subagent_detail, read_native_subagent_dispatches,
    read_native_subagent_statuses, read_native_turn_times, read_recent_checkpoint,
)
from cc_remote.wrapper.antigravity_metadata import AntigravityMetadata, AntigravityMetadataStore
from cc_remote.wrapper.antigravity_profiles import gateway_home, gateway_launch, read_profiles, session_account
from cc_remote.wrapper.antigravity_quota import AntigravityQuotaReader
from cc_remote.wrapper.antigravity_stream import (
    MCP_SEND_MESSAGE, AntigravityTranscript, config_options, context_usage, event_id, native_diff, prompt_usage, records, slash_commands,
    text, wire_session_id,
)
from cc_remote.wrapper.antigravity_tools import AntigravityTools
from cc_remote.wrapper.artifact_inspection import FILE_LINK_GUIDANCE
from cc_remote.wrapper.claude_questions import AskDeclined, AskUnavailable
from cc_remote.wrapper.command_router import UNHANDLED_COMMAND
from cc_remote.wrapper.history_payload_cache import HistoryPayloadCache
from cc_remote.wrapper.history_scheduler import HistoryReadBusy
from cc_remote.wrapper.dsh_mutations import DshMutationJournal, digest
from cc_remote.wrapper.engine_capabilities import antigravity_capabilities
from cc_remote.wrapper.history_store import history_image_id, materialize_history_turns
from cc_remote.wrapper.ringbuffer import RingBuffer
from cc_remote.wrapper.session_ctx import SessionContext

log = logger("antigravity_runtime")
_ENGINE = "antigravity"
_MISSING_DIRECTORY = "Gemini 工作目录已不存在。仍可查看历史，恢复原目录后可继续。"
_DISCONNECTED = "本机 agy 连接已断开，请重新打开会话。"
_WORKSPACE_ENV = "CC_REMOTE_ANTIGRAVITY_TRUSTED_WORKSPACES"
_WORKSPACE_COMMANDS = frozenset({"/add-dir", "/projects", "/resume"})
_CONTROL_LABELS = {"model": "模型", "thought_level": "思考强度", "mode": "权限模式"}
_CODE_PROMPT_APPEND = (
    "When you need the user's decision, use the CC Remote ask_user tool. "
    "It presents a questionnaire and returns the user's submitted answers.\n\n"
    + FILE_LINK_GUIDANCE
)
_CANCEL_TIMEOUT = 15
_CLOSE_TIMEOUT = 4
_FOLLOWUP_NOTICE_AFTER = 15.0
_FOLLOWUP_STOP_SETTLE = .2
_SUBAGENT_REFRESH_INTERVAL = 1.5
_SUBAGENT_DISPATCH_TIMEOUT = 30
_NEW_WORK = frozenset({"new_session", "fork_session", "query", "steer", "get_models", "antigravity_auth"})
_COMMON = frozenset({
    "get_turn_navigation",
    "hello", "ping", "list_dir", "answer_question",
    "acknowledge_completion", "cancel_queued_query", "get_queued_query", "update_queued_query",
    "reorder_queued_queries", "browse_files", "get_file_preview", "save_markdown",
    "get_preview_asset", "authorize_preview", "get_session_artifacts",
    "get_session_artifact_preview", "get_diff", "get_turn_file_changes",
})


def _cwd(value):
    try:
        path = Path(value).expanduser().resolve(strict=True)
        if path.is_dir():
            return str(path)
    except (OSError, ValueError, TypeError, RuntimeError):
        pass
    raise AcpError("directory", "Gemini 工作目录不存在或不可读取。")


def _native_home(launch) -> Path | None:
    home = getattr(launch, "environment", {}).get("HOME")
    return Path(home) if home and os.path.isabs(home) else None


def _subagent_stop_status(reason: str) -> ProcessStatus:
    if reason.upper() in {"NO_TOOL_CALL", "MODEL_STOP"}:
        return "succeeded"
    if reason.upper() in {"CANCELLED", "CANCELED", "INTERRUPTED", "USER_INTERRUPTED"}:
        return "interrupted"
    return "failed" if reason else "unknown"


@dataclass
class PromptTurn:
    started: float = field(default_factory=time.monotonic)
    responses: list[tuple[str, asyncio.Future[dict]]] = field(default_factory=list)
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    finished: asyncio.Event = field(default_factory=asyncio.Event)
    stopping: bool = False
    force_requested: bool = False
    delivery_msg_id: str | None = None
    autonomous: bool = False
    activity_at: float = field(default_factory=time.monotonic)
    native_stop: tuple[float, str] | None = None
    interactions: int = 0
    waiting_for_subagents: bool = False
    offered_background_wait: bool = False
    cursor_run_id: str | None = field(default_factory=lambda: uuid4().hex)
    checkpoint_step: int = -1
    started_at: float = field(default_factory=time.time)

    @property
    def responses_done(self):
        return all(response.done() for _, response in self.responses)

    def touch(self):
        self.activity_at = time.monotonic()
        self.changed.set()

    @contextmanager
    def interaction(self):
        self.interactions += 1
        try:
            yield
        finally:
            self.interactions -= 1
            self.touch()


@dataclass
class PromptHandoff:
    command: Query
    next_turn: PromptTurn
    ready: asyncio.Event = field(default_factory=asyncio.Event)


@dataclass
class AntigravityHandle:
    client: AcpClient
    native_id: str = ""
    model: str | None = None
    effort: str | None = None
    permission_mode: str = ""
    options: dict[str, tuple[str, AntigravityOption]] = field(default_factory=dict)
    commands: list[NativeCommandInfo] = field(default_factory=list)
    commands_ready: asyncio.Event = field(default_factory=asyncio.Event)
    usage: ContextReport | None = None
    transcript: AntigravityTranscript = field(default_factory=AntigravityTranscript)
    turn: PromptTurn | None = None
    handoff: PromptHandoff | None = None
    subagents: OrderedDict[str, BackgroundProcessItem] = field(default_factory=OrderedDict)
    subagent_steps: dict[int, tuple[str, str | None, float]] = field(default_factory=dict)
    subagent_refresh: asyncio.Task | None = None
    stream_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    input_ready: asyncio.Event = field(default_factory=asyncio.Event)
    revision: str = field(default_factory=lambda: uuid4().hex)
    title: str | None = None
    opened_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    attached: bool = True
    disconnect_published: bool = False
    tools: AntigravityTools | None = None
    saved_controls: dict[str, str] = field(default_factory=dict)
    unrestored_controls: dict[str, str] = field(default_factory=dict)
    history_params: dict | None = None
    fork_replayed: bool = False

    def __post_init__(self):
        self.input_ready.set()

    @property
    def connected(self):
        return self.attached and self.client.running

    @property
    def accepts_updates(self):
        # A revoked mount may still need a native close receipt, but late
        # replay frames must never change saved controls or start a turn.
        return self.connected and (self.tools is None or not self.tools.closed)

    @property
    def turn_active(self):
        return self.turn is not None

    @property
    def has_running_subagents(self):
        return any(item.status == "running" for item in self.subagents.values())

    @property
    def background_processes(self):
        return {
            **self.transcript.background,
            **{item.item_id: item for item in self.subagents.values() if item.status == "running"},
        }

    async def wait_for_input(self):
        await self.input_ready.wait()
        # ACP updates are session-scoped. The first response is the fence:
        # drain its updates, then hold the next one's until its user echo.
        if self.handoff and self.turn and self.turn.responses_done:
            await self.handoff.ready.wait()

    def controls(self):
        return AntigravityState(connected=self.connected,
                                options=[option for _, option in self.options.values()],
                                commands=self.commands)

    def update(self, update):
        kind = update.get("sessionUpdate")
        if kind == "config_option_update":
            self.set_options(update)
        elif kind == "available_commands_update":
            self.commands = slash_commands(update.get("availableCommands"))
            self.commands_ready.set()
        elif kind == "usage_update":
            self.usage = context_usage(update) or self.usage
        elif kind == "session_info_update":
            self.title = text(update.get("title"), 512) or self.title
        elif kind == "current_mode_update" and "mode" in self.options:
            config_id, option = self.options["mode"]
            current = text(update.get("currentModeId"), 256)
            if current:
                self.options["mode"] = (config_id, option.model_copy(update={"current": current}))
                self.permission_mode = current

    def set_options(self, result):
        if "configOptions" not in result:
            return
        self.options = config_options(result["configOptions"])
        model = self.current("model")
        if self.model and model != self.model:
            self.usage = None
        self.model = model
        self.effort = self.current("thought_level")
        self.permission_mode = self.current("mode") or ""

    def current(self, category):
        pair = self.options.get(category)
        return pair[1].current if pair else None

    async def disconnect(self, *, require_native_close=False):
        if require_native_close and self.connected:
            capabilities = self.client.capabilities.get("sessionCapabilities") or {}
            if "close" not in capabilities:
                raise AcpError("version", "本机 agy 无法确认释放当前 Gemini 会话。")
            try:
                await self.client.call("session/close", {"sessionId": self.native_id}, timeout=_CLOSE_TIMEOUT)
            except (AcpError, asyncio.CancelledError) as exc:
                # An explicit refusal leaves a usable session. With an unknown
                # outcome revoke this mount, but keep requiring a close receipt
                # before a later delete may clean the native conversation.
                if self.tools and (isinstance(exc, asyncio.CancelledError) or exc.unknown):
                    await self.tools.close()
                raise
            self.attached = False
        capabilities = self.client.capabilities.get("sessionCapabilities") or {}
        try:
            if self.native_id and self.connected and "close" in capabilities:
                with suppress(AcpError):
                    await self.client.call("session/close", {"sessionId": self.native_id})
        finally:
            self.attached = False
            try:
                await self.stop_subagent_refresh()
            finally:
                if self.tools:
                    await self.tools.close()

    async def stop_subagent_refresh(self):
        if self.subagent_refresh is not None:
            task, self.subagent_refresh = self.subagent_refresh, None
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


class AntigravityRuntime:
    def __init__(self, machine, *, launch_factory=AntigravityLaunch.require_local, args=(),
                 owner=None, profile_id="default"):
        # One ACP client, event stream and catalog per native home. Keep the
        # device-wide session pool, mutation ledger and history budget shared.
        self.owner = owner or self
        self.profile_id = profile_id
        self.machine = machine
        self.launch_factory = launch_factory
        self.opted_out = antigravity_opted_out
        self.args = args
        self.client: AcpClient | None = None
        self.connect_lock = asyncio.Lock()
        self.setup_lock = owner.setup_lock if owner else asyncio.Lock()
        self.controls_lock = owner.controls_lock if owner else asyncio.Lock()
        self.auth_lock = owner.auth_lock if owner else asyncio.Lock()
        self.quota = AntigravityQuotaReader()
        self.draining = False
        self.install_fence: Path | None = None
        self.opening: AntigravityHandle | None = None
        self.early_controls: OrderedDict[str, AntigravityHandle] = OrderedDict()
        self.early_subagents: OrderedDict[str, tuple[ProcessStatus, float]] = OrderedDict()
        owner_state = Path(machine.cfg.antigravity_owner_state_dir or machine.cfg.state_dir)
        self.mutations = owner.mutations if owner else DshMutationJournal(owner_state, engine=_ENGINE, label="Gemini", error_type=AcpError)
        self.control_store = AntigravityControlStore(owner_state)
        self.metadata = AntigravityMetadataStore(owner_state)
        # Earlier catalogs may point at sessions created in a project.
        suffix = "" if not owner else "-" + profile_id
        self.catalog_path = owner_state / f"antigravity-control-catalog{suffix}.json"
        self.catalog: OrderedDict[str | None, tuple[float, AntigravityHandle, str | None]] = OrderedDict()
        self.catalog_refresh_client: AcpClient | None = None
        self.cached_history = owner.cached_history if owner else HistoryPayloadCache[str, NativeHistory](
            2, machine._resource_budget.gemini_history_bytes, lambda entry: entry.transcript.total_bytes)
        self.history_cache_hits = 0
        self.history_projections = 0
        self.history_build_seq = 0
        # The running ACP process can continue listing records deleted by the CLI.
        self.deleted_sessions: set[str] = set()

        if not owner:
            self.accounts = {"default": self}
            self.profile_warning = None
            try:
                self.labels = read_profiles(owner_state)
            except (OSError, UpdateError, ValueError, RecursionError):
                log.warning("Invalid antigravity-profiles.json; additional Gemini accounts disabled")
                self.profile_warning = "Gemini 多账号配置读取失败，目前仅可使用默认账号。请检查 antigravity-profiles.json 的格式和权限。"
                self.labels = {}
            for key in self.labels:
                self.accounts[key] = AntigravityRuntime(machine, owner=self, profile_id=key, args=args)

    def account(self, sid=None, requested=None):
        key = session_account(sid) if sid else (requested or "default")
        if key not in self.owner.accounts or (requested and requested != key):
            raise AcpError("profile", "Gemini 账号不可用或与会话不匹配，请重新选择账号。")
        return self.owner.accounts[key]

    def wire_id(self, native):
        return wire_session_id(native, self.profile_id)

    def native_id(self, sid):
        if self.account(sid) is not self:
            raise AcpError("scope", "Gemini 会话与账号不匹配。")
        return sid.rsplit("@", 1)[-1]

    def profile_info(self, errors=None):
        if not self.owner.labels:
            return []
        return [AntigravityProfileInfo(id=key, label=label, error=(errors or {}).get(key))
                for key, label in ({"default": "default", **self.owner.labels}).items()]

    def launch(self):
        base = self.owner.launch_factory()
        if self is not self.owner and base is not None:
            return gateway_launch(base, self.profile_id)
        return base

    def _available_launch(self):
        if self.owner.opted_out():
            return None
        try:
            return self.launch()
        except AcpError:
            return None

    def available(self):
        return self._available_launch() is not None

    def availability(self, cmd):
        return AntigravityAvailability(
            enabled=self.available(), to=cmd.client_id, antigravity_profiles=self.profile_info(),
            profile_warning=self.owner.profile_warning,
            route_id=getattr(cmd, "route_id", None),
        )

    def admission_paused(self):
        return self.owner.draining or (self.owner.install_fence is not None and self.owner.install_fence.exists())

    def targets(self, cmd):
        engine = getattr(cmd, "engine", None)
        sid = self.sid(cmd)
        if engine == _ENGINE or (isinstance(sid, str) and sid.startswith("agy@")):
            return True
        return (engine is None and sid is None
                and cmd.type in {"interrupt", "get_context", "set_model", "set_effort", "set_perm"}
                and (ctx := self.machine._focused_ctx()) is not None and ctx.engine == _ENGINE)

    @staticmethod
    def sid(cmd):
        return getattr(cmd, "session_id", None) or getattr(cmd, "sid", None)

    async def dispatch(self, cmd):
        if not self.targets(cmd):
            return UNHANDLED_COMMAND
        try:
            if (getattr(cmd, "engine", None) not in (None, _ENGINE)
                    or getattr(cmd, "space", "code") != "code"):
                raise AcpError("scope", "此操作与 Gemini Code 会话不匹配。")
            # Reject new admissions while letting accepted turns, approvals
            # and wrapper-owned queues continue on the resident ACP process.
            if cmd.type in _NEW_WORK and self.opted_out():
                raise AcpError("unavailable", "此设备已关闭 Gemini 新会话和消息。")
            if cmd.type in _COMMON:
                return UNHANDLED_COMMAND
            sid = self.sid(cmd)
            if not sid and cmd.type in {"query", "interrupt", "get_context", "set_model", "set_effort", "set_perm"}:
                focused = self.machine._focused_ctx()
                if focused and focused.engine == _ENGINE:
                    sid = focused.key
            requested = getattr(cmd, "antigravity_profile_id", None)
            # Only the new-chat picker can select a gateway for a fresh session.
            # A stale view SID must not silently change its destination.
            if cmd.type == "new_session":
                requested = requested or "default"
            account = self.account(sid, requested)
            if cmd.type == "query":
                await account.context(cmd.sid)
                return UNHANDLED_COMMAND
            handler = getattr(account, "handle_" + cmd.type, None)
            if handler is None:
                raise AcpError("unsupported", "当前 Gemini ACP 不支持此操作。")
            return await handler(cmd)
        except AcpError as exc:
            return await self.error(cmd, exc)

    async def error(self, cmd, exc):
        sid = self.sid(cmd)
        target = {"sid": sid, "to": getattr(cmd, "client_id", None)}
        if cmd.type in {"get_models", "get_engine_capabilities"}:
            return await self.send(antigravity_catalog_error(
                cmd, str(exc), to=cmd.client_id, default_cwd=self.machine.cfg.cc_cwd))
        if cmd.type == "antigravity_auth":
            client = self.client
            return await self.send(AntigravityAuthResult(
                request_id=cmd.cmd_id, to=cmd.client_id, error=str(exc),
                methods=client.auth_methods if client else [],
            ))
        if cmd.type == "get_history":
            return await self.send(History(
                session_id=sid, revision=self.machine.instance_id, detail=cmd.detail,
                before=cmd.before, authoritative=False, error=str(exc), **target))
        if cmd.type == "get_turn_navigation":
            return await self.send(TurnNavigation(
                session_id=sid, request_id=cmd.request_id, revision=cmd.revision,
                status="unsupported" if exc.code == "service" else "error", **target))
        if cmd.type == "get_history_image":
            return await self.history_image(cmd, self.machine.instance_id, error=str(exc))
        if cmd.type == "get_turn_detail":
            return await self.send(TurnDetail(
                session_id=sid, turn_id=cmd.turn_id, before=cmd.before,
                revision=cmd.revision or self.machine.instance_id, authoritative=False,
                reset_required=exc.code == "detail_changed", error=str(exc), **target))
        if cmd.type == "get_agent_detail":
            return await self.send(AgentDetail(
                session_id=sid, run_id=cmd.run_id, request_id=cmd.request_id,
                revision=cmd.revision or self.machine.instance_id,
                detail_revision="unavailable", before=cmd.before,
                authoritative=False, error=str(exc), owner_id=cmd.owner_id, **target))
        if cmd.type == "list_sessions":
            await self.send(SessionList(engine=_ENGINE, sessions=[], request_id=cmd.cmd_id, **target))
        if cmd.type == "open_btw":
            return await self.machine._send_btw_error(cmd, "gemini_unsupported", str(exc),
                                                      engine="antigravity", stage="preflight", reason="unsupported")
        code = exc.code
        if code not in {ERR_BUSY, ERR_BAD_PROMPT, ERR_NOT_STEERABLE}:
            code = "gemini_" + code
        return await self.send(Error(
            code=code, message=str(exc), request_id=getattr(cmd, "request_id", None) or cmd.cmd_id,
            msg_id=getattr(cmd, "msg_id", None), **target))

    async def send(self, frame):
        await self.machine.transport.send(frame)
        return frame

    def trusted_workspace(self, cwd: str) -> str:
        try:
            workspace = str(Path(cwd).resolve())
        except (OSError, ValueError, RuntimeError):
            raise AcpError("directory", "Gemini 工作目录无效或不可读取。") from None
        allowed = parse_trusted_workspaces(self.machine.cfg.antigravity_trusted_workspaces)
        if allowed is None:
            raise AcpError("workspace_config",
                           f'请将 Wrapper 上的 {_WORKSPACE_ENV} 设为物理绝对路径的 JSON 数组，或用 ["*"] 授权所有目录。')
        # Compare with the configured physical path verbatim. A symlink named
        # in the trust list must not silently transfer trust to a new target.
        if allowed != ["*"] and workspace not in allowed:
            raise AcpError("workspace_untrusted",
                           f'此 Gemini 目录尚未受信任。请在 Wrapper 的 {_WORKSPACE_ENV} 中加入该目录的物理路径，或用 ["*"] 授权所有目录。')
        return workspace

    async def connection(self):
        async with self.connect_lock:
            if self.client is not None:
                if self.client.running:
                    return self.client
                await self.client.close()
                await self.close_tools(self.client)
            launch = self.launch()
            if launch is None:
                raise AcpError("unavailable", "此设备未启用 Gemini 或没有安装 agy。")
            client = AcpClient(launch, self.on_update,
                               self.on_request, args=self.args, on_disconnect=self.on_disconnect,
                               on_lifecycle=self.on_native_lifecycle)
            self.early_subagents.clear()
            await client.start()
            self.client = client
            return client

    async def close(self):
        if self is self.owner:
            await asyncio.gather(*(account.close() for account in self.accounts.values() if account is not self))
        self.quota.invalidate()
        if self.client:
            client = self.client
            await self.client.close()
            await self.close_tools(client)
            for ctx in list(self.machine.sessions.values()):
                if ctx.engine == _ENGINE and ctx.sdk.client is client:
                    await ctx.sdk.stop_subagent_refresh()
                    if ctx.sdk.turn:
                        ctx.sdk.turn.changed.set()
        self.catalog.clear()
        self.catalog_refresh_client = None
        self.cached_history.clear()

    async def close_tools(self, client):
        await asyncio.gather(*(ctx.sdk.tools.close() for ctx in list(self.machine.sessions.values())
                               if ctx.engine == _ENGINE and ctx.sdk.client is client and ctx.sdk.tools))

    async def on_disconnect(self, client):
        for ctx in list(self.machine.sessions.values()):
            if ctx.engine != _ENGINE:
                continue
            handle = ctx.sdk
            # wait_turn owns the terminal events of an in-flight prompt.
            if handle.client is not client or not handle.attached:
                continue
            if handle.turn is not None:
                handle.turn.changed.set()
            else:
                try:
                    await self.publish_disconnect(ctx, handle)
                except Exception as exc:
                    log.warning("Gemini disconnect event unavailable", sid=ctx.key,
                                error_type=type(exc).__name__)

    async def publish_disconnect(self, ctx, handle, *, interrupted=False):
        if (ctx.sdk is not handle or not self.machine._is_resident_context(ctx)
                or handle.disconnect_published):
            return
        handle.disconnect_published = True
        await handle.stop_subagent_refresh()
        if handle.tools:
            await handle.tools.close()
        await self.machine._set_session_control(
            ctx, control_mode="remote", write_state="read_only", terminal_attached=False,
            reason=_DISCONNECTED)
        await self.machine._emit(ctx, handle.controls())
        if handle.background_processes:
            background = handle.transcript.close_background(interrupted=interrupted)
            handle.subagents.clear()
            for frame in background:
                await self.emit(ctx, frame)
            await self.machine._emit(ctx, self.machine._background_process_sync(ctx))
        handle.subagent_steps.clear()

    async def rows(self, *, wanted=None):
        client = await self.connection()
        if "list" not in (client.capabilities.get("sessionCapabilities") or {}):
            raise AcpError("version", "本机 agy 缺少 ACP 会话列表支持，请更新 Antigravity CLI。")
        params = {}
        visited = set()
        rows = {}
        for _ in range(100):
            result = await client.call("session/list", params)
            for row in records(result.get("sessions")):
                sid = self.wire_id(row.get("sessionId"))
                if sid and sid not in self.deleted_sessions:
                    rows[sid] = row
                    if sid == wanted:
                        return rows
            cursor = result.get("nextCursor")
            if not isinstance(cursor, str) or not cursor or cursor in visited:
                break
            visited.add(cursor)
            params = {"cursor": cursor}
        return rows

    async def session_cwd(self, sid):
        account = self.account(sid)
        if account is not self:
            return await account.session_cwd(sid)
        ctx = self.machine.sessions.get(sid)
        if ctx and ctx.engine == _ENGINE:
            return ctx.cwd
        row = (await self.rows(wanted=sid)).get(sid)
        if row is None:
            raise AcpError("session", "找不到此 Gemini 会话，请刷新会话列表。")
        cwd = row.get("cwd")
        if not isinstance(cwd, str) or not os.path.isabs(cwd) or "\0" in cwd or len(cwd) > 4096:
            raise AcpError("directory", "Gemini 历史记录中的工作目录无效。")
        # Retain the recorded path even after a worktree is removed.
        return cwd

    @staticmethod
    async def _tool_params(client, tools, *, browse=False):
        if tools is None:
            return {"mcpServers": []}
        try:
            params = {"mcpServers": [] if browse else await tools.start()}
        except OSError as exc:
            raise AcpError("tools", "无法启动 Gemini 会话工具，请重试。") from exc
        metadata = client.capabilities.get("_meta")
        extension = metadata.get("antigravity") if isinstance(metadata, dict) else None
        prompt = extension.get("systemPrompt") if isinstance(extension, dict) else None
        if isinstance(prompt, dict) and prompt.get("append") is True:
            append = _CODE_PROMPT_APPEND
            if tools.computer_server_name:
                append += (
                    f"\nFor desktop GUI tasks, use MCP server {tools.computer_server_name}. "
                    "When available, start with computer_get_app_state and use the new state returned by each action."
                )
            params["_meta"] = {"antigravity": {"systemPrompt": {"append": append}}}
        return params

    async def open_native(self, cwd: str | None, sid=None, *, interactive=False):
        """Call under setup_lock so early native replay has one exact owner."""
        if cwd is not None:
            cwd = self.trusted_workspace(cwd)
        client = await self.connection()
        # Only the internal, prompt-free catalog passes no user directory.
        cwd = cwd or client.cwd
        if cwd is None:
            raise AcpError("startup", "无法创建 Gemini 私有控制目录。")
        handle = AntigravityHandle(client, self.native_id(sid) if sid else "")
        handle.transcript.native_id = handle.native_id
        self.opening = handle
        tools = None
        identified = False
        try:
            saved = {}
            if sid and interactive:
                async with self.controls_lock:
                    saved = await asyncio.to_thread(self.control_store.get, sid)
            if interactive:
                tools = AntigravityTools(self, cwd)
            params = {"cwd": cwd}
            method = "session/new"
            fork = False
            if sid:
                if not client.capabilities.get("loadSession"):
                    raise AcpError("version", "本机 agy 缺少 ACP 历史加载支持。")
                params["sessionId"] = handle.native_id
                # agy can persist a fork in its database without ever creating
                # a standalone transcript. Explicit opens need ACP replay even
                # on a peer with resume. Keep tools cold until the first input.
                fork = (await asyncio.to_thread(self.metadata.get, sid)).fork_parent is not None
                method = ("session/resume" if interactive and not fork and
                          "resume" in (client.capabilities.get("sessionCapabilities") or {})
                          else "session/load")
            # Browsing only needs native controls. agy eagerly spawns every
            # advertised MCP, so mount them once, on the first prompt's load.
            tool_params = await self._tool_params(client, tools, browse=fork or method == "session/resume")
            result = await client.call(method, {**params, **tool_params})
            native_id = result.get("sessionId", handle.native_id)
            if self.wire_id(native_id) is None or (handle.native_id and handle.native_id != native_id):
                raise AcpError("identity", "本机 agy 返回了不匹配的会话标识。")
            # The session ID is established by the RPC reply. A late update
            # from an earlier catalog probe cannot claim a new session.
            handle = self.opening = self.early_controls.get(native_id, handle)
            handle.native_id = handle.transcript.native_id = native_id
            handle.tools = tools
            handle.fork_replayed = fork
            if method == "session/resume" or (fork and interactive):
                handle.history_params = params
            identified = True
            await self.finish_history_replay(handle)
            handle.set_options(result)
            # agy sends its first command update just after the new/load
            # response. Keep accepting notifications for this unbound session.
            if sid is None:
                with suppress(TimeoutError):
                    await asyncio.wait_for(handle.commands_ready.wait(), 0.75)
            if saved:
                await self.restore_controls(handle, saved)
            return handle
        except BaseException:
            if identified:
                await handle.disconnect()
            elif tools:
                await tools.close()
            raise
        finally:
            self.opening = None
            self.early_controls.clear()

    @staticmethod
    async def finish_history_replay(handle):
        transcript = handle.transcript
        transcript.complete(replay=True)
        home = getattr(handle.client.launch, "environment", {}).get("HOME")
        if transcript.replay_turns and home and os.path.isabs(home):
            times = await asyncio.to_thread(read_native_turn_times, Path(home), handle.native_id)
            apply_native_turn_times(transcript, times)

    async def load_resumed_history(self, handle, *, browse=False):
        """Under setup_lock, stage ACP replay without mounting tools for a read-only check."""
        params = handle.history_params
        if params is None:
            return handle.transcript
        params = {**params, "cwd": self.trusted_workspace(params["cwd"])}
        tools = handle.tools
        if not tools or not tools.workspace_matches():
            raise AcpError("directory", "Gemini 工作目录已更换，请重新打开会话后继续。")
        staged = self.opening = AntigravityHandle(handle.client, handle.native_id)
        staged.transcript.native_id = handle.native_id
        try:
            params.update(await self._tool_params(handle.client, tools, browse=browse))
            result = await handle.client.call("session/load", params)
            if result.get("sessionId", handle.native_id) != handle.native_id:
                raise AcpError("identity", "本机 agy 返回了不匹配的会话标识。")
            await self.finish_history_replay(staged)
            if browse:
                return staged.transcript
            handle.transcript = staged.transcript
            handle.usage = staged.usage or handle.usage
            handle.history_params = None
            return handle.transcript
        except BaseException:
            # A failed or cancelled load may still start children, even if
            # none have connected yet. Revoke this mount. The next context()
            # will resume cleanly before admitting a prompt.
            if not browse:
                await tools.close()
            raise
        finally:
            self.opening = None

    async def context(self, sid, *, expected_cwd=None):
        if sid is None:
            focused = self.machine._focused_ctx()
            if focused is None or focused.engine != _ENGINE:
                raise AcpError("session", "请选择 Gemini 会话。")
            sid = focused.key
        account = self.account(sid)
        if account is not self:
            return await account.context(sid, expected_cwd=expected_cwd)

        def check_directory(cwd):
            if expected_cwd is not None and cwd != expected_cwd:
                raise AcpError("directory", "Gemini 派生会话的工作目录不匹配。")

        ctx = self.machine.sessions.get(sid)
        if self.reusable(ctx):
            check_directory(ctx.cwd)
            self.trusted_workspace(ctx.cwd)
            if ctx.state == "idle":
                await self.sync_directory_control(ctx)
            return ctx
        async with self.setup_lock:
            ctx = self.machine.sessions.get(sid)
            if self.reusable(ctx):
                check_directory(ctx.cwd)
                self.trusted_workspace(ctx.cwd)
                if ctx.state == "idle":
                    await self.sync_directory_control(ctx)
                return ctx
            if ctx and ctx.engine != _ENGINE:
                raise AcpError("scope", "会话与 Gemini 引擎不匹配。")
            cwd = await self.session_cwd(sid)
            check_directory(cwd)
            if not ctx:
                await self.ensure_capacity()
            else:
                await ctx.sdk.disconnect()
            handle = await self.open_native(cwd, sid, interactive=os.path.isdir(cwd))
            if ctx:
                ctx.sdk = handle
                if handle.tools:
                    handle.tools.bind(ctx)
            else:
                ctx = self.add_context(handle, cwd)
            await self.sync_directory_control(ctx)
            await self.persist_controls(ctx)
            await self.publish_controls(ctx)
            if handle.unrestored_controls:
                labels = "、".join(_CONTROL_LABELS[category] for category in handle.unrestored_controls)
                await self.machine._emit(ctx, Notice(
                    notice_id="gemini-controls-restore", severity="warning", category="config",
                    title="Gemini 会话设置需要确认", message=f"本机 agy 无法恢复原来的{labels}，请核对底部的会话设置。",
                ))
            return ctx

    @staticmethod
    def reusable(ctx):
        if ctx is None or ctx.engine != _ENGINE:
            return False
        tools = ctx.sdk.tools
        return ctx.state != "idle" or (ctx.sdk.connected and (
            not os.path.isdir(ctx.cwd) or (tools is not None and tools.workspace_matches())))

    async def sync_directory_control(self, ctx):
        present = os.path.isdir(ctx.cwd)
        await self.machine._set_session_control(
            ctx, control_mode="remote", write_state="writable" if present else "read_only",
            terminal_attached=False, reason=None if present else _MISSING_DIRECTORY,
        )

    async def ensure_capacity(self):
        if not await self.machine._ensure_session_capacity():
            raise AcpError("capacity", "会话驻留已满，请先结束一个运行中的会话。")

    def add_context(self, handle, cwd):
        sid = self.wire_id(handle.native_id)
        ctx = SessionContext(
            session_id=sid, key=sid, engine=_ENGINE, sdk=handle, cwd=cwd,
            buffer=RingBuffer(self.machine.cfg.ring_max_events, self.machine.cfg.ring_max_bytes),
        )
        self.machine._register_resident(sid, ctx)
        if handle.tools:
            handle.tools.bind(ctx)
        return ctx

    def can_fork(self):
        caps = self.client.capabilities if self.client and self.client.running else {}
        sessions = caps.get("sessionCapabilities")
        return (caps.get("loadSession") is True and isinstance(sessions, dict)
                and isinstance(sessions.get("fork"), dict) and "list" in sessions
                and not self.owner.opted_out() and not self.admission_paused())

    def can_fork_turn(self):
        # The unversioned fork capability also covers peers which ignore
        # messageId and silently copy the entire conversation.
        return self.can_fork() and self.client.version == "1.6.7"

    async def _account_sessions(self):
        entries = await self.rows()
        can_fork = self.can_fork()
        persisted = set(entries) if can_fork else set()
        for sid, ctx in self.machine.sessions.items():
            if (ctx.engine == _ENGINE and sid not in entries and ctx.sdk.connected
                    and self.wire_id(ctx.sdk.native_id) == sid):
                entries[sid] = {"sessionId": ctx.sdk.native_id, "cwd": ctx.cwd, "updatedAt": ctx.sdk.opened_at}
        metadata = await asyncio.to_thread(self.metadata.all)
        sessions = []
        for sid, row in entries.items():
            if sid in self.deleted_sessions:
                continue
            ctx = self.machine.sessions.get(sid)
            local = metadata.get(sid, AntigravityMetadata())
            forkable = sid in persisted and not local.hidden and bool(row.get("cwd"))
            session = SessionInfo(
                session_id=sid, native_session_id=row["sessionId"], engine=_ENGINE,
                antigravity_profile_id=self.profile_id if self.owner.labels else None,
                antigravity_can_fork=True if forkable else None,
                antigravity_can_fork_turn=True if forkable and self.can_fork_turn() else None,
                forked_from_id=local.fork_parent,
                cwd=text(row.get("cwd"), 4096) or None,
                summary=local.title or (ctx.sdk.title if ctx else None) or text(row.get("title"), 512) or None,
                last_modified=text(row.get("updatedAt"), 128) or None,
                state=ctx.state if ctx else "idle", pinned=local.pinned,
                tag="archived" if local.hidden else None,
            )
            if self.machine._session_presentation:
                presentation = self.machine._session_presentation.get(_ENGINE, sid)
                session.completion_id = presentation.completion_id
                session.completion_unread = presentation.completion_unread
                session.completion_revision = presentation.completion_revision
            sessions.append(session)
        return sessions

    async def list_sessions(self, *, errors=None):
        accounts = self.owner.accounts
        if len(accounts) == 1:
            sessions = await self._account_sessions()
        else:
            sessions = []

            async def collect(key, account):
                try:
                    sessions.extend(await account._account_sessions())
                except AcpError as exc:
                    log.warning("Gemini account catalog unavailable", profile=key, code=exc.code)
                    if errors is not None:
                        errors[key] = "此账号的会话列表暂不可用，请检查本机 Gemini 配置。"

            await asyncio.gather(*(collect(key, account) for key, account in accounts.items()))
        sessions.sort(key=lambda row: row.last_modified or "", reverse=True)
        return sessions

    async def handle_list_sessions(self, cmd):
        errors = {}
        sessions = await self.list_sessions(errors=errors)
        event = SessionList(
            engine=_ENGINE, sessions=sessions, request_id=cmd.cmd_id, to=cmd.client_id,
            owner_id=getattr(cmd, "owner_id", None), antigravity_profiles=self.profile_info(errors))
        remember_catalog(self.machine, event)
        return await self.send(event)

    async def handle_switch_session(self, cmd):
        ctx = await self.context(cmd.session_id)
        self.machine._focus_session(ctx)
        await self.publish_controls(ctx)
        await self.machine._emit(ctx, self.machine._background_process_sync(ctx))
        if self.waiting_state(ctx) is not None:
            await self.machine._emit_current_state(ctx)
        return await self.send(SessionFocus(session_id=ctx.key, cwd=ctx.cwd, to=cmd.client_id))

    async def handle_archive_session(self, cmd):
        sid = cmd.session_id
        ctx = self.machine.sessions.get(sid)
        if not sid.startswith("agy@") or (ctx is not None and ctx.engine != _ENGINE):
            raise AcpError("scope", "此操作需要 Gemini 会话。")
        if ctx is None:
            await self.session_cwd(sid)
            await asyncio.to_thread(self.metadata.set_hidden, sid, cmd.archived)
        else:
            async with ctx.query_lock:
                if cmd.archived and (ctx.state != "idle" or ctx.queued_queries
                                     or ctx.sdk.connected and ctx.sdk.background_processes):
                    raise AcpError(ERR_BUSY, "请在 Gemini 会话和排队都结束后隐藏会话。")
                await asyncio.to_thread(self.metadata.set_hidden, sid, cmd.archived)
        return await self.send(SessionListInvalidated(engine=_ENGINE))

    async def handle_delete_session(self, cmd):
        sid = cmd.session_id
        native_id = self.native_id(sid)
        if not sid.startswith("agy@") or not is_full_conversation_id(native_id):
            raise AcpError("identity", "删除 Gemini 会话需要完整的原生会话 ID。")

        ctx = self.machine.sessions.get(sid)
        async with AsyncExitStack() as locks:
            # Prompt admission can hold query_lock while acquiring setup_lock.
            if ctx is not None:
                await locks.enter_async_context(ctx.query_lock)
            await locks.enter_async_context(self.setup_lock)
            if self.machine.sessions.get(sid) is not ctx:
                raise AcpError(ERR_BUSY, "Gemini 会话状态刚更新，请重试删除。")
            if ctx is not None and (ctx.engine != _ENGINE or ctx.sdk.native_id != native_id):
                raise AcpError("scope", "会话与 Gemini 引擎不匹配。")
            client = await self.connection()
            client.require_conversation_clean()
            row = (await self.rows(wanted=sid)).get(sid)
            if ctx is not None:
                if (self.machine._session_delete_busy(ctx) or ctx.pending_asks
                        or (ctx.sdk.connected and ctx.sdk.background_processes)):
                    raise AcpError(ERR_BUSY, "Gemini 会话仍有运行中的任务或排队消息，请结束后再删除。")
                await ctx.sdk.disconnect(require_native_close=True)
            if row is not None or ctx is not None:
                await client.clean_conversation(native_id)
                self.deleted_sessions.add(sid)
            elif sid not in self.deleted_sessions and await client.conversation_is_saved(native_id):
                raise AcpError("session", "请刷新列表并重新选择要删除的 Gemini 会话。")

            self.cached_history.pop(sid, None)
            if ctx is not None:
                self.machine.sessions.pop(sid, None)
                self.machine._purge_preview_image_snapshots(ctx.preview_snapshot_token)
            self.machine._watch.pop(sid, None)
            if self.machine.focused_sid == sid:
                self.machine.focused_sid = None

        try:
            await asyncio.to_thread(self.metadata.delete, sid)
            async with self.controls_lock:
                await asyncio.to_thread(self.control_store.delete, sid)
        except AcpError as exc:
            log.warning("Gemini sidebar cleanup failed after confirmed deletion", code=exc.code)
        await self.machine._drop_preview_session(_ENGINE, sid)
        await self.send(SessionListInvalidated(engine=_ENGINE))
        return await self.handle_list_sessions(cmd)

    async def handle_rename_session(self, cmd):
        await self.session_cwd(cmd.session_id)
        await asyncio.to_thread(self.metadata.set_title, cmd.session_id, cmd.title)
        return await self.send(SessionListInvalidated(engine=_ENGINE))

    async def mutation_intent(self, cmd, kind, fields):
        if kind in {"prompt", "steer"}:
            request_id = cmd.msg_id
        else:
            request_id = getattr(cmd, "request_id", None) or cmd.cmd_id or uuid4().hex
        owner = getattr(cmd, "owner_id", None) or cmd.client_id

        def claim():
            identity = digest([kind, owner, request_id])
            fresh, row = self.mutations.begin(identity, digest(fields))
            return identity, fresh, row

        return await asyncio.to_thread(claim)

    @staticmethod
    def uncertain():
        return AcpError("outcome_unknown", "上次 Gemini 请求结果待核实，请查看原生会话后再发送。", unknown=True)

    async def handle_antigravity_auth(self, cmd):
        if self is not self.owner:
            raise AcpError("profile", "请在设备上配置 Gemini 网关账号。")
        client = await self.connection()
        fields = {"request_id": cmd.cmd_id, "to": cmd.client_id, "methods": client.auth_methods}
        if cmd.method is None:
            return await self.send(AntigravityAuthResult(**fields))
        if cmd.method not in client.auth_methods:
            raise AcpError("unsupported", "当前 agy 未提供这种 Gemini 登录方式。")
        if self.auth_lock.locked() or any(
                ctx.engine == _ENGINE and (ctx.state != "idle" or ctx.query_lock.locked() or ctx.queued_queries
                                           or ctx.sdk.connected and ctx.sdk.background_processes)
                for ctx in self.machine.sessions.values()):
            raise AcpError(ERR_BUSY, "请等本机 Gemini 会话和队列空闲后再登录。")
        async with self.auth_lock:
            with self.quota.account_change():
                identity, fresh, row = await self.mutation_intent(cmd, "auth", [cmd.method])
                if fresh:
                    await client.call("authenticate", {"methodId": cmd.method}, timeout=300)
                    self.catalog.clear()
                    self.catalog_refresh_client = client
                    await asyncio.to_thread(self.mutations.finish, identity, {"status": "signed_in"})
                elif not (row.get("result") and json.loads(row["result"]).get("status") == "signed_in"):
                    raise self.uncertain()
            if fresh:
                await self.refresh_catalog_connection()
                await self.send(SessionListInvalidated(engine=_ENGINE))
            return await self.send(AntigravityAuthResult(signed_in=True, **fields))

    async def refresh_catalog_connection(self) -> tuple[asyncio.Future[dict], ...]:
        """Retire an idle authenticated agy, or return the reads still holding it."""
        client = self.catalog_refresh_client
        if client is None:
            return ()
        async with self.setup_lock, self.connect_lock, client.write_lock:
            if client is self.client and client.running:
                if client.interactions or any(
                    ctx.engine == _ENGINE and ctx.sdk.client is client
                    and not self.machine._session_idle(key, ctx)
                    for key, ctx in self.machine.sessions.items()
                ):
                    return ()
                pending = tuple(reply for reply in client.pending.values() if not reply.done())
                if pending:
                    return pending
                await client.close()
                await self.close_tools(client)
                self.client = None
                self.catalog.clear()
            self.catalog_refresh_client = None
        return ()

    async def handle_get_antigravity_quota(self, cmd):
        report = await self.quota.refresh(self._available_launch())
        return await self.send(report.model_copy(update={
            "request_id": cmd.cmd_id, "to": cmd.client_id,
        }))

    async def handle_fork_session(self, cmd):
        parent = cmd.session_id
        native = self.native_id(parent)
        ctx = self.machine.sessions.get(parent)
        async with AsyncExitStack() as locks:
            if ctx is not None:
                await locks.enter_async_context(ctx.query_lock)
            await locks.enter_async_context(self.setup_lock)
            if (ctx is not self.machine.sessions.get(parent) or (ctx is not None and (
                    ctx.engine != _ENGINE or ctx.sdk.native_id != native or ctx.sdk.handoff
                    or self.machine._session_delete_busy(ctx) or ctx.pending_asks or ctx.queued_queries
                    or ctx.sdk.background_processes or ctx.sdk.subagent_steps))):
                raise AcpError(ERR_BUSY, "请等待 Gemini 会话和排队任务结束后再派生。")
            client = await self.connection()
            point = cmd.last_turn_id
            if not (self.can_fork_turn() if point else self.can_fork()):
                raise AcpError("unsupported", "当前 Gemini ACP 不支持此派生操作。")
            entries = await self.rows()
            local = await asyncio.to_thread(self.metadata.get, parent)
            if parent not in entries or local.hidden:
                raise AcpError("session", "请从可见的 Gemini 会话派生。")
            directory = entries[parent].get("cwd")
            if not isinstance(directory, str) or not os.path.isabs(directory) or len(directory) > 4096:
                raise AcpError("directory", "Gemini 工作目录无效。")
            cwd = self.trusted_workspace(_cwd(directory))
            if ctx and (ctx.cwd != cwd or (ctx.sdk.tools and not ctx.sdk.tools.workspace_matches())):
                raise AcpError("directory", "Gemini 工作目录已变化，请重新打开。")

            identity, fresh, previous = await self.mutation_intent(cmd, "fork", [parent, point] if point else [parent])
            if fresh:
                params = {"sessionId": native, "cwd": cwd, "mcpServers": []}
                try:
                    if point:
                        if not ctx or ctx.sdk.client is not client or not ctx.sdk.accepts_updates:
                            raise AcpError("fork_point", "请重新打开 Gemini 会话后再派生。")
                        handle = ctx.sdk
                        transcript = handle.transcript
                        if handle.history_params is not None and not handle.fork_replayed:
                            transcript = await self.load_resumed_history(handle, browse=True)
                        message = transcript.fork_message(parent, point)
                        if not message:
                            raise AcpError("fork_point", "无法确认 Gemini 回复位置，请刷新后重试。")
                        params["_meta"] = {"jetbrains": {"air": {"fork": {"version": 1, "messageId": message}}}}
                    await self.ensure_capacity()
                    if client is not self.client or not (self.can_fork_turn() if point else self.can_fork()):
                        raise AcpError("unavailable", _DISCONNECTED)
                except BaseException:
                    await asyncio.to_thread(self.mutations.discard_unsent, identity)
                    raise
                # There is no native idempotency key. Once submitted, only
                # recover a confirmed child; never run session/fork twice.
                try:
                    result = await client.call("session/fork", params)
                except AcpError as exc:
                    if exc.unknown:
                        raise self.uncertain() from exc
                    raise
                child = self.wire_id(result.get("sessionId"))
                if (not child or child in entries or child in self.machine.sessions
                        or child in self.deleted_sessions):
                    raise self.uncertain()
                await asyncio.to_thread(self.mutations.created, identity, child)
            else:
                child = previous["sid"]
                if not child:
                    raise self.uncertain()
                if child not in entries or (await asyncio.to_thread(self.metadata.get, child)).hidden:
                    raise AcpError("session", "找不到已派生的 Gemini 会话。")
            await asyncio.to_thread(self.metadata.remember_fork, child, parent)
            if fresh or previous["result"] is None:
                await asyncio.to_thread(self.mutations.finish, identity, {"status": "created"})
        await self.send(SessionListInvalidated(engine=_ENGINE))
        try:
            child_ctx = await self.context(child, expected_cwd=cwd)
        except AcpError as exc:
            raise AcpError("fork_open", "Gemini 会话已派生，请刷新侧栏后检查新会话，无需再次派生。") from exc
        return await self.send(SessionForked(
            parent_session_id=parent, session_id=child, cwd=child_ctx.cwd,
            target="same_cwd", last_turn_id=point, request_id=cmd.request_id, to=cmd.client_id))

    async def handle_new_session(self, cmd):
        if cmd.prompt is not None or cmd.images or cmd.files:
            self.validate_input(cmd)
        cwd = self.trusted_workspace(_cwd(cmd.cwd or self.machine.cfg.cc_cwd))
        fields = cmd.model_dump(exclude={"v", "ts", "cmd_id", "client_id", "owner_id", "to", "route_id"})
        if self is self.owner:
            # Keep the digest of legacy requests stable across the protocol upgrade.
            fields.pop("antigravity_profile_id", None)
        identity, fresh, previous = await self.mutation_intent(cmd, "create", fields)
        if not fresh:
            sid = previous["sid"]
            if not sid or previous["result"] is None:
                raise self.uncertain()
            ctx = await self.context(sid)
            self.machine._focus_session(ctx)
            return await self.send(SessionFocus(
                session_id=sid, cwd=ctx.cwd, request_id=cmd.request_id, to=cmd.client_id))
        async with self.setup_lock:
            await self.ensure_capacity()
            try:
                handle = await self.open_native(cwd, interactive=True)
            except AcpError as exc:
                if exc.code in {"workspace_untrusted", "workspace_config", "directory", "profile"}:
                    await asyncio.to_thread(self.mutations.discard_unsent, identity)
                raise
            sid = self.wire_id(handle.native_id)
            try:
                await asyncio.to_thread(self.mutations.created, identity, sid)
                configured = handle.client.launch.default_model
                offered = self.choices(handle, "model")
                if cmd.model or configured in offered:
                    await self.set_option(handle, "model", cmd.model or configured)
                if cmd.antigravity_effort:
                    await self.set_option(handle, "thought_level", cmd.antigravity_effort)
                if cmd.antigravity_mode:
                    await self.set_option(handle, "mode", cmd.antigravity_mode)
                ctx = self.add_context(handle, cwd)
                await self.persist_controls(ctx)
            except BaseException:
                self.machine.sessions.pop(sid, None)
                await handle.disconnect()
                raise
        self.machine._focus_session(ctx)
        focus = await self.send(SessionFocus(session_id=sid, cwd=cwd, request_id=cmd.request_id, to=cmd.client_id))
        await self.publish_controls(ctx)
        await self.send(SessionListInvalidated(engine=_ENGINE))
        if cmd.msg_id:
            initial = Query(sid=sid, prompt=cmd.prompt or "", msg_id=cmd.msg_id,
                            images=cmd.images, files=cmd.files, client_id=cmd.client_id,
                            owner_id=cmd.owner_id, cmd_id=cmd.cmd_id)
            async with ctx.query_lock:
                result = await self.query(ctx, initial)
        else:
            result = None
        await asyncio.to_thread(self.mutations.finish, identity, {"status": "created"})
        return focus, result

    @staticmethod
    def choices(handle, category):
        pair = handle.options.get(category)
        return {item.value: item for item in pair[1].choices} if pair else {}

    async def set_option(self, handle, category, value):
        if value not in self.choices(handle, category):
            raise AcpError("option", "当前 Gemini 会话未提供所选选项。")
        if value == handle.current(category):
            return
        config_id, _ = handle.options[category]
        updated = await handle.client.call("session/set_config_option", {
            "sessionId": handle.native_id, "configId": config_id, "value": value,
        })
        handle.set_options(updated)
        if handle.current(category) != value:
            raise AcpError("option", "本机 agy 未确认此选项，请刷新会话后重试。")

    async def restore_controls(self, handle, saved):
        handle.saved_controls = saved
        for category in CONTROL_CATEGORIES:
            value = saved.get(category)
            if value is None or value == handle.current(category):
                continue
            if category == "thought_level" and saved.get("model", handle.model) != handle.model:
                continue
            try:
                await self.set_option(handle, category, value)
            except AcpError as exc:
                if not handle.connected or exc.unknown:
                    raise
                log.warning("Gemini selection unavailable", category=category, error_code=exc.code)
        handle.unrestored_controls = {category: value for category, value in saved.items()
                                      if handle.current(category) != value}

    async def persist_controls(self, ctx):
        handle = ctx.sdk
        if not handle.tools:
            return
        async with self.controls_lock:
            if ctx.sdk is not handle or not handle.connected or not self.machine._is_resident_context(ctx):
                return
            for category, value in tuple(handle.unrestored_controls.items()):
                if value == handle.current(category):
                    handle.unrestored_controls.pop(category)
            snapshot = {category: value for category in CONTROL_CATEGORIES
                        if (value := handle.current(category))}
            snapshot.update(handle.unrestored_controls)
            if snapshot == handle.saved_controls:
                return
            try:
                await asyncio.to_thread(self.control_store.save, ctx.key, snapshot)
            except (OSError, ValueError):
                await self.machine._emit(ctx, Notice(
                    notice_id="gemini-controls-save", severity="warning", category="config",
                    title="Gemini 设置尚未保存", message="当前选择已生效，本机状态文件写入失败。",
                ))
            else:
                handle.saved_controls = snapshot

    async def apply_option(self, ctx, category, value):
        handle = ctx.sdk
        await self.set_option(handle, category, value)
        handle.unrestored_controls.pop(category, None)
        if category == "model":
            handle.unrestored_controls.pop("thought_level", None)
        await self.persist_controls(ctx)
        await self.publish_controls(ctx)

    async def handle_set_antigravity_option(self, cmd):
        await self.change_option(cmd.sid, cmd.category, cmd.value)

    async def handle_set_model(self, cmd):
        await self.change_option(cmd.sid, "model", cmd.model)

    async def handle_set_effort(self, cmd):
        await self.change_option(cmd.sid, "thought_level", cmd.effort)

    async def handle_set_perm(self, cmd):
        await self.change_option(cmd.sid, "mode", "accept-edits" if cmd.mode == "acceptEdits" else cmd.mode)

    async def change_option(self, sid, category, value):
        ctx = await self.context(sid)
        async with ctx.query_lock:
            if ctx.state != "idle":
                raise AcpError(ERR_BUSY, "Gemini 正在处理消息，结束当前回合后可以切换设置。")
            if ctx.write_state != "writable":
                raise AcpError("directory", _MISSING_DIRECTORY)
            await self.apply_option(ctx, category, value)

    async def open_catalog_probe(self):
        # A prompt-free session remains on disk after session/close. Persist
        # its identity so every catalogue scope reuses it across restarts.
        try:
            saved = await asyncio.to_thread(read_json, self.catalog_path, os.getuid(), limit=4096)
        except FileNotFoundError:
            saved = {}
        except (OSError, ValueError, UpdateError):
            raise AcpError("catalog_state", "无法读取本机 Gemini 模型目录状态。") from None
        native_id = saved.get("session_id")
        sid = self.wire_id(native_id)
        if sid:
            try:
                handle = await self.open_native(None, sid)
            except AcpError as exc:
                if exc.code != "session_missing":
                    raise
            else:
                if not handle.transcript.groups:
                    return handle, text(saved.get("default_model"), 256) or handle.model
                await handle.disconnect()
        elif saved:
            raise AcpError("catalog_state", "本机 Gemini 模型目录会话标识无效。")

        handle = await self.open_native(None)
        try:
            await asyncio.to_thread(write_json, self.catalog_path, {
                "session_id": handle.native_id, "default_model": handle.model,
            }, mode=0o600)
        except OSError:
            await handle.disconnect()
            raise AcpError("catalog_state", "无法保存本机 Gemini 模型目录状态。") from None
        return handle, handle.model

    async def handle_get_models(self, cmd):
        while self.catalog_refresh_client is not None:
            async with self.auth_lock:
                pending = await self.refresh_catalog_connection()
            if not pending:
                break
            # Keep the original picker request open while native reads settle.
            # Other commands can finish and the original RPCs retain their own timeouts.
            await asyncio.wait(pending)
        cwd = cmd.cwd
        native_default = None
        saved = {}
        ctx = self.machine.sessions.get(cmd.sid) if cmd.sid else None
        if ctx is not None and ctx.engine != _ENGINE:
            raise AcpError("scope", "会话与 Gemini 引擎不匹配。")
        if ctx is not None and ctx.sdk.attached and not ctx.sdk.disconnect_published:
            self.trusted_workspace(ctx.cwd)
            # A successful login replaces the catalog connection. Restore
            # controls on that replacement only for still-attached sessions.
            handle = ctx.sdk if ctx.sdk.connected else (await self.context(cmd.sid)).sdk
        else:
            scope = cmd.antigravity_model
            if cmd.sid:
                # A model picker must not admit a cold session or evict a
                # different resident. Use the prompt-free catalog instead.
                self.trusted_workspace(await self.session_cwd(cmd.sid))
                async with self.controls_lock:
                    saved = await asyncio.to_thread(self.control_store.get, cmd.sid)
                scope = cmd.antigravity_model or saved.get("model")
            async with self.setup_lock:
                cached = self.catalog.get(scope)
                if cached and time.monotonic() - cached[0] < 60 and cached[1].client.running:
                    _, handle, native_default = cached
                else:
                    handle, native_default = await self.open_catalog_probe()
                    try:
                        choices = self.choices(handle, "model")
                        configured = handle.client.launch.default_model
                        if native_default not in choices:
                            native_default = handle.model
                        if configured in choices:
                            native_default = configured
                        selected = scope if scope in choices else native_default
                        if selected:
                            await self.set_option(handle, "model", selected)
                    finally:
                        await handle.disconnect()
                    self.catalog[scope] = (time.monotonic(), handle, native_default)
                    self.catalog.move_to_end(scope)
                    if len(self.catalog) > 8:
                        self.catalog.popitem(last=False)
        thinking = self.choices(handle, "thought_level")
        # A catalog probe is shared across sessions. Project saved controls
        # into a copy, and only reuse an effort for its own model.
        if saved.get("model") != handle.model:
            saved.pop("model", None)
            saved.pop("thought_level", None)
        options = handle.controls().options
        for index, option in enumerate(options):
            value = saved.get(option.category)
            if value and value in self.choices(handle, option.category):
                options[index] = option.model_copy(update={"current": value})
        effort = saved.get("thought_level") if saved.get("thought_level") in thinking else handle.effort
        models = [dict(id=choice.value, display_name=choice.name, description=choice.description,
                       efforts=list(thinking) if choice.value == handle.model else [],
                       effort_names={key: item.name for key, item in thinking.items()}
                       if choice.value == handle.model else {},
                       effort_descriptions={key: item.description for key, item in thinking.items()}
                       if choice.value == handle.model else {},
                       default_effort=effort if choice.value == handle.model else None)
                  for choice in self.choices(handle, "model").values()]
        return await self.send(Models(
            engine=_ENGINE, sid=cmd.sid, cwd=cwd, to=cmd.client_id, models=models,
            default_model=handle.model if cmd.sid else native_default, default_effort=effort,
            antigravity_profile_id=cmd.antigravity_profile_id,
            antigravity_model=cmd.antigravity_model, antigravity_options=options,
            antigravity_commands=handle.commands,
        ))

    async def handle_get_engine_capabilities(self, cmd):
        cwd = _cwd(cmd.cwd or self.machine.cfg.cc_cwd)
        gemini_dir = (Path.home() if self is self.owner else gateway_home(self.profile_id)) / ".gemini"
        items = await asyncio.to_thread(antigravity_capabilities, cwd, gemini_dir,
                                        skills_only=cmd.skills_only)
        return await self.send(EngineCapabilities(
            engine=_ENGINE, space="code", request_id=cmd.cmd_id, cwd=cmd.cwd or self.machine.cfg.cc_cwd,
            items=items, to=cmd.client_id, skills_only=cmd.skills_only,
            antigravity_profile_id=cmd.antigravity_profile_id,
            notes=["配置由 Antigravity CLI 管理。原生命令随会话加载。"],
        ))

    async def handle_pin_session(self, cmd):
        await self.session_cwd(cmd.session_id)
        await asyncio.to_thread(self.metadata.set_pinned, cmd.session_id, cmd.pinned)
        await self.send(SessionListInvalidated(engine=_ENGINE))

    async def publish_controls(self, ctx):
        handle = ctx.sdk
        await self.machine._emit(ctx, handle.controls())
        if handle.model:
            await self.machine._emit(ctx, Model(model=handle.model))
        await self.machine._emit(ctx, Effort(effort=handle.effort or ""))
        await self.machine._emit(ctx, Perm(mode=handle.permission_mode))
        if handle.usage:
            await self.send(handle.usage.model_copy(update={"sid": ctx.key, "model": handle.model}))

    async def replay_controls(self, ctx, cmd):
        handle = ctx.sdk
        fields = {"sid": ctx.key, "to": cmd.client_id, "route_id": getattr(cmd, "route_id", None)}
        await self.send(handle.controls().model_copy(update=fields))
        if handle.model:
            await self.send(Model(model=handle.model, **fields))
        await self.send(Effort(effort=handle.effort or "", **fields))
        if handle.usage:
            await self.send(handle.usage.model_copy(update={**fields, "model": handle.model}))

    async def handle_get_context(self, cmd):
        ctx = await self.context(cmd.sid)
        report = ctx.sdk.usage or ContextReport(
            total_tokens=0, max_tokens=0, percentage=0, available=False)
        return await self.send(report.model_copy(update={
            "sid": ctx.key, "model": ctx.sdk.model,
            "request_id": cmd.cmd_id, "to": cmd.client_id,
        }))

    async def on_update(self, params):
        native_id, update = params.get("sessionId"), params.get("update")
        sid = self.wire_id(native_id)
        if sid is None or not isinstance(update, dict):
            return
        try:
            update = self.with_message_receipt(sid, update)
            if self.opening and not self.opening.native_id and sid not in self.machine.sessions:
                staged = self.early_controls.get(native_id)
                if staged is None:
                    staged = self.early_controls[native_id] = AntigravityHandle(self.opening.client, native_id)
                    if len(self.early_controls) > 8:
                        self.early_controls.popitem(last=False)
                staged.update(update)
                return
            if self.opening and self.opening.native_id == native_id:
                # Reopening a disconnected resident; the old projection still
                # owns the browser until the new native replay completes.
                self.opening.update(update)
                self.opening.transcript.load_update(update)
                return
            ctx = self.machine.sessions.get(sid)
            if not ctx or ctx.engine != _ENGINE:
                return
            handle = ctx.sdk
            await handle.wait_for_input()
            async with handle.stream_lock:
                if (ctx.sdk is not handle or not handle.accepts_updates
                        or not self.machine._is_resident_context(ctx)):
                    return
                await self.apply_update(ctx, handle, update)
        except Exception as exc:
            log.warning("Gemini ACP update unavailable", sid=sid, error_type=type(exc).__name__)

    async def apply_update(self, ctx, handle, update):
        if update.get("sessionUpdate") in {
            "user_message_chunk", "agent_message_chunk", "agent_thought_chunk", "tool_call", "tool_call_update", "plan",
        }:
            ctx.idle_clock.reset()
        if (handle.turn is None and ctx.state == "idle" and handle.connected
                and handle.transcript.followup_input(update)):
            await self.start_followup(ctx, handle)
        kind = update.get("sessionUpdate")
        turn = handle.turn
        was_waiting = self.waiting_state(ctx) is not None
        messages = self.machine._session_messages
        # ACP associates streaming updates with a session, not a specific
        # prompt RPC. Once steered, use the original RPC's terminal reply.
        if (messages is not None and turn is not None and turn.delivery_msg_id
                and len(turn.responses) == 1 and not turn.stopping
                and kind in {"agent_message_chunk", "agent_thought_chunk", "tool_call", "plan"}):
            messages.accepted(turn.delivery_msg_id)
        previous_usage = handle.usage
        handle.update(update)
        active_tasks = len(handle.transcript.background)
        native_tool = text(update.get("toolCallId"), 512)
        detached_command = native_tool in handle.transcript.background and native_tool in handle.transcript.detachable
        frames = handle.transcript.translate(update)
        detached_completed = detached_command and any(frame.type == "tool_result" for frame in frames)
        if turn is None and ctx.state == "idle" and detached_completed:
            # Claim the possible wakeup before forwarding the tool result or
            # letting a new prompt enter the session-scoped native stream.
            await self.start_followup(ctx, handle)
        if turn and turn.autonomous:
            if detached_completed or kind == "tool_call":
                turn.native_stop = None
            if frames or kind == "usage_update":
                turn.touch()
        for frame in frames:
            await self.emit(ctx, frame)
        if len(handle.transcript.background) != active_tasks:
            await self.machine._emit(ctx, self.machine._background_process_sync(ctx))
        if kind == "usage_update" and handle.usage:
            await self.send(handle.usage.model_copy(update={"sid": ctx.key, "model": handle.model}))
            if (turn and previous_usage and previous_usage.max_tokens == handle.usage.max_tokens
                    and previous_usage.total_tokens > handle.usage.total_tokens):
                await self.confirm_checkpoint(ctx, handle, turn)
        if kind in {"config_option_update", "current_mode_update"}:
            await self.persist_controls(ctx)
        if kind in {"config_option_update", "available_commands_update", "current_mode_update"}:
            await self.publish_controls(ctx)
        if kind == "session_info_update":
            await self.send(SessionListInvalidated(engine=_ENGINE))
        await self.publish_waiting_change(ctx, was_waiting)

    async def confirm_checkpoint(self, ctx, handle, turn):
        # ACP reports usage changes but no compaction event. A decrease only
        # triggers a bounded look-up, never a synthetic completion or a wait
        # behind a busy history reader.
        owner = handle.transcript.turn_id
        home = _native_home(handle.client.launch)
        if not owner or not home:
            return
        try:
            checkpoint = await self.machine._history_scheduler.run(
                _ENGINE, ctx.key, lambda: asyncio.to_thread(
                    read_recent_checkpoint, home, handle.native_id, turn.started_at),
                background=True, wait=False)
        except HistoryReadBusy:
            return
        if (checkpoint is None or checkpoint.step <= turn.checkpoint_step or handle.turn is not turn
                or handle.transcript.turn_id != owner or ctx.sdk is not handle):
            return
        turn.checkpoint_step = checkpoint.step
        for frame in handle.transcript.close_message():
            await self.emit(ctx, frame)
        await self.emit(ctx, checkpoint.frame(handle.native_id, owner))

    async def start_followup(self, ctx, handle):
        turn_id = event_id("agy-followup", handle.native_id, uuid4().hex)
        turn = handle.turn = PromptTurn(autonomous=True)
        ctx.interrupt_event.clear()
        ctx.active_msg_id = turn_id
        ctx.turn_task = asyncio.create_task(self.wait_followup(ctx, handle, turn), name=f"agy-followup-{ctx.key}")
        await self.emit(ctx, handle.transcript.start_followup(turn_id))
        await self.machine._set_state(ctx, "running", msg_id=turn_id)
        await self.send(SessionActivity(engine=_ENGINE, session_id=ctx.key, state="running"))

    @staticmethod
    def _background_wait_turn(ctx):
        if ctx.engine != _ENGINE:
            return None
        handle = ctx.sdk
        turn = handle.turn
        if (
            ctx.state == "running" and ctx.write_state == "writable" and handle.connected
            and turn and turn.waiting_for_subagents and not turn.stopping and not turn.responses_done
            and handle.handoff is None
            and not (turn.interactions or ctx.pending_asks or handle.transcript.foreground_tools_pending())
        ):
            return turn
        return None

    def can_send_while_waiting(self, ctx):
        return self._background_wait_turn(ctx) is not None and ctx.sdk.has_running_subagents

    def waiting_state(self, ctx):
        turn = self._background_wait_turn(ctx)
        # The child may retire before agy delivers the parent's next
        # invocation. That gap does not represent foreground activity.
        if turn and (turn.offered_background_wait or ctx.sdk.has_running_subagents):
            return StateEvent(state="running", phase="waiting", detail="等待子代理", msg_id=ctx.active_msg_id)
        return None

    async def publish_waiting_change(self, ctx, was_waiting):
        waiting = self.waiting_state(ctx)
        if waiting:
            ctx.sdk.turn.offered_background_wait = True
        if bool(waiting) != was_waiting:
            ctx.queued_query_wakeup.set()
            await self.machine._emit(ctx, waiting or StateEvent(state=ctx.state, msg_id=ctx.active_msg_id))

    async def resolve_subagents(self, ctx, handle, *, recipient=None):
        if not handle.subagent_steps and not recipient:
            return
        if recipient and (item := handle.subagents.get(recipient)) and item.status == "running":
            return
        home = _native_home(handle.client.launch)
        if home is None:
            return
        matches = await asyncio.to_thread(
            read_native_subagent_dispatches, home, handle.native_id, set(handle.subagent_steps),
            recipient=recipient)
        changed = False
        for step, dispatch in matches.items():
            native = dispatch.child
            title, turn_id, observed = handle.subagent_steps.pop(
                step, ("Gemini 子代理", handle.transcript.turn_id, time.time()))
            previous = handle.subagents.get(native)
            if previous and (not recipient or previous.status == "running"):
                continue
            if previous is None and len(handle.subagents) >= MAX_BACKGROUND_PROCESS_ITEMS:
                retired = next((key for key, item in handle.subagents.items() if item.status != "running"), None)
                if retired is None:
                    continue
                handle.subagents.pop(retired)
            status, updated_at = self.early_subagents.pop(native, ("running", observed))
            started_at = observed if recipient else dispatch.created_at or observed
            item = BackgroundProcessItem(
                item_id=event_id("agy-subagent", handle.native_id, native),
                kind="agent", status=status, turn_id=turn_id,
                title=previous.title if previous else title, started_at=started_at, updated_at=updated_at,
            )
            handle.subagents[native] = item
            await self.emit_subagent(ctx, item)
            changed = True
        if changed:
            await self.machine._emit(ctx, self.machine._background_process_sync(ctx))

    async def emit_subagent(self, ctx, item):
        if item.turn_id:
            await self.emit(ctx, ProcessEvent(
                item_id=item.item_id, kind="agent", background=True,
                phase="start" if item.status == "running" else "end",
                status=item.status, turn_id=item.turn_id, title=item.title,
                ts=item.updated_at or time.time(),
            ))

    def schedule_subagent_refresh(self, ctx, handle):
        if (handle.subagent_refresh is None or handle.subagent_refresh.done()) and _native_home(handle.client.launch):
            handle.subagent_refresh = asyncio.create_task(
                self.refresh_subagents(ctx, handle), name=f"agy-subagents-{ctx.key}")

    async def refresh_subagents(self, ctx, handle):
        home = _native_home(handle.client.launch)
        while handle.connected and (handle.has_running_subagents or handle.subagent_steps):
            await asyncio.sleep(_SUBAGENT_REFRESH_INTERVAL)
            async with handle.stream_lock:
                if (ctx.sdk is not handle or not handle.connected
                        or not self.machine._is_resident_context(ctx)):
                    return
                await self.reconcile_subagents(ctx, handle, home)

    async def reconcile_subagents(self, ctx, handle, home):
        was_waiting = self.waiting_state(ctx) is not None
        await self.resolve_subagents(ctx, handle)
        cutoff = time.time() - _SUBAGENT_DISPATCH_TIMEOUT
        for step, (_, _, observed) in tuple(handle.subagent_steps.items()):
            if observed < cutoff:
                handle.subagent_steps.pop(step)
        active = {child: item for child, item in handle.subagents.items() if item.status == "running"}
        if not active:
            return
        states = await asyncio.to_thread(read_native_subagent_statuses, home, handle.native_id, set(active))
        changed = False
        for child, state in states.items():
            item = active[child]
            if state.status == "running" or state.updated_at < (item.started_at or 0):
                continue
            ended = item.model_copy(update={"status": state.status, "updated_at": state.updated_at})
            handle.subagents[child] = ended
            await self.emit_subagent(ctx, ended)
            changed = True
        if changed:
            await self.machine._emit(ctx, self.machine._background_process_sync(ctx))
            ctx.queued_query_wakeup.set()
        await self.publish_waiting_change(ctx, was_waiting)

    async def on_native_lifecycle(self, client, native, kind, reason, *, step=None, title=None, recipient=None):
        if client is not self.client or not client.running:
            return
        ctx = self.machine.sessions.get(self.wire_id(native))
        is_subagent = ctx is None
        if is_subagent:
            if kind not in {"invoke", "stop"} or wire_session_id(native) is None:
                return
            ctx = next((item for item in self.machine.sessions.values()
                        if item.engine == _ENGINE and item.sdk.client is client and native in item.sdk.subagents), None)
            if ctx is None:
                # The child can start before the dispatch result reaches disk.
                status = "running" if kind == "invoke" else _subagent_stop_status(reason)
                self.early_subagents[native] = status, time.time()
                self.early_subagents.move_to_end(native)
                if len(self.early_subagents) > 2 * MAX_BACKGROUND_PROCESS_ITEMS:
                    self.early_subagents.popitem(last=False)
                return
        if ctx.engine != _ENGINE:
            return
        handle = ctx.sdk
        await handle.wait_for_input()
        async with handle.stream_lock:
            if (ctx.sdk is not handle or handle.client is not client or not handle.accepts_updates
                    or (self.opening and self.opening.native_id == native)
                    or not self.machine._is_resident_context(ctx)):
                return
            turn = handle.turn
            was_waiting = self.waiting_state(ctx) is not None
            if is_subagent:
                item = handle.subagents.get(native)
                if item is None:
                    return
                updated = time.time()
                status = "running" if kind == "invoke" else _subagent_stop_status(reason)
                if status != item.status:
                    changes = {"status": status, "updated_at": updated}
                    if status == "running":
                        changes.update(turn_id=handle.transcript.turn_id or item.turn_id, started_at=updated)
                    item = handle.subagents[native] = item.model_copy(update=changes)
                    handle.subagents.move_to_end(native)
                    await self.emit_subagent(ctx, item)
                    await self.machine._emit(ctx, self.machine._background_process_sync(ctx))
                    if status == "running":
                        self.schedule_subagent_refresh(ctx, handle)
                    else:
                        ctx.queued_query_wakeup.set()
                await self.publish_waiting_change(ctx, was_waiting)
                return
            if kind == "subagent":
                # The native hook arrives before the result step is flushed.
                # Match it on the following invocation or Stop.
                if turn and not turn.stopping and len(handle.subagent_steps) < MAX_BACKGROUND_PROCESS_ITEMS:
                    handle.subagent_steps[step] = title, handle.transcript.turn_id, time.time()
                    self.schedule_subagent_refresh(ctx, handle)
                return
            if kind == "subagent_message":
                # A restored older session can wake an existing child before
                # this bridge sees any new invoke_subagent. Verify the exact
                # recipient against its parent's original dispatch.
                if turn and not turn.stopping and recipient:
                    await self.resolve_subagents(ctx, handle, recipient=recipient)
                    if handle.has_running_subagents:
                        self.schedule_subagent_refresh(ctx, handle)
                    await self.publish_waiting_change(ctx, was_waiting)
                return
            await self.resolve_subagents(ctx, handle)
            if kind == "invoke":
                if turn:
                    turn.waiting_for_subagents = False
                if turn is None and ctx.state == "idle" and ctx.write_state == "writable":
                    await self.start_followup(ctx, handle)
                elif turn and turn.autonomous:
                    turn.native_stop = None
                    turn.touch()
            elif turn and not turn.stopping:
                turn.waiting_for_subagents = kind == "waiting" and not turn.autonomous
                if kind == "stop" and turn.autonomous:
                    turn.native_stop = (time.monotonic(), reason.upper())
                    turn.changed.set()
            await self.publish_waiting_change(ctx, was_waiting)

    def with_message_receipt(self, sid, update):
        if update.get("name") != MCP_SEND_MESSAGE or update.get("status") != "completed":
            return update
        messages = self.machine._session_messages
        arguments = update.get("rawInput")
        if messages is None or not isinstance(arguments, dict):
            return update
        # agy exposes completion but can omit the MCP output in ACP, including
        # during history replay. The caller's durable receipt owns this status.
        receipt = messages.send_receipt(reference(_ENGINE, sid), arguments)
        return {**update, "rawOutput": json.dumps(receipt, ensure_ascii=False), "content": []} if receipt is not None else update

    async def emit(self, ctx, frame):
        ctx.sdk.transcript.remember(frame)
        await self.machine._emit(ctx, frame)

    @staticmethod
    def validate_input(cmd):
        if not cmd.prompt and not cmd.images and not cmd.files:
            raise AcpError(ERR_BAD_PROMPT, "请输入内容或添加附件。")
        if validate_attachments(cmd.images, cmd.files):
            raise AcpError(ERR_BAD_PROMPT, "附件不符合大小或格式要求。")
        parts = (cmd.prompt or "").split(maxsplit=1)
        slash = parts[0].casefold() if parts and parts[0].startswith("/") else None
        if slash in _WORKSPACE_COMMANDS:
            raise AcpError("workspace_command", "请从 CC Remote 的会话入口切换 Gemini 工作目录或恢复会话。")
        if slash == "/goal" and len(parts) == 1:
            raise AcpError(ERR_BAD_PROMPT, "请在 /goal 后填写目标。")

    @staticmethod
    def prompt_blocks(client, cmd):
        capabilities = client.capabilities.get("promptCapabilities") or {}
        if cmd.images and not capabilities.get("image"):
            raise AcpError(ERR_BAD_PROMPT, "当前 agy 未声明图片输入支持。")
        if cmd.files and not capabilities.get("embeddedContext"):
            raise AcpError(ERR_BAD_PROMPT, "当前 agy 未声明文件附件支持。")
        prompt = [{"type": "text", "text": cmd.prompt}] if cmd.prompt else []
        prompt += [
            {"type": "image", "mimeType": "image/jpeg" if image["media_type"] == "image/jpg" else image["media_type"],
             "data": image["data"]}
            for image in cmd.images or []
        ]
        for i, item in enumerate(cmd.files or []):
            name = item["filename"]
            resource = {"uri": f"cc-remote://attachment/{i}/{quote(name, safe='')}"}
            mime_type, _ = mimetypes.guess_type(name)
            try:
                resource["text"] = decode_attachment(item["data"]).decode("utf-8")
                resource["mimeType"] = mime_type or "text/plain"
            except UnicodeDecodeError:
                resource.update(blob=item["data"], mimeType=mime_type or "application/octet-stream")
            prompt.append({"type": "resource", "resource": resource})
        return prompt

    async def handle_steer(self, cmd):
        ctx = self.machine.sessions.get(cmd.sid)
        if not ctx or ctx.engine != _ENGINE:
            raise AcpError(ERR_NOT_STEERABLE, "Gemini 没有可补充的当前回合。")
        async with ctx.query_lock:
            return await self.query(ctx, cmd, steer=True)

    async def query(self, ctx, cmd, *, steer=False, launch_receipt=None):
        account = self.account(ctx.key)
        if account is not self:
            return await account.query(ctx, cmd, steer=steer, launch_receipt=launch_receipt)

        def check_steer():
            if (not turn or handle.turn is not turn or handle.handoff or ctx.state != "running"
                    or turn.stopping or ctx.pending_asks or len(turn.responses) >= 32 or turn.responses_done):
                raise AcpError(ERR_NOT_STEERABLE, "Gemini 当前回合无法接收补充，可排队到下一轮。")

        def check_prompt():
            nonlocal queue_after_wait
            allowed = (self.can_send_while_waiting(ctx) if handoff
                       else handle.turn is None and ctx.state == "idle")
            current = not self.admission_paused() and ctx.sdk is handle and handle.turn is turn
            if current and not allowed and turn and turn.offered_background_wait and not turn.stopping:
                queue_after_wait = launch_receipt is None
            if not current or not allowed:
                raise AcpError(ERR_BUSY, "Gemini 正在处理消息，可将新消息排队到下一轮。")

        claim = None
        queue_after_wait = False
        try:
            self.validate_input(cmd)
            if self.admission_paused():
                raise AcpError(ERR_BUSY, "Gemini 服务正在切换，请稍后重试。")
            if self.auth_lock.locked():
                raise AcpError(ERR_BUSY, "Gemini 正在登录，完成后可以发送。")
            handle = ctx.sdk
            # Queue delivery bypasses dispatch(), which normally reopens
            # a mount revoked by a previous failed history load.
            if (not steer and ctx.state == "idle" and handle.history_params is not None
                    and handle.tools and handle.tools.closed and self.machine._is_resident_context(ctx)):
                await self.context(ctx.key)
                handle = ctx.sdk
            if not handle.connected:
                raise AcpError("offline", "本机 agy 已断开，请重新打开 Gemini 会话。")
            self.trusted_workspace(ctx.cwd)
            if not os.path.isdir(ctx.cwd):
                if ctx.state == "idle":
                    await self.sync_directory_control(ctx)
                raise AcpError("directory", _MISSING_DIRECTORY)
            if ctx.write_state != "writable":
                raise AcpError("offline", "请重新打开 Gemini 会话后继续。")
            if handle.tools and not handle.tools.workspace_matches():
                raise AcpError("directory", "Gemini 工作目录已更换，请重新打开会话后继续。")
            blocked = handle.unrestored_controls.keys() & {"model", "mode"}
            if blocked:
                labels = "、".join(_CONTROL_LABELS[category] for category in CONTROL_CATEGORIES if category in blocked)
                raise AcpError("controls_restore", f"Gemini 无法恢复原来的{labels}，请重新选择后再发送。")
            if (await asyncio.to_thread(self.metadata.get, ctx.key)).hidden:
                raise AcpError("hidden", "请恢复显示此 Gemini 会话后继续。")
            if handle.history_params is not None:
                async with self.setup_lock:
                    await self.load_resumed_history(handle)
            turn = handle.turn
            handoff = not steer and self.can_send_while_waiting(ctx)
            guard = check_steer if steer else check_prompt
            guard()
            blocks = self.prompt_blocks(handle.client, cmd)
            identity, fresh, _ = await self.mutation_intent(
                cmd, "steer" if steer else "prompt", [ctx.key, blocks])
            if not fresh:
                raise self.uncertain()
            claim = identity
            response = await handle.client.submit("session/prompt", {
                "sessionId": handle.native_id, "prompt": blocks,
            }, guard=guard)
        except AcpError as exc:
            if claim and not exc.unknown:
                with suppress(AcpError):
                    await asyncio.to_thread(self.mutations.discard_unsent, claim)
            if queue_after_wait:
                # The child's receipt woke the parent before our final write
                # guard. Let the original result finish before this prompt.
                return await self.machine._enqueue_deferred_query(
                    ctx, cmd.model_copy(update={"delivery": "queue"}))
            if launch_receipt and not launch_receipt.done():
                launch_receipt.set_result(exc.unknown)
            return await self.error(cmd, exc)

        if launch_receipt and not launch_receipt.done():
            launch_receipt.set_result(True)
        if handoff:
            # agy accepts the prompt during its background wait and closes
            # the old prompt first. Keep its transcript owner until that ack.
            handle.handoff = PromptHandoff(cmd, self.new_prompt_turn(cmd, response))
            response.add_done_callback(lambda _future: turn.changed.set())
        else:
            # The write is committed. Publish the user echo before new chunks.
            handle.input_ready.clear()
            if turn is None:
                turn = handle.turn = self.new_prompt_turn(cmd, response)
            else:
                turn.responses.append((cmd.msg_id, response))
                turn.waiting_for_subagents = False
                turn.changed.set()
                response.add_done_callback(lambda _future: turn.changed.set())
            try:
                await self.publish_prompt(ctx, handle, cmd, steer=steer)
            finally:
                handle.input_ready.set()
                if not steer:
                    ctx.turn_task = asyncio.create_task(self.wait_turn(ctx, handle, turn), name=f"agy-turn-{ctx.key}")
        if cmd.files:
            await self.machine._artifacts.uploads(ctx, cmd.msg_id, cmd.files)
        return None

    def new_prompt_turn(self, cmd, response):
        messages = self.machine._session_messages
        outbound = messages is not None and messages.owns(cmd.msg_id)
        turn = PromptTurn(delivery_msg_id=cmd.msg_id if outbound else None)
        turn.responses.append((cmd.msg_id, response))
        response.add_done_callback(lambda _future: turn.changed.set())
        return turn

    async def publish_prompt(self, ctx, handle, cmd, *, steer=False):
        if not steer:
            ctx.interrupt_event.clear()
            await self.machine._set_state(ctx, "running", msg_id=cmd.msg_id)
            await self.send(SessionActivity(engine=_ENGINE, session_id=ctx.key, state="running"))
        fields = dict(msg_id=cmd.msg_id, prompt=cmd.prompt, images=cmd.images,
                      files=[{"filename": item["filename"]} for item in cmd.files or []] or None)
        if steer:
            for frame in handle.transcript.complete("steered"):
                if frame.type == "assistant_msg_end":
                    await self.machine._emit(ctx, frame)
        user = UserMsg(**fields)
        handle.transcript.start(user)
        ctx.active_msg_id = cmd.msg_id
        await self.machine._emit(ctx, TurnSteered(
            turn_id=cmd.msg_id, preserve_open_tools=True, **fields) if steer else user)
        await self.emit(ctx, TurnBinding(msg_id=cmd.msg_id, turn_id=cmd.msg_id))

    async def wait_turn(self, ctx, handle, turn):
        try:
            while True:
                turn.changed.clear()
                async with ctx.query_lock:
                    handoff = handle.handoff
                    if handoff and handoff.next_turn.responses_done:
                        # A rejected next request need not end the old one,
                        # and both responses can arrive in one reader cycle.
                        try:
                            handoff.next_turn.responses[0][1].result()
                        except AcpError as exc:
                            rejection = exc
                        else:
                            rejection = None if turn.responses_done else self.uncertain()
                        if rejection:
                            handle.handoff = None
                            handoff.ready.set()
                            await self.error(handoff.command, rejection)
                            await self.publish_waiting_change(ctx, False)
                            handoff = None
                    if turn.responses_done:
                        async with handle.stream_lock:
                            subtype, failed = await self.prompt_result(ctx, turn)
                            await self.finish_turn(ctx, handle, turn, subtype, failed, release=handoff is None)
                            if handoff is None:
                                return
                            turn.finished.set()
                            turn = handle.turn = handoff.next_turn
                            await self.publish_prompt(ctx, handle, handoff.command)
                            handle.handoff = None
                            handoff.ready.set()
                        continue
                await turn.changed.wait()
        finally:
            if handle.handoff:
                handle.handoff.ready.set()
                handle.handoff = None
            if handle.turn is turn:
                await self.release_turn(ctx, handle, turn)

    async def prompt_result(self, ctx, turn):
        subtype, failed = "success", False
        for i, (turn_id, response) in enumerate(turn.responses):
            try:
                result = response.result()
                reason = result.get("stopReason")
                if usage := prompt_usage(result.get("usage")):
                    await self.emit(ctx, TurnUsage(turn_id=turn_id, usage=usage))
                messages = self.machine._session_messages
                if (i == 0 and messages is not None and turn.delivery_msg_id
                        and reason in {"end_turn", "max_tokens", "max_turn_requests", "refusal"}):
                    messages.accepted(turn.delivery_msg_id)
                if reason == "cancelled":
                    subtype = "interrupted"
                elif reason in {"max_tokens", "max_turn_requests", "refusal"}:
                    subtype, failed = "error", True
            except AcpError as exc:
                subtype, failed = "error", True
                await self.machine._emit(ctx, Error(code="gemini_" + exc.code, message=str(exc),
                                                    msg_id=ctx.active_msg_id))
        return subtype, failed

    async def wait_followup(self, ctx, handle, turn):
        # The native Stop hook supplies the terminal for unsolicited output.
        # Leave a short interval for the hook process to exit and buffered ACP
        # frames to arrive. Silence by itself never settles the turn.
        notified = False
        try:
            while True:
                async with handle.stream_lock:
                    turn.changed.clear()
                    if not handle.connected:
                        subtype = "interrupted" if turn.force_requested else "error"
                        await self.finish_turn(ctx, handle, turn, subtype, subtype == "error")
                        return
                    pending = turn.interactions or ctx.pending_asks or handle.transcript.foreground_tools_pending()
                    wait = None
                    if not pending and not turn.stopping and turn.native_stop:
                        stopped_at, reason = turn.native_stop
                        wait = max(stopped_at, turn.activity_at) + _FOLLOWUP_STOP_SETTLE - time.monotonic()
                        if wait <= 0:
                            if reason in {"NO_TOOL_CALL", "MODEL_STOP"}:
                                subtype = "background_followup"
                            elif reason in {"CANCELLED", "CANCELED", "INTERRUPTED", "USER_INTERRUPTED"}:
                                subtype = "interrupted"
                            else:
                                subtype = "error"
                            await self.finish_turn(ctx, handle, turn, subtype, subtype == "error")
                            return
                    elif not pending and not notified and not turn.stopping:
                        wait = _FOLLOWUP_NOTICE_AFTER - (time.monotonic() - turn.activity_at)
                    if wait is not None and wait <= 0:
                        notified = True
                        wait = None
                        try:
                            await self.machine._emit(ctx, StateEvent(
                                state="running", msg_id=ctx.active_msg_id,
                                detail="Gemini 尚未确认续写结束，可点停止继续处理排队消息",
                            ))
                        except Exception as exc:
                            log.warning("Gemini follow-up status unavailable", sid=ctx.key,
                                        error_type=type(exc).__name__)
                with suppress(TimeoutError):
                    await asyncio.wait_for(turn.changed.wait(), wait)
        finally:
            if handle.turn is turn:
                await self.release_turn(ctx, handle, turn)

    async def finish_turn(self, ctx, handle, turn, subtype, failed, *, release=True):
        if handle.tools:
            handle.tools.end_computer_cursor(turn)
        try:
            await self.machine._cancel_pending_asks(ctx)
            active_tasks = len(handle.transcript.background)
            frames = handle.transcript.complete(
                subtype, duration_ms=int((time.monotonic() - turn.started) * 1000), is_error=failed,
                keep_background=handle.connected)
            if frames and self.can_fork_turn():
                frames[-1].result.antigravity_fork_point = handle.transcript.fork_point(ctx.key, frames[-1].turn_id)
            if len(handle.transcript.background) != active_tasks:
                await self.machine._emit(ctx, self.machine._background_process_sync(ctx))
            for frame in frames:
                await self.machine._emit(ctx, frame)
        finally:
            if release:
                await self.release_turn(ctx, handle, turn)

    async def release_turn(self, ctx, handle, turn):
        if handle.tools:
            handle.tools.end_computer_cursor(turn)
        ctx.active_msg_id = None
        ctx.active_turn_binding = None
        ctx.turn_task = None
        ctx.interrupt_event.clear()
        handle.turn = None
        try:
            if self.machine._is_resident_context(ctx):
                if not handle.connected:
                    await self.publish_disconnect(ctx, handle, interrupted=turn.force_requested)
                await self.machine._set_state(ctx, "idle")
                await self.send(SessionActivity(engine=_ENGINE, session_id=ctx.key, state="idle"))
                await self.send(SessionListInvalidated(engine=_ENGINE))
        finally:
            turn.finished.set()

    async def handle_interrupt(self, cmd):
        ctx = self.machine._ctx_for(cmd.sid)
        if not ctx or ctx.engine != _ENGINE:
            raise AcpError("session", "没有可停止的 Gemini 会话。")
        async with ctx.query_lock:
            handle = ctx.sdk
            turn = handle.turn
            force = bool(turn and turn.stopping and ctx.state == "draining")
            if not turn or (turn.stopping and not force):
                return
            if handle.has_running_subagents or handle.handoff:
                raise AcpError(ERR_BUSY, "Gemini 的停止操作会取消后台子代理。请等待子代理回报。")
            _, fresh, _ = await self.mutation_intent(cmd, "cancel", [ctx.key])
            if not fresh:
                return
            if turn.autonomous:
                await self.stop_followup(ctx, handle, turn)
                return
            if all(response.done() for _, response in turn.responses):
                return
            if force:
                await self.force_stop(handle, turn)
            else:
                turn.stopping = True
                ctx.interrupt_event.set()
                try:
                    await handle.client.notify("session/cancel", {"sessionId": handle.native_id})
                except AcpError as exc:
                    if handle.connected:
                        await self.machine._set_state(ctx, "draining")
                        raise AcpError("cancel_pending", "停止请求尚未确认。可以再次点击停止来恢复会话。") from exc
                    turn.stopping = False
                    ctx.interrupt_event.clear()
                    raise
                await self.machine._set_state(ctx, "interrupting")
                await self.machine._cancel_pending_asks(ctx)
                turn.touch()
        try:
            await asyncio.wait_for(turn.finished.wait(), _CANCEL_TIMEOUT)
        except TimeoutError:
            if not turn.finished.is_set():
                await self.machine._set_state(ctx, "draining")
                raise AcpError("cancel_pending", "Gemini 尚未确认停止。可以再次点击停止来恢复会话。") from None
        if force and self.machine._is_resident_context(ctx):
            await self.context(ctx.key)

    async def stop_followup(self, ctx, handle, turn):
        # Keep the query lock until the old native subscription is closed and
        # the session is reopened. A notification-only cancel has no receipt.
        turn.stopping = True
        ctx.interrupt_event.set()
        await self.machine._set_state(ctx, "interrupting")
        await self.machine._cancel_pending_asks(ctx)
        try:
            await self.force_stop(handle, turn)
            await asyncio.wait_for(turn.finished.wait(), _CANCEL_TIMEOUT)
        except AcpError:
            if not turn.finished.is_set():
                await self.machine._set_state(ctx, "draining")
            raise
        except TimeoutError:
            if not turn.finished.is_set():
                await self.machine._set_state(ctx, "draining")
            raise AcpError("cancel_pending", "Gemini 尚未确认停止。可以再次点击停止来恢复会话。") from None
        if self.machine._is_resident_context(ctx):
            await self.context(ctx.key)

    async def force_stop(self, handle, turn):
        """Called with the target query lock held to fence newer prompts."""
        client = handle.client
        turn.force_requested = True
        if "close" in (client.capabilities.get("sessionCapabilities") or {}):
            with suppress(AcpError, TimeoutError):
                async with asyncio.timeout(_CLOSE_TIMEOUT):
                    await client.call("session/close", {"sessionId": handle.native_id})
                handle.attached = False
                if handle.tools:
                    await handle.tools.close()
                for _, response in turn.responses:
                    if not response.done():
                        response.set_result({"stopReason": "cancelled"})
                turn.changed.set()
                return
        # An unresponsive shared process can be restarted once no other
        # running Gemini turn would be stopped without an explicit request.
        async with self.setup_lock, self.connect_lock, client.write_lock:
            if not turn.autonomous and all(response.done() for _, response in turn.responses):
                return
            if any(other.engine == _ENGINE and other.sdk.client is client and other.sdk is not handle
                   and (other.sdk.background_processes
                        or ((active := other.sdk.turn) is not None and not active.force_requested
                            and (active.autonomous or any(not response.done() for _, response in active.responses))))
                   for other in self.machine.sessions.values()):
                raise AcpError("cancel_pending", "其他 Gemini 会话仍在运行。可分别强制停止卡住的会话，再恢复共享引擎。")
            await client.close()
            await self.close_tools(client)
            for ctx in self.machine.sessions.values():
                if ctx.engine == _ENGINE and ctx.sdk.client is client and ctx.sdk.turn:
                    ctx.sdk.turn.changed.set()
            if self.client is client:
                self.client = None

    def history_home(self, ctx):
        if self is not self.owner:
            return gateway_home(self.profile_id)
        client = ctx.sdk.client if ctx is not None else self.client
        return (_native_home(client.launch) if client is not None else None) or Path.home()

    async def history_source(self, sid, *, revision=None, background=False):
        account = self.account(sid)
        if account is not self:
            return await account.history_source(sid, revision=revision, background=background)
        native_id = self.native_id(sid)
        local_revision = (revision or "").startswith(NATIVE_HISTORY_REVISION + "-")
        ctx = self.machine.sessions.get(sid)
        if ctx and ctx.engine == _ENGINE and (ctx.sdk.history_params is None or ctx.sdk.fork_replayed) and not local_revision:
            return ctx.sdk, ctx

        # The shared scheduler preserves the one-native-reader limit. Recheck
        # the owner after waiting, just as we do after the disk read.
        async def read():
            ctx = self.machine.sessions.get(sid)
            if ctx and ctx.engine != _ENGINE:
                raise AcpError("scope", "此操作需要 Gemini 会话。")
            if ctx and (ctx.sdk.history_params is None or ctx.sdk.fork_replayed) and not local_revision:
                return ctx.sdk, ctx
            history = None
            previous = self.cached_history.get(sid)
            if sid not in self.deleted_sessions:
                history = await asyncio.to_thread(
                    read_native_history, self.history_home(ctx), native_id, previous)
            # A prompt or deletion can finish independently of the disk read.
            ctx = self.machine.sessions.get(sid)
            if ctx and ctx.engine == _ENGINE and (ctx.sdk.history_params is None or ctx.sdk.fork_replayed) and not local_revision:
                return ctx.sdk, ctx
            if history is None or sid in self.deleted_sessions:
                self.cached_history.pop(sid, None)
                raise AcpError("history_unavailable", "本机没有此 Gemini 会话可读取的历史转录。")
            # Only the native reader can validate the source and the catalog.
            if previous is history:
                self.owner.history_cache_hits += 1
            else:
                self.owner.history_projections += 1
            self.cached_history[sid] = history
            return history, ctx

        try:
            return await self.machine._history_scheduler.run(_ENGINE, sid, read, background=background)
        except HistoryReadBusy as exc:
            raise AcpError("history_busy", str(exc)) from exc

    async def handle_get_history(self, cmd, *, publish=True, revision=None, background=False):
        handle, ctx = await self.history_source(cmd.session_id, revision=revision, background=background)
        keys = list(handle.transcript.groups)
        if cmd.before is not None and cmd.before not in keys:
            raise AcpError("history_changed", "Gemini 历史已更新，请重新打开会话。")
        stop = keys.index(cmd.before) if cmd.before else len(keys)
        start = max(0, stop - min(cmd.limit or 8, 32))
        if cmd.detail == "full":
            # Full compatibility pages still fit the relay's frame budget.
            while start < stop - 1 and sum(handle.transcript.sizes[key] for key in keys[start:stop]) > 6 * 1024 * 1024:
                start += 1
        selected = keys[start:stop]
        events = [event for key in selected for event in handle.transcript.groups[key]]
        turns = list(materialize_history_turns(
            events, include_live_detail=True,
            preserve_steered_tools=True, preserve_block_order=True,
        )) if cmd.detail == "summary" else []
        can_fork_turn = self.can_fork_turn()
        for row in turns:
            turn_id = row.pop("forkPointId", None)
            if can_fork_turn and (point := handle.transcript.fork_point(cmd.session_id, turn_id)):
                row["forkPointId"] = point
            row.pop("checkpointId", None)
        if cmd.detail == "full" and can_fork_turn:
            for i, event in enumerate(events):
                if (event["type"] == "turn_end"
                        and (point := handle.transcript.fork_point(cmd.session_id, event["turn_id"]))):
                    events[i] = {**event, "result": {**event["result"], "antigravity_fork_point": point}}
        if cmd.before is None:
            self.owner.history_build_seq += 1
        result = History(
            sid=cmd.session_id, session_id=cmd.session_id, to=cmd.client_id,
            revision=handle.revision, generation=self.machine.instance_id,
            build_seq=self.owner.history_build_seq, live_seq=ctx.seq if ctx else 0,
            in_progress=bool(ctx and ctx.state != "idle"),
            before=cmd.before, detail=cmd.detail, has_more=start > 0,
            oldest_id=selected[0] if selected else None, newest_id=selected[-1] if selected else None,
            events=events if cmd.detail == "full" else [], turns=turns,
            control=self.machine._session_control(ctx) if ctx else None,
        )
        return await self.send(result) if publish else result

    async def handle_get_turn_detail(self, cmd):
        from cc_remote.wrapper.machine import _turn_detail_page

        handle, _ = await self.history_source(cmd.session_id, revision=cmd.revision)
        if cmd.revision is not None and cmd.revision != handle.revision:
            raise AcpError("history_changed", "Gemini 历史已更新，请重新展开该轮。")
        events = handle.transcript.groups.get(cmd.turn_id)
        if events is None:
            raise AcpError("detail_changed", "Gemini 详情已更新，请刷新会话。")
        page, more, older, later, newer = _turn_detail_page(
            events, before=cmd.before, limit=cmd.limit, max_bytes=4 * 1024 * 1024,
            include_source_order=True)
        if cmd.before and not page:
            raise AcpError("detail_changed", "Gemini 详情已更新，请刷新会话。")
        return await self.send(TurnDetail(
            session_id=cmd.session_id, sid=cmd.session_id, turn_id=cmd.turn_id, to=cmd.client_id,
            revision=handle.revision, events=page, has_more=more, oldest_cursor=older,
            has_newer=later, newer_cursor=newer, before=cmd.before,
        ))

    async def handle_get_agent_detail(self, cmd):
        from cc_remote.wrapper.machine import _turn_detail_page

        sid = cmd.session_id
        parent = self.native_id(sid)
        if (not cmd.client_id or not sid.startswith("agy@") or not is_full_conversation_id(parent)
                or not cmd.run_id.startswith("agy-subagent-")):
            raise AcpError("agent_unavailable", "Gemini 子代理详情暂不可用。")
        ctx = self.machine.sessions.get(sid)
        ctx = ctx if ctx and ctx.engine == _ENGINE else None
        handle = ctx.sdk if ctx else None
        if (cmd.revision or "").startswith(NATIVE_HISTORY_REVISION + "-"):
            history, _ = await self.history_source(sid, revision=cmd.revision)
        else:
            history = handle or self.cached_history.get(sid)
        revision = history.revision if history else self.machine.instance_id
        if (cmd.revision not in {None, revision}
                or (cmd.before is not None and cmd.detail_revision is None)):
            raise AcpError("agent_changed", "Gemini 子代理详情已更新，请重新打开。")
        home = self.history_home(ctx)

        known = next(((child, item) for child, item in handle.subagents.items()
                      if item.item_id == cmd.run_id), None) if handle else None

        def read_detail():
            if known:
                child, item = known
            else:
                matches = read_native_subagent_dispatches(home, parent, set(), run_id=cmd.run_id)
                dispatch = next(iter(matches.values()), None)
                if dispatch is None:
                    raise AcpError("agent_unavailable", "Gemini 子代理详情暂不可用。")
                child, item = dispatch.child, None
            detail = read_native_subagent_detail(home, child, cmd.run_id)
            states = read_native_subagent_statuses(home, parent, {child})
            return child, item, detail, states

        try:
            child, item, (rows, source_revision), states = (
                await self.machine._history_scheduler.to_thread(_ENGINE, sid, read_detail))
        except HistoryReadBusy as exc:
            raise AcpError("history_busy", str(exc)) from exc
        if cmd.detail_revision is not None and cmd.detail_revision != source_revision:
            raise AcpError("agent_changed", "Gemini 子代理详情已更新，请重新打开。")
        if ctx and (self.machine.sessions.get(sid) is not ctx or ctx.sdk is not handle):
            raise AcpError("agent_changed", "Gemini 子代理详情已更新，请重新打开。")
        item = handle.subagents.get(child, item) if handle else item
        native = states.get(child)
        status = item.status if item else "unknown"
        if native and (not item or (item.status == "running" and native.updated_at >= (item.started_at or 0))):
            status = native.status
        page, more, older, later, newer = _turn_detail_page(
            rows, agent=True, before=cmd.before, limit=cmd.limit,
            max_bytes=min(2 * 1024 * 1024, self.machine.cfg.ws_max_size_bytes // 2))
        if cmd.before and not page:
            raise AcpError("agent_changed", "Gemini 子代理详情已更新，请重新打开。")
        return await self.send(AgentDetail(
            session_id=sid, sid=sid, to=cmd.client_id, owner_id=cmd.owner_id,
            run_id=cmd.run_id, request_id=cmd.request_id,
            title=item.title if item else "Gemini 子代理", status=status,
            revision=revision, detail_revision=source_revision,
            before=cmd.before, events=page, has_more=more, oldest_cursor=older,
            has_newer=later, newer_cursor=newer,
        ))

    async def history_image(self, cmd, revision, *, publish=True, **fields):
        result = HistoryImage(
            session_id=cmd.session_id, sid=cmd.session_id, turn_id=cmd.turn_id,
            image_id=cmd.image_id, variant=cmd.variant, revision=revision,
            request_id=cmd.request_id, to=cmd.client_id, **fields,
        )
        return await self.send(result) if publish else result

    async def handle_get_history_image(self, cmd, *, publish=True):
        handle, _ = await self.history_source(cmd.session_id, revision=cmd.revision)
        if cmd.revision not in {None, handle.revision}:
            raise AcpError("image_changed", "Gemini 历史已更新，请刷新会话。")
        events = handle.transcript.groups.get(cmd.turn_id) or []
        for index, image in enumerate(events[0].get("images", []) if events else []):
            if cmd.image_id == history_image_id(cmd.turn_id, index):
                return await self.history_image(cmd, handle.revision, publish=publish, **image)
        raise AcpError("image_unavailable", "原生 Gemini 历史没有提供此图片的数据。")

    async def on_request(self, method, identity, params):
        if method == "session/request_permission":
            cancel = {"outcome": {"outcome": "cancelled"}}
            request = self.permission
        elif method == "elicitation/create":
            cancel = {"action": "cancel"}
            if params.get("mode") != "form":
                return cancel
            request = self.elicitation
        else:
            return None
        sid = self.wire_id(params.get("sessionId"))
        ctx = self.machine.sessions.get(sid)
        if ctx is None or ctx.engine != _ENGINE:
            return cancel
        handle = ctx.sdk
        await handle.wait_for_input()
        async with handle.stream_lock:
            if (ctx.sdk is not handle or not self.machine._is_resident_context(ctx)
                    or not handle.accepts_updates or ctx.write_state != "writable"
                    or (self.opening and self.opening.native_id == handle.native_id)):
                return cancel
            if handle.turn is None and ctx.state == "idle":
                await self.start_followup(ctx, handle)
            turn = handle.turn
            if turn is None or turn.stopping or ctx.state != "running":
                return cancel
            was_waiting = self.waiting_state(ctx) is not None
            turn.waiting_for_subagents = False
            await self.publish_waiting_change(ctx, was_waiting)
        with turn.interaction():
            return await request(ctx, identity, params)

    async def permission(self, ctx, identity, params):
        tool = params.get("toolCall")
        tool = tool if isinstance(tool, dict) else {}
        handle = ctx.sdk
        tools = handle.tools
        tool_name = tool.get("name")
        direct_question = tools is not None and tools.owns_question(tool_name)
        # Each local helper enforces its own site or app grants. Auto mode
        # trusts only the exact tools mounted by this active Code session.
        direct_local = handle.permission_mode == "auto" and tools is not None and (
            tools.owns_browser_tool(tool_name) or tools.owns_computer_tool(tool_name)
        )
        labels = {}
        options = []
        for option in records(params.get("options")):
            option_id = text(option.get("optionId"), 256)
            kind = text(option.get("kind"), 32)
            if not option_id or kind not in {"allow_once", "allow_always", "reject_once", "reject_always"}:
                continue
            if kind == "allow_once" and (direct_question or direct_local):
                return {"outcome": {"outcome": "selected", "optionId": option_id}}
            label = text(option.get("name"), 480) or kind
            if label in labels:
                label = f"{label} ({len(options) + 1})"
            labels[label] = option_id
            options.append({"label": label})
            if len(options) >= ASK_OPTION_MAX_COUNT:
                break
        if not options:
            return {"outcome": {"outcome": "cancelled"}}
        if len(options) == 1:
            options.append({"label": "取消本次请求"})
        title = text(tool.get("title"), 8192) or "Gemini 请求运行工具。"
        content = tool.get("content")
        raw_input = tool.get("rawInput")
        raw_input = raw_input if isinstance(raw_input, dict) else {}
        command = text(raw_input.get("CommandLine") or raw_input.get("command") or raw_input.get("cmd"), 4096)
        paths = [item.get("path") for item in islice(records(content), 64) if item.get("type") == "diff"]
        paths.extend(item.get("path") for item in islice(records(tool.get("locations")), 32))
        if not paths:
            paths.append(raw_input.get("Path") or raw_input.get("file_path") or raw_input.get("path"))
        targets = dict.fromkeys(os.path.normpath(os.path.join(ctx.cwd, path)) for path in paths
                                if isinstance(path, str) and 0 < len(path) <= 4096
                                and not any(char in path for char in "\0\n\r"))
        details = [item for item in (*targets, command) if item and item not in title]
        title = "\n\n".join([title, *details])[:ASK_QUESTION_MAX_CHARS]
        patch = native_diff(content)
        if len(patch) > 64 * 1024:
            notice = "\n… 差异预览已截断"
            patch = patch[:64 * 1024 - len(notice)] + notice
        elif not patch and any(item.get("type") == "diff" for item in records(content)):
            patch = "此编辑未能生成差异预览。"
        try:
            answers = await self.machine._on_ask_batch(ctx, [AskQuestion(
                question=title, options=options, header="Gemini 工具权限",
            )], ask_id=event_id("agy-approval", ctx.sdk.revision, identity),
                timeout=float("inf"), dismiss_actions=["cancel"], approval_diff=patch or None)
            answer = answers[0]
        except AskUnavailable:
            answer = None
        if isinstance(answer, str) and answer in labels:
            return {"outcome": {"outcome": "selected", "optionId": labels[answer]}}
        return {"outcome": {"outcome": "cancelled"}}

    async def elicitation(self, ctx, identity, params):
        # The shared questionnaire supports string choices and free text.
        # Unsupported schemas receive a native decline instead of guessed data.
        schema = params.get("requestedSchema")
        properties = schema.get("properties") if isinstance(schema, dict) else None
        if not isinstance(properties, dict) or not 1 <= len(properties) <= ASK_QUESTION_MAX_COUNT:
            return {"action": "decline"}
        questions = []
        message = text(params.get("message"), 8192) or "Gemini 有一个问题。"
        for name, item in properties.items():
            if not isinstance(item, dict) or item.get("type") != "string" or item.get("format"):
                return {"action": "decline"}
            choices = item.get("enum")
            if choices is not None and (not isinstance(choices, list)
                    or not 2 <= len(choices) <= ASK_OPTION_MAX_COUNT
                    or not all(isinstance(value, str) and 0 < len(value) <= 512 for value in choices)):
                return {"action": "decline"}
            label = text(item.get("title"), 512) or name[:512]
            description = text(item.get("description"), 2048)
            questions.append(AskQuestion(
                header=label, question="\n\n".join(filter(None, (message, description))),
                options=[{"label": value} for value in choices or ()], allow_text=choices is None,
            ))
        try:
            answers = await self.machine._on_ask_batch(
                ctx, questions, ask_id=event_id("agy-question", ctx.sdk.revision, identity),
                timeout=float("inf"), dismiss_actions=["decline", "cancel"])
        except AskDeclined:
            return {"action": "decline"}
        except AskUnavailable:
            return {"action": "cancel"}
        for item, answer in zip(properties.values(), answers):
            if not isinstance(answer, str) or not item.get("minLength", 0) <= len(answer) <= item.get("maxLength", 4096):
                return {"action": "decline"}
        return {"action": "accept", "content": dict(zip(properties, answers))}
