"""SDK-shaped controller for the private persistent service."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import dataclasses
import os
from uuid import uuid4

from cc_remote.claude_steering import ClaudeSteerRejected
from cc_remote.log import logger
from cc_remote.rpc_reply import release_reply

from .wire import ControllerLeaseConflict, decode_sdk, encode_sdk, read_frame, write_frame

log = logger("cc_remote.claude_service.client")

CONTROLLER_LEASE_WAIT_SECONDS = 5.0
CONTROLLER_LEASE_RETRY_DELAY = 0.1

callback_identity: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "claude_service_callback", default=None)


def service_owner_exited(identity) -> bool:
    """Prove an exact local owner exited; an unreadable PID is not proof."""
    if identity is None:
        return False
    from cc_remote.wrapper.process_scan import process_identity

    current = process_identity(identity.pid)
    if current is not None:
        return current != identity
    try:
        os.kill(identity.pid, 0)
    except ProcessLookupError:
        return True
    except OSError:
        pass
    return False


class Connection:
    def __init__(self, socket_path: str):
        self.socket_path = os.path.expanduser(socket_path)
        self.reader = None
        self.writer = None
        self.task = None
        self.lock = asyncio.Lock()
        self.pending: dict[str, asyncio.Future] = {}

    async def connect(self) -> None:
        self.reader, self.writer = await asyncio.open_unix_connection(self.socket_path)
        self.task = asyncio.create_task(self._read())

    async def _read(self) -> None:
        try:
            while True:
                reply = await read_frame(self.reader)
                future = self.pending.get(reply.get("id"))
                if future is not None and not future.done():
                    if "error" in reply:
                        error_type = TimeoutError if reply.get("timeout") else RuntimeError
                        if reply["error"] == "ControllerLeaseConflict":
                            error_type = ControllerLeaseConflict
                        future.set_exception(error_type("Claude service: " + reply["error"]))
                    else:
                        future.set_result(reply.get("result"))
        except (asyncio.IncompleteReadError, ConnectionError, ValueError):
            pass
        finally:
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(ConnectionError("Claude service connection closed"))

    async def call(self, method: str, params: dict | None = None, *, request_id=None, timeout=90):
        if self.task is None or self.task.done():
            raise ConnectionError("Claude service is not connected")
        key = request_id or uuid4().hex
        future = asyncio.get_running_loop().create_future()
        self.pending[key] = future
        try:
            async with self.lock:
                if not future.done():
                    await write_frame(self.writer, {"id": key, "method": method, "params": params or {}})
            return await asyncio.wait_for(future, timeout)
        finally:
            release_reply(self.pending, key, future)

    async def disconnect(self) -> None:
        if self.writer is not None:
            self.writer.close()
            with contextlib.suppress(ConnectionError):
                await self.writer.wait_closed()
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)


async def upgrade_inventory(socket_path: str) -> tuple[dict, list]:
    """Inspect workers without taking a controller lease or sending a turn."""
    connection = Connection(socket_path)
    try:
        async with asyncio.timeout(3):
            await connection.connect()
            hello = await connection.call("hello")
            workers = await connection.call("list")
            return hello, workers
    finally:
        await connection.disconnect()


def worker_busy_for_upgrade(worker: dict) -> bool:
    return (
        worker["turn"] is not None
        or worker.get("process_work_pending") is True
        or worker["head"] != worker["after"]
        or bool(worker.get("pending_steers"))
        or bool(worker.get("callbacks_pending"))
        or any(seed["data"].get("subtype") == "task_started" for seed in worker["task_seeds"])
    )


def options_payload(options) -> dict:
    # Callables and live MCP objects stay in their owning processes. Provider
    # environment goes over the same-user socket only, never to disk/relay/log.
    omitted = {"can_use_tool", "stderr", "debug_stderr", "mcp_servers"}
    if options.hooks or options.session_store:
        raise ValueError("custom SDK hooks/session stores require a service adapter")
    result = {
        field.name: encode_sdk(getattr(options, field.name))
        for field in dataclasses.fields(options) if field.name not in omitted
    }
    servers = options.mcp_servers
    if isinstance(servers, dict):
        result["mcp_servers"] = {
            name: encode_sdk({key: value for key, value in config.items() if key != "instance"})
            for name, config in servers.items()
        }
    else:
        result["mcp_servers"] = encode_sdk(servers)
    return result


class RemoteClient:
    def __init__(self, socket_path, *, options, metadata, isolated=False,
                 previous_owner_identity=None, user_dialog_callback=None):
        self.connection = Connection(socket_path)
        self.options = options
        self.metadata = metadata
        self.isolated = isolated
        self.description: dict = {}
        self.id = None
        self._query = self
        self.callback_task = None
        self.callback_tasks: dict[str, asyncio.Task] = {}
        self.bridges = {}
        self.bridge_ready: set[str] = set()
        self.bridge_locks: dict[str, asyncio.Lock] = {}
        self.next_turn: dict | None = None
        self.recovery: dict | None = None
        self.last_seq = 0
        self.process_work_pending: bool | None = None
        self.ready = asyncio.Event()
        self._idle_closed = False
        self.idle_close_vetoed = False
        self.idle_instance = None
        self.idle_resume = False
        self.idle_open_id = None
        self.owner_identity = None
        self.previous_owner_identity = previous_owner_identity
        self.user_dialog_callback = user_dialog_callback

    async def connect(self) -> None:
        await self.connection.connect()
        try:
            from importlib.metadata import version

            hello = await self.connection.call("hello")
            self.idle_instance = hello.get("idle_instance")
            if hello["sdk_version"] != version("claude-agent-sdk"):
                raise RuntimeError("Claude service SDK differs from this Wrapper; drain before upgrading it")
            from cc_remote.wrapper.child_env import sanitized_child_env, claude_sdk_process_env

            payload = options_payload(self.options)
            environment = sanitized_child_env()
            payload["env"] = (
                claude_sdk_process_env(self.options.env, environment)
                if self.isolated else {**environment, **self.options.env}
            )
            worker_id = self.metadata.get("service_id")
            from cc_remote.wrapper.process_scan import process_identity

            owner = process_identity(hello["pid"])
            if (worker_id and self.options.resume and not self.options.fork_session
                    and owner is not None and owner != self.previous_owner_identity
                    and service_owner_exited(self.previous_owner_identity)):
                sessions = await self.connection.call("list")
                if not any(item["id"] == worker_id or all(
                    item["metadata"].get(key) == self.metadata.get(key)
                    for key in ("profile_root", "session_id", "space", "work_id", "btw")
                ) for item in sessions):
                    # A restarted service has no old in-memory worker. Resume
                    # the same native transcript using its full account/cwd
                    # identity, without submitting any prior accepted input.
                    # Keep the hint until open succeeds so a failed connection
                    # does not erase recovery authority. A replacement worker
                    # already owning this transcript needs ordinary replay
                    # recovery, not this idle control/new-input reconnect.
                    worker_id = None
            # A socket failure before this point cannot have created a worker.
            # Assign an identity even if the reply carrying its ID is lost.
            if self.idle_resume:
                self.idle_open_id = uuid4().hex
            self.description = await self._open({
                **({"idle_open_id": self.idle_open_id} if self.idle_open_id and self.idle_instance else {}),
                "options": payload,
                "metadata": self.metadata,
                "isolated": self.isolated,
                "supported_dialog_kinds": ["refusal_fallback_prompt"] if self.user_dialog_callback else [],
                "fork": self.options.fork_session,
                "session": worker_id,
                "strict_session": bool(hello.get("strict_controller_leases")),
            }, legacy=not hello.get("strict_controller_leases"))
        except BaseException:
            await self.connection.disconnect()
            raise
        self.id = self.description["id"]
        from cc_remote.wrapper.process_scan import process_identity

        self.owner_identity = process_identity(self.description["pid"])
        self.recovery = self.description["turn"]
        self.last_seq = self.description["after"]
        # A newly opened legacy worker can be tracked locally from seq 0.
        # An old service may have pruned timer receipts before reattachment.
        self.process_work_pending = self.description.get("process_work_pending")
        if self.process_work_pending is None and self.description.get("attached") and self.last_seq:
            self.process_work_pending = True
        self.callback_task = asyncio.create_task(self._callbacks())

    async def _open(self, params, *, legacy):
        if params["session"] is None:
            return await self.connection.call("open", params)
        # Only recovery of a listed worker may wait for the previous socket's
        # finally block. Never retry an unknown open response or resubmit Query.
        async with asyncio.timeout(None) as wait:
            while True:
                try:
                    return await self.connection.call("open", params)
                except RuntimeError as exc:
                    conflict = isinstance(exc, ControllerLeaseConflict)
                    if not conflict and (not legacy or str(exc) != "Claude service: RuntimeError"):
                        raise
                    if wait.when() is None:
                        wait.reschedule(asyncio.get_running_loop().time() + CONTROLLER_LEASE_WAIT_SECONDS)
                    # Older immutable services report only exception names.
                    # Their existing-worker open has exactly one RuntimeError:
                    # an occupied lease. Recheck its full identity before retry.
                    if not conflict:
                        sessions = await self.connection.call("list")
                        if not any(item["id"] == params["session"] and all(
                            item["metadata"].get(key) == self.metadata.get(key)
                            for key in ("profile_root", "session_id", "space", "work_id", "btw", "cwd")
                        ) for item in sessions):
                            raise
                await asyncio.sleep(CONTROLLER_LEASE_RETRY_DELAY)

    async def call(self, method, params=None, **kwargs):
        return await self.connection.call(method, {"session": self.id, **(params or {})}, **kwargs)

    async def query(self, prompt) -> None:
        if not isinstance(prompt, str):
            prompt = [item async for item in prompt]
        turn = self.next_turn
        if not turn or not turn.get("id"):
            raise ValueError("persistent Claude query requires its original turn identity")
        self.next_turn = None
        await self.call("query", {"prompt": prompt, "turn": turn}, request_id="query-" + turn["id"])

    async def receive_messages(self):
        await self.ready.wait()
        for seed in self.description.get("task_seeds", []):
            if seed["seq"] <= self.last_seq:
                yield {**seed["data"], "__cc_service_origin": seed["origin_id"]}
        while True:
            await self.ready.wait()
            result = await self.call("events", {"after": self.last_seq})
            if "process_work_pending" in result:
                self.process_work_pending = result["process_work_pending"] is not False
            for event in result["events"]:
                self.last_seq = event["seq"]
                yield {**event["data"], "__cc_service_seq": event["seq"],
                       "__cc_service_ts": event["ts"]}
                if event["seq"] == self.description["head"]:
                    # Even an ignored rate-limit/extension frame can be the
                    # last backlog row. Flush reconstruction without waiting
                    # for the model to produce another visible event.
                    yield {"type": "system", "subtype": "cc_remote_service_replay_end",
                           "__cc_service_seq": event["seq"]}
            if result["failure"] and not result["events"]:
                raise RuntimeError("Claude SDK stream ended: " + result["failure"])

    async def steer(self, prompt, *, native_id, metadata, turn_id, background_id=None):
        if not self.description.get("native_steering"):
            raise ClaudeSteerRejected("Claude service requires a steering upgrade")
        if background_id is not None and not self.description.get("background_steering"):
            raise ClaudeSteerRejected("Claude service requires a background steering upgrade")
        accepted = await self.call("steer", {
            "prompt": prompt, "native_id": native_id,
            "metadata": metadata, "turn_id": turn_id,
            **({"background_id": background_id} if background_id is not None else {}),
        }, request_id="steer-" + native_id)
        if not accepted:
            raise ClaudeSteerRejected("Claude response has already ended")

    async def _callbacks(self) -> None:
        while True:
            await self.ready.wait()
            result = await self.call("callbacks", {"known": list(self.callback_tasks)})
            for key in result["closed"]:
                task = self.callback_tasks.pop(key, None)
                if task is not None:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
            for call in result["pending"]:
                key = call["id"]
                if key not in self.callback_tasks:
                    self.callback_tasks[key] = asyncio.create_task(self._callback(call))

    async def _callback(self, call) -> None:
        token = callback_identity.set(call["id"])
        handled = False
        value = None
        delay = 0.25
        try:
            while True:
                try:
                    if not handled:
                        if call["kind"] == "permission":
                            value = encode_sdk(await self.options.can_use_tool(
                                call["name"], call["input"], decode_sdk(call["context"])))
                        elif call["kind"] == "mcp":
                            value = await self._mcp(call["name"], call["message"])
                        elif call["kind"] == "user_dialog" and self.user_dialog_callback is not None:
                            value = await self.user_dialog_callback(call["request_id"], call["payload"])
                        else:
                            raise ValueError("unknown Claude callback")
                        handled = True
                    # An unknown answer delivery must reuse both the value and
                    # request identity, never execute the tool a second time.
                    await self.call("answer", {"callback_id": call["id"], "value": value},
                                    request_id="answer-" + call["id"])
                    return
                except Exception as exc:
                    if self.connection.task is None or self.connection.task.done():
                        raise
                    # Keep this known callback alive until the service closes
                    # it or the controller detaches. Cancellation must escape.
                    log.warning("Claude service callback will retry", callback_id=call["id"],
                                kind=call["kind"], stage="answer" if handled else "handler",
                                error=type(exc).__name__)
                    await asyncio.sleep(delay)
                    delay = min(delay * 2, 5)
        finally:
            callback_identity.reset(token)

    async def _mcp(self, name: str, message: dict):
        from claude_agent_sdk._internal.sdk_mcp_bridge import SdkMcpBridge

        if name not in self.bridges:
            self.bridges[name] = SdkMcpBridge(name, self.options.mcp_servers[name]["instance"])
            self.bridge_locks[name] = asyncio.Lock()
        bridge = self.bridges[name]
        async with self.bridge_locks[name]:
            if name not in self.bridge_ready:
                initialize = self.description.get("initializers", {}).get(name)
                if message.get("method") != "initialize" and initialize:
                    await bridge.handle(initialize)
                    await bridge.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})
                self.bridge_ready.add(name)
        return await bridge.handle(message)

    async def _send_control_request(self, request, timeout=60):
        return await self.call("control", {"request": request, "timeout": timeout}, timeout=timeout + 10)

    async def mark_message_tools_refresh(self, name):
        # Uses the original service's metadata operation; no owner restart or
        # new service protocol is required to recover a lost toggle callback.
        await self.call("metadata", {"value": {"message_tools_refresh": name}}, timeout=10)

    async def interrupt(self):
        return await self.call("interrupt")

    async def stop_task(self, task_id: str):
        return await self._send_control_request({"subtype": "stop_task", "task_id": task_id})

    async def set_model(self, model):
        return await self._send_control_request({"subtype": "set_model", "model": model})

    async def set_permission_mode(self, mode):
        return await self._send_control_request({"subtype": "set_permission_mode", "mode": mode})

    async def rewind_files(self, user_message_id):
        return await self._send_control_request({"subtype": "rewind_files", "user_message_id": user_message_id})

    async def detach(self) -> None:
        # Close the socket first: cancelled Wrapper callbacks must not become
        # negative native answers. The service retains their original Futures.
        await self.connection.disconnect()
        tasks = [*self.callback_tasks.values()]
        if self.callback_task is not None:
            tasks.append(self.callback_task)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for bridge in self.bridges.values():
            await bridge.aclose()

    async def close_if_idle(self, native_id: str | None, *, abort_open: bool = False) -> bool:
        # An old service can still report activity but cannot authorize close.
        # A failed setup can precede start_service_events(). Don't start replay
        # just to abort a worker created by this exact open request.
        self.idle_close_vetoed = False
        ready = self.ready.is_set()
        if native_id is None and (self.description.get("prewarm_idle_close") is not True
                                  or self.last_seq or not self.metadata.get("key")):
            return False
        if (self.description.get("conditional_idle_close") is not True
                or self.callback_tasks or (not ready and not abort_open)
                or (abort_open and (self.description.get("attached") is not False
                                    or self.recovery is not None))):
            return False
        self.ready.clear()
        try:
            reply = await self.call("close_if_idle", {
                "after": self.last_seq, "native_id": native_id,
                "prewarm_key": self.metadata["key"] if native_id is None else None,
                "space": self.metadata.get("space"), "work_id": self.metadata.get("work_id"),
            }, timeout=10)
            # Only the service's explicit veto proves the controller is
            # still attached. A local refusal or lost reply cannot do so.
            self.idle_close_vetoed = reply is False
            self._idle_closed = reply is True
            return self._idle_closed
        finally:
            if ready and not self._idle_closed:
                self.ready.set()

    async def disconnect(self) -> None:
        try:
            if not self._idle_closed:
                await self.call("close")
        finally:
            await self.detach()
