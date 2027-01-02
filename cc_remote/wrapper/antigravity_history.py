"""Read native transcript metadata that Antigravity omits from ACP."""
from __future__ import annotations

from collections import Counter, defaultdict
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from hashlib import sha256
from io import BytesIO
from itertools import islice
import json
import os
from pathlib import Path
import sqlite3
import stat
from uuid import UUID

from cc_remote.protocol import (
    MAX_SAFE_WIRE_INTEGER, AssistantMsgEnd, Delta, ProcessEvent, ProcessStatus, ToolResult, ToolUse, UserMsg,
)
from cc_remote.session_messages import parse_message
from cc_remote.wrapper.antigravity_stream import (
    AntigravityTranscript, event_id, records, reply_variants, text, wire_session_id,
)
from cc_remote.wrapper.sanitize import bounded_tool_input

_MAX_TRANSCRIPT_BYTES = 16 * 1024 * 1024
NATIVE_HISTORY_REVISION = "agy-local-history"


@dataclass
class NativeTurnTime:
    prompt: bytes
    sent_at: float | None
    answer: bytes | None = None
    answered_at: float | None = None
    tool_count: int = 0
    checkpoints: list[tuple[int, _Checkpoint]] = field(default_factory=list)


@dataclass
class _Checkpoint:
    step: int
    stamp: float | None
    before: int | None
    after: int | None = None

    def frame(self, native_id: str, turn: str) -> ProcessEvent:
        summary = None
        if self.before is not None and self.after is not None:
            summary = f"请求输入 {self.before:,} → {self.after:,} tokens"
        elif self.before is not None:
            summary = f"压缩输入 {self.before:,} tokens"
        elif self.after is not None:
            summary = f"压缩后请求输入 {self.after:,} tokens"
        return ProcessEvent(
            item_id=event_id("agy-compact", native_id, self.step), turn_id=turn,
            kind="compaction", phase="end", status="succeeded", title="压缩上下文", summary=summary,
            **({"ts": self.stamp} if self.stamp is not None else {}),
        )


def _request_input(row: dict) -> int | None:
    # Native log counters, like ACP prompt usage, separate uncached input
    # from cache reads/writes. Output is the summary, not the new context.
    counts = (row.get("input_tokens"), row.get("cache_read_tokens", 0), row.get("cache_write_tokens", 0))
    if all(type(n) is int and n >= 0 for n in counts) and 0 < sum(counts) <= MAX_SAFE_WIRE_INTEGER:
        return sum(counts)
    return None


def _native_steps(lines, check=None):
    """Look ahead just one step. Never pass through a checkpoint's private text."""
    pending = None
    position = 0
    for raw in lines:
        if check:
            check()
        try:
            row = json.loads(raw)
        except (ValueError, RecursionError):
            row = None
        if not isinstance(row, dict):
            row = {}
        step = row.get("step_index")
        if pending is not None:
            if (row.get("type") == "PLANNER_RESPONSE" and row.get("source") == "MODEL"
                    and row.get("status") == "DONE" and type(step) is int and step == pending.step + 1):
                pending.after = _request_input(row)
            yield position, b"", pending
            pending = None
        position += len(raw)
        if row.get("type") == "CHECKPOINT":
            if (row.get("source") == "SYSTEM" and row.get("status") == "DONE"
                    and type(step) is int and 0 <= step <= MAX_SAFE_WIRE_INTEGER):
                pending = _Checkpoint(step, _time(row.get("created_at")), _request_input(row))
            continue
        yield position, raw, row
    if pending is not None:
        yield position, b"", pending


def read_recent_checkpoint(home: Path, native_id: str, since: float) -> _Checkpoint | None:
    tail = _read_transcript_tail(home, native_id, 256 * 1024)
    if b"CHECKPOINT" not in tail:
        return None
    latest = None
    for _, _, row in _native_steps(BytesIO(tail)):
        if isinstance(row, _Checkpoint):
            if row.stamp is not None and row.stamp >= since:
                latest = row
        elif row.get("type") == "USER_INPUT":
            latest = None
    return latest


def _fingerprint(value: str) -> bytes:
    return sha256(value.strip().encode("utf-8", errors="replace")).digest()


def _user_request(value: str) -> str:
    prefix = "<USER_REQUEST>\n"
    if value.startswith(prefix):
        body, end, _ = value[len(prefix):].rpartition("\n</USER_REQUEST>")
        if end:
            return body
    return value


def _prompt_text(value: str) -> str:
    value = _user_request(value)
    message = parse_message(value)
    return message.prompt if message else value


def _time(value) -> float | None:
    if not isinstance(value, str) or len(value) > 64:
        return None
    try:
        date = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
        if date.tzinfo is not None and (stamp := date.timestamp()) > 0:
            return stamp
    except (ValueError, OverflowError, OSError):
        pass
    return None


@contextmanager
def _open_transcript(home: Path, native_id: str, *, full: bool = False):
    if wire_session_id(native_id) is None:
        raise ValueError("invalid Gemini conversation ID")
    root = (home / ".gemini/antigravity-cli/brain").resolve(strict=True)
    name = "transcript_full.jsonl" if full else "transcript.jsonl"
    path = root / native_id / ".system_generated/logs" / name
    if path.resolve(strict=True) != path:
        raise PermissionError("Gemini transcript must not be a symlink")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or (full and info.st_nlink != 1):
            raise PermissionError("Gemini transcript must be a local file owned by this user")
        yield stream, info


@contextmanager
def _history_files(home: Path, native_id: str):
    """The compact log owns event positions. The optional full log may only expand verified excerpts."""
    with ExitStack() as stack:
        compact = stack.enter_context(_open_transcript(home, native_id))
        try:
            full = stack.enter_context(_open_transcript(home, native_id, full=True))
        except (OSError, ValueError, RuntimeError):
            full = None
        yield (compact, full) if full else (compact,)


def _transcript_tail(stream, size: int, limit: int, check=None) -> tuple[int, bytes]:
    offset = max(0, size - limit)
    stream.seek(max(0, offset - 1))
    at_boundary = not offset or stream.read(1) == b"\n"
    if check:
        chunks = []
        remaining = min(size, limit)
        while remaining:
            check()
            chunk = stream.read(min(remaining, 512 * 1024))
            if not chunk:
                raise OSError("short Gemini transcript")
            chunks.append(chunk)
            remaining -= len(chunk)
        body = b"".join(chunks)
    else:
        body = stream.read(min(size, limit))
    if not at_boundary:
        prefix, newline, body = body.partition(b"\n")
        offset += len(prefix) + len(newline)
    return offset, body


def _read_transcript_tail(home: Path, native_id: str, limit: int = _MAX_TRANSCRIPT_BYTES) -> bytes:
    try:
        with _open_transcript(home, native_id) as (stream, info):
            return _transcript_tail(stream, info.st_size, limit)[1]
    except (OSError, ValueError, RuntimeError):
        return b""


@contextmanager
def _native_summaries(home: Path):
    path = (home / ".gemini/antigravity-cli").resolve(strict=True) / "conversation_summaries.db"
    info = path.stat(follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
        raise PermissionError("invalid Gemini conversation catalog")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=.15)) as db:
        yield db


@dataclass(frozen=True)
class NativeHistory:
    source: tuple[int, ...] | None
    revision: str
    transcript: AntigravityTranscript


def _source(*infos: os.stat_result) -> tuple[int, ...]:
    return tuple(n for info in infos for n in (
        info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))


def _reply_key(row: dict) -> tuple[int, str] | None:
    step, stamp = row.get("step_index"), row.get("created_at")
    if (row.get("type") == "PLANNER_RESPONSE" and row.get("source") == "MODEL"
            and row.get("status") == "DONE" and type(step) is int and 0 <= step <= MAX_SAFE_WIRE_INTEGER
            and _time(stamp) is not None):
        return step, stamp
    return None


def _full_replies(body, stream, info, check) -> dict[tuple[int, str], str]:
    # Only collect long, public answers. Never import prompts, thoughts, tool
    # arguments or checkpoint summaries from the more detailed log.
    excerpts = (line for line in BytesIO(body) if b'"truncated_fields"' in line and b'<truncated ' in line)
    wanted = set()
    for _, _, row in _native_steps(excerpts, check):
        if isinstance(row, dict) and (key := _reply_key(row)):
            fields = row.get("truncated_fields")
            if isinstance(fields, list) and "content" in fields:
                wanted.add(key)
    if not wanted:
        return {}
    replies = {}
    # Full logs may contain large tool results. Stream only the bounded tail.
    offset = max(0, info.st_size - _MAX_TRANSCRIPT_BYTES)
    stream.seek(max(0, offset - 1))
    boundary = not offset or stream.read(1) == b"\n"
    while stream.tell() < info.st_size:
        if check:
            check()
        raw = stream.readline(min(4 * 1024 * 1024, info.st_size - stream.tell()))
        if not raw:
            break
        started_at_boundary, boundary = boundary, raw.endswith(b"\n")
        if not started_at_boundary or not boundary or b'PLANNER_RESPONSE' not in raw:
            continue
        try:
            row = json.loads(raw)
        except (ValueError, RecursionError):
            continue
        if not isinstance(row, dict) or (key := _reply_key(row)) not in wanted:
            continue
        value = row.get("content")
        fields = row.get("truncated_fields", [])
        # Duplicate keys are ambiguous, even if only one answer looks right.
        if (key in replies or not isinstance(fields, list) or "content" in fields
                or not isinstance(value, str) or len(value) > 512 * 1024):
            replies[key] = ""
            continue
        try:
            value.encode("utf-8")
            replies[key] = value
        except UnicodeEncodeError:
            replies[key] = ""
    return replies


def read_native_history(home: Path, native_id: str, cached: NativeHistory | None, *, check=None) -> NativeHistory | None:
    """Project one saved conversation without a workspace, ACP, or an agent."""
    empty = False
    source = None
    transcript = AntigravityTranscript(native_id)
    try:
        try:
            with _native_summaries(home) as db:
                row = db.execute(
                    "SELECT parent_conversation_id, step_count FROM conversation_summaries WHERE conversation_id = ?",
                    (native_id,),
                ).fetchone()
                if row is None or row[0]:
                    return None
                empty = row[1] == 0
        except FileNotFoundError:
            # Older installations may only have the standalone transcript.
            pass
        try:
            with _history_files(home, native_id) as files:
                stream, info = files[0]
                source = _source(*(meta for _, meta in files))
                if cached and cached.source == source:
                    return cached
                offset, body = _transcript_tail(stream, info.st_size, _MAX_TRANSCRIPT_BYTES, check)
                replies = None
                if len(files) == 2 and b'<truncated ' in body:
                    replies = _full_replies(body, *files[1], check)
                if _source(*(os.fstat(f.fileno()) for f, _ in files)) != source:
                    return None
            transcript = _project_history(native_id, offset, body, check, replies=replies)
        except FileNotFoundError:
            if not empty:
                return None
    except (OSError, ValueError, RuntimeError, sqlite3.Error):
        return None

    if not transcript.groups and not empty:
        return None
    revision = event_id(NATIVE_HISTORY_REVISION, native_id, source)
    return NativeHistory(source, revision, transcript)


def _project_history(native_id: str, offset: int, body: bytes, check=None, *, replies=None) -> AntigravityTranscript:
    transcript = AntigravityTranscript(native_id)
    stream = BytesIO(body)
    answered_at = None
    pending_tool = None

    def finish_turn():
        turn = transcript.turn_id
        transcript.complete(replay=True)
        if turn and answered_at is not None:
            transcript.groups[turn][-1]["ts"] = answered_at

    for end, _, row in _native_steps(stream, check):
        previous_tool, pending_tool = pending_tool, None
        if isinstance(row, _Checkpoint):
            if turn := transcript.turn_id:
                for frame in transcript.close_message():
                    transcript.remember(frame, replay=True)
                transcript.remember(row.frame(native_id, turn), replay=True)
            continue
        kind = row.get("type")
        position = offset + end
        if kind == "USER_INPUT" and isinstance(row.get("content"), str):
            finish_turn()
            answered_at = None
            turn = event_id("agy-local-turn", native_id, position)
            transcript.start(UserMsg(msg_id=turn, prompt=_user_request(row["content"])), replay=True)
            if (stamp := _time(row.get("created_at"))) is not None:
                transcript.groups[turn][0]["ts"] = stamp
            for media in islice(records(row.get("media")), 16):
                transcript.load_update({"sessionUpdate": "user_message_chunk", "content": {
                    "type": "image", "mimeType": media.get("mime_type"), "data": media.get("data"),
                }})
        elif kind == "PLANNER_RESPONSE" and transcript.turn_id:
            # A cold projection can suggest a boundary from the native ledger.
            # The runtime must match it to a real ACP replay before forking.
            step = row.get("step_index")
            reply = (f"step-{step}" if type(step) is int and row.get("status") == "DONE"
                     and row.get("source") == "MODEL" and not row.get("tool_calls") else None)
            for key, channel in (("thinking", "agent_thought_chunk"), ("content", "agent_message_chunk")):
                if value := text(row.get(key), 512 * 1024):
                    fields = row.get("truncated_fields")
                    if key == "content" and isinstance(fields, list) and "content" in fields:
                        full = replies.get(_reply_key(row)) if replies else None
                        variants = reply_variants(full) if full else ()
                        if len(variants) == 2 and variants[1] == value.strip():
                            value = full
                        else:
                            transcript.has_incomplete_replies = True
                    transcript.load_update({"sessionUpdate": channel, "messageId": reply,
                                            "content": {"type": "text", "text": value}})
                    if key == "content":
                        answered_at = _time(row.get("created_at"))
            calls = list(islice(records(row.get("tool_calls")), 32))
            for index, call in enumerate(calls):
                if name := text(call.get("name"), 256):
                    tool_id = f"{position}:{index}"
                    transcript.load_update({
                        "sessionUpdate": "tool_call", "toolCallId": tool_id,
                        "name": name, "kind": "execute" if name == "run_command" else name,
                        "title": name, "rawInput": call.get("args"),
                    })
                    if len(calls) == 1 and type(step := row.get("step_index")) is int:
                        pending_tool = (step + 1, tool_id)
        elif (kind == "GENERIC" and previous_tool and row.get("step_index") == previous_tool[0]
              and row.get("status") in ("DONE", "ERROR")):
            # The log has no tool-call ID on output rows. Only associate the
            # immediately following native step of a single-call response.
            transcript.load_update({
                "sessionUpdate": "tool_call_update", "toolCallId": previous_tool[1],
                "status": "completed" if row["status"] == "DONE" else "failed",
                "rawOutput": text(row.get("content"), 128 * 1024),
            })
    finish_turn()
    return transcript


@dataclass(frozen=True)
class NativeSubagentDispatch:
    child: str
    created_at: float | None


def read_native_subagent_dispatches(
    home: Path, native_id: str, steps: set[int],
    *, recipient: str | None = None, run_id: str | None = None,
) -> dict[int, NativeSubagentDispatch]:
    """Verify a child against an actual dispatch in this parent's transcript."""
    result = {}
    marker = b"Created the following subagent:"
    decoder = json.JSONDecoder()
    try:
        if recipient and str(UUID(recipient)) != recipient:
            return result
    except ValueError:
        return result
    recipient_bytes = recipient.encode() if recipient else None
    limit = _MAX_TRANSCRIPT_BYTES if recipient or run_id else 1024 * 1024
    for line in reversed(_read_transcript_tail(home, native_id, limit).splitlines()):
        if marker not in line or (recipient_bytes and recipient_bytes not in line):
            continue
        try:
            row = json.loads(line)
            if not isinstance(row, dict) or row.get("type") != "GENERIC":
                continue
            step, content = row.get("step_index"), row.get("content")
            if (type(step) is not int or (not recipient and not run_id and step not in steps)
                    or step in result or not isinstance(content, str)):
                continue
            _, _, output = content.partition("\nCreated the following subagent:\n")
            value, _ = decoder.raw_decode(output.lstrip())
            child = value.get("conversationId") if isinstance(value, dict) else None
            if (isinstance(child, str) and len(child) == 36 and str(UUID(child)) == child and child != native_id
                    and (not recipient or child == recipient)
                    and (not run_id or event_id("agy-subagent", native_id, child) == run_id)):
                result[step] = NativeSubagentDispatch(child, _time(row.get("created_at")))
        except (ValueError, RecursionError):
            continue
        if result and (recipient or run_id or result.keys() == steps):
            break
    return result


@dataclass(frozen=True)
class NativeSubagentStatus:
    status: ProcessStatus
    updated_at: float


def read_native_subagent_statuses(
    home: Path, parent: str, children: set[str],
) -> dict[str, NativeSubagentStatus]:
    """Read authoritative idle/active state for already verified direct children."""
    if not children:
        return {}
    try:
        with _native_summaries(home) as db:
            placeholders = ",".join("?" for _ in children)
            rows = db.execute(
                "SELECT conversation_id, status, not_fully_idle, killed, last_modified_time "
                "FROM conversation_summaries WHERE parent_conversation_id = ? "
                f"AND conversation_id IN ({placeholders})", (parent, *children),
            ).fetchall()
    except (OSError, ValueError, RuntimeError, sqlite3.Error):
        return {}
    result = {}
    for child, status, not_idle, killed, updated in rows:
        if (stamp := _time(updated)) is None:
            continue
        if killed == 1:
            state = "interrupted"
        elif status == "CASCADE_RUN_STATUS_IDLE" and not_idle == 0:
            state = "succeeded"
        elif not_idle == 1:
            state = "running"
        else:
            continue
        result[child] = NativeSubagentStatus(state, stamp)
    return result


def read_native_subagent_detail(home: Path, child: str, run_id: str) -> tuple[list[dict], str]:
    """Read events and their revision from the same bounded transcript window."""
    events = []
    revision = sha256(run_id.encode("utf-8"))
    lines = _read_transcript_tail(home, child, 2 * 1024 * 1024).splitlines()[-512:]
    for _, raw, row in _native_steps(lines):
        if isinstance(row, _Checkpoint):
            event = row.frame(child, run_id).model_dump(mode="json", exclude_none=True, exclude={"ts"})
            if row.stamp is not None:
                event["ts"] = row.stamp
            events.append(event)
            revision.update(json.dumps(event, sort_keys=True).encode())
            continue
        if row.get("type") != "PLANNER_RESPONSE":
            continue
        step = row.get("step_index")
        if type(step) is not int or step < 0:
            continue
        stamp = _time(row.get("created_at"))
        frames = []
        for key, channel in (("thinking", "thinking"), ("content", "final")):
            if content := text(row.get(key), 24 * 1024):
                identity = event_id("agy-agent-text", run_id, f"{step}:{key}")
                frames.extend((
                    Delta(message_id=identity, turn_id=run_id, channel=channel, text=content),
                    AssistantMsgEnd(message_id=identity, turn_id=run_id, channel=channel),
                ))
        for index, tool in enumerate(list(records(row.get("tool_calls")))[:32]):
            if name := text(tool.get("name"), 256):
                identity = event_id("agy-agent-tool", run_id, f"{step}:{index}")
                frames.extend((
                    ToolUse(message_id=identity, tool_use_id=identity, turn_id=run_id,
                            tool=name, title=name, input=bounded_tool_input(tool.get("args") or {}, 8 * 1024)),
                    ToolResult(tool_use_id=identity, turn_id=run_id, content="", is_error=False, status="unknown"),
                ))
        if frames:
            revision.update(b"\n")
            revision.update(raw)
        for frame in frames:
            event = frame.model_dump(mode="json", exclude_none=True, exclude={"ts"})
            if stamp is not None:
                event["ts"] = stamp
            events.append(event)
    return events, f"agy-detail-{revision.hexdigest()}"


def read_native_turn_times(home: Path, native_id: str) -> list[NativeTurnTime]:
    turns: list[NativeTurnTime] = []
    for _, _, row in _native_steps(BytesIO(_read_transcript_tail(home, native_id))):
        if isinstance(row, _Checkpoint):
            if turns:
                turns[-1].checkpoints.append((turns[-1].tool_count, row))
            continue
        content = row.get("content")
        if row.get("type") == "USER_INPUT" and isinstance(content, str):
            turns.append(NativeTurnTime(_fingerprint(_prompt_text(content)), _time(row.get("created_at"))))
        elif row.get("type") == "PLANNER_RESPONSE" and turns:
            turns[-1].tool_count += sum(1 for call in records(row.get("tool_calls")) if call.get("name"))
            if isinstance(content, str) and content.strip():
                turns[-1].answer = _fingerprint(content)
                turns[-1].answered_at = _time(row.get("created_at"))
    return turns


def _replay_keys(group: list[dict]) -> list[tuple[bytes, bytes | None]]:
    prompt = _fingerprint(group[0]["prompt"])
    visible = [entry for entry in group if entry["type"] == "delta" and entry.get("channel") != "thinking"]
    if not visible:
        return [(prompt, None)]
    final_id = visible[-1]["message_id"]
    answer = "".join(entry["text"] for entry in visible if entry["message_id"] == final_id)
    return [(prompt, _fingerprint(value)) for value in reply_variants(answer)]


def apply_native_turn_times(transcript: AntigravityTranscript, native: list[NativeTurnTime]) -> None:
    groups = [group for group in transcript.groups.values() if group and group[0]["type"] == "user_msg"]
    if not groups or not native:
        return
    candidates = [_replay_keys(group) for group in groups]
    tail = native[-len(groups):]
    if len(native) == transcript.replay_turns and [turn.prompt for turn in tail] == [keys[0][0] for keys in candidates]:
        # Matching prompt order also resolves repeated identical turns.
        matches = tail
    else:
        # If the native log and replay have different boundaries, only match
        # a prompt/answer pair that occurs once in each source.
        by_key: dict[tuple[bytes, bytes | None], list[NativeTurnTime]] = defaultdict(list)
        for turn in native:
            by_key[turn.prompt, turn.answer].append(turn)
        counts = Counter(key for keys in candidates for key in keys)
        matches = []
        for keys in candidates:
            found = [key for key in keys if key in by_key]
            if len(found) == 1 and counts[found[0]] == len(by_key[found[0]]) == 1:
                matches.append(by_key[found[0]][0])
            else:
                matches.append(None)
    for group, keys, match in zip(groups, candidates, matches, strict=True):
        if match is None:
            continue
        if match.sent_at is not None:
            group[0].setdefault("ts", match.sent_at)
        if match.checkpoints:
            # ACP replay omits checkpoints. Only insert at a verified turn
            # boundary when the tool sequence can be reconciled.
            boundaries = [1] + [i + 1 for i, row in enumerate(group) if row["type"] == "tool_result"]
            if len(boundaries) == match.tool_count + 1:
                for count, checkpoint in reversed(match.checkpoints):
                    frame = checkpoint.frame(transcript.native_id, group[0]["msg_id"])
                    transcript.remember(frame, replay=True, before=boundaries[count])
        if (match.answer is not None and (match.prompt, match.answer) in keys and match.answered_at is not None
                and (match.sent_at is None or match.answered_at >= match.sent_at)):
            for entry in group:
                if entry["type"] == "turn_end":
                    entry.setdefault("ts", match.answered_at)
