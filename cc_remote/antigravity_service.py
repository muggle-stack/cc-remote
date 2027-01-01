"""Optional private Gemini worker. Its ACP sessions outlive a Wrapper connection."""
from __future__ import annotations

import argparse
import asyncio
import fcntl
import json
import os
import signal
import stat
from time import monotonic
from contextlib import ExitStack, asynccontextmanager, suppress
from contextvars import ContextVar
from pathlib import Path
from uuid import uuid4

from cc_remote.claude_service.wire import private_directory, read_frame, same_user, write_frame
from cc_remote.log import logger
from cc_remote import protocol
from cc_remote.protocol import AntigravityAuthResult, AntigravityAvailability, FilePreview, SessionInfo
from cc_remote.rpc_reply import release_reply
from cc_remote.update import UpdateError
from cc_remote.update_jobs import read_json, write_json
from cc_remote.wrapper.antigravity_client import (
    AcpError, AntigravityLaunch, WRAPPER_ENV_KEYS, antigravity_opted_out, parse_trusted_workspaces,
)
from cc_remote.wrapper.media_preview import MediaRegistration
from cc_remote.wrapper.session_search import remember_catalog
from cc_remote.wrapper.idle_observation import _VIEW_SECONDS
from cc_remote.wrapper.session_presentation import SessionPresentationStore, SessionPresentationStoreError

log = logger("antigravity_service")
_REPLAY = ContextVar("gemini_replay", default=False)
_DISCONNECT = (OSError, ValueError, asyncio.IncompleteReadError, TimeoutError)
_SOCKET = "service.sock"
GEMINI_SERVICE_VERSION = 3
_GEMINI_TRUST_ALL_VERSION = 4
_GEMINI_PROFILE_VERSION = 5
GEMINI_CONTROL_VERSION = 1
GEMINI_SWITCH_FENCE = "service-switching"
_MAX_VIEWS = 512
_IDLE_SAMPLE = "view-ttl-v1"


def _attach_protocol(trusted_workspaces: str, profiles=None) -> int:
    if profiles:
        return _GEMINI_PROFILE_VERSION
    # Older workers understand path lists. Require the new attach contract
    # before sending a trust setting whose meaning they cannot enforce.
    if parse_trusted_workspaces(trusted_workspaces) == ["*"]:
        return _GEMINI_TRUST_ALL_VERSION
    return GEMINI_SERVICE_VERSION


def service_message(event):
    """The local contract is versioned independently of browser chat."""
    fields = json.loads(protocol.serialize(event))
    fields.pop("v", None)
    return fields


def unavailable_media(event: FilePreview) -> FilePreview:
    return event.model_copy(update={"media_id": None, "error": (
        "视频暂时无法读取，请重新打开文件。" if event.format == "video" else event.error)})


def local_message(fields):
    try:
        if not isinstance(fields, dict) or "v" in fields:
            raise ValueError("invalid Gemini service message")
        # Additive fields belong to the sending release. The local version
        # must change if a new field is required for correct interpretation.
        return protocol.deserialize(
            json.dumps({**fields, "v": protocol.PROTOCOL_VERSION}, ensure_ascii=False),
            allow_additive_fields=True,
        )
    except (protocol.ProtocolError, TypeError, ValueError):
        raise AcpError("service_protocol", "Gemini 本机服务消息格式不兼容，请检查服务版本。", unknown=True) from None


def validate_socket(path: Path):
    info, root = path.lstat(), path.parent.lstat()
    if (not stat.S_ISSOCK(info.st_mode) or not stat.S_ISDIR(root.st_mode)
            or any(item.st_uid != os.getuid() or item.st_mode & 0o077 for item in (info, root))):
        raise PermissionError("untrusted Gemini service socket")


@asynccontextmanager
async def service_control(path: Path, machine: str, op: str):
    validate_socket(path)
    writer = None
    try:
        async with asyncio.timeout(3):
            reader, writer = await asyncio.open_unix_connection(str(path))
            if not same_user(writer):
                raise PermissionError("untrusted Gemini service process")
            await write_frame(writer, {"op": op, "protocol": GEMINI_CONTROL_VERSION, "machine": machine})
            reply = await read_frame(reader)
        yield reply
    finally:
        if writer:
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()


class ServiceTransport:
    """A detached controller has no event sink. The machine retains its own rings."""

    def __init__(self):
        self.writer: asyncio.StreamWriter | None = None
        self.lock = asyncio.Lock()
        self.on_connected = None
        self.media_previews = None

    async def write(self, writer, frame):
        async with self.lock:
            if self.writer is not writer:
                return
            try:
                async with asyncio.timeout(3):
                    await write_frame(writer, frame)
            except _DISCONNECT:
                self.writer = None
                writer.transport.abort()

    async def send(self, event):
        if _REPLAY.get() and event.type != "antigravity_availability" and not (event.sid or "").startswith("agy@"):
            return
        if (writer := self.writer) is not None:
            frame = {"event": service_message(event)}
            if isinstance(event, FilePreview) and event.media_id and self.media_previews is not None:
                with suppress(ValueError):
                    if source := self.media_previews.gemini_registration(event.media_id):
                        frame["media_registration"] = source.model_dump(mode="json")
            await self.write(writer, frame)


class GeminiService:
    def __init__(self, machine, transport, *, message_state=None):
        self.machine = machine
        self.transport = transport
        self.transport.media_previews = machine.media_previews
        self.message_state = message_state or machine._antigravity.metadata.root
        self.environment: dict[str, str] | None = None
        self.machine._antigravity.opted_out = lambda: antigravity_opted_out(self.environment)
        self.attach_lock = asyncio.Lock()
        self.commands = set()
        self.processing = {}
        self.drain_owner = None
        self.view_epoch = None

    def status(self):
        messages = self.machine._session_messages
        return {
            "ready": self.machine._antigravity.available(),
            "busy": bool(self.commands or self.machine._ui_updates.busy_count()
                         or (messages and messages.active)),
            "state_dir": str(self.machine._antigravity.metadata.root.resolve()),
            "release": str(Path(__file__).resolve().parents[1]),
        }

    async def follow_resource_profile(self, stopped: asyncio.Event, interval: float = 5) -> None:
        """The independent worker can outlive its owner and has its own rings."""
        from cc_remote.wrapper.resource_profiles import read_budget

        while not stopped.is_set():
            try:
                await asyncio.wait_for(stopped.wait(), interval)
            except TimeoutError:
                budget = await asyncio.to_thread(read_budget, self.machine._resource_path)
                if budget != self.machine._resource_budget:
                    self.machine._apply_resource_budget(budget)

    def _import_completion_receipts(self):
        owner = self.machine.cfg.antigravity_owner_state_dir
        store = self.machine._session_presentation
        if owner is None or store is None:
            return
        marker = Path(self.machine.cfg.state_dir) / "gemini-completion-import.json"
        try:
            try:
                read_json(marker, os.getuid())
            except FileNotFoundError:
                source = SessionPresentationStore(owner).entries_for_engine("antigravity")
                store.import_completions("antigravity", source)
                write_json(marker, {"version": 1}, mode=0o600)
        except (OSError, ValueError, UpdateError, SessionPresentationStoreError) as exc:
            log.warning("Gemini completion receipt migration unavailable", error_type=type(exc).__name__)

    async def attach(self, writer, settings, version):
        if not isinstance(settings, dict) or not isinstance(settings.get("session_messages"), bool):
            await write_frame(writer, {"error": "scope"})
            return False
        environment = settings.get("environment")
        trusted_workspaces = settings.get("trusted_workspaces")
        if (not isinstance(environment, dict) or environment.keys() - WRAPPER_ENV_KEYS
                or any(not isinstance(value, str) or "\0" in value for value in environment.values())
                or sum(len(value) for value in environment.values()) > 131072
                or not isinstance(trusted_workspaces, str) or len(trusted_workspaces) > 131072
                or settings.get("profiles", {}) != self.machine._antigravity.labels
                or version != _attach_protocol(trusted_workspaces, self.machine._antigravity.labels)):
            await write_frame(writer, {"error": "scope"})
            return False
        async with self.attach_lock:
            if self.transport.writer is not None or self.machine._antigravity.admission_paused():
                await write_frame(writer, {"error": "occupied"})
                return False
            messages = self.machine._session_messages
            if settings["session_messages"] and messages is None:
                from cc_remote.wrapper.session_messages import SessionMessages

                messages = SessionMessages(self.machine, gemini_worker_state=self.message_state)
                try:
                    await messages.start()
                except BlockingIOError:
                    # The old in-process Wrapper may still hold the receiver.
                    await write_frame(writer, {"error": "occupied"})
                    return False
                self.machine._session_messages = messages
            if messages is not None:
                messages.set_enabled(settings["session_messages"])
            # Read the old owner only after its replacement can attach, so
            # completions produced between installation and takeover survive.
            await asyncio.to_thread(self._import_completion_receipts)
            self.environment = environment
            self.machine.cfg.antigravity_trusted_workspaces = trusted_workspaces
            # No events can precede the attach reply.
            self.transport.writer = writer
            self.view_epoch = None
            self.machine._antigravity_idle.last_sample = None
            await self.transport.write(writer, {"attached": True, "idle_sample": _IDLE_SAMPLE,
                                                "whole_fork": True, "turn_fork": True, "search_home": True})
        return True

    async def connection(self, reader, writer):
        try:
            if not same_user(writer):
                return
            async with asyncio.timeout(3):
                attach = await read_frame(reader)
                op = attach.get("op")
                version = attach.get("protocol")
                if (attach.get("machine") != self.machine.cfg.machine_id
                        or (op in {"status", "drain"} and version != GEMINI_CONTROL_VERSION)):
                    await write_frame(writer, {"error": "scope"})
                    return
                if op == "status":
                    await write_frame(writer, self.status())
                    return
                if op == "drain":
                    if self.drain_owner is not None or self.attach_lock.locked() or self.status()["busy"]:
                        await write_frame(writer, {"error": "busy"})
                        return
                    self.drain_owner = writer
                    self.machine._antigravity.draining = True
                    await write_frame(writer, {"draining": True,
                                              "state_dir": str(self.machine._antigravity.metadata.root.resolve())})
                elif op != "attach":
                    await write_frame(writer, {"error": "scope"})
                    return
                elif not await self.attach(writer, attach.get("runtime"), version):
                    return
            if self.drain_owner is writer:
                await reader.read(1)
                return
            while True:
                request = await read_frame(reader)
                if self.machine._antigravity.admission_paused():
                    await self.transport.write(writer, {"id": request.get("id"), "error": "draining"})
                    continue
                if len(self.commands) >= 128:
                    await self.transport.write(writer, {"id": request.get("id"), "error": "busy"})
                    continue
                task = asyncio.create_task(self.command(writer, request))
                self.commands.add(task)
                task.add_done_callback(self.commands.discard)
        except _DISCONNECT:
            pass
        finally:
            if self.drain_owner is writer:
                self.drain_owner = None
                self.machine._antigravity.draining = False
            if self.transport.writer is writer:
                self.transport.writer = None
                self.machine._antigravity_idle.last_sample = None
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()

    async def command(self, writer, request):
        identity = request.get("id")
        try:
            if request.get("op") == "idle_sample":
                result = await self.sample_idle(writer, request)
            elif request.get("op") == "list_sessions":
                result = [session.model_dump(mode="json") for session in await self.machine._antigravity.list_sessions()]
            elif request.get("op") == "check_media":
                await asyncio.to_thread(self._check_media, request.get("media_id"), request.get("owner_id"))
                result = True
            elif request.get("op") == "search_home":
                # Local socket only. The service owns the launched HOME and
                # deletion fences, including deletes initiated by other tabs.
                sid = request.get("sid")
                if self.transport.writer is not writer or not isinstance(sid, str) or not sid.startswith("agy@"):
                    raise ValueError("invalid search scope")
                account = self.machine._antigravity.account(sid)
                ctx = self.machine.sessions.get(sid)
                result = None
                if (sid not in account.deleted_sessions and not account.owner.opted_out()
                        and (not ctx or (ctx.engine == "antigravity" and not ctx.btw))):
                    result = str(account.history_home(ctx))
            elif request.get("op") == "session_cwd":
                sid = request.get("sid")
                if not isinstance(sid, str) or not sid.startswith("agy@"):
                    raise ValueError("not a Gemini session")
                result = await self.machine._antigravity.session_cwd(sid)
            else:
                result = await self.handle_command(local_message(request["command"]),
                                                   reliable=request.get("reliable") is True)
            frame = {"id": identity, "reply": result}
        except Exception as exc:
            log.warning("Gemini service request failed", error_type=type(exc).__name__)
            frame = {"id": identity, "error": "command"}
        await self.transport.write(writer, frame)

    async def sample_idle(self, writer, request):
        """Only the currently attached controller knows which views are live."""
        if self.transport.writer is not writer:
            raise ValueError("stale controller")
        observer = self.machine._antigravity_idle
        epoch, views = request["epoch"], request["views"]
        if epoch != self.view_epoch:
            self.view_epoch = epoch
            observer.last_sample = None
        observer.unknown_view_until = float("inf")
        if views is not None:
            if not isinstance(views, dict) or len(views) > _MAX_VIEWS:
                raise ValueError("invalid view snapshot")
            now = monotonic()
            for sid, remaining in views.items():
                if (not sid.startswith("agy@") or type(remaining) not in (int, float)
                        or not 0 <= remaining <= _VIEW_SECONDS):
                    raise ValueError("invalid view lease")
                ctx = self.machine.sessions.get(sid)
                if ctx and ctx.engine == "antigravity":
                    clock = ctx.idle_clock
                    # An expired lease still records a visit since the last
                    # acknowledged sample. Never count idle time across it.
                    clock.reset()
                    clock.viewed_until = max(clock.viewed_until, now + remaining)
            observer.unknown_view_until = 0
        sample = await observer.sample(self.machine)
        cache = self.machine._antigravity.cached_history
        sample["history"] = {
            **self.machine._history_scheduler.snapshot(),
            "native_entries": len(cache), "native_bytes": cache.bytes,
            "native_hits": self.machine._antigravity.history_cache_hits,
            "native_projections": self.machine._antigravity.history_projections,
        }
        return sample

    def _check_media(self, media_id, owner_id):
        store = self.machine.media_previews
        if store.get(media_id, owner_id).engine != "antigravity":
            raise FileNotFoundError("video unavailable")
        with store.open(media_id, owner_id)[0]:
            pass

    async def handle_command(self, cmd, *, reliable=False):
        if cmd.type == "hello" and cmd.role == "client":
            token = _REPLAY.set(True)
            try:
                await self.machine._handle_client_hello(cmd)
            finally:
                _REPLAY.reset(token)
            return []
        if not self.machine._antigravity.targets(cmd):
            raise ValueError("not a Gemini command")
        self.machine._antigravity_idle.observe_command(self.machine, cmd)
        if reliable:
            key = (cmd.client_id, cmd.cmd_id)
            if active := self.processing.get(key):
                await asyncio.shield(active)
            else:
                self.processing[key] = asyncio.current_task()
                try:
                    await self.machine._process_command(cmd)
                finally:
                    self.processing.pop(key, None)
            return []
        result = await self.machine._handle(cmd)
        responses = result if isinstance(result, (tuple, list)) else (result,)
        return [service_message(item) for item in responses if item is not None]

    async def close(self):
        writer = self.transport.writer
        self.transport.writer = None
        if writer:
            writer.transport.abort()
        for command in tuple(self.commands):
            command.cancel()
        await asyncio.gather(*self.commands, return_exceptions=True)
        if self.machine._session_messages:
            await self.machine._session_messages.close()
        await self.machine._command_scheduler.close()
        await self.machine._history_navigation.close()
        await self.machine._history_scheduler.close()
        await self.machine._antigravity.close()


class GeminiController:
    """Wrapper-side client for one independently supervised service."""

    def __init__(self, path, machine):
        self.path = Path(path).expanduser()
        self.machine = machine
        self.writer = None
        self.reader_task = None
        self.lock = asyncio.Lock()
        self.pending = {}
        self._login_guards: dict[tuple[str | None, str | None], ExitStack] = {}
        self.idle_supported = False
        self.fork_supported = False
        self.turn_fork_supported = False
        self.search_supported = False
        self.views = {}
        self.view_revision = 0
        self.reset_views()

    def reset_views(self):
        self.view_epoch = uuid4().hex
        self.view_known = False

    def observe_view(self, cmd):
        if cmd.type not in {"hello", "ping", "switch_session"}:
            return
        sid = getattr(cmd, "session_id", None) or getattr(cmd, "sid", None)
        if not sid:
            # The local unknown lease may expire before the next successful
            # sample. Break continuity for every session in the worker too.
            self.view_epoch = uuid4().hex
            return
        self.view_known = True
        if sid.startswith("agy@"):
            self.view_revision += 1
            now = monotonic()
            if sid not in self.views and len(self.views) >= _MAX_VIEWS:
                # Pruning may discard an unacknowledged visit.
                self.view_epoch = uuid4().hex
                self.views = {key: expiry for key, expiry in self.views.items() if expiry > now}
                if len(self.views) >= _MAX_VIEWS:
                    self.machine._antigravity_idle.unknown_view_until = now + _VIEW_SECONDS
                    return
            self.views[sid] = now + _VIEW_SECONDS

    async def sample_idle(self):
        # Never start a service, negotiate an upgrade or disrupt a foreground
        # request for telemetry. Legacy workers don't advertise this operation.
        if (not self.writer or self.writer.is_closing() or not self.idle_supported
                or self.lock.locked()):
            return {"observe_only": True, "unavailable": "no_sampler"}
        now = monotonic()
        known = (self.view_known and self.machine._antigravity_idle.unknown_view_until <= now
                 and getattr(self.machine.transport, "connected", True))
        epoch, revision, writer = self.view_epoch, self.view_revision, self.writer
        # Keep expired entries until their visit has reached this controller's
        # worker. A busy writer can skip an entire 90 s lease between samples.
        views = {sid: max(0, end - now) for sid, end in self.views.items()} if known else None
        try:
            result = await self.request({"op": "idle_sample", "epoch": epoch,
                                         "views": views}, timeout=3, passive=True)
        except BaseException:
            # The worker may already have advanced its last_sample.
            self.view_epoch = uuid4().hex
            raise
        if writer is not self.writer:
            return {"observe_only": True, "unavailable": "reconnected"}
        if epoch != self.view_epoch or revision != self.view_revision:
            return {"observe_only": True, "unavailable": "view_changed"}
        if views is not None:
            self.views = {sid: end for sid, end in self.views.items() if end > now}
        return result

    async def _connect(self):
        if self.reader_task is not None and not self.reader_task.done() and self.writer is not None:
            return
        writer = None
        try:
            validate_socket(self.path)
            settings = {
                "environment": {key: os.environ[key] for key in WRAPPER_ENV_KEYS if key in os.environ},
                "session_messages": self.machine.cfg.session_messages_enabled,
                "trusted_workspaces": self.machine.cfg.antigravity_trusted_workspaces,
            }
            profiles = self.machine._antigravity.labels
            if profiles:
                settings["profiles"] = profiles
            version = _attach_protocol(settings["trusted_workspaces"], profiles)
            async with asyncio.timeout(3):
                while True:
                    reader, writer = await asyncio.open_unix_connection(str(self.path))
                    if not same_user(writer):
                        raise ValueError("untrusted Gemini service process")
                    await write_frame(writer, {"op": "attach", "protocol": version,
                                              "machine": self.machine.cfg.machine_id, "runtime": settings})
                    reply = await read_frame(reader)
                    if reply.get("attached") is True:
                        break
                    if version == _GEMINI_PROFILE_VERSION and reply.get("error") == "scope":
                        raise AcpError("profile", "请更新本机 Gemini 服务并重新加载一致的多账号配置。")
                    if version == _GEMINI_TRUST_ALL_VERSION and reply.get("error") == "scope":
                        raise AcpError("service_workspace_trust",
                                       "本机 Gemini 服务拒绝了所有目录授权。请核对设备配置，旧版服务需用 --upgrade 更新。")
                    if reply.get("error") != "occupied":
                        raise ValueError("Gemini service configuration mismatch")
                    # During Wrapper replacement the service may not have
                    # observed EOF on the old controller yet. Retry only the
                    # attach handshake, before sending any command.
                    writer.close()
                    await writer.wait_closed()
                    await asyncio.sleep(0.1)
            self.idle_supported = reply.get("idle_sample") == _IDLE_SAMPLE
            self.fork_supported = reply.get("whole_fork") is True
            self.turn_fork_supported = reply.get("turn_fork") is True
            self.search_supported = reply.get("search_home") is True
            self.writer = writer
            self.reader_task = asyncio.create_task(self._read(reader, writer))
        except _DISCONNECT:
            raise AcpError("service", "无法连接本机 Gemini 服务。请检查服务状态和版本。") from None
        finally:
            if writer is not None and writer is not self.writer:
                writer.transport.abort()

    async def _read(self, reader, writer):
        disconnect = "本机 Gemini 服务连接中断。"
        try:
            while True:
                frame = await read_frame(reader)
                if "event" in frame:
                    event = local_message(frame["event"])
                    if isinstance(event, protocol.SessionList):
                        remember_catalog(self.machine, event)
                    elif isinstance(event, AntigravityAvailability) and self.machine._antigravity.profile_warning:
                        event.profile_warning = self.machine._antigravity.profile_warning
                    elif isinstance(event, FilePreview) and event.media_id:
                        event = self._register_media(event, frame.get("media_registration"))
                    elif isinstance(event, AntigravityAuthResult):
                        # The browser refreshes quota as soon as it sees the
                        # result, which can precede the worker's command reply.
                        if guard := self._login_guards.get((event.to, event.request_id)):
                            guard.close()
                        elif event.signed_in:
                            self.machine._antigravity.quota.invalidate()
                    await self.machine.transport.send(event)
                elif (future := self.pending.get(frame.get("id"))) and not future.done():
                    if "error" in frame:
                        message = ("Gemini 服务正在切换，请稍后重试。" if frame["error"] == "draining"
                                   else "本机 Gemini 服务未完成请求。")
                        future.set_exception(AcpError("service", message))
                    else:
                        future.set_result(frame["reply"])
        except _DISCONNECT:
            pass
        except AcpError as exc:
            disconnect = str(exc)
        finally:
            if self.writer is writer:
                self.writer = None
                for future in self.pending.values():
                    if not future.done():
                        future.set_exception(AcpError("service", disconnect, unknown=True))
            writer.transport.abort()

    def _register_media(self, event: FilePreview, registration) -> FilePreview:
        try:
            source = MediaRegistration.model_validate(registration)
            if source.media_id != event.media_id or source.sid != event.sid or not source.sid.startswith("agy@"):
                raise ValueError("video registration scope mismatch")
            self.machine.media_previews.register_gemini(source, lambda: self._check_media(source))
            return event
        except ValueError:
            return unavailable_media(event)

    async def _check_media(self, source: MediaRegistration) -> None:
        try:
            async with asyncio.timeout(5):
                if await self.request({"op": "check_media", "media_id": source.media_id,
                                       "owner_id": source.owner}) is True:
                    return
        except (AcpError, TimeoutError):
            pass
        raise FileNotFoundError("video unavailable")

    async def search_home(self, sid):
        home = await self.request({"op": "search_home", "sid": sid}, timeout=1, passive=True)
        if home is None:
            return None
        if not isinstance(home, str) or not Path(home).is_absolute():
            raise AcpError("service_protocol", "本机 Gemini 服务返回了无效的会话目录。")
        return Path(home)

    async def request(self, fields, *, timeout=90, passive=False):
        key = uuid4().hex
        future = asyncio.get_running_loop().create_future()
        writer = None
        try:
            async with self.lock:
                if not passive:
                    await self._connect()
                elif not self.writer or self.writer.is_closing():
                    raise AcpError("service", "本机 Gemini 服务暂未连接。")
                elif fields.get("op") == "search_home":
                    # Check the capabilities of this exact connection, without
                    # starting or reconnecting the service for a search.
                    if not self.search_supported:
                        raise AcpError("search_upgrade", "请升级本机 Gemini 服务后再搜索消息。")
                elif not self.idle_supported:
                    raise AcpError("service", "Gemini 空闲观察暂不可用。")
                command = fields.get("command", {})
                if command.get("type") == "fork_session" and (
                        not self.fork_supported or
                        (command.get("last_turn_id") is not None and not self.turn_fork_supported)):
                    raise AcpError("fork_upgrade", "请先升级这台设备的 Gemini 服务，再派生会话。")
                writer = self.writer
                self.pending[key] = future
                async with asyncio.timeout(0.1 if passive else 5):
                    await write_frame(writer, {"id": key, **fields})
            return await asyncio.wait_for(future, timeout)
        except _DISCONNECT:
            if not passive and writer is not None and self.writer is writer:
                writer.transport.abort()
            raise AcpError("service", "本机 Gemini 服务响应中断。", unknown=True) from None
        finally:
            release_reply(self.pending, key, future)

    async def _request_command(self, cmd, *, reliable=False):
        # Old services intentionally ignore additive fields. A stale browser
        # selection must never turn into a request against the default account.
        requested = getattr(cmd, "antigravity_profile_id", None)
        sid = self.machine._antigravity.sid(cmd)
        if requested or (sid and sid.startswith("agy@") and sid.count("@") > 1):
            self.machine._antigravity.account(sid, requested)
        payload = {"command": service_message(cmd)}
        if reliable:
            payload["reliable"] = True
        is_auth = cmd.type == "antigravity_auth"
        timeout = 310 if is_auth else 90
        key = (cmd.client_id, cmd.cmd_id) if is_auth and cmd.method else None
        with ExitStack() as guard:
            if key is not None and key not in self._login_guards:
                guard.enter_context(self.machine._antigravity.quota.account_change())
                if cmd.client_id and cmd.cmd_id:
                    self._login_guards[key] = guard
            try:
                return await self.request(payload, timeout=timeout)
            finally:
                if key is not None and self._login_guards.get(key) is guard:
                    del self._login_guards[key]

    async def call(self, cmd):
        reply = await self._request_command(cmd)
        events = [local_message(raw) for raw in reply]
        return [unavailable_media(event) if isinstance(event, FilePreview) and event.media_id
                and self.machine.media_previews.gemini_registration(event.media_id) is None else event
                for event in events]

    async def list_sessions(self):
        return [SessionInfo.model_validate(row, extra="ignore")
                for row in await self.request({"op": "list_sessions"})]

    async def session_cwd(self, sid):
        return await self.request({"op": "session_cwd", "sid": sid})

    async def dispatch(self, cmd):
        try:
            values = await self.call(cmd)
            return None if not values else values[0] if len(values) == 1 else tuple(values)
        except AcpError as exc:
            return await self.machine._antigravity.error(cmd, exc)

    async def process(self, cmd):
        try:
            await self._request_command(cmd, reliable=True)
        except AcpError as exc:
            await self.machine._antigravity.error(cmd, exc)
            if not exc.unknown:
                await self.machine._send_command_ack(cmd.client_id, cmd.cmd_id)

    async def replay(self, hello):
        try:
            await self.call(hello)
        except AcpError as exc:
            if hello.discover_engines:
                await self.machine.transport.send(AntigravityAvailability(
                    enabled=False, to=hello.client_id, route_id=hello.route_id,
                    profile_warning=str(exc) if exc.code == "profile" else self.machine._antigravity.profile_warning))

    async def close(self):
        if self.writer:
            self.writer.transport.abort()
        if self.reader_task:
            self.reader_task.cancel()
            await asyncio.gather(self.reader_task, return_exceptions=True)


async def serve(directory: Path, *, wrapper_state: Path | None = None, machine_id: str | None = None,
                cwd: str | None = None):
    from cc_remote.config import WrapperConfig, valid_machine_id
    from cc_remote.wrapper.machine import WrapperMachine

    private_directory(directory)
    path = directory / _SOCKET
    if len(os.fsencode(path)) > 103:
        raise ValueError("Gemini service socket path is too long")
    lock_fd = os.open(directory / "service.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if path.exists() or path.is_symlink():
            info = path.lstat()
            if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
                raise PermissionError("Refusing to replace an unrelated service socket")
            path.unlink()
        cfg = WrapperConfig()
        cfg.state_dir = (wrapper_state or cfg.state_dir).expanduser().resolve()
        if machine_id is not None:
            if not valid_machine_id(machine_id):
                raise ValueError("invalid Gemini device id")
            cfg.machine_id = machine_id
        if cwd is not None:
            cfg.cc_cwd = cwd
        if cfg.state_dir.resolve() == directory.resolve():
            raise ValueError("Gemini requires a dedicated service state directory")
        cfg.antigravity_owner_state_dir = cfg.state_dir
        cfg.state_dir = directory
        cfg.antigravity_service_socket = ""
        cfg.session_messages_enabled = False
        transport = ServiceTransport()
        machine = WrapperMachine(cfg, transport)
        machine._antigravity.install_fence = directory / GEMINI_SWITCH_FENCE
        service = GeminiService(machine, transport, message_state=cfg.antigravity_owner_state_dir)
        machine._antigravity.launch_factory = lambda: AntigravityLaunch.require_local(
            wrapper_environment=service.environment)
        try:
            server = await asyncio.start_unix_server(service.connection, str(path))
            try:
                path.chmod(0o600)
                stopped = asyncio.Event()
                loop = asyncio.get_running_loop()
                for signum in (signal.SIGTERM, signal.SIGINT):
                    loop.add_signal_handler(signum, stopped.set)
                await service.follow_resource_profile(stopped)
            finally:
                server.close()
                await server.wait_closed()
        finally:
            await service.close()
            path.unlink(missing_ok=True)
    finally:
        os.close(lock_fd)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--wrapper-state-dir", type=Path)
    parser.add_argument("--machine-id")
    parser.add_argument("--cwd")
    args = parser.parse_args()
    asyncio.run(serve(args.state_dir.expanduser().absolute(), wrapper_state=args.wrapper_state_dir,
                      machine_id=args.machine_id, cwd=args.cwd))


if __name__ == "__main__":
    main()
