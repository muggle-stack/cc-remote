"""Bounded lifecycle extraction for an official Claude TUI transcript.

The local broker owns only the PTY.  Claude itself remains the sole writer of
its normal JSONL transcript, which gives the wrapper an engine-authored signal
for user-turn start and terminal ``end_turn`` without scraping ANSI output.
This parser intentionally extracts no prompt/tool text.
"""
from __future__ import annotations

import json
import os
import stat
from dataclasses import dataclass, field


MAX_TRANSCRIPT_LINE = 4 * 1024 * 1024
MAX_PARTIAL_LINE = MAX_TRANSCRIPT_LINE
DEFAULT_TAIL_BYTES = 16 * 1024 * 1024
_META_USER_PREFIXES = (
    "This session is being continued from a previous conversation",
    "<command-name>",
    "<command-message>",
    "<command-args>",
    "<local-command-stdout>",
    "<local-command-stderr>",
    "<task-notification>",
)
_INTERRUPTED_USER_TEXTS = {
    "[Request interrupted by user]",
    "[Request interrupted by user for tool use]",
}


def _is_interrupt(content: object) -> bool:
    if isinstance(content, list) and len(content) == 1:
        block = content[0]
        content = block.get("text") if isinstance(block, dict) and block.get("type") == "text" else None
    return isinstance(content, str) and content.strip() in _INTERRUPTED_USER_TEXTS


@dataclass(frozen=True)
class ClaudeBrokerLifecycle:
    started: tuple[str, ...] = field(default_factory=tuple)
    completed: tuple[str, ...] = field(default_factory=tuple)
    ordered: tuple[tuple[str, str], ...] = field(default_factory=tuple)
    partial: bytes = b""
    api_errors: frozenset[str] = field(default_factory=frozenset)


def _wire_id(value: object) -> str | None:
    if not isinstance(value, str) or not value or len(value) > 256:
        return None
    if any(ord(char) < 32 for char in value):
        return None
    return value


def _is_task_notification(row: dict) -> bool:
    origin = row.get("origin")
    return origin == "task-notification" or (
        isinstance(origin, dict) and origin.get("kind") == "task-notification")


def _is_real_user_message(row: dict, message: dict) -> bool:
    if (row.get("isSidechain") is True or row.get("isMeta") is True
            or row.get("isCompactSummary") is True
            or row.get("sourceToolAssistantUUID")
            or _is_task_notification(row)):
        return False
    if message.get("role") != "user":
        return False
    content = message.get("content")
    if _is_interrupt(content):
        return False
    if isinstance(content, str):
        text = content.lstrip()
        return bool(text) and not text.startswith(_META_USER_PREFIXES)
    if not isinstance(content, list):
        return False
    # Tool results are represented as user-role rows but do not start a new
    # human turn.  A genuine multimodal prompt has text/image/document blocks.
    types = {
        item.get("type") for item in content if isinstance(item, dict)
    }
    if types == {"text"}:
        text = "".join(str(item.get("text", "")) for item in content
                       if isinstance(item, dict)).lstrip()
        if not text or text.startswith(_META_USER_PREFIXES):
            return False
    return bool(types.intersection({"text", "image", "document"}))


@dataclass
class ClaudeCliTurnCursor:
    """Detect a foreground CLI completion, Stop, or rewind after a quota stop."""

    path: str
    file_id: tuple[int, int]
    offset: int
    _skip_line: bool = False
    _foreground: set[str] = field(default_factory=set)
    _superseded: bool = False

    @classmethod
    def at_end(cls, path: str) -> ClaudeCliTurnCursor | None:
        try:
            with open(path, "rb") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode):
                    return None
                if info.st_size:
                    stream.seek(info.st_size - 1)
                return cls(
                    path, (info.st_dev, info.st_ino), info.st_size,
                    _skip_line=bool(info.st_size and stream.read(1) != b"\n"),
                )
        except OSError:
            return None

    def superseded(self) -> bool | None:
        """Return None when the saved source or its current tail cannot be checked."""
        if self._superseded:
            return True
        try:
            with open(self.path, "rb") as stream:
                info = os.fstat(stream.fileno())
                if ((info.st_dev, info.st_ino) != self.file_id
                        or info.st_size < self.offset):
                    return None
                stream.seek(self.offset)
                # Read incrementally, including when a cold session grew by
                # several megabytes. Incomplete records are retried in place.
                budget = MAX_TRANSCRIPT_LINE
                while budget > 0:
                    line = stream.readline(MAX_TRANSCRIPT_LINE + 1)
                    complete = line.endswith(b"\n")
                    if not complete and len(line) <= MAX_TRANSCRIPT_LINE:
                        # The holder/launch checks govern busy turns. A torn EOF
                        # alone is not evidence that the reservation is obsolete.
                        break
                    self.offset += len(line)
                    budget -= len(line)
                    if self._skip_line or not complete or len(line) > MAX_TRANSCRIPT_LINE:
                        self._skip_line = not complete
                    elif self._observe(line):
                        self._superseded = True
                        return True
                return False if stream.tell() == os.fstat(stream.fileno()).st_size else None
        except OSError:
            return None

    def _observe(self, line: bytes) -> bool:
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            return False
        if (not isinstance(row, dict) or row.get("isSidechain") is True
                or _is_task_notification(row)):
            return False
        kind, uid = row.get("type"), _wire_id(row.get("uuid"))
        if kind == "last-prompt" and row.get("explicit") is True and row.get("rewound") is True:
            return True
        if uid is None:
            return False
        message = row.get("message")
        parent = _wire_id(row.get("parentUuid"))
        if kind == "system" and row.get("subtype") == "compact_boundary":
            if _wire_id(row.get("logicalParentUuid")) in self._foreground:
                self._foreground.add(uid)
            return False
        if not isinstance(message, dict):
            return False
        entrypoint = row.get("entrypoint")
        cli_source = entrypoint in (None, "cli") and row.get("promptSource") != "sdk"
        if kind == "user":
            content = message.get("content")
            if _is_real_user_message(row, message):
                self._foreground = {uid} if entrypoint == "cli" and cli_source else set()
            elif _is_interrupt(content):
                return (
                    bool(self._foreground)
                    and cli_source
                    and message.get("role") == "user"
                    and (row.get("parentUuid") is None or parent in self._foreground)
                )
            elif parent in self._foreground and (
                row.get("isCompactSummary") is True or (
                    isinstance(content, list)
                    and any(isinstance(block, dict) and block.get("type") == "tool_result"
                            for block in content))
            ):
                self._foreground.add(uid)
        elif (kind == "assistant" and message.get("role") == "assistant"
              and parent in self._foreground and cli_source and not row.get("isMeta")):
            if row.get("isApiErrorMessage") is True or message.get("error"):
                self._foreground.clear()
            elif message.get("stop_reason") == "end_turn":
                return True
            else:
                self._foreground.add(uid)
        return False


def parse_claude_broker_lifecycle(
    data: bytes,
    partial: bytes = b"",
) -> ClaudeBrokerLifecycle:
    """Extract ordered turn boundaries from one bounded append chunk.

    The caller retains ``partial`` between reads.  Oversized unterminated rows
    are discarded fail-closed so a corrupt transcript cannot grow the wrapper
    indefinitely; later newline-delimited records remain recoverable.
    """
    blob = partial + data
    pieces = blob.split(b"\n")
    trailing = pieces.pop() if pieces else b""
    if len(trailing) > MAX_PARTIAL_LINE:
        trailing = b""

    started: list[str] = []
    completed: list[str] = []
    ordered: list[tuple[str, str]] = []
    api_errors: set[str] = set()
    for raw in pieces:
        if not raw or len(raw) > MAX_TRANSCRIPT_LINE:
            continue
        try:
            row = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue
        if not isinstance(row, dict) or row.get("isSidechain") is True:
            continue
        if (row.get("type") == "last-prompt" and row.get("rewound") is True
                and row.get("explicit") is True):
            ordered.append(("completed", "rewind"))
            continue
        message = row.get("message")
        if not isinstance(message, dict):
            continue
        uid = _wire_id(row.get("uuid"))
        if uid is None:
            continue
        if row.get("type") == "user" and _is_interrupt(message.get("content")):
            completed.append(uid)
            ordered.append(("completed", uid))
            continue
        if row.get("type") == "user" and _is_real_user_message(row, message):
            started.append(uid)
            ordered.append(("started", uid))
            continue
        if (row.get("type") == "assistant"
                and message.get("role") == "assistant"
                and (message.get("stop_reason") == "end_turn"
                     or row.get("isApiErrorMessage") is True)):
            completed.append(uid)
            ordered.append(("completed", uid))
            if row.get("isApiErrorMessage") is True:
                api_errors.add(uid)

    return ClaudeBrokerLifecycle(
        started=tuple(started),
        completed=tuple(completed),
        ordered=tuple(ordered),
        partial=trailing,
        api_errors=frozenset(api_errors),
    )


def first_claude_sdk_user_id(data: bytes) -> str | None:
    """Return the first real top-level user UUID proven to be SDK-authored.

    This is deliberately stricter than text matching: ``promptId`` is native
    Claude metadata and is unrelated to the browser message id. A tool-result
    envelope, sidechain, meta row, malformed line, or row without explicit SDK
    provenance cannot establish the binding.
    """
    if not data or not data.endswith(b"\n"):
        return None
    rows: list[dict] = []
    try:
        for raw in data.splitlines():
            if not raw.strip():
                continue
            row = json.loads(raw)
            if not isinstance(row, dict):
                return None
            rows.append(row)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None

    for row in rows:
        if (
            row.get("entrypoint") != "sdk-py"
            and row.get("promptSource") != "sdk"
        ):
            continue
        message = row.get("message")
        if (
            row.get("type") != "user"
            or not isinstance(message, dict)
            or not _is_real_user_message(row, message)
        ):
            continue
        return _wire_id(row.get("uuid"))
    return None


def claude_broker_tail_state(
    path: str,
    max_bytes: int = DEFAULT_TAIL_BYTES,
    *, snapshot_size: int | None = None,
) -> tuple[bool, bytes]:
    """Return whether the latest top-level turn is active plus trailing bytes."""
    if not 1 <= max_bytes <= DEFAULT_TAIL_BYTES:
        raise ValueError("invalid Claude transcript tail limit")
    size = os.path.getsize(path)
    if snapshot_size is not None:
        size = min(size, max(0, snapshot_size))
    start = max(0, size - max_bytes)
    with open(path, "rb") as stream:
        stream.seek(start)
        data = stream.read(size - start)
    if start:
        _discarded, separator, data = data.partition(b"\n")
        if not separator:
            return False, b""
    parsed = parse_claude_broker_lifecycle(data)
    active = False
    for kind, _event_id in parsed.ordered:
        active = kind == "started"
    return active, parsed.partial
