"""Bounded, browser-owned DSH subscriptions. Only public projections leave the Host."""
import asyncio
import json
from contextlib import aclosing
import time

from cc_remote.protocol import DshItem, DshReadResult
from cc_remote.wrapper.dsh_client import DshError, TESTED_DSH_VERSION, native_session_id
from cc_remote.wrapper.dsh_terminal import terminal_items


async def current_host(client):
    if await client.host_version() != TESTED_DSH_VERSION or not client.generation:
        raise DshError("unsupported", "此功能需要新版 DSH。")
    return client.generation


async def first(client, name, args=None):
    try:
        async with asyncio.timeout(6), aclosing(client.stream(name, args or {})) as stream:
            frame = await anext(stream, None)
            if frame is None:
                raise DshError("unavailable", "DSH 暂未提供此功能。")
            return frame
    except TimeoutError:
        raise DshError("timeout", "读取 DSH 数据超时，请稍后重试。") from None


class DshWatch:
    def __init__(self, runtime):
        self.runtime = runtime
        self.tasks = {}
        self.deadlines = {}
        self.slots = {}
        self.questions = {}
        self.listeners = {}

    def stop_session(self, sid):
        for key, task in list(self.tasks.items()):
            if key[1] == sid:
                task.cancel()
                self.remove(key, task)

    async def stop_request(self, cmd):
        # A component may unmount after archiveUnused has already removed the
        # side ID. A release targets only the sender's local lease, never DSH.
        if (cmd.type != "read_dsh" or cmd.kind != "diagnostics" or not cmd.client_id
                or cmd.target_sid or not cmd.query.startswith("{")):
            return None
        try:
            body = json.loads(cmd.query)
        except (ValueError, RecursionError):
            return None
        if (not isinstance(body, dict) or body.keys() != {"lease", "stop"}
                or body["stop"] is not True or not isinstance(body["lease"], str)):
            return None
        await self.request(cmd, body)
        result = DshReadResult(sid=cmd.sid, to=cmd.client_id, owner_id=cmd.owner_id,
                               request_id=cmd.cmd_id, kind=cmd.kind)
        await self.runtime.machine.transport.send(result)
        return result

    def changed(self, sid):
        for event in self.listeners.get(sid, ()):
            event.set()

    async def close(self):
        tasks = list(self.tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.tasks.clear()
        self.deadlines.clear()
        self.slots.clear()
        self.questions.clear()

    def remove(self, key, task):
        if self.tasks.get(key) is task:
            self.tasks.pop(key)
            self.deadlines.pop(key, None)
            self.slots.pop(key, None)

    async def request(self, cmd, query):
        if not cmd.client_id or not isinstance(query, dict):
            raise ValueError
        owner = (cmd.client_id, cmd.sid)
        if "watch" not in query:
            key = (*owner, query["lease"])
            task = self.tasks.get(key)
            if query.get("stop") is True:
                if task:
                    task.cancel()
            elif task and not task.done():
                # Passive watches such as a held question may not receive
                # another frame after a Host change. Retire them at heartbeat.
                if self.slots[key][1] != self.runtime.client.generation:
                    task.cancel()
                    raise DshError("expired", "DSH 订阅已结束。")
                self.deadlines[key] = time.monotonic() + 50
            else:
                raise DshError("expired", "DSH 订阅已结束。")
            return False
        client = self.runtime.client
        generation = await current_host(client)
        key = (*owner, cmd.cmd_id)
        if key in self.tasks and not self.tasks[key].done():
            self.deadlines[key] = time.monotonic() + 50
            return True
        # One mounted panel keeps its slot across transport reconnects. A late
        # stop still addresses only the retired command ID.
        slot = query.get("slot")
        if slot is not None:
            if not isinstance(slot, str) or not 1 <= len(slot) <= 64:
                raise ValueError
            for old, (token, _) in list(self.slots.items()):
                if old[:2] == owner and token == slot:
                    task = self.tasks[old]
                    task.cancel()
                    self.remove(old, task)
        if len(self.tasks) >= 48 or sum(k[0] == cmd.client_id for k in self.tasks) >= 10:
            raise DshError("limit", "DSH 订阅过多，请关闭其他面板。")
        task = asyncio.create_task(self.run(cmd, query, client, generation, key))
        self.tasks[key] = task
        self.slots[key] = (slot, generation)
        self.deadlines[key] = time.monotonic() + 50
        task.add_done_callback(lambda done: self.remove(key, done))
        return True

    async def run(self, cmd, query, client, generation, key):
        async def send(items, *, error=None, more=True):
            if error is None and (generation != client.generation or client is not self.runtime.client):
                raise DshError("disconnected", "DSH 连接已变化。")
            await self.runtime.machine.transport.send(DshReadResult(
                sid=cmd.sid, to=cmd.client_id, request_id=cmd.cmd_id, kind=cmd.kind,
                items=items, has_more=more, available=error is None, error=error))

        owner = asyncio.current_task()

        async def expire():
            while self.tasks.get(key) is owner:
                remaining = self.deadlines[key] - time.monotonic()
                if remaining <= 0:
                    owner.cancel()
                    return
                await asyncio.sleep(remaining)

        watchdog = asyncio.create_task(expire())
        try:
            try:
                async with aclosing(self.observe(cmd, query, client)) as stream:
                    async for items in stream:
                        await send(items)
                await send([], more=False, error=None if query["watch"] == "question" else "订阅已结束")
            except (DshError, KeyError, TypeError, AttributeError, ValueError, OSError) as exc:
                retry = (generation != client.generation or client is not self.runtime.client
                         or isinstance(exc, OSError) or isinstance(exc, DshError) and exc.code in {
                             "disconnected", "timeout", "stream_limit", "stream_overflow", "request_failed"})
                await send([], error="连接已中断，正在恢复订阅。" if retry else "DSH 实时订阅不可用，请刷新确认。", more=False)
        except (DshError, ConnectionError):
            pass
        finally:
            watchdog.cancel()
            await asyncio.gather(watchdog, return_exceptions=True)

    async def observe(self, cmd, query, client):
        watch = query["watch"]
        native = native_session_id(cmd.sid)
        if watch == "answers":
            from cc_remote.wrapper.dsh_questions import cards
            changed = asyncio.Event()
            listeners = self.listeners.setdefault(cmd.sid, set())
            listeners.add(changed)
            try:
                while True:
                    changed.clear()
                    yield await cards(client, cmd.sid)
                    await changed.wait()
                    await asyncio.sleep(.08)
            finally:
                listeners.discard(changed)
                if not listeners:
                    self.listeners.pop(cmd.sid, None)
        if watch == "question":
            clock = self.questions.get((cmd.sid, query.get("ask")))
            if clock:
                async with aclosing(clock.observe(client, cmd.client_id)) as stream:
                    async for item in stream:
                        yield [item]
            return
        if watch == "files":
            from cc_remote.wrapper.dsh_workspace import watch_path
            path = await watch_path(client, cmd.sid, query)
            endpoint, args = "workspaceFiles/changes", {"workspaceFileScopeId": native, "path": path}
        elif watch == "terminals":
            endpoint, args = "terminal/watch", {"sessionId": native}
        elif watch == "plugins":
            endpoint, args = "pluginEvents/follow", {}
        elif watch == "mcp":
            endpoint, args = "mcpManager/watch", {}
        elif watch == "connectors":
            endpoint, args = "connectors/watchServers", {}
        else:
            raise ValueError
        async with aclosing(client.stream(endpoint, args)) as stream:
            async for frame in stream:
                if watch == "terminals":
                    yield terminal_items(frame)
                elif watch in {"mcp", "connectors"}:
                    from cc_remote.wrapper.dsh_connectors import server_items
                    yield server_items(watch, frame)
                elif watch == "files":
                    change = frame.get("change") or {}
                    yield [DshItem(id="file", state="missing" if change.get("absent") else frame["kind"])]
                elif frame.get("type") in {"baseline", "graph", "rebuilt"}:
                    # graph includes native configuration. Only emit invalidations.
                    yield [DshItem(id="plugins", state=frame["type"])]
