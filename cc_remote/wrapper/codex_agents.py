"""Read-only, account-local Codex subagent details with proven ancestry."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import re

from cc_remote.protocol import AgentRuntimeSettings
from cc_remote.wrapper.agent_settings import observed
from cc_remote.wrapper.codex_external import _SAFE_WIRE_ID, rollout_terminal_status
from cc_remote.wrapper.codex_sessions import codex_rollout_path, _read_meta
from cc_remote.wrapper.codex_stream import codex_translate_history, _live_id
from cc_remote.wrapper.history_store import HistorySourceFingerprint
from cc_remote.wrapper.rollout_io import RolloutDiskStamp, is_compressed_rollout, rollout_disk_stamp, rollout_open

_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,127}$")
_MAX_BYTES = 64 * 1024 * 1024
_MAX_RECORD = 16 * 1024 * 1024
_MAX_TURNS = 4096
_STALE_DETAIL = "协作代理详情已更新，请重新打开"
# Match only the native outer envelope. A command can contain arbitrary JSON
# fragments and the noncanonical/legacy layout still needs a full decode.
_RESPONSE_ITEM = re.compile(
    rb'^\s*\{\s*(?:"timestamp"\s*:\s*"[^"\\]*"\s*,\s*)?'
    rb'(?:"ordinal"\s*:\s*[0-9]{1,20}\s*,\s*)?"type"\s*:\s*"response_item"\s*,'
)


_PUBLIC_EVENTS = {"assistant_msg_start", "assistant_msg_end", "delta",
                  "tool_use", "tool_result", "tool_delta", "process"}


@dataclass
class AgentTurn:
    """One native task, shared by the incremental dock and the detail reader."""

    turn_id: str | None = None
    status: str = "pending"
    settings: AgentRuntimeSettings | None = None
    applied: AgentRuntimeSettings | None = None
    owned: bool | None = None
    boundary: bool = False
    needs_owner: bool = False

    @property
    def eligible(self) -> bool:
        return self.turn_id is not None and self.owned is not False and (
            not self.needs_owner or self.owned is True)

    def observe(self, sid: str, kind: str, payload: dict) -> bool:
        """Return True on a new task. Never adopt an open inherited turn by position."""
        event = payload.get("type") if kind == "event_msg" else None
        turn = payload.get("turn_id")
        thread = payload.get("thread_id")
        if event == "thread_settings_applied" and thread == sid and not self.boundary:
            # Codex can write task_started + turn_context *before* this marker.
            # Keep them pending until an event ties this exact turn to the child.
            self.boundary = True
            self.needs_owner = True
            # Child-scoped applied settings can be shown before the first
            # item arrives, without disclosing an unverified turn_context.
            applied = payload.get("thread_settings")
            if isinstance(applied, dict):
                self.applied = observed(applied.get("model"), applied.get("reasoning_effort"))
        if event == "task_started" and isinstance(turn, str) and _SAFE_WIRE_ID.fullmatch(turn):
            self.turn_id, self.status = turn, "running"
            self.settings = self.applied = None
            self.needs_owner = False
            self.owned = thread == sid if isinstance(thread, str) else None
            return True
        if not self.turn_id or turn != self.turn_id:
            return False
        if kind == "turn_context":
            self.settings = observed(payload.get("model"), payload.get("effort"))
        elif (kind == "token_usage_record" or event in ("item_started", "item_completed")) and isinstance(thread, str):
            self.owned = thread == sid and self.owned is not False
        elif kind == "event_msg" and (status := rollout_terminal_status(payload)):
            self.status = "succeeded" if status == "completed" else status
        return False


def _source(home, sid):
    if not isinstance(sid, str) or not _ID.fullmatch(sid):
        raise ValueError("协作代理标识无效")
    path = codex_rollout_path(sid, codex_home=home)
    if not path:
        raise ValueError("协作代理记录尚未生成，请稍后重试")
    meta = _read_meta(path)
    if not meta or meta.get("id") != sid:
        raise ValueError("协作代理记录身份不匹配")
    return path, meta


def _parent(meta):
    source = meta.get("source")
    if not isinstance(source, dict):
        return None
    subagent = source.get("subagent")
    spawn = subagent.get("thread_spawn") if isinstance(subagent, dict) else None
    return spawn.get("parent_thread_id") if isinstance(spawn, dict) else None


def _records(path, *, start=0, end=None, on_line=None, parent_lookup=False):
    # Never allocate an unbounded transcript or record for a detail request.
    with rollout_open(path, "rb") as stream:
        if start:
            stream.seek(start)
        while True:
            offset = stream.tell()
            if end is not None and offset >= end:
                return
            limit = _MAX_RECORD + 1
            line = stream.readline(limit if end is None else min(limit, end - offset))
            if not line:
                return
            if on_line and parent_lookup:
                on_line(line)
            if len(line) > _MAX_RECORD:
                if (parent_lookup or end is None) and _RESPONSE_ITEM.match(line):
                    # Parent lookup only needs native task / activity markers.
                    while line and not line.endswith(b"\n"):
                        left = 128 * 1024 if end is None else min(128 * 1024, end - stream.tell())
                        line = stream.readline(left)
                        if on_line:
                            on_line(line)
                    continue
                raise ValueError("协作代理单条记录过大，暂时无法读取完整过程")
            if not line.endswith(b"\n"):
                return  # The native writer may still be appending this row.
            if on_line and not parent_lookup:
                on_line(line)
            if _RESPONSE_ITEM.match(line):
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and isinstance(row.get("payload"), dict):
                yield offset, row["payload"], row.get("type")


def _legacy_targets(path, run_id):
    for _, payload, kind in _records(path):
        if kind != "event_msg":
            continue
        item = payload.get("item") if payload.get("type") == "item_completed" else payload
        if not isinstance(item, dict):
            continue
        typ = str(item.get("type", "")).replace("_", "").lower()
        if typ == "subagentactivity":
            if _live_id(item.get("id") or item.get("event_id"), "sub-agent") == run_id:
                return [item.get("agentThreadId") or item.get("agent_thread_id")]
        elif typ == "collabagenttoolcall":
            if _live_id(item.get("id"), "collab-agent") == run_id:
                return item.get("receiverThreadIds") or item.get("receiver_thread_ids") or []
    return []


def _detail_events(events, root_sid, ancestors):
    # Correlate before paging: the tool call and its activity may land on
    # different pages. Only this child's translated (bounded) inputs qualify.
    messages = {e.tool_use_id: e.input.get("message") for e in events
                if e.type == "tool_use" and isinstance(e.input, dict) and e.tool.rsplit(".", 1)[-1]
                in {"send_message", "send_input", "sendInput"}}
    public = [e.model_dump(exclude_none=True) for e in events if e.type in _PUBLIC_EVENTS]
    return _public_detail(public, root_sid, ancestors, messages.get)


def _public_detail(public, root_sid, ancestors, lookup, parents=None):
    for event in public:
        if event["type"] != "process" or event["kind"] != "agent":
            continue
        inputs = event.get("input") or {}
        run_id = inputs.get("agent_run_id")
        if not isinstance(run_id, str) or not run_id.startswith("codex-agent:"):
            continue
        target = run_id.removeprefix("codex-agent:")
        if target not in ancestors:
            continue
        message = lookup(event["item_id"])
        if not isinstance(message, str) and event.get("tool") == "sendInput":
            message = inputs.get("prompt")
        role = "主代理" if target == root_sid else "上级代理"
        has_message = isinstance(message, str) and bool(message)
        event["title"] = f"向{role}汇报" if has_message else f"{role}动态"
        if has_message:
            event["detail"] = message
        # An ancestor reference is an inline activity, not a descendant detail.
        # Explicit null keeps legacy cards without this field navigable.
        event["input"] = {"agent_run_id": None}
    return _visible_detail(public, parents)


def _visible_detail(events, parents=None):
    """Page the rows the Codex panel can display, not empty message envelopes."""
    text = {e["message_id"] for e in events if e["type"] == "delta"
            and e["text"].strip() and e.get("channel") != "thinking"}
    agents = {e["parent_id"] for e in events if e["type"] == "process"
              and e["kind"] == "agent" and e.get("parent_id")}
    if parents:
        agents.update(parents)
    steps = {}
    for event in events:
        if event["type"] != "tool_use":
            continue
        tool_id = event["tool_use_id"]
        if tool_id in agents and (event.get("category") == "agent"
                                  or event["tool"].lower() in {"agent", "task"}):
            continue
        # Count tools before slicing. Text, reports and receipts are also page
        # groups but do not advance the compact timeline's step number.
        event["agent_step"] = steps.setdefault(tool_id, len(steps) + 1)
    visible = []
    for event in events:
        typ = event["type"]
        if typ == "process":
            if event["kind"] == "reasoning" and not (event.get("summary") or "").strip():
                continue
            if event["kind"] == "hook" and event.get("status") not in {
                    "failed", "declined", "cancelled", "interrupted"}:
                continue
            if event.get("tool") == "model_refusal_fallback":
                continue
        elif typ in {"tool_use", "tool_delta", "tool_result"}:
            if event["tool_use_id"] not in steps:
                continue
        elif event["message_id"] not in text:
            continue
        visible.append(event)
    return visible


def _matching_parent_turns(path, candidates, **window):
    for _, payload, kind in _records(path, parent_lookup=True, **window):
        if kind == "event_msg" and payload.get("type") == "task_started":
            turn = payload.get("turn_id")
            if isinstance(turn, str) and turn in candidates:
                yield turn


@dataclass
class _ParentPrefix:
    """Evidence for a legacy child without its own thread boundary."""

    stamp: RolloutDiskStamp
    digest: bytes
    complete: int
    own_turns: set[str]

    @classmethod
    def scan(cls, path, starts):
        stamp = rollout_disk_stamp(path)
        end = None if is_compressed_rollout(path) else stamp[3]
        digest = hashlib.sha256()
        size = complete = 0

        def consume(data):
            nonlocal size, complete
            digest.update(data)
            size += len(data)
            if data.endswith(b"\n"):
                complete = size

        candidates = {turn for _, turn in starts}
        inherited = set(_matching_parent_turns(path, candidates, end=end, on_line=consume))
        if end is not None and size != end:
            raise ValueError(_STALE_DETAIL)
        return cls(stamp, digest.digest(), complete, candidates - inherited)

    def verify(self, path):
        current = rollout_disk_stamp(path)
        if current == self.stamp:
            return
        # Rewrites, rotations and changes to compressed streams require a fresh read.
        if (is_compressed_rollout(path) or current[:3] != self.stamp[:3]
                or current[3] <= self.stamp[3]):
            raise ValueError(_STALE_DETAIL)
        digest = hashlib.sha256()
        remaining = self.stamp[3]
        with rollout_open(path, "rb") as stream:
            while remaining:
                chunk = stream.read(min(1024 * 1024, remaining))
                if not chunk:
                    raise ValueError(_STALE_DETAIL)
                digest.update(chunk)
                remaining -= len(chunk)
        # Include a partially written record straddling the old end.
        if digest.digest() != self.digest or any(_matching_parent_turns(
                path, self.own_turns, start=self.complete, end=current[3])):
            raise ValueError(_STALE_DETAIL)
        after = rollout_disk_stamp(path)
        if after != current and (after[:3] != current[:3] or after[3] <= current[3]):
            raise ValueError(_STALE_DETAIL)


def _detail_window(home, path, sid, parent, snapshot, revision):
    """Bind all pages to the same complete JSONL prefix, even as the child writes."""
    end = snapshot.size
    if revision is not None:
        match = re.fullmatch(r"ca1\.(\d{1,12})\.[0-9a-f]{64}", revision)
        if not match or int(match[1]) > end:
            raise ValueError(_STALE_DETAIL)
        end = int(match[1])
    digest = hashlib.sha256()
    size = 0

    def consume(line):
        nonlocal size
        digest.update(line)
        size += len(line)

    task = AgentTurn()
    starts = []
    current = None
    for pos, payload, kind in _records(path, end=end, on_line=consume):
        boundary, eligible = task.boundary, task.eligible
        if task.observe(sid, kind, payload):
            if eligible:
                starts.append(current)
            if len(starts) > _MAX_TURNS:
                raise ValueError("native agent turn limit exceeded")
            current = pos, task.turn_id
        if not boundary and task.boundary:
            # Only the task straddling this marker can still prove ownership.
            starts.clear()
    if task.eligible:
        starts.append(current)
    elif starts:
        raise ValueError(_STALE_DETAIL)
    prefix = None
    if starts and not task.boundary:
        prefix = _ParentPrefix.scan(_source(home, parent)[0], starts)
        starts = [(pos, turn) for pos, turn in starts if turn in prefix.own_turns]
    offset = starts[0][0] if starts else None
    # Include the resolved start: a legacy parent's history can also change.
    digest.update(f"\0{sid}\0{parent}\0{offset}".encode())
    token = f"ca1.{size}.{digest.hexdigest()}"
    if revision is not None and token != revision:
        raise ValueError(_STALE_DETAIL)
    return offset, size, task.status if starts else "pending", token, prefix


def load_detail(home, root_sid, run_id, tool_result_max, detail_revision=None, *,
                cache=None, before=None, limit=192, max_bytes=8 * 1024 * 1024):
    """Resolve a public card against native ancestry and return a bounded snapshot."""
    root_path, _ = _source(home, root_sid)
    if run_id.startswith("codex-agent:"):
        targets = [run_id.removeprefix("codex-agent:")]
    elif cache is not None:
        targets = cache.targets(root_path, run_id, _legacy_targets)
    else:
        targets = _legacy_targets(root_path, run_id)
    if (not isinstance(targets, list) or not targets or len(targets) > 32
            or not all(isinstance(target, str) and _ID.fullmatch(target) for target in targets)):
        raise ValueError("未找到这个协作代理")
    sources = []
    for target in dict.fromkeys(targets):
        path, meta = _source(home, target)
        parent = _parent(meta)
        seen = {target}
        while parent != root_sid:
            if not parent or parent in seen or len(seen) >= 32:
                raise ValueError("协作代理不属于当前会话")
            seen.add(parent)
            _, ancestor = _source(home, parent)
            parent = _parent(ancestor)
        sources.append((target, path, meta, (seen - {target}) | {root_sid}))
    if len(sources) > 1:
        # A native wait/send call can address several agents. Preserve each
        # identity as a separate drill-down, rather than mixing their streams.
        events = [{"type": "process", "item_id": f"codex-agent:{sid}",
                   "kind": "agent", "phase": "update", "status": "unknown",
                   "title": str(meta.get("agent_path") or "协作代理")[:1024]}
                  for sid, _, meta, _ in sources]
        revision = hashlib.sha256(json.dumps(targets).encode()).hexdigest()
        if cache is not None:
            from cc_remote.wrapper.machine import _turn_detail_page
            events = _turn_detail_page(events, before=before, limit=limit, max_bytes=max_bytes)
        return events, "unknown", "协作代理", revision
    sid, path, meta, ancestors = sources[0]
    snapshot = HistorySourceFingerprint.capture(path)
    title = str(meta.get("agent_path") or "协作代理")[:1024]
    parent = _parent(meta)
    if cache is None and snapshot.size > _MAX_BYTES:
        # Full-list callers have no paging budget. The UI always uses the index.
        raise ValueError("协作代理记录过大，请分页读取")
    key = (str(home), root_sid, sid, str(path), parent, frozenset(ancestors), tool_result_max, max_bytes)
    index = cache.take(key) if cache is not None else None
    try:
        if (index is not None and snapshot == index.snapshot
                and (detail_revision or index.token) == index.token
                and (index.parent_stamp is None or index.parent_stamp == rollout_disk_stamp(
                    _source(home, parent)[0]))):
            # A cached prefix may be older than the source after an append.
            if detail_revision or index.latest:
                return index.page(before, limit, max_bytes), index.status, title, index.token

        offset, end, status, token, prefix = _detail_window(
            home, path, sid, parent, snapshot, detail_revision)
        stamp = prefix.stamp if prefix else None
        if index is not None and index.token == token:
            if prefix:
                prefix.verify(_source(home, parent)[0])
            index.snapshot, index.parent_stamp = snapshot, stamp
            index.latest = end == snapshot.size
            return index.page(before, limit, max_bytes), status, title, token

        def translate(sink=None):
            if offset is None:
                return [], None
            return codex_translate_history(
                path, tool_result_max, start_offset=offset, end_offset=end,
                snapshot_in_progress=status == "running", agent_sink=sink)

        if cache is None:
            events, _ = translate()
            output = _detail_events(events, root_sid, ancestors)
        else:
            from cc_remote.wrapper.codex_agent_index import AgentIndex
            if index:
                index.file.close()
                index = None
            pending = AgentIndex(snapshot, stamp, token, status)
            try:
                pending.build(translate, root_sid, ancestors, max_bytes)
                pending.latest = end == snapshot.size
                output = pending.page(before, limit, max_bytes)
            except BaseException:
                pending.file.close()
                raise

        try:
            after = HistorySourceFingerprint.capture(path)
            if after != snapshot:
                if ((after.device, after.inode) != (snapshot.device, snapshot.inode)
                        or after.size <= snapshot.size):
                    raise ValueError(_STALE_DETAIL)
                # Never publish a mixed projection from a rewrite + append.
                _detail_window(home, path, sid, parent, after, token)
            if prefix:
                prefix.verify(_source(home, parent)[0])
        except BaseException:
            if cache is not None:
                pending.file.close()
            raise
        if cache is not None:
            index = pending
        return output, status, title, token
    finally:
        if index is not None:
            cache.put(key, index)
