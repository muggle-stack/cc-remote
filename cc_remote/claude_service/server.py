"""Own SDK/CLI lifetimes and pending callbacks outside the Wrapper process.

Disconnecting a controller never interrupts a query. Only explicit ``close`` or
``interrupt`` operations do that. The private journal retains an unacknowledged
human turn from its beginning, including its terminal result, for reconstruction.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import hashlib
import json
import os
import shutil
import sqlite3
import time
from pathlib import Path
from uuid import uuid4

from cc_remote.claude_permissions import native_permission_mode
from cc_remote.claude_process_work import ClaudeProcessWork, terminal_task_update
from cc_remote.claude_steering import (
    PendingSteers, background_end_ids, is_human_result, is_managed_input, steer_message,
)

from .wire import (
    ControllerLeaseConflict, decode_sdk, encode_sdk, private_directory,
    read_frame, same_user, write_frame,
)

MAX_SESSIONS = 64
MAX_CALLS = 64


async def _prompt_messages(messages: list[dict]):
    # Bind the materialized list as an argument. Closing over a variable that
    # is then replaced by this iterator makes the iterator try to iterate itself.
    for message in messages:
        yield message


class Journal:
    def __init__(self, path: Path):
        self.db = sqlite3.connect(path)
        os.chmod(path, 0o600)
        self.db.execute("CREATE TABLE events (seq INTEGER PRIMARY KEY, ts REAL NOT NULL, payload TEXT NOT NULL)")
        self.seq = 0
        self.size = 0

    def append(self, value: dict) -> int:
        payload = json.dumps(value, ensure_ascii=False)
        self.seq += 1
        self.db.execute("INSERT INTO events VALUES (?, ?, ?)", (self.seq, time.time(), payload))
        self.db.commit()
        self.size += len(payload.encode())
        return self.seq

    def after(self, seq: int) -> list[dict]:
        # Bound the batch by bytes as well as count; a single SDK frame can be
        # much larger than a normal text delta.
        result = []
        size = 0
        for key, ts, payload in self.db.execute(
            "SELECT seq, ts, payload FROM events WHERE seq > ? ORDER BY seq LIMIT 32", (seq,)
        ):
            if result and size + len(payload.encode()) > 16 * 1024 * 1024:
                break
            size += len(payload.encode())
            result.append({"seq": key, "ts": ts, "data": json.loads(payload)})
        return result

    def prune(self, seq: int) -> None:
        self.db.execute("DELETE FROM events WHERE seq <= ?", (seq,))
        self.db.commit()
        self.size = self.db.execute(
            "SELECT COALESCE(SUM(LENGTH(CAST(payload AS BLOB))), 0) FROM events"
        ).fetchone()[0]

    def close(self) -> None:
        self.db.close()


def _human_result(data: dict) -> bool:
    return is_human_result(data)


class Session:
    def __init__(self, directory: Path, metadata: dict, factory=None):
        self.id = uuid4().hex
        self.idle_open_id = None
        self.metadata = dict(metadata)
        self.journal_path = directory / f"{self.id}.sqlite3"
        self.journal = Journal(self.journal_path)
        self.factory = factory
        self.client = None
        self.controller = None
        self.reader = None
        self.changed = asyncio.Condition()
        self.callbacks: dict[str, tuple[dict, asyncio.Future]] = {}
        self.callback_answers: dict[str, object] = {}
        self.initializers: dict[str, dict] = {}
        self.turn: dict | None = None
        self.managed_input_seen = False
        self.pending_compact = False
        self.steers = PendingSteers()
        # Controller replacement may happen before an attachment's native echo.
        # Keep ownership here until exact terminal commit or explicit close.
        self.steer_attachment_dirs: set[str] = set()
        self.origin_id: str | None = None
        self.ack = 0
        self.terminal_seq: int | None = None
        self.failure: str | None = None
        self.controls: dict = {}
        self.permission_state_seq = 0
        self.permission_revision = 0
        self.model_state_seq = 0
        self.model_revision = 0
        self.supported_dialog_kinds: list[str] = []
        self.task_seeds: dict[str, dict] = {}
        self.process_work = ClaudeProcessWork()
        self.background_turns: list[dict] = []
        self.submitted_turns: set[str] = set()
        self.question_answers: dict[str, object] = {}
        self.closed = False
        self.mutations: dict[str, asyncio.Task] = {}
        self.mutation_fingerprints: dict[str, str] = {}
        self.lock = asyncio.Lock()

    async def notify(self) -> None:
        async with self.changed:
            self.changed.notify_all()

    @property
    def background_start(self) -> int | None:
        return self.background_turns[0]["start_seq"] if self.background_turns else None

    async def callback(self, kind: str, payload: dict):
        if len(self.callbacks) >= MAX_CALLS:
            raise RuntimeError("Claude callback capacity reached")
        key = "claude-call-" + uuid4().hex
        future = asyncio.get_running_loop().create_future()
        self.callbacks[key] = ({"id": key, "kind": kind, **payload}, future)
        await self.notify()
        try:
            return await future
        finally:
            self.callbacks.pop(key, None)
            await self.notify()

    def mcp_proxy(self, name: str):
        import anyio
        from mcp import types
        from mcp.server import Server
        from mcp.shared.message import SessionMessage

        session = self

        class Proxy(Server):
            async def run(self, read_stream, write_stream, initialization_options, **kwargs):
                async def forward(item):
                    value = item.message.model_dump(mode="json", by_alias=True, exclude_none=True)
                    if value.get("method") == "initialize":
                        session.initializers[name] = value
                    reply = await session.callback("mcp", {"name": name, "message": value})
                    if reply is not None:
                        await write_stream.send(SessionMessage(types.JSONRPCMessage.model_validate(reply)))

                async with anyio.create_task_group() as group:
                    async for item in read_stream:
                        group.start_soon(forward, item)

        return Proxy(name)

    async def start(self, options: dict, isolated: bool, *, user_dialogs: bool = False) -> None:
        from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient

        from cc_remote.wrapper.claude_transport import account_isolated_transport, user_dialog_transport

        async def permission(name, tool_input, context):
            # The SDK's signal is process-local; pending native requests remain
            # owned here. All public context fields retain their SDK types.
            context = dataclasses.replace(context, signal=None)
            answer = await self.callback("permission", {
                "name": name, "input": tool_input, "context": encode_sdk(context),
            })
            return decode_sdk(answer)

        async def user_dialog(request_id, payload):
            return await self.callback("user_dialog", {
                "request_id": request_id, "payload": payload,
            })

        values = decode_sdk(options)
        servers = values.get("mcp_servers", {})
        if isinstance(servers, dict):
            for name, config in servers.items():
                if config.get("type") == "sdk":
                    config["instance"] = self.mcp_proxy(name)
        opts = ClaudeAgentOptions(**values, can_use_tool=permission, stderr=lambda _: None)
        self.controls = {"model": opts.model, "permission_mode": opts.permission_mode,
                         "effort": opts.effort}
        factory = self.factory or ClaudeSDKClient
        kwargs = {"options": opts}
        if user_dialogs:
            kwargs["transport"] = user_dialog_transport(opts, user_dialog, isolated=isolated)
            self.supported_dialog_kinds = ["refusal_fallback_prompt"]
        elif isolated:
            kwargs["transport"] = account_isolated_transport(opts)
        self.client = factory(**kwargs)
        await self.client.connect()
        self.reader = asyncio.create_task(self.read_messages())

    async def read_messages(self) -> None:
        try:
            async for value in self.client._query.receive_messages():
                if self.closed:
                    return
                # This worker survives controller changes and journal pruning.
                self.process_work.observe(value)
                managed_pending = bool(self.turn and self.terminal_seq is None
                                       and not self.turn.get("awaiting_steer"))
                pending_compact = managed_pending and self.pending_compact
                if managed_pending and (
                    is_managed_input(value)
                    or (pending_compact and self.steers.claims_pending_compaction(
                        value, unclaimed=not self.steers.background_id))
                ):
                    self.managed_input_seen = True
                    self.origin_id = self.turn["id"]
                value = self.steers.annotate(
                    value, managed_active=managed_pending and self.managed_input_seen,
                    pending_compact=pending_compact)
                if "__cc_steer" in value:
                    self.managed_input_seen = True
                    self.origin_id = value["__cc_steer"]["id"]
                    if self.turn is not None:
                        if self.turn.get("awaiting_steer"):
                            identity = self.turn.get("background_id")
                            self.steers.handoff_background(identity)
                            # The exact human echo transfers this continuation
                            # to the managed turn. Some native versions emit no
                            # separate autonomous Result at this safe boundary.
                            self.background_turns = [t for t in self.background_turns
                                                     if t.get("identity") != identity]
                        self.turn.pop("awaiting_steer", None)
                if (value.get("__cc_steer_cancelled") and not self.steers.pending
                        and self.turn and self.turn.get("awaiting_steer")):
                    self.turn = None
                    self._cleanup_steer_attachments()
                # The journal is on disk, like Claude's own transcript. Do not
                # stop the sole native reader at a per-turn byte cap: an offline
                # long turn could then never deliver the Result that frees it.
                seq = self.journal.append(value)
                from cc_remote.wrapper.claude_model_fallback import model_fallback_event

                fallback = model_fallback_event(value)
                if fallback is not None and fallback.input["scope"] == "session":
                    self.controls["model"] = fallback.input["fallback_model"]
                    self.model_state_seq = seq
                    self.model_revision += 1
                permission = native_permission_mode(value)
                if permission is not None:
                    self.controls["permission_mode"] = permission
                    self.permission_state_seq = seq
                    self.permission_revision += 1
                background = value.get("__cc_background_start")
                if background and not any(t["identity"] == background["id"] for t in self.background_turns):
                    self.background_turns.append({"start_seq": seq - 1, "terminal_seq": None,
                                                  "identity": background["id"]})
                ended = background_end_ids(value)
                if ended:
                    for turn in self.background_turns:
                        if turn["terminal_seq"] is None and turn["identity"] in ended:
                            turn["terminal_seq"] = seq
                if value.get("type") == "system":
                    subtype = value.get("subtype")
                    task_id = value.get("task_id")
                    if subtype in {"task_started", "task_notification"} and task_id:
                        self.task_seeds[str(task_id)] = {
                            "data": value, "origin_id": self.origin_id, "seq": seq,
                        }
                    elif subtype == "task_updated" and task_id and terminal_task_update(value):
                        seed = self.task_seeds.get(str(task_id))
                        if seed and seed["data"].get("subtype") == "task_started":
                            self.task_seeds.pop(str(task_id))
                sid = value.get("session_id")
                if isinstance(sid, str) and sid:
                    self.metadata["session_id"] = sid
                if (self.turn is not None and _human_result(value)
                        and not self.turn.get("awaiting_steer")
                        and not value.get("__cc_steer_intermediate")
                        and (self.managed_input_seen or not ended)):
                    self.terminal_seq = seq
                    if not self.managed_input_seen:
                        # Commands/errors can terminate without a user replay.
                        self.origin_id = self.turn["id"]
                if _human_result(value):
                    self.managed_input_seen = False
                await self.notify()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.failure = type(exc).__name__
        else:
            self.failure = "SDKStreamClosed"
        finally:
            await self.notify()

    def _process_work_pending(self) -> bool:
        if self.process_work.pending:
            self.process_work.recheck_overdue(idle=(
                not self.closed and not self.failure and not self.lock.locked()
                and self.turn is None and self.background_start is None and not self.steers.pending
                and self.ack == self.journal.seq
                and not any(not future.done() for _, future in self.callbacks.values())
                and not any(seed["data"].get("subtype") == "task_started"
                            for seed in self.task_seeds.values())
            ))
        return self.process_work.pending

    def pending_beyond_initialization(self) -> bool:
        """A controller can finish SDK initialization without resubmitting a turn."""
        return any(
            not reply.done() and not (
                call.get("kind") == "mcp" and call.get("message", {}).get("method") == "initialize"
                and self.initializers.get(call.get("name")) == call["message"])
            for call, reply in self.callbacks.values()
        )

    def description(self) -> dict:
        return {
            "conditional_idle_close": True,
            "prewarm_idle_close": self.metadata.get("bootstrap_prewarm") is True,
            "process_work_pending": self._process_work_pending(),
            "id": self.id, "metadata": self.metadata, "turn": self.turn,
            "origin_id": self.origin_id, "terminal_seq": self.terminal_seq,
            "after": self.turn["start_seq"] if self.turn else (
                min(self.ack, self.background_start)
                if self.background_start is not None else self.ack),
            "initializers": self.initializers, "failure": self.failure,
            "head": self.journal.seq, "controls": self.controls, "pid": os.getpid(),
            "permission_state_seq": self.permission_state_seq,
            "model_state_seq": self.model_state_seq,
            "supported_dialog_kinds": self.supported_dialog_kinds,
            "task_seeds": list(self.task_seeds.values()),
            "callbacks_pending": any(not future.done() for _, future in self.callbacks.values()),
            "native_steering": True,
            "background_steering": True,
            "background_activity_steering": True,
            "human_result_receipts": True,
            "pending_steers": {uid: {"id": data["id"]} for uid, data in self.steers.pending.items()},
        }

    async def events(self, after: int) -> dict:
        async with self.changed:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.changed.wait_for(
                    lambda: self.closed or self.failure or self.journal.seq > after
                ), 20)
        return {"events": [] if self.closed else self.journal.after(after), "failure": self.failure,
                "process_work_pending": self._process_work_pending()}

    async def pending(self, known: list[str]) -> dict:
        async with self.changed:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.changed.wait_for(
                    lambda: self.closed or set(known) != {
                        key for key, (_, future) in self.callbacks.items() if not future.done()
                    }
                ), 20)
        pending = {key: value for key, (value, future) in self.callbacks.items() if not future.done()}
        return {"pending": [value for key, value in pending.items() if key not in known],
                "closed": [key for key in known if key not in pending]}

    async def mutate(self, request_id: str, method: str, params: dict):
        # Accepted writes outlive their connection. A lost acknowledgement may
        # be retried with the same ID but must never submit a second model turn.
        identity = [method, params]
        if method == "steer" and params.get("metadata", {}).get("fingerprint"):
            # A controller replacement may stage identical attachment bytes at
            # another private path. Compare the original browser payload digest,
            # not those incidental paths; the first mutation keeps its payload.
            # The first accepted operation owns its target. Recovery can see
            # that background continuation already adopted as a human turn.
            identity = [method, params["native_id"],
                        params["metadata"]["fingerprint"]]
        fingerprint = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
        previous = self.mutation_fingerprints.get(request_id)
        if previous is not None and previous != fingerprint:
            raise ValueError("Claude request identity was reused with different data")
        task = self.mutations.get(request_id)
        if task is None:
            if len(self.mutations) >= 1024:
                done = [key for key, value in self.mutations.items() if value.done()]
                for key in done[:512]:
                    self.mutations.pop(key)
                    self.mutation_fingerprints.pop(key, None)
            if len(self.mutations) >= 1024:
                raise RuntimeError("Claude service request capacity reached")
            task = asyncio.create_task(self._mutate(method, params))
            self.mutations[request_id] = task
            self.mutation_fingerprints[request_id] = fingerprint
        return await asyncio.shield(task)

    async def _mutate(self, method: str, params: dict):
        if method == "remember_answer":
            key = params["ask_id"]
            if key in self.question_answers and self.question_answers[key] != params["answer"]:
                raise ValueError("Claude question was already answered differently")
            self.question_answers[key] = params["answer"]
            return None
        if method == "answer":
            key = params["callback_id"]
            pending = self.callbacks.get(key)
            if pending is not None and not pending[1].done():
                pending[1].set_result(params.get("value"))
                self.callback_answers[key] = True
            elif key not in self.callback_answers:
                raise ValueError("Claude callback is no longer pending")
            return None
        if method == "interrupt":
            return await self.client.interrupt()
        if method == "control":
            permission_revision = self.permission_revision
            model_revision = self.model_revision
            result = await self.client._query._send_control_request(
                params["request"], timeout=params.get("timeout", 60))
            request = params["request"]
            if request.get("subtype") == "set_model":
                if self.model_revision == model_revision:
                    self.controls["model"] = request.get("model")
                    self.model_state_seq = self.journal.seq
                    self.model_revision += 1
                return {**(result or {}), "cc_remote_model_state": {
                    "model": self.controls["model"], "seq": self.model_state_seq,
                }}
            elif request.get("subtype") == "set_permission_mode":
                # A native status received while awaiting the ACK is newer
                # evidence than the requested value (including native fallback).
                if self.permission_revision == permission_revision:
                    self.controls["permission_mode"] = request.get("mode")
                    self.permission_state_seq = self.journal.seq
                    self.permission_revision += 1
                # The controller may still be replaying rows from before this
                # ACK. Send the same snapshot boundary used by reattachment.
                return {**(result or {}), "cc_remote_permission_state": {
                    "mode": self.controls["permission_mode"],
                    "seq": self.permission_state_seq,
                }}
            return result
        async with self.lock:
            if method == "steer":
                background = self.turn is None and params.get("background_id") is not None
                if self.failure or (background and params["background_id"] != self.steers.background_id):
                    return False
                if not background and (self.turn is None or self.terminal_seq is not None
                                       or params["turn_id"] != self.turn["id"]):
                    return False
                self.steers.add(params["native_id"], params["metadata"])
                if background:
                    self.turn = {**params["metadata"], "background_steer": True, "awaiting_steer": True,
                                 "background_id": params["background_id"],
                                 "background_origin": self.steers.background_origin_data,
                                 "previous_origin_id": self.origin_id,
                                 "start_seq": self.journal.seq, "started_at": time.time()}
                    self.terminal_seq = None
                    self.managed_input_seen = False
                    self.pending_compact = False
                directory = params["metadata"].get("attachment_dir")
                if directory:
                    self.steer_attachment_dirs.add(directory)

                async def stream():
                    yield steer_message(params["prompt"], params["native_id"])

                await self.client.query(stream())
                return True
            if method == "query":
                if params["turn"]["id"] in self.submitted_turns:
                    raise ValueError("Claude turn was already submitted")
                if self.turn is not None or self.background_start is not None or self.failure:
                    raise RuntimeError("Claude session is busy or unavailable")
                prompt = params["prompt"]
                if isinstance(prompt, list):
                    if not prompt or not all(isinstance(item, dict) for item in prompt):
                        raise ValueError("Claude prompt must contain message objects")
                    # Validate before claiming the turn. Once a transport write
                    # starts, an exception cannot prove that delivery failed.
                    json.dumps(prompt)
                    prompt = _prompt_messages(prompt)
                elif not isinstance(prompt, str):
                    raise ValueError("Claude prompt must be text or message objects")
                self.turn = {**params["turn"], "start_seq": self.journal.seq, "started_at": time.time(),
                             "previous_origin_id": self.origin_id}
                self.managed_input_seen = False
                self.steers.begin_turn()
                self.pending_compact = (isinstance(prompt, str)
                                        and prompt.split(maxsplit=1)[:1] == ["/compact"])
                self.terminal_seq = None
                self.submitted_turns.add(self.turn["id"])
                self.callback_answers.clear()
                self.task_seeds = {
                    key: seed for key, seed in self.task_seeds.items()
                    if seed["data"].get("subtype") != "task_notification"
                }
                # Retain the accepted operation even on a transport exception:
                # acceptance may be unknown, so automatic resubmission is unsafe.
                await self.client.query(prompt)
                return None
            if method == "commit":
                if self.turn and params["turn_id"] == self.turn["id"]:
                    if self.terminal_seq is None or params["seq"] != self.terminal_seq:
                        raise ValueError("Claude terminal was not acknowledged exactly")
                    self.ack = max(self.ack, self.terminal_seq)
                    self._retire_backgrounds(self.terminal_seq)
                    self.turn = None
                    self._cleanup_steer_attachments()
                    self.journal.prune(
                        min(self.ack, self.background_start)
                        if self.background_start is not None else self.ack)
                    await self.notify()
                return None
            if method == "ack":
                seq = params["seq"]
                if not 0 <= seq <= self.journal.seq:
                    raise ValueError("invalid Claude journal acknowledgement")
                self.ack = max(self.ack, seq)
                self._retire_backgrounds(seq)
                boundary = min(self.ack, self.turn["start_seq"]) if self.turn else self.ack
                if self.background_start is not None:
                    boundary = min(boundary, self.background_start)
                self.journal.prune(boundary)
                await self.notify()
                return None
            if method == "metadata":
                self.metadata.update(params["value"])
                return None
        raise ValueError("unknown Claude service operation")

    def _retire_backgrounds(self, seq: int) -> None:
        retired = [turn["terminal_seq"] for turn in self.background_turns
                   if turn["terminal_seq"] is not None and seq >= turn["terminal_seq"]]
        if retired:
            self.background_turns = [turn for turn in self.background_turns
                                     if turn["terminal_seq"] not in retired]
            self.task_seeds = {
                key: seed for key, seed in self.task_seeds.items()
                if seed["data"].get("subtype") != "task_notification"
                or seed["seq"] > max(retired)
            }

    def _cleanup_steer_attachments(self) -> None:
        for directory in self.steer_attachment_dirs:
            shutil.rmtree(directory, ignore_errors=True)
        self.steer_attachment_dirs.clear()

    async def close(self) -> None:
        self.closed = True
        await self.notify()
        if self.reader is not None:
            self.reader.cancel()
            await asyncio.gather(self.reader, return_exceptions=True)
        if self.client is not None:
            await self.client.disconnect()
        self._cleanup_steer_attachments()
        for _, future in self.callbacks.values():
            future.cancel()
        self.journal.close()
        self.journal_path.unlink(missing_ok=True)


class Service:
    def __init__(self, directory: Path, *, factory=None):
        private_directory(directory)
        self.directory = directory
        self.factory = factory
        self.sessions: dict[str, Session] = {}
        self.instance = uuid4().hex
        self.open_lock = asyncio.Lock()
        self._opening: dict[str, asyncio.Event] = {}

    @staticmethod
    def _check_open_identity(session: Session, identity: dict, owner) -> None:
        if any(session.metadata.get(key) != identity.get(key) for key in (
            "profile_root", "session_id", "space", "work_id", "btw", "cwd",
        )):
            raise PermissionError("Claude session identity mismatch")
        if session.controller is not None and session.controller is not owner:
            raise ControllerLeaseConflict("Claude service already has a controller")

    async def _open(self, owner, params):
        # Only reserve/check identity and capacity under the service-wide lock.
        # Native connect can wait on a slow CLI; unrelated sessions stay usable.
        async with self.open_lock:
            identity = params["metadata"]
            session = self.sessions.get(params.get("session"))
            if params.get("strict_session") and params.get("session") is not None and session is None:
                raise KeyError("Claude service recovery worker no longer exists")
            if session is None and identity.get("session_id") and not params.get("fork"):
                session = next((item for item in self.sessions.values() if all(
                    item.metadata.get(key) == identity.get(key)
                    for key in ("profile_root", "session_id", "space", "work_id", "btw")
                )), None)
            attached = session is not None
            if session is not None:
                self._check_open_identity(session, identity, owner)
                opening = self._opening.get(session.id)
            else:
                if len(self.sessions) >= MAX_SESSIONS:
                    raise RuntimeError("Claude service session capacity reached")
                session = Session(self.directory, identity, self.factory)
                session.idle_open_id = params.get("idle_open_id")
                self.sessions[session.id] = session
                opening = self._opening[session.id] = asyncio.Event()

        if not attached:
            try:
                await session.start(params["options"], params.get("isolated", False), user_dialogs=(
                    "refusal_fallback_prompt" in params.get("supported_dialog_kinds", [])))
                session.controller = owner
                return {**session.description(), "attached": False}
            except BaseException:
                # Retain the reservation until startup cleanup finishes. A
                # concurrent open must not create a second native writer.
                try:
                    await session.close()
                finally:
                    self.sessions.pop(session.id, None)
                raise
            finally:
                self._opening.pop(session.id, None)
                opening.set()

        if opening is not None:
            # Cancelling a joining controller only cancels its own wait, never
            # the creator's startup. Failure does not silently spawn a new CLI.
            await opening.wait()
        async with self.open_lock:
            if self.sessions.get(session.id) is not session or session.closed:
                raise RuntimeError("Claude service session is no longer available")
            self._check_open_identity(session, identity, owner)
            session.idle_open_id = None  # An attachment supersedes the original opener.
            session.controller = owner
            return {**session.description(), "attached": True,
                    "initialization_only": not session.pending_beyond_initialization()}

    async def connection(self, reader, writer) -> None:
        if not same_user(writer):
            writer.close()
            return
        owner = object()
        send_lock = asyncio.Lock()
        tasks: set[asyncio.Task] = set()

        async def request(frame):
            key = frame.get("id")
            try:
                value = await self.dispatch(owner, key, frame["method"], frame.get("params", {}))
                reply = {"id": key, "result": value}
            except Exception as exc:
                # SDK errors may contain account/provider data; the local client
                # gets a classification, never a credential-bearing traceback.
                from cc_remote.wrapper.sdk import _is_control_request_timeout

                subtype = frame.get("params", {}).get("request", {}).get("subtype", "")
                reply = {"id": key, "error": type(exc).__name__, "timeout": bool(
                    subtype and _is_control_request_timeout(exc, subtype=subtype))}
            async with send_lock:
                await write_frame(writer, reply)

        try:
            while True:
                frame = await read_frame(reader)
                if len(tasks) >= MAX_CALLS:
                    raise ValueError("too many Claude service requests")
                task = asyncio.create_task(request(frame))
                tasks.add(task)
                task.add_done_callback(tasks.discard)
        except (asyncio.IncompleteReadError, ConnectionError, ValueError):
            pass
        finally:
            # Cancel connection waiters, never the shielded mutations or SDK.
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            for session in self.sessions.values():
                if session.controller is owner:
                    session.controller = None
            writer.close()
            with contextlib.suppress(ConnectionError):
                await writer.wait_closed()

    def _idle(self, session: Session, *, abandoned=False) -> bool:
        from .client import worker_busy_for_upgrade

        state = session.description()
        if abandoned:
            # Before the open reply, the lost controller cannot service MCP
            # initialization. A tool call, permission or dialog still blocks.
            state["callbacks_pending"] = session.pending_beyond_initialization()
        return (
            (session.controller is not None or abandoned) and not session.closed and session.failure is None
            and session.id not in self._opening and session.reader is not None
            and not session.reader.done() and not session.lock.locked()
            and session.background_start is None
            and not any(not task.done() for task in session.mutations.values())
            and not worker_busy_for_upgrade(state)
        )

    @staticmethod
    def _idle_target(session, params) -> bool:
        native = params.get("native_id")
        if native:
            return session.metadata.get("session_id") == native
        # Blank sessions do not share an identity. Only the exact startup
        # route can be closed, and never after a submission or native event.
        key = params.get("prewarm_key")
        return (native is None and isinstance(key, str) and key.startswith("tmp-")
                and session.metadata.get("key") == key
                and session.metadata.get("bootstrap_prewarm") is True
                and session.metadata.get("session_id") is None
                and session.metadata.get("space") == "code"
                and not session.submitted_turns and session.journal.seq == 0)

    async def _close_if_idle(self, session, owner, params) -> bool:
        # Recheck the live controller and the exact acknowledged prefix here.
        # close() sets closed before its first await, excluding further writers.
        abandoned = owner is None and bool(session.idle_open_id) and session.idle_open_id == params.get("opening")
        space = params.get("space", "code")  # Older controllers only close Code.
        work_id = params.get("work_id")
        if (self.sessions.get(session.id) is not session or session.controller is not owner
                or session.metadata.get("btw") or session.metadata.get("space") != space
                or session.metadata.get("work_id") != work_id
                or not ((space == "code" and work_id is None)
                        or (space == "work" and isinstance(work_id, str) and work_id))
                or not self._idle(session, abandoned=abandoned) or session.journal.seq != params.get("after")
                or not self._idle_target(session, params)):
            return False
        if abandoned:
            for _, reply in session.callbacks.values():
                reply.cancel()  # Only the unclaimed initializers verified above.
        await session.close()
        self.sessions.pop(session.id, None)
        return True

    async def dispatch(self, owner, request_id, method, params):
        if method == "hello":
            from importlib.metadata import version

            return {"sdk_version": version("claude-agent-sdk"), "pid": os.getpid(),
                    "idle_instance": self.instance,
                    "strict_controller_leases": True,
                    "source": str(Path(__file__).resolve().parents[2])}
        if method == "verify_idle_exit":
            # list() hides workers as soon as close starts. Only removal
            # from this exact service's registry proves teardown finished.
            if params.get("instance") != self.instance:
                return False
            prewarm = params.get("prewarm_key")
            if not params.get("native_id") and not (params.get("native_id") is None
                                                    and isinstance(prewarm, str) and prewarm.startswith("tmp-")):
                return False
            worker, opening = params.get("worker"), params.get("opening")
            if worker in self.sessions or not (worker or opening):
                return False
            for candidate in list(self.sessions.values()):
                # A prewarm has no native id. Match its original temporary
                # route even if another controller has since submitted input.
                if candidate.metadata.get("profile_root") != params.get("profile_root"):
                    continue
                if params.get("native_id"):
                    if candidate.metadata.get("session_id") != params["native_id"]:
                        continue
                elif candidate.metadata.get("key") != prewarm and not (
                        opening and candidate.idle_open_id == opening):
                    continue
                # A lost open reply may leave our own brand-new, untouched
                # worker. Never close an attachment or a journal with events.
                if worker or not opening or candidate.idle_open_id != opening:
                    return False
                return await asyncio.shield(self._close_if_idle(candidate, None, {
                    "native_id": params.get("native_id"), "prewarm_key": prewarm,
                    "after": 0, "opening": opening,
                    "space": params.get("space", "code"), "work_id": params.get("work_id"),
                }))
            return True
        if method == "list":
            if params.get("activity_only"):
                # Never transport prompts, callback payloads or SDK initializers for a sample.
                return [
                    {"id": session.id, "idle": self._idle(session)}
                    for session in self.sessions.values() if not session.closed
                ]
            return [session.description() for session in self.sessions.values() if not session.closed]
        if method == "open":
            return await self._open(owner, params)
        session = self.sessions[params["session"]]
        if session.controller is not owner:
            raise PermissionError("Claude service controller lease is required")
        if method == "close_if_idle":
            return await asyncio.shield(self._close_if_idle(session, owner, params))
        if method == "events":
            return await session.events(params["after"])
        if method == "callbacks":
            return await session.pending(params.get("known", []))
        if session.closed:
            raise RuntimeError("Claude service worker is closing")
        if method == "question_answer":
            key = params["ask_id"]
            return {"found": key in session.question_answers, "answer": session.question_answers.get(key)}
        if method == "close":
            await session.close()
            self.sessions.pop(session.id, None)
            return None
        return await session.mutate(request_id, method, params)
