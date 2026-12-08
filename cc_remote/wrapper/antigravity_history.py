"""Read native transcript metadata that Antigravity omits from ACP."""
from __future__ import annotations

from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import stat
from uuid import UUID

from cc_remote.protocol import AssistantMsgEnd, Delta, ProcessStatus, ToolResult, ToolUse
from cc_remote.session_messages import parse_message
from cc_remote.wrapper.antigravity_stream import AntigravityTranscript, event_id, records, text, wire_session_id
from cc_remote.wrapper.sanitize import bounded_tool_input

_MAX_TRANSCRIPT_BYTES = 16 * 1024 * 1024


@dataclass
class NativeTurnTime:
    prompt: bytes
    sent_at: float | None
    answer: bytes | None = None
    answered_at: float | None = None


def _fingerprint(value: str) -> bytes:
    return sha256(value.strip().encode("utf-8", errors="replace")).digest()


def _prompt_text(value: str) -> str:
    prefix = "<USER_REQUEST>\n"
    if value.startswith(prefix):
        body, end, _ = value[len(prefix):].rpartition("\n</USER_REQUEST>")
        if end:
            value = body
    message = parse_message(value)
    return message.prompt if message else value


def _time(value) -> float | None:
    if not isinstance(value, str) or len(value) > 64:
        return None
    try:
        date = datetime.fromisoformat(value)
        if date.tzinfo is not None and (stamp := date.timestamp()) > 0:
            return stamp
    except (ValueError, OverflowError, OSError):
        pass
    return None


def _read_transcript_tail(home: Path, native_id: str, limit: int = _MAX_TRANSCRIPT_BYTES) -> bytes:
    if wire_session_id(native_id) is None:
        return b""
    try:
        root = (home / ".gemini/antigravity-cli/brain").resolve(strict=True)
        path = root / native_id / ".system_generated/logs/transcript.jsonl"
        if path.resolve(strict=True) != path:
            return b""
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                return b""
            offset = max(0, info.st_size - limit)
            stream.seek(offset)
            body = stream.read(limit)
            return body.partition(b"\n")[2] if offset else body
    except (OSError, ValueError, RuntimeError):
        return b""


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
        directory = (home / ".gemini/antigravity-cli").resolve(strict=True)
        path = directory / "conversation_summaries.db"
        info = path.stat(follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            return {}
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=.15)) as db:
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
    for raw in _read_transcript_tail(home, child, 2 * 1024 * 1024).splitlines()[-512:]:
        try:
            row = json.loads(raw)
        except (ValueError, RecursionError):
            continue
        if not isinstance(row, dict) or row.get("type") != "PLANNER_RESPONSE":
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
    for line in _read_transcript_tail(home, native_id).splitlines():
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(row, dict) or not isinstance(content := row.get("content"), str):
            continue
        if row.get("type") == "USER_INPUT":
            turns.append(NativeTurnTime(_fingerprint(_prompt_text(content)), _time(row.get("created_at"))))
        elif row.get("type") == "PLANNER_RESPONSE" and turns and content.strip():
            turns[-1].answer = _fingerprint(content)
            turns[-1].answered_at = _time(row.get("created_at"))
    return turns


def _replay_key(group: list[dict]) -> tuple[bytes, bytes | None]:
    prompt = _fingerprint(group[0]["prompt"])
    visible = [entry for entry in group if entry["type"] == "delta" and entry.get("channel") != "thinking"]
    if not visible:
        return prompt, None
    final_id = visible[-1]["message_id"]
    answer = "".join(entry["text"] for entry in visible if entry["message_id"] == final_id)
    return prompt, _fingerprint(answer)


def apply_native_turn_times(transcript: AntigravityTranscript, native: list[NativeTurnTime]) -> None:
    groups = [group for group in transcript.groups.values() if group and group[0]["type"] == "user_msg"]
    if not groups or not native:
        return
    keys = [_replay_key(group) for group in groups]
    tail = native[-len(groups):]
    if len(native) == transcript.replay_turns and [turn.prompt for turn in tail] == [key[0] for key in keys]:
        # Matching prompt order also resolves repeated identical turns.
        matches = tail
    else:
        # If the native log and replay have different boundaries, only match
        # a prompt/answer pair that occurs once in each source.
        by_key: dict[tuple[bytes, bytes | None], list[NativeTurnTime]] = defaultdict(list)
        for turn in native:
            by_key[turn.prompt, turn.answer].append(turn)
        counts = Counter(keys)
        matches = [by_key[key][0] if counts[key] == len(by_key[key]) == 1 else None for key in keys]
    for group, key, match in zip(groups, keys, matches, strict=True):
        if match is None:
            continue
        if match.sent_at is not None:
            group[0].setdefault("ts", match.sent_at)
        if (key[1] is not None and key[1] == match.answer and match.answered_at is not None
                and (match.sent_at is None or match.answered_at >= match.sent_at)):
            for entry in group:
                if entry["type"] == "turn_end":
                    entry.setdefault("ts", match.answered_at)
