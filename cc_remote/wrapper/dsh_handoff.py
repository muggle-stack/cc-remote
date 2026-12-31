"""Opt-in, per-session routing between a Desktop Host and a private Web owner.

Only one runtime follows a given ordinary session. Web owns only the Agents
created through its private plugin. Switches never replay a browser action.
"""
from __future__ import annotations

import asyncio
from collections import Counter
from contextlib import aclosing, contextmanager
import json
from pathlib import Path

from cc_remote.log import logger
from cc_remote.wrapper.command_router import UNHANDLED_COMMAND
from cc_remote.wrapper.dsh_client import (
    DshClient, DshDesktop, DshError, native_session_id, wire_session_id,
)
from cc_remote.wrapper.dsh_runtime import DshRuntime

log = logger("dsh_handoff")


def switching():
    return DshError("handoff", "DSH 正在交接此会话，请同步完成后重试。")


class WebOwner(DshClient):
    """Session ownership travels only on a private same-user local socket."""

    def __init__(self, socket, router):
        super().__init__(socket)
        self.router = router

    async def control(self, op, *, generation=None, **fields):
        peer = await self._connection()
        if generation is not None and generation != peer.generation:
            raise switching()
        request = json.dumps({"op": op, **fields}, ensure_ascii=False).encode()
        if len(request) > 16384:
            raise DshError("invalid_request", "DSH 会话参数过长。")
        sent = False
        try:
            async with asyncio.timeout(12), self.connection.channel(limit=65536) as (login, reader, writer):
                if login != peer.local_login or peer is not self._peer:
                    raise switching()
                writer.write(request + b"\n")
                sent = True
                await writer.drain()
                result = json.loads(await reader.readline())
                if not isinstance(result, dict) or not isinstance(result.get("status"), str):
                    raise ValueError
                if peer is not self._peer:
                    raise ValueError
                return result
        except DshError:
            raise
        except (OSError, ValueError, RecursionError, RuntimeError):
            if sent and op in {"create", "resume"}:
                self.router.web_generation = None
            raise DshError("handoff_unavailable", "无法确认 Web Host 的会话归属，请检查本机交接插件。",
                           outcome_unknown=sent and op in {"release", "create"}) from None

    async def ownership(self):
        result = await self.control("owners")
        ids = result.get("ids")
        if result["status"] != "owners" or not isinstance(ids, list) or len(ids) > 256 or not all(
                isinstance(native, str) for native in ids):
            raise DshError("handoff_unavailable", "DSH Web Host 交接插件版本不兼容。")
        return {wire_session_id(native) for native in ids}

    async def claim(self, native=None, *, create=None, generation=None):
        if create is not None:
            result = await self.control("create", create=create, generation=generation)
        else:
            sid = wire_session_id(native)
            # Native side chats/subagents have their own lifecycle and ACL.
            if sid in self.router.sidechats.check():
                self.router.foreign.add(sid)
                return native
            if self.router.owner(sid) is not self.router.web or self.router.blocked(sid):
                raise switching()
            result = await self.control("resume", sid=native, generation=generation)
        if result["status"] == "foreign" and create is None:
            # Already resident in this same Host but created by a different
            # owner. We can use its ordinary API, never dispose its Agent.
            self.router.foreign.add(sid)
            return native
        if result["status"] == "held":
            raise DshError("session/writer-held", "另一 DSH 进程仍在使用此会话，请稍后重试。")
        if (result["status"] != "owned" or not isinstance(result.get("sid"), str)
                or (native and native != result["sid"])):
            if create is not None:
                self.router.web_generation = None
            raise DshError("handoff_unavailable", "DSH 未能接管此会话，请检查工作区和预设。",
                           outcome_unknown=create is not None)
        sid = wire_session_id(result.get("sid"))
        self.router.foreign.discard(sid)
        self.router.claimed.add(sid)
        self.router.bind(sid, self.router.web)
        return result["sid"]

    async def rpc(self, endpoint, args=None, *, generation=None):
        # Claim before native APIs implicitly resume an Agent and discard
        # its disposer. Passive history, follow and listing stay passive.
        if generation is not None and generation != self.generation:
            raise switching()
        values = args or {}
        if endpoint == "session/create":
            return {"sessionId": await self.claim(create=values["request"], generation=generation)}
        if endpoint in {"session/prompt", "session/rename", "session/selectModel", "commands/execute",
                        "fileUploads/upload", "agentPresets/select", "goals/create", "goals/resume",
                        "goals/edit", "goals/pause", "goals/complete", "goals/clear", "actionCards/act",
                        "agentTeams/setEnabled", "commands/list"}:
            native = values.get("agentId") or values.get("request", {}).get("sessionId")
            if native:
                generation = generation or (await self._connection()).generation
                await self.claim(native, generation=generation)
        return await super().rpc(endpoint, args, generation=generation)


class DshHandoff:
    """One Wrapper, two isolated API peers and a single owner per session."""

    def __init__(self, machine):
        self.machine = machine
        desktop = DshDesktop(Path(machine.cfg.dsh_desktop_socket))
        socket = DshDesktop(Path(machine.cfg.dsh_handoff_socket))
        self.authority = desktop.origin
        self.desktop = DshRuntime(machine, DshClient(desktop), handoff=self)
        self.web = DshRuntime(machine, WebOwner(socket, self), handoff=self)
        self._pin_version(machine.cfg.dsh_handoff_version)
        self.version_conflict = False
        # Same journal and owner-scoped sidechat index across both transports.
        self.sidechats = self.desktop.sidechats
        self.web.sidechats.rows = self.sidechats.rows
        self.web.sidechats.lock = self.sidechats.lock
        self.web.context_lock = self.desktop.context_lock
        # Historical details/attachments already advertised to a browser
        # must still resolve after the same native session changes Host.
        for name in ("history_pages", "agent_pages", "agent_links", "history_cursors", "fork_boundaries", "image_refs"):
            setattr(self.web, name, getattr(self.desktop, name))
        self.primary = self.desktop
        self.routes = {}
        self.claimed = set()
        self.foreign = set()
        self.moving = set()
        self.returning: dict[str, int] = {}
        self.active = Counter()
        self.lock = asyncio.Lock()
        self.monitor = None
        self.initialized = False
        self.web_generation = None
        self.closed = False

    def _pin_version(self, version):
        self.desktop.client.expected_version = self.web.client.expected_version = version

    def targets(self, cmd):
        return self.desktop.targets(cmd)

    def owner(self, sid):
        return self.routes.get(sid, self.primary)

    def blocked(self, sid):
        return sid in self.moving or sid in self.returning

    def bind(self, sid, runtime):
        self.routes[sid] = runtime

    def session_client(self, sid):
        return self.owner(sid).client

    def start(self):
        # Recover plugin-owned Agents even when the Wrapper was restarted
        # and no browser has opened the DSH tab since then.
        if not self.closed and not self.monitor:
            self.monitor = asyncio.create_task(self._watch(), name="dsh-handoff")

    async def connection(self):
        if self.closed:
            raise DshError("closed", "DSH 连接已关闭。")
        if not self.initialized:
            async with self.lock:
                if not self.initialized:
                    await self.reconcile()
                    self.initialized = True
                    self.start()
        primary = self.primary
        primary.client.check_version(await primary.client.host_version())
        return await primary.connection()

    async def _watch(self):
        while not self.closed:
            try:
                if self.initialized:
                    await asyncio.sleep(1)
                async with self.lock:
                    await self.reconcile()
                    self.initialized = True
            except Exception as exc:
                # Fail closed on a malformed socket, wrong user, incompatible
                # metadata or transient I/O. Only confirmed absence is an exit.
                log.warning("DSH handoff postponed", error_type=type(exc).__name__,
                            code=getattr(exc, "code", None))
                await asyncio.sleep(2)

    async def reconcile(self):
        paths = self.desktop.client.connection.path, self.web.client.connection.path
        if not all(p.is_absolute() for p in paths) or paths[0] == paths[1]:
            raise DshError("invalid_connection", "自动交接需要两个不同的 DSH 本机套接字。")
        try:
            version = await self.desktop.client.host_version()
            self.desktop.client.check_version(version)
            target = self.desktop
        except DshError as exc:
            if exc.code != "desktop_offline":
                raise
            target = self.web
        web = self.web.client
        owned = None
        if not self.web_generation or self.web_generation != web.generation or target is not self.primary:
            try:
                owned = await web.ownership()
            except DshError as exc:
                if target is self.web:
                    if exc.code == "desktop_offline":
                        raise DshError("handoff_unavailable", "DSH 桌面端和 Web Host 均未连接。") from None
                    raise
                if exc.code == "desktop_offline":
                    if self.web_generation:
                        await self.web.host_stopped()
                    self.claimed.clear()
                    self.foreign.clear()
                    self.web_generation = None
                elif (self.claimed or self.returning
                      or exc.code not in {"disconnected", "handoff_unavailable"}):
                    raise
                else:
                    self.web_generation = None
        if target is self.web:
            version = await web.host_version()
            web.check_version(version)
        elif owned is not None or self.web_generation:
            if await web.host_version() != version:
                # An unregistered socket pair has no trusted version on its
                # first poll. Losing either side cannot resolve a conflict.
                self.version_conflict = web.expected_version is None
                raise DshError("version_mismatch", "DSH 桌面端与 Web Host 版本不同，已暂停交接。")
            self.version_conflict = False
        if self.version_conflict:
            raise DshError("version_mismatch", "请确认两个 DSH Host 版本一致后重试。")
        self._pin_version(version)
        if owned is not None:
            if web.generation != self.web_generation:
                self.foreign.clear()
            else:
                # A claim can finish while the ownership snapshot is in flight.
                owned.update(self.claimed)
            self.web_generation = web.generation
            self.claimed = owned
            for sid in owned:
                self.routes.setdefault(sid, self.web)
        if self.active[None]:
            return
        if target is not self.primary:
            if target is self.web:
                await self.desktop.host_stopped()
            self.primary = target
            await target.invalidate()
        await target.connection()
        if self.claimed:
            await self.web.connection()
        for sid, source in list(self.routes.items()):
            if (sid not in self.machine.sessions and sid not in self.claimed
                    and sid not in self.returning and not self.active[sid]):
                self.routes.pop(sid, None)
                self.foreign.discard(sid)
                continue
            if (source is target and sid not in self.returning) or self.active[sid] or sid in self.foreign:
                continue
            ctx = self.machine.sessions.get(sid)
            if ctx and ctx.query_lock.locked():
                continue
            if target is self.desktop and ctx and source.client.generation and (
                    ctx.pending_asks or ctx.queued_queries or ctx.queued_query_lock.locked()
                    or ctx.state != "idle" or any(j.status in {"running", "stopping"} for j in ctx.sdk.state.jobs)
                    or any(a.sid == sid for a in source.features.terminals.attachments.values())):
                continue
            self.moving.add(sid)
            try:
                if target is self.desktop and (sid in self.claimed or sid in self.returning):
                    if not await self._return(sid, ctx):
                        continue
                await self._switch(sid, ctx, source, target)
                self.returning.pop(sid, None)
            except (DshError, StopAsyncIteration, TimeoutError) as exc:
                log.debug("DSH handoff deferred", code=getattr(exc, "code", type(exc).__name__))
            finally:
                self.moving.discard(sid)

    async def _release(self, sid, native, request):
        web, desktop = self.web.client, self.desktop.client
        generation = web.generation
        status = await web.rpc("session/state", request)
        cursor = status.get("cursor")
        if (type(cursor) is not int or type(status.get("active")) is not bool
                or status.get("running") is not False
                or status.get("queue") != [] or status.get("pendingInput")):
            return False
        if not status.get("active"):
            # An interrupted dispose can complete after the socket timed out.
            # Do not send another release or assume a stale receipt is current.
            if sid in await web.ownership():
                return False
            self.claimed.discard(sid)
            self.returning[sid] = cursor
            return True
        children = await web.list_subagents(sid)
        if any(child["activity"] == "running" for child in children["entries"]):
            return False
        await desktop.check_session(sid)
        visible = await desktop.rpc("session/state", request)
        if visible.get("cursor") != cursor:
            return False
        try:
            result = await web.control("release", sid=native, generation=generation)
        except DshError as exc:
            if not exc.outcome_unknown:
                raise
            # A lost reply is not evidence that the old Agent was disposed.
            # Recheck ownership before attempting any activation.
        else:
            if result["status"] not in {"released", "absent"}:
                return False
            self.claimed.discard(sid)
        self.returning[sid] = cursor
        return True

    async def _return(self, sid, ctx):
        """Keep writes paused across a lost release ACK or failed activation."""
        native = native_session_id(sid)
        request = {"request": {"sessionId": native}}
        desktop = self.desktop.client
        if sid not in self.returning:
            if not await self._release(sid, native, request):
                return False
            if ctx:
                await self._pause(ctx, self.web)
        if sid in self.claimed:
            if sid in await self.web.client.ownership():
                # The Web Agent survived. Restore its follow before retrying.
                await self._switch(sid, ctx, self.web, self.web)
                self.returning.pop(sid, None)
                return False
            self.claimed.discard(sid)
        await desktop.check_session(sid)
        generation = desktop.generation
        # A snapshot precedes activation. Require a live destination Agent
        # at the observed cursor. Never retry the original user action.
        frames = desktop.stream("session/follow", {"request": {
            "address": {"kind": "session", "sessionId": native}, "activate": True, "maxMessages": 1}})
        async with asyncio.timeout(5), aclosing(frames):
            await anext(frames)
            for _ in range(30):
                current = await desktop.rpc("session/state", request)
                if generation != desktop.generation:
                    raise switching()
                if current.get("active") and current.get("cursor", -1) >= self.returning[sid]:
                    return True
                await asyncio.sleep(.05)
        return False

    async def _pause(self, ctx, source):
        source.features.watch.stop_session(ctx.key)
        await ctx.sdk.disconnect()
        ctx.sdk.ready.clear()
        ctx.sdk.state.connected = False
        await self.machine._set_session_control(ctx, control_mode="remote", write_state="read_only",
                                                terminal_attached=False, reason="DSH 正在同步会话…")

    async def _switch(self, sid, ctx, source, target):
        if ctx is None or self.machine.sessions.get(sid) is not ctx:
            if sid in self.claimed:
                self.bind(sid, self.web)
            else:
                self.routes.pop(sid, None)
            return
        if ctx.sdk.watch or ctx.sdk.jobs_watch or sid not in self.returning:
            await self._pause(ctx, source)
        ctx.sdk.projection_seqs.clear()
        ctx.sdk.goal_activation = None
        ctx.sdk.goal_epoch += 1
        self.bind(sid, target)
        ctx.sdk.jobs_watch = asyncio.create_task(target._job_watch(ctx))
        target.start_follow(ctx)

    async def catalog(self, runtime, rows):
        if runtime is self.desktop and self.claimed:
            # A failed ancillary list must not hide healthy Desktop sessions.
            try:
                other = await self.web.client.list_sessions()
            except DshError:
                return rows
            result = {r["sessionId"]: r for r in rows}
            result.update((r["sessionId"], r) for r in other if wire_session_id(r["sessionId"]) in self.claimed)
            return list(result.values())
        return rows

    @contextmanager
    def _using(self, sid):
        if self.blocked(sid):
            raise switching()
        self.active[sid] += 1
        try:
            yield self.owner(sid)
        finally:
            self.active[sid] -= 1
            if not self.active[sid]:
                del self.active[sid]

    async def dispatch(self, cmd):
        if not self.targets(cmd):
            return UNHANDLED_COMMAND
        sid = getattr(cmd, "session_id", None) or getattr(cmd, "sid", None)
        if sid is None and getattr(cmd, "engine", None) is None:
            sid = getattr(self.machine._focused_ctx(), "key", None)
        try:
            await self.connection()
            with self._using(sid) as runtime:
                return await runtime.dispatch(cmd)
        except DshError as exc:
            return await self.owner(sid).error(cmd, exc)

    async def query(self, ctx, cmd, *, launch_receipt=None):
        try:
            await self.connection()
            with self._using(ctx.key) as runtime:
                return await runtime.query(ctx, cmd, launch_receipt=launch_receipt)
        except DshError as exc:
            if launch_receipt and not launch_receipt.done():
                launch_receipt.set_result(False)
            return await self.owner(ctx.key).error(cmd, exc)

    async def session_cwd(self, sid):
        return await self.owner(sid).session_cwd(sid)

    async def handle_get_history(self, cmd, **options):
        return await self.owner(cmd.session_id).handle_get_history(cmd, **options)

    async def handle_get_history_image(self, cmd, **options):
        return await self.owner(cmd.session_id).handle_get_history_image(cmd, **options)

    async def navigation_archive(self, sid):
        return await self.owner(sid).navigation_archive(sid)

    async def close(self):
        self.closed = True
        if self.monitor:
            self.monitor.cancel()
            await asyncio.gather(self.monitor, return_exceptions=True)
        await asyncio.gather(self.desktop.close(), self.web.close())
