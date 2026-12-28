"""Persistent, rebuildable materialized history pages.

The engine transcript/rollout remains the source of truth.  This store keeps
only derived conversation pages so opening a session does not repeatedly scan
and translate the same JSONL bytes.  Every row is bound to a strong-enough
source fingerprint and can therefore be discarded without affecting engine
state or recovery.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import sys
import time
from collections import OrderedDict
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from threading import BoundedSemaphore, Lock, RLock
from typing import Any, Callable

from cc_remote.wrapper.rollout_io import rollout_fstat, rollout_open
from cc_remote.wrapper.codex_delegation import codex_message_target
from cc_remote.wrapper.claude_rewind_history import rewind_anchor_row
from cc_remote.wrapper.claude_index import (
    NEED_WALK, PLAN_ROWS, PendingRows, QueueContent, index_line, new_prefix_digest, row_facts,
    unverified_chunks,
    verify_chunk,
    verify_prefix,
    whole_chunks,
)

from cc_remote.attachments import (
    ALLOWED_IMAGE_TYPES,
    MAX_IMAGE_DIMENSION,
    MAX_IMAGE_PIXELS,
    MAX_SINGLE_ATTACHMENT_BYTES,
    decode_attachment,
    image_dimensions,
)
from cc_remote.protocol import ConversationTurn, TimedMessage
from cc_remote.wrapper.usage_limit import is_usage_limit_failure
from cc_remote.wrapper.history_responses import event_ms as _event_ms, response_process_summaries


# v17 also discards Codex pages whose legacy rollout user rows were materialized
# without the adjacent native app-server item id used by the live stream. v18
# rebuilds page projections once: older summary pages could be truncated against
# source-complete event size before lightweight turns were materialized. v19
# rebuilds summaries with exact/unknown process-detail metadata; raw details,
# image assets, and compact ancestry remain source-valid. v20 adds the Claude
# Agent detail cache. v21 discards Codex pages/details that may contain parser-
# time timestamps created when official turns omitted startedAt/completedAt.
# v22 rebuilds Claude pages/details whose browser-message alias may have been
# attached to a synthetic interrupt marker instead of the replacement prompt.
# v23 rebuilds Codex projections whose bounded single-turn tail treated a late
# compaction marker as the first public-process timestamp.
# v24 rebuilds Codex pages after source-bound live process clocks become an
# independent input which can change without modifying rollout bytes. v25
# rebuilds Codex pages whose leading compact marker was projected as a separate
# prompt-less turn before the owning user item reached the full snapshot. v26
# rebuilds Claude pages/details whose terminal clock could be extended by a
# cold-resume task notification appended after the final answer. v27 rebuilds
# Claude narrative projections so image-producing Read results use the lazy
# view-image projection instead of cached textual tool output. v28 rebuilds
# Codex narrative projections that discarded native async question metadata.
# v29 rebuilds Codex summary pages where an async question hid a normal answer
# without phase metadata. Source-complete details and binary assets remain valid.
# v30 rebuilds Codex narrative rows with bounded generated-image references.
# Binary assets and other engines' projections remain source-valid.
# v31 retains native model fallback notes and durable per-turn file summaries.
# v32 repairs missing file summaries on the full-page cache population path.
# v35 preserves task_complete.error and binds assistant-only native turns.
# v36 restores explicit usage-limit failures and their native retry dates.
# v37 restores reviewed policy-refusal copy across both branch histories.
# Rebuild pages which promoted an RPC-accepted steer's presentation clock to
# process presence before the native user segment existed.
# v39 hides local command caveats and preserves the pre-compact answer clock.
# v40 gives real Claude background replies their source completion time while
# retaining the old boundary for task bookkeeping without a reply.
# v41 keeps native isMeta recovery prompts inside their original human turn.
# v42 replaces recovered text prefixes and bounds summary answer block counts.
# v43 makes manual /compact a visible turn owning its native boundary.
# v44 restores consumed human queued_command attachments as visible inputs.
# v45 restores public AgentMessage records in new Codex rollouts and the
# native owner of source-window tails. Old tools-only projections must rebuild.
# v46 restores native commands, source clocks and closed segment envelopes.
# v47 preserves native cross-thread provenance and outgoing message receipts.
# v48 retains Codex async task receipt boundaries in compact summaries.
# v49 retains native child/task return identities for all engines.
# v50 keeps return-link metadata out of process counts and timing.
# v51 repairs Claude's failed-answer -> native background continuation scope.
# v52 honors native conversation rewind anchors, including an empty branch.
# v53 recovers native Claude Edit/Write diffs from the transcript envelope.
# v54 preserves the active rewind branch after native settings and new prompts.
# v55 rebuilds Claude catalogs truncated behind pending image metadata leaves.
# v56 makes native /goal a visible turn owning its live Remote identity.
# v57 demotes provider errors Claude Code continued past to progress text.
# v58 restores native tool-result clocks instead of history-read timestamps.
# v59 supplies per-response process headers before lazy detail is opened.
# v60 removes human aliases from synthetic Codex callback anchors.
# v61 rebuilds Codex summary pages that mislabeled omitted task results.
# v62 reconnects Claude manual compactions and parallel tool results in history.
# v63 invalidates persisted Codex navigation after adding native task receipts.
# v64 rebuilds Codex errors that lost the audio input failure reason.
# v65 adds Claude question receipts to the lightweight turn projection.
# v66 rebuilds Claude pages with keyed answers and a bounded last progress note.
# v67 assigns public question receipts to their respective Claude responses.
# v68 adds Codex question receipts to derived summaries, reusing the
# existing bounded wire fields so older readers can still accept the page.
# v69 includes native web.search results previously omitted from Codex history.
# v70 stores routing and tool identities with the offsets, never tool payloads.
# Rebuild Claude pages/details missing split batches or containing teammate messages.
# v71 uses the complete queued task text for matching, including elided fragments.
# v72 keeps the original position of byte-identical UUID replays.
_SCHEMA_VERSION = 72
# Serialize a session's first head/plan scan. Different sessions still
# progress concurrently without one graph and WAL reader per subscriber.
_CLAUDE_READERS = BoundedSemaphore(2)
_CLAUDE_PATH_LOCKS = tuple(RLock() for _ in range(32))
_FINGERPRINT_SAMPLE_BYTES = 64 * 1024
_DEFAULT_MAX_ENTRIES = 128
_DEFAULT_MAX_BYTES = 64 * 1024 * 1024
_CODEX_READOUT_MAX_BYTES = 64 * 1024 * 1024
_CODEX_READOUT_MAX_ROWS = 128
_SUMMARY_PROMPT_MAX_CHARS = 128 * 1024
_SUMMARY_TEXT_MAX_CHARS = 256 * 1024
_SUMMARY_LIVE_TEXT_MAX_CHARS = 64 * 1024
_SUMMARY_LIVE_MESSAGE_MAX_CHARS = 16 * 1024
_SUMMARY_LIVE_FIELD_MAX_CHARS = 4 * 1024
_SUMMARY_LIVE_BLOCK_MAX = 24
_SUMMARY_BLOCK_MAX = 32
_VOLATILE_EVENT_FIELDS = frozenset({"ts", "seq", "to", "route_id"})
_SUMMARY_PAGE_PAYLOAD_SQL = """
json_set(
    payload_json,
    '$.events',
    COALESCE(
        (
            SELECT json_group_array(json(event.value))
            FROM json_each(payload_json, '$.events') AS event
            WHERE json_extract(event.value, '$.type') IN ('model', 'effort')
        ),
        json('[]')
    )
)
""".strip()
_PRUNED_TABLES = (
    "history_pages",
    "history_turn_details",
    "history_agent_details",
    "history_image_assets",
)
_COMPACT_SOURCE_LIMIT = 16
_COMPACT_MEMORY_BYTES = 32 * 1024 * 1024
_COMPACT_MEMORY_ENTRIES = 2
_SAFE_COMPACT_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}$")
_DETAIL_SNAPSHOT_TOKEN = re.compile(r"^[0-9a-f]{64}$")
_DETAIL_SNAPSHOT_TURN_HASH = re.compile(r"^[0-9a-f]{16}$")
_GENERIC_HISTORY_TURN_FAILURE = "该轮未正常结束"


def history_turn_snapshot_hash(turn_id: str) -> str:
    """Return the compact, non-reversible turn key used in detail cursors."""
    return hashlib.sha256(
        turn_id.encode("utf-8", "surrogatepass")
    ).hexdigest()[:16]


def _summary_projection_fallback(
    error: sqlite3.OperationalError,
) -> str | None:
    """Classify only JSON projection failures that a raw read can recover."""
    message = str(error).casefold()
    if (
        ("no such function" in message or "no such table" in message)
        and any(
            name in message
            for name in ("json_set", "json_each", "json_group_array")
        )
    ):
        return "unsupported"
    if (
        "malformed json" in message
        or "json cannot hold blob" in message
    ):
        return "payload"
    return None
_PROVIDER_AUTH_TURN_FAILURE = (
    "模型服务认证已失效或当前账号无权限，"
    "请检查当前服务的凭据或账号权限后重试。"
)
_SAFE_HISTORY_TURN_FAILURES = frozenset({
    "网络异常，连接失败，请重新尝试。",
    "网络连接异常，请检查网络后重试。",
    _PROVIDER_AUTH_TURN_FAILURE,
    "请求过于频繁或当前额度受限，请稍后重试。",
    "请求超时，请重新尝试。",
    "Codex 上游服务暂时不可用，请稍后重试。",
    "当前模型繁忙，请稍后重试或切换模型。",
    "Codex 无法读取音频，可能来自历史录屏。请更换附件，或在新会话中继续。",
    "上游模型因安全策略拒绝了本次请求（cyber_policy）。"
    "这不是本地权限或网络错误；请核实并说明任务背景与授权范围，"
    "若属误判请向服务提供方反馈。",
})
_LEGACY_HISTORY_TURN_FAILURES = {
    "Codex 登录已失效或当前账号无权限，请重新登录后重试。":
        _PROVIDER_AUTH_TURN_FAILURE,
    "Codex 本次回复未完成，请重试。": _GENERIC_HISTORY_TURN_FAILURE,
    "Claude 本次回复未完成，请稍后重试。": _GENERIC_HISTORY_TURN_FAILURE,
    "本次回复未完成，请重试。": _GENERIC_HISTORY_TURN_FAILURE,
    "error": _GENERIC_HISTORY_TURN_FAILURE,
}


def _historical_turn_failure(value: Any) -> str:
    """Keep only reviewed product copy in a persisted history summary."""
    if not isinstance(value, str):
        return _GENERIC_HISTORY_TURN_FAILURE
    message = value.strip()
    if not message:
        return _GENERIC_HISTORY_TURN_FAILURE
    legacy = _LEGACY_HISTORY_TURN_FAILURES.get(message)
    if legacy is not None:
        return legacy
    if message in _SAFE_HISTORY_TURN_FAILURES or is_usage_limit_failure(message):
        return message
    return _GENERIC_HISTORY_TURN_FAILURE


# Failed deferred prefix checks per transcript, saved so that what a scan kept
# on disk before one stays rejected after a restart. What was built from the
# rejected index must not be published, though the file is unchanged.
_PREFIX_REJECTIONS: dict[str, int] = {}
# Held by a check while it records its result and by a publisher while it
# rechecks and writes, so the count can move after the rows are committed
# without letting an older build in between.
_PUBLISH_LOCK = Lock()


def prefix_rejections(path: str) -> int:
    """Failed checks so far for one resolved transcript path."""
    return _PREFIX_REJECTIONS.get(path, 0)


def history_rejections() -> int:
    """All failed checks so far, for caches that hold no source fingerprint."""
    return sum(tuple(_PREFIX_REJECTIONS.values()))


@dataclass(frozen=True)
class HistorySourceFingerprint:
    """Identity of the exact transcript snapshot used to build a page."""

    path: str
    device: int
    inode: int
    size: int
    mtime_ns: int
    head_sha256: str
    tail_sha256: str
    sample_sha256: str
    changed_ns: int = 0
    # Not part of the token: the file is the same, earlier builds of it are not.
    rejections: int = 0

    def superseded(self) -> bool:
        """Whether a check has failed since this fingerprint was captured."""
        return self.rejections != prefix_rejections(self.path)

    @classmethod
    def capture(cls, path: str | os.PathLike[str]) -> "HistorySourceFingerprint":
        resolved = os.path.realpath(os.fspath(path))
        rejections = _PREFIX_REJECTIONS.get(resolved, 0)
        with rollout_open(resolved, "rb") as source:
            stat = rollout_fstat(source)
            head = source.read(_FINGERPRINT_SAMPLE_BYTES)
            tail = head
            digest = hashlib.sha256()
            digest.update(head)
            if stat.st_size > _FINGERPRINT_SAMPLE_BYTES:
                source.seek(max(0, stat.st_size - _FINGERPRINT_SAMPLE_BYTES))
                tail = source.read(_FINGERPRINT_SAMPLE_BYTES)
                digest.update(tail)
        return cls(
            path=resolved,
            device=int(stat.st_dev),
            inode=int(stat.st_ino),
            size=int(stat.st_size),
            mtime_ns=int(stat.st_mtime_ns),
            head_sha256=hashlib.sha256(head).hexdigest(),
            tail_sha256=hashlib.sha256(tail).hexdigest(),
            sample_sha256=digest.hexdigest(),
            changed_ns=int(getattr(stat, "st_ctime_ns", 0)),
            rejections=rejections,
        )

    @property
    def token(self) -> str:
        payload = "\0".join((
            self.path,
            str(self.device),
            str(self.inode),
            str(self.size),
            str(self.mtime_ns),
            str(self.changed_ns),
            self.head_sha256,
            self.tail_sha256,
            self.sample_sha256,
        ))
        return hashlib.sha256(payload.encode("utf-8", "surrogatepass")).hexdigest()


@dataclass(frozen=True)
class ClaudeCompactChainIndex:
    """Persistent payload-free metadata for one bounded transcript snapshot."""

    leaf: str
    rows: dict[str, tuple[object, ...]]
    queued_notifications: frozenset[tuple[int, str]]
    indexed_size: int


def history_prefix_samples(source, size: int) -> tuple[str, str]:
    sample_size = min(max(0, int(size)), _FINGERPRINT_SAMPLE_BYTES)
    if sample_size == 0:
        empty = hashlib.sha256(b"").hexdigest()
        return empty, empty
    source.seek(0)
    head = source.read(sample_size)
    source.seek(max(0, size - sample_size))
    tail = source.read(sample_size)
    return hashlib.sha256(head).hexdigest(), hashlib.sha256(tail).hexdigest()


def history_source_extends(
    previous: HistorySourceFingerprint,
    current: HistorySourceFingerprint,
) -> bool:
    """Return whether ``current`` preserves the exact previous file prefix."""
    if previous.token == current.token:
        return True
    if (
        previous.path != current.path
        or previous.device != current.device
        or previous.inode != current.inode
        or current.size < previous.size
    ):
        return False
    sample_size = min(previous.size, _FINGERPRINT_SAMPLE_BYTES)
    try:
        with rollout_open(current.path, "rb") as source:
            stat = rollout_fstat(source)
            if (
                int(stat.st_dev) != current.device
                or int(stat.st_ino) != current.inode
                or int(stat.st_size) < current.size
            ):
                return False
            head = source.read(sample_size)
            source.seek(max(0, previous.size - sample_size))
            tail = source.read(sample_size)
    except OSError:
        return False
    return (
        hashlib.sha256(head).hexdigest() == previous.head_sha256
        and hashlib.sha256(tail).hexdigest() == previous.tail_sha256
    )


@dataclass(frozen=True)
class MaterializedHistoryPage:
    """Immutable narrative projection stored independently of live control."""

    events: tuple[dict[str, Any], ...]
    has_more: bool
    oldest_id: str | None
    newest_id: str | None
    turns: tuple[dict[str, Any], ...] = ()
    # Claude transcript EOF is only a synthetic terminal. Bind newest-page
    # projections to the resident lifecycle state so an exact source
    # fingerprint cached during a turn cannot close it (or remain open) after
    # ResultMessage changes state without adding another JSONL row.
    in_progress: bool | None = None
    # Codex can resume one persisted rollout task under a different control
    # user-item id without appending another source record first. Bind a newest-
    # page projection to the complete source-proven active task set.
    active_task_ids: tuple[str, ...] = ()
    # A segmented Claude page contains only one turn's newest process part.
    claude_parts: int = 1

    def as_payload(self) -> dict[str, Any]:
        return {
            "events": list(self.events),
            "has_more": self.has_more,
            "oldest_id": self.oldest_id,
            "newest_id": self.newest_id,
            "turns": list(self.turns),
            "in_progress": self.in_progress,
            "active_task_ids": list(self.active_task_ids),
            "claude_parts": self.claude_parts,
        }

    def semantic_token(self) -> str:
        """Hash narrative identity while ignoring transport-time metadata.

        A few legacy translators construct synthetic start/end envelopes after
        reading the transcript, so their default ``ts`` can vary across equal
        parses.  That timestamp is useful for the first materialization but is
        not evidence that the underlying conversation changed.
        """
        events = [
            {key: value for key, value in event.items()
             if key not in _VOLATILE_EVENT_FIELDS}
            for event in self.events
        ]
        payload = {
            "events": events,
            "has_more": self.has_more,
            "oldest_id": self.oldest_id,
            "newest_id": self.newest_id,
            "turns": list(self.turns),
            "in_progress": self.in_progress,
            "active_task_ids": list(self.active_task_ids),
            "claude_parts": self.claude_parts,
        }
        encoded = json.dumps(
            payload, ensure_ascii=False, sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def semantically_equals(self, other: "MaterializedHistoryPage") -> bool:
        return self.semantic_token() == other.semantic_token()

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> "MaterializedHistoryPage":
        events = payload.get("events")
        if not isinstance(events, list) or not all(
                isinstance(event, dict) for event in events):
            raise ValueError("invalid materialized history events")
        turns = payload.get("turns")
        if turns is None:
            turns = materialize_history_turns(events)
        if not isinstance(turns, (list, tuple)) or not all(
                isinstance(turn, dict) for turn in turns):
            raise ValueError("invalid materialized history turns")
        raw_in_progress = payload.get("in_progress")
        if raw_in_progress is not None and not isinstance(raw_in_progress, bool):
            raise ValueError("invalid materialized history lifecycle")
        parts = payload.get("claude_parts", 1)
        if type(parts) is not int or parts < 1:
            raise ValueError("invalid Claude detail part count")
        raw_active_task_ids = payload.get("active_task_ids", [])
        if not isinstance(raw_active_task_ids, (list, tuple)) or not all(
                isinstance(value, str) and value
                for value in raw_active_task_ids):
            raise ValueError("invalid materialized history active tasks")
        # The SQLite projection is rebuildable, but can outlive a wire-schema
        # change.  Validate its cached summary at this single boundary so an
        # obsolete field is never served to the client; callers invalidate the
        # whole session and rebuild from the engine source on validation error.
        normalized_turns: list[dict[str, Any]] = []
        for turn in turns:
            # Preserve omitted defaults in old cache rows: they remain omitted
            # on the wire today, while values that *are* present get Pydantic's
            # canonical JSON form.  Unknown keys are rejected by the model.
            normalized = ConversationTurn.model_validate(turn).model_dump(
                mode="json")
            normalized_turns.append({key: normalized[key] for key in turn})
        return cls(
            events=tuple(events),
            has_more=bool(payload.get("has_more")),
            oldest_id=(payload.get("oldest_id")
                       if isinstance(payload.get("oldest_id"), str) else None),
            newest_id=(payload.get("newest_id")
                       if isinstance(payload.get("newest_id"), str) else None),
            turns=tuple(normalized_turns),
            in_progress=raw_in_progress,
            active_task_ids=tuple(sorted(set(raw_active_task_ids))),
            claude_parts=parts,
        )


@dataclass(frozen=True)
class MaterializedTurnDetail:
    """One source-bound heavyweight turn projection.

    ``source_token`` is populated only for a standalone immutable detail row.
    A group recovered from a compact page remains readable, but must not issue
    snapshot-bound cursors because its tighter detail row may already be gone.
    """

    events: tuple[dict[str, Any], ...]
    turn_id: str
    source_token: str | None = None
    claude_parts: int = 1


def group_history_events(
    events: list[dict[str, Any]] | tuple[dict[str, Any], ...],
) -> list[list[dict[str, Any]]]:
    """Split translated wire events into stable completed/in-flight turns."""
    groups: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    for event in events:
        event_type = event.get("type")
        if event_type in {"model", "effort", "perm", "fast",
                          "collaboration_mode", "session_control"}:
            continue
        if event_type == "user_msg" and current:
            groups.append(current)
            current = []
        current.append(event)
        if event_type == "turn_end":
            groups.append(current)
            current = []
    if current:
        groups.append(current)
    return groups


def history_turn_id(group: list[dict[str, Any]] | tuple[dict[str, Any], ...]) -> str | None:
    """Return the same source identity for summary and detail projections."""
    for event in group:
        if event.get("type") == "user_msg" and isinstance(event.get("msg_id"), str):
            return event["msg_id"]
    for event in group:
        if event.get("type") == "turn_binding" and isinstance(event.get("msg_id"), str):
            return event["msg_id"]
    for event in reversed(group):
        if event.get("type") == "turn_end" and isinstance(event.get("turn_id"), str):
            return event["turn_id"]
    for field in ("message_id", "item_id", "tool_use_id"):
        for event in group:
            if isinstance(event.get(field), str):
                return event[field]
    return None


def _turn_detail_identity(event: dict[str, Any]) -> str | None:
    event_type = event.get("type")
    field = (
        "tool_use_id"
        if event_type in {"tool_use", "tool_delta", "tool_result"}
        else "item_id"
        if event_type in {"process", "turn_plan", "turn_diff"}
        else "message_id"
        if event_type in {
            "assistant_msg_start", "delta", "assistant_msg_end",
        }
        else None
    )
    value = event.get(field) if field is not None else None
    return value if isinstance(value, str) else None


def history_image_id(turn_id: str, index: int) -> str:
    digest = hashlib.sha256(
        f"{turn_id}\0{index}".encode("utf-8", "surrogatepass")
    ).hexdigest()[:24]
    return f"img-{digest}"


def _history_image_refs(turn_id: str, raw_images: Any) -> list[dict[str, Any]]:
    refs: list[dict[str, Any]] = []
    if not isinstance(raw_images, list):
        return refs
    for index, image in enumerate(raw_images):
        if not isinstance(image, dict):
            continue
        media_type = image.get("media_type")
        data = image.get("data")
        if not isinstance(media_type, str) or not isinstance(data, str):
            continue
        if media_type not in ALLOWED_IMAGE_TYPES:
            continue
        try:
            decoded = decode_attachment(data)
        except ValueError:
            continue
        if len(decoded) > MAX_SINGLE_ATTACHMENT_BYTES:
            continue
        dimensions = image_dimensions(decoded, media_type)
        if dimensions is None:
            continue
        width, height = dimensions
        if (
            width <= 0 or height <= 0
            or width > MAX_IMAGE_DIMENSION or height > MAX_IMAGE_DIMENSION
            or width * height > MAX_IMAGE_PIXELS
        ):
            continue
        refs.append({
            "image_id": history_image_id(turn_id, index),
            "media_type": media_type,
            "width": width,
            "height": height,
            "byte_size": len(decoded),
        })
    return refs


def history_image_from_events(
    events: list[dict[str, Any]] | tuple[dict[str, Any], ...],
    turn_id: str,
    image_id: str,
) -> dict[str, Any] | None:
    """Resolve an opaque history image id inside one indexed turn group."""
    for event in events:
        if event.get("type") == "process":
            tool_input = event.get("input")
            image = (
                tool_input.get("history_image")
                if isinstance(tool_input, dict)
                else None
            )
            if (
                isinstance(image, dict)
                and image.get("image_id") == image_id
            ):
                return image
            continue
        if event.get("type") != "user_msg" or event.get("msg_id") != turn_id:
            continue
        images = event.get("images")
        if not isinstance(images, list):
            continue
        for index, image in enumerate(images):
            if history_image_id(turn_id, index) == image_id and isinstance(image, dict):
                return image
    return None


_CLAUDE_ASK_TOOLS = {
    "mcp__cc-remote-ask__ask_user", "mcp__cc_remote_ask__ask_user", "AskUserQuestion",
}


def _private_question(value: Any) -> bool:
    return not isinstance(value, dict) or any(
        value.get(key) for key in ("secret", "isSecret", "is_secret"))


def public_question_input(payload: Any) -> bool:
    if _private_question(payload):
        return False
    rows = payload.get("questions", [payload])
    return (isinstance(rows, list) and 1 <= len(rows) <= 4
            and all(not _private_question(row) and isinstance(row.get("question"), str)
                    and row["question"].strip() for row in rows))


def _codex_ask(event: dict) -> bool:
    tool = event.get("tool")
    if tool == "ask_user":
        return (event.get("category") == "mcp"
                and event.get("server") in ("cc_remote_ask", "cc-remote-ask"))
    return (not event.get("server") and event.get("category") != "mcp"
            and tool == "request_user_input")


def _question_summary(event: dict[str, Any]) -> dict[str, Any] | None:
    payload = event.get("input")
    if event.get("parent_id") or not public_question_input(payload):
        return None
    batch = "questions" in payload
    raw = payload.get("questions") if batch else [payload]
    questions = [item["question"] for item in raw]
    codex = event["tool"] == "request_user_input"
    summary = {
        "toolUseId": event["tool_use_id"], "questions": questions,
        "kind": "native" if codex or event["tool"] == "AskUserQuestion" else "batch" if batch else "single",
        "startedTs": _event_ms(event.get("ts")),
    }
    if codex:
        ids = [q.get("id") for q in raw]
        if not batch or not all(isinstance(key, str) and key for key in ids) or len(set(ids)) != len(ids):
            return None
        summary["_ids"] = ids
    if summary["kind"] == "native":
        _index_answers(summary, payload.get("answers"))
    return summary


def _index_answers(summary: dict[str, Any], values: Any) -> None:
    """Match exact original questions before shortening them for the search index."""
    if isinstance(values, list):
        values = {pair["question"]: pair.get("answer") for pair in values
                  if isinstance(pair, dict) and isinstance(pair.get("question"), str)}
    if not isinstance(values, dict):
        return
    rows = []
    budget = 8192
    for question in summary.get("_ids", summary["questions"]):
        value = values.get(question)
        if "_ids" in summary and isinstance(value, dict):
            value = value.get("answers")
        row = []
        for part in value if isinstance(value, list) else [value]:
            if isinstance(part, str) and part.strip():
                budget -= len(part) + 1
                if budget < 0:
                    summary["truncated"] = True
                    return
                row.append(part)
        rows.append(row)
    if any(rows):
        summary["answers"] = rows


def _native_text_answers(questions: list[str], reply: str) -> dict[str, str]:
    """Older Claude logs only store prose. Embedded quotes are not separators."""
    prefix = "User has answered your questions: "
    if not reply.startswith(prefix):
        return {}
    text = reply[len(prefix):].rstrip()
    end = len(text) - 1 if text.endswith('"') else text.rfind('".')
    if end < 0:
        return {}
    answers = {}
    markers = {f'"{question}"="': question for question in questions}
    start = 0
    while start < end and markers:
        key = next((m for m in markers if text.startswith(m, start)), None)
        if key is None:
            return {}
        question = markers.pop(key)
        start += len(key)
        splits = (text.find('", ' + m, start, end) for m in markers)
        stop = min((i for i in splits if i >= 0), default=end)
        answers[question] = text[start:stop]
        start = stop + 3
    return answers


def _finish_question(summary: dict[str, Any], event: dict[str, Any]) -> None:
    reply = event.get("content")
    if event.get("is_error") or event.get("status") in (
            "failed", "cancelled", "declined", "interrupted") or (
            isinstance(reply, str) and reply.startswith("ask_user rejected:")):
        summary.pop("answers", None)
        summary.pop("reply", None)
        summary["failed"] = True
        return
    if not isinstance(reply, str) or summary.get("failed"):
        return
    if (summary["kind"] != "single" and not event.get("truncated")
            and "answers" not in summary and reply.lstrip().startswith("{")):
        try:
            result = json.loads(reply)
        except (ValueError, RecursionError):
            result = None
        if isinstance(result, dict):
            _index_answers(summary, result.get("answers"))
    if "_ids" in summary:
        # Never re-match an unrecognized id by title, or index an opaque envelope.
        if event.get("truncated"):
            summary["truncated"] = True
        return
    if summary["kind"] == "native" and not event.get("truncated") and "answers" not in summary:
        _index_answers(summary, _native_text_answers(summary["questions"], reply))
    if "answers" not in summary:
        summary["reply"] = reply[:8192]
        if len(reply) > 8192 or event.get("truncated"):
            summary["truncated"] = True


def has_public_summary(summary: object, append_to: object, delta: object) -> bool:
    """Ignore lifecycle shells and unrelated delta channels in process clocks."""
    return bool(
        (isinstance(summary, str) and summary.strip())
        or (append_to == "summary" and isinstance(delta, str) and delta.strip())
    )


def materialize_history_turns(
    events: list[dict[str, Any]] | tuple[dict[str, Any], ...],
    *,
    include_live_detail: bool = False,
    include_claude_questions: bool = False,
    include_codex_questions: bool = False,
    preserve_steered_tools: bool = False,
    preserve_block_order: bool = False,
    complete_text: bool = False,
) -> tuple[dict[str, Any], ...]:
    """Build the lightweight UI projection persisted beside full detail.

    Tool/process/commentary bodies deliberately stay in ``events`` for an
    explicit detail request.  The initial projection contains only the prompt,
    final answer, terminal state and a count advertising expandable detail.
    Claude may also include a bounded question index for in-session search.
    Native Codex App activity has no live app-server stream, so its current
    moving head may additionally carry bounded commentary and lifecycle
    summaries. Large inputs, outputs, diffs and completed history stay deferred.
    """
    turns: list[dict[str, Any]] = []
    for group in group_history_events(events):
        turn_id = history_turn_id(group)
        if turn_id is None:
            continue
        prompt = ""
        has_user = False
        continuation = None
        client_msg_id = None
        source_thread_id = None
        timed_task = None
        session_messages: dict[str, dict] = {}
        questions: dict[str, dict] = {}
        prompt_truncated = False
        image_refs: list[dict[str, Any]] = []
        deferred_image_count = 0
        files = None
        started_ms = None
        done_ms = None
        duration_ms = None
        dsh_turn = None
        token_usage = None
        background_tool_ids = set()
        fork_point = None
        checkpoint_id = None
        done = False
        steered = False
        interrupted = False
        error = None
        channels: dict[str, str] = {}
        texts: dict[str, list[str]] = {}
        text_order: list[str] = []
        text_done: set[str] = set()
        text_first_ms: dict[str, int] = {}
        text_last_ms: dict[str, int] = {}
        text_done_ms: dict[str, int] = {}
        text_background: set[str] = set()
        async_messages: dict[str, dict[str, Any]] = {}
        detail_items: set[str] = set()
        process_evidence: dict[str, dict[str, Any]] = {}
        live_blocks: list[dict[str, Any]] = []
        live_texts: dict[str, dict[str, Any]] = {}
        live_tools: dict[str, dict[str, Any]] = {}
        live_processes: dict[str, dict[str, Any]] = {}
        generated_images: dict[str, dict[str, Any]] = {}
        model_notices: dict[str, dict[str, Any]] = {}
        task_receipts: dict[str, dict[str, Any]] = {}
        source_order: dict[str, int] = {}
        return_links_truncated = False

        def short(value: Any) -> str | None:
            if not isinstance(value, str) or not value:
                return None
            return value[:_SUMMARY_LIVE_FIELD_MAX_CHARS]

        def add_live_text(message_id: str, channel: str) -> dict[str, Any] | None:
            if not include_live_detail or channel not in {
                    "commentary", "thinking"}:
                return None
            block = live_texts.get(message_id)
            if block is None:
                block = {
                    "kind": "text",
                    "message_id": message_id,
                    "text": "",
                    "done": False,
                    "channel": channel,
                }
                live_texts[message_id] = block
                live_blocks.append(block)
            elif channel != "unknown":
                block["channel"] = channel
            return block

        def touch_process(
            item_id: str,
            event: dict[str, Any],
            *,
            visible: bool = True,
            terminal: bool = False,
        ) -> None:
            row = process_evidence.setdefault(item_id, {
                "visible": False,
                "terminal": False,
                "first_ms": None,
                "last_ms": None,
                "terminal_ms": None,
            })
            row["visible"] = bool(row["visible"] or visible)
            row["terminal"] = bool(row["terminal"] or terminal)
            # Hidden reasoning/success-hook plumbing cannot start the public
            # process clock. If a hook later becomes actionable, its first
            # visible failure event establishes the timestamp instead.
            if not row["visible"]:
                return
            stamp = _event_ms(event.get("ts"))
            if stamp is None:
                return
            if row["first_ms"] is None:
                row["first_ms"] = stamp
            row["last_ms"] = stamp
            if terminal:
                row["terminal_ms"] = stamp

        for event_index, event in enumerate(group):
            event_type = event.get("type")
            if preserve_block_order:
                source_id = _turn_detail_identity(event)
                if source_id is not None:
                    source_order.setdefault(source_id, len(source_order))
            else:
                source_id = (event.get("item_id") or event.get("tool_use_id")
                             or event.get("message_id"))
                if isinstance(source_id, str):
                    source_order.setdefault(source_id, event_index)
            if (event_type == "process"
                    and ((event.get("server") == "cc_remote_tasks"
                          and event.get("tool") == "task_result" and event.get("kind") == "task")
                         or (event.get("server") == "cc_remote"
                             and event.get("tool") in {"agent_return", "task_return"}))
                    and event.get("phase") == "end"
                    and isinstance(event.get("item_id"), str)):
                # This compact boundary is narrative, not a heavy tool body.
                # Retain it alongside the answer, even before detail is opened.
                task_receipts[event["item_id"]] = {
                    "kind": "process", "item_id": event["item_id"],
                    "processKind": event.get("kind"), "phase": "end", "done": True,
                    "turn_id": event.get("turn_id"),
                    "status": event.get("status") or "unknown",
                    "server": event.get("server"), "tool": event.get("tool"),
                    "input": {"agent_run_id": (event.get("input") or {}).get("agent_run_id")},
                    "title": short(event.get("title")) or "后台任务",
                    "summary": short(event.get("summary")),
                    "startedTs": _event_ms(event.get("ts")),
                }
                if len(task_receipts) > 16:
                    omitted = task_receipts.pop(next(iter(task_receipts)))
                    # Native task results remain available in process detail.
                    # Omitted return links still need the content disclosure.
                    if omitted["server"] == "cc_remote":
                        return_links_truncated = True
                if (event.get("server") == "cc_remote"
                        and event["item_id"].startswith(("return-", "dsh-return-"))):
                    # Link metadata is already in the summary. It must not add
                    # a process disclosure, count or duration to the parent.
                    continue
            if (event_type == "process" and event.get("kind") == "model"
                    and event.get("tool") == "model_refusal_fallback"
                    and isinstance(event.get("item_id"), str)):
                model_notices[event["item_id"]] = {
                    "kind": "process", "item_id": event["item_id"],
                    "processKind": "model", "phase": "snapshot",
                    "status": "succeeded", "done": True,
                    "title": "模型已回退", "tool": "model_refusal_fallback",
                    "summary": short(event.get("summary")),
                }
                while len(model_notices) > 4:
                    model_notices.pop(next(iter(model_notices)))
                # This note is fully included in the visible summary. It must
                # not create an empty deferred process disclosure on reload.
                continue
            if (event_type == "process" and event.get("tool") == "image_generation"
                    and event.get("phase") == "end"
                    and event.get("status") == "succeeded"
                    and isinstance(event.get("item_id"), str)):
                # A generated image is output, not just heavy process detail.
                # Keep a bounded reference in summary; never its result/prompt.
                image_input: dict[str, Any] = {}
                raw_input = event.get("input")
                if isinstance(raw_input, dict):
                    path = short(raw_input.get("file_path"))
                    if path:
                        image_input["file_path"] = path
                    ref = raw_input.get("history_image")
                    if isinstance(ref, dict):
                        image_input["history_image"] = {
                            key: ref[key] for key in (
                                "image_id", "media_type", "width", "height", "byte_size"
                            ) if key in ref
                        }
                generated_images[event["item_id"]] = {
                    "kind": "process", "item_id": event["item_id"],
                    "processKind": "server_tool", "phase": "end",
                    "status": "succeeded", "done": True, "title": "生成图片",
                    "turn_id": event.get("turn_id"), "tool": "image_generation",
                    "input": image_input,
                }
                while len(generated_images) > 8:
                    generated_images.pop(next(iter(generated_images)))
            if started_ms is None:
                started_ms = _event_ms(event.get("ts"))
            if event_type == "user_msg":
                has_user = True
                source_thread_id = event.get("source_thread_id")
                if isinstance(event.get("timed_task"), dict):
                    try:
                        timed_task = TimedMessage.model_validate(event["timed_task"]).model_dump()
                    except ValueError:
                        pass
                if isinstance(event.get("client_msg_id"), str):
                    client_msg_id = event["client_msg_id"]
                if isinstance(event.get("prompt"), str):
                    prompt = event["prompt"]
                    if not complete_text and len(prompt) > _SUMMARY_PROMPT_MAX_CHARS:
                        suffix = "\n\n…（完整问题请展开本轮过程）"
                        keep = _SUMMARY_PROMPT_MAX_CHARS - len(suffix)
                        prompt = prompt[:keep] + suffix
                        prompt_truncated = True
                raw_images = event.get("images")
                image_refs = _history_image_refs(turn_id, raw_images)
                if isinstance(raw_images, list):
                    deferred_image_count = max(
                        0, len(raw_images) - len(image_refs))
                files = event.get("files")
            elif event_type == "assistant_msg_start":
                message_id = event.get("message_id")
                if isinstance(message_id, str):
                    if event.get("background") is True:
                        text_background.add(message_id)
                    channels[message_id] = str(event.get("channel") or "unknown")
                    if message_id not in texts:
                        texts[message_id] = []
                        text_order.append(message_id)
                    add_live_text(message_id, channels[message_id])
                    stamp = _event_ms(event.get("ts"))
                    if stamp is not None:
                        text_first_ms.setdefault(message_id, stamp)
                        text_last_ms[message_id] = stamp
            elif event_type == "delta":
                message_id = event.get("message_id")
                if isinstance(message_id, str) and isinstance(event.get("text"), str):
                    if event.get("background") is True:
                        text_background.add(message_id)
                    channels[message_id] = str(
                        event.get("channel") or channels.get(message_id) or "unknown")
                    if message_id not in texts:
                        texts[message_id] = []
                        text_order.append(message_id)
                    if event.get("replace"):
                        texts[message_id] = [event["text"]]
                    else:
                        texts[message_id].append(event["text"])
                    block = add_live_text(message_id, channels[message_id])
                    if block is not None:
                        block["text"] = event["text"] if event.get("replace") else block["text"] + event["text"]
                    stamp = _event_ms(event.get("ts"))
                    if stamp is not None:
                        text_first_ms.setdefault(message_id, stamp)
                        text_last_ms[message_id] = stamp
            elif event_type == "assistant_msg_end":
                message_id = event.get("message_id")
                if isinstance(message_id, str):
                    if event.get("delivery") == "async":
                        async_messages[message_id] = {
                            "delivery": "async", "questions": event.get("questions"),
                        }
                    if event.get("background") is True:
                        text_background.add(message_id)
                    text_done.add(message_id)
                    block = live_texts.get(message_id)
                    if block is not None:
                        block["done"] = True
                    stamp = _event_ms(event.get("ts"))
                    if stamp is not None:
                        text_first_ms.setdefault(message_id, stamp)
                        text_last_ms[message_id] = stamp
                        text_done_ms[message_id] = stamp
            elif event_type == "turn_binding":
                if event.get("autonomous") and event.get("continuation") == "subagent":
                    continuation = event["continuation"]
                if isinstance(event.get("turn_id"), str):
                    fork_point = event["turn_id"]
                if started_ms is None:
                    started_ms = _event_ms(event.get("ts"))
            elif event_type == "turn_usage" and event.get("turn_id") == turn_id:
                token_usage = event.get("usage")
            elif event_type == "turn_end":
                done = True
                done_ms = _event_ms(event.get("ts"))
                if isinstance(event.get("turn_id"), str):
                    fork_point = event["turn_id"]
                if isinstance(event.get("checkpoint_id"), str):
                    checkpoint_id = event["checkpoint_id"]
                result = event.get("result")
                if isinstance(result, dict):
                    subtype = str(result.get("subtype") or "")
                    steered = subtype == "steered"
                    if type(result.get("dsh_turn")) is int:
                        dsh_turn = result["dsh_turn"]
                    ids = result.get("background_tool_ids")
                    if isinstance(ids, list):
                        background_tool_ids.update(item for item in ids[:64] if isinstance(item, str))
                    if (
                        subtype != "steered"
                        and isinstance(result.get("duration_ms"), int)
                    ):
                        duration_ms = result["duration_ms"]
                    interrupted = subtype in {
                        "interrupted", "error_during_execution", "aborted",
                    }
                    if (
                        bool(result.get("is_error"))
                        and not interrupted
                    ):
                        error = _historical_turn_failure(
                            error if error is not None else subtype)
            elif event_type == "error":
                if isinstance(event.get("message"), str):
                    error = _historical_turn_failure(event["message"])
            if event_type == "tool_use" and len(questions) < 16 and (
                    (include_claude_questions and isinstance(event.get("tool"), str)
                     and event["tool"] in _CLAUDE_ASK_TOOLS)
                    or (include_codex_questions and _codex_ask(event))):
                tool_id = event.get("tool_use_id")
                if isinstance(tool_id, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}", tool_id):
                    question = _question_summary(event)
                    if question:
                        questions.setdefault(tool_id, question)
            elif event_type == "tool_result" and questions:
                tool_id = event.get("tool_use_id")
                question = questions.get(tool_id) if isinstance(tool_id, str) else None
                if question is not None:
                    _finish_question(question, event)
            if event_type == "tool_use" and len(session_messages) < 16:
                target = codex_message_target(event.get("tool"), event.get("input"), event.get("server"))
                item_id = event.get("tool_use_id")
                if target and isinstance(item_id, str):
                    session_messages.setdefault(item_id, {
                        "itemId": item_id, "threadId": target, "status": "sending",
                    })
            elif event_type == "tool_result" and event.get("tool_use_id") in session_messages:
                receipt = session_messages[event["tool_use_id"]]
                from cc_remote.session_messages import receipt_status
                receipt["status"] = receipt_status(event.get("content")) if receipt["threadId"].startswith("ccr:") else (
                    "failed" if event.get("is_error") or event.get("status") in {
                        "failed", "cancelled", "declined", "interrupted",
                    } else "sent")
            if include_live_detail and event_type == "tool_use":
                tool_id = event.get("tool_use_id")
                message_id = event.get("message_id")
                tool = event.get("tool")
                if all(isinstance(value, str) for value in (
                        tool_id, message_id, tool)):
                    block = live_tools.get(tool_id)
                    if block is None:
                        block = {
                            "kind": "tool",
                            "message_id": message_id,
                            "tool_use_id": tool_id,
                            "tool": tool,
                            "input": {},
                            "category": event.get("category") or "tool",
                            "title": short(event.get("title")),
                            "parent_id": event.get("parent_id"),
                            "server": short(event.get("server")),
                            "done": False,
                        }
                        live_tools[tool_id] = block
                        live_blocks.append(block)
            if event_type == "tool_use":
                tool_id = event.get("tool_use_id")
                if isinstance(tool_id, str):
                    touch_process(f"tool:{tool_id}", event)
            elif include_live_detail and event_type == "tool_result":
                tool_id = event.get("tool_use_id")
                block = live_tools.get(tool_id) if isinstance(tool_id, str) else None
                if block is not None:
                    result = {
                        "content": "",
                        "is_error": bool(event.get("is_error")),
                    }
                    for key in ("status", "exit_code", "duration_ms"):
                        if event.get(key) is not None:
                            result[key] = event[key]
                    summary = short(event.get("summary"))
                    if summary is not None:
                        result["summary"] = summary
                    if event.get("truncated") is not None:
                        result["truncated"] = bool(event["truncated"])
                    block["result"] = result
                    block["done"] = True
            if event_type == "tool_result":
                tool_id = event.get("tool_use_id")
                if (
                    isinstance(tool_id, str)
                    and f"tool:{tool_id}" in process_evidence
                ):
                    touch_process(
                        f"tool:{tool_id}", event, terminal=True)
            elif include_live_detail and event_type == "process":
                item_id = event.get("item_id")
                if isinstance(item_id, str):
                    block = live_processes.get(item_id)
                    reasoning = event.get("kind") == "reasoning"
                    if block is None:
                        block = {
                            "kind": "process",
                            "item_id": item_id,
                            "processKind": event.get("kind") or "task",
                            "phase": event.get("phase") or "snapshot",
                            "status": event.get("status") or "unknown",
                            "turn_id": event.get("turn_id"),
                            "parent_id": event.get("parent_id"),
                            "title": short(event.get("title")) or "处理",
                            "done": False,
                        }
                        live_processes[item_id] = block
                        live_blocks.append(block)
                    if reasoning:
                        snapshot = short(event.get("summary"))
                        if snapshot and snapshot.strip():
                            block["summary"] = snapshot
                        if event.get("append_to") == "summary":
                            block["summary"] = short(
                                (block.get("summary") or "") + (short(event.get("delta")) or ""))
                    else:
                        for key in ("summary", "progress", "server", "tool", "command", "cwd"):
                            value = short(event.get(key))
                            if value is not None:
                                block[key] = value
                    for key in ("exit_code", "duration_ms", "truncated"):
                        if event.get(key) is not None:
                            block[key] = event[key]
                    if event.get("background") is True:
                        block["background"] = True
                    stamp = _event_ms(event.get("ts"))
                    if block.get("background") is True and stamp is not None:
                        block.setdefault("startedTs", stamp)
                        block["updatedTs"] = stamp
                    block["phase"] = event.get("phase") or block["phase"]
                    block["status"] = event.get("status") or block["status"]
                    block["done"] = (
                        block["phase"] == "end"
                        or block["status"] in {
                            "succeeded", "failed", "declined", "cancelled",
                            "interrupted",
                        }
                    )
                    if (block.get("background") is True
                            and block["done"] and stamp is not None):
                        block["terminalTs"] = stamp
            elif include_live_detail and event_type == "turn_plan":
                item_id = event.get("item_id")
                if isinstance(item_id, str):
                    raw_plan = event.get("plan")
                    plan = []
                    if isinstance(raw_plan, list):
                        for entry in raw_plan[:32]:
                            if not isinstance(entry, dict):
                                continue
                            step = short(entry.get("step"))
                            status = entry.get("status")
                            if step and status in {
                                    "pending", "inProgress", "completed"}:
                                plan.append({"step": step, "status": status})
                    succeeded = bool(
                        plan and all(entry["status"] == "completed"
                                     for entry in plan)
                    )
                    replacement = {
                        "kind": "process",
                        "item_id": item_id,
                        "processKind": "plan",
                        "phase": "snapshot",
                        "status": "succeeded" if succeeded else "running",
                        "turn_id": event.get("turn_id"),
                        "parent_id": None,
                        "title": "计划",
                        "done": succeeded,
                        "plan": plan,
                    }
                    explanation = short(event.get("explanation"))
                    if explanation is not None:
                        replacement["explanation"] = explanation
                    block = live_processes.get(item_id)
                    if block is None:
                        block = replacement
                        live_processes[item_id] = block
                        live_blocks.append(block)
                    else:
                        block.clear()
                        block.update(replacement)
            if event_type == "process":
                item_id = event.get("item_id")
                kind = event.get("kind")
                status = event.get("status")
                phase = event.get("phase")
                if isinstance(item_id, str):
                    actionable_hook = kind == "hook" and status in {
                        "failed", "declined", "cancelled", "interrupted",
                    }
                    visible = (has_public_summary(
                        event.get("summary"), event.get("append_to"), event.get("delta"),
                    ) if kind == "reasoning" else kind != "hook" or actionable_hook)
                    touch_process(
                        f"process:{item_id}",
                        event,
                        visible=visible,
                        terminal=(
                            phase == "end"
                            or status in {
                                "succeeded", "failed", "declined",
                                "cancelled", "interrupted",
                            }
                        ),
                    )
            elif event_type == "turn_plan":
                item_id = event.get("item_id")
                if isinstance(item_id, str):
                    raw_plan = event.get("plan")
                    terminal = bool(
                        isinstance(raw_plan, list)
                        and raw_plan
                        and all(
                            isinstance(entry, dict)
                            and entry.get("status") == "completed"
                            for entry in raw_plan
                        )
                    )
                    touch_process(
                        f"plan:{item_id}", event, terminal=terminal)
            elif event_type == "turn_diff":
                item_id = event.get("item_id")
                if isinstance(item_id, str):
                    # A diff snapshot is complete at the event boundary.
                    touch_process(
                        f"diff:{item_id}", event, terminal=True)
            if event_type in {"tool_use", "process", "turn_plan", "turn_diff"}:
                detail_id = event.get("tool_use_id") or event.get("item_id")
                if isinstance(detail_id, str):
                    detail_items.add(detail_id)

        # Async questions are displayable content, not evidence of a formal
        # final answer. Select ordinary answers (including the legacy unphased
        # fallback) independently, then include questions in source order.
        final_id_set = {
            message_id for message_id in text_order
            if channels.get(message_id) == "final"
            and message_id not in async_messages
        }
        if not final_id_set:
            final_id_set = {
                message_id for message_id in text_order
                if channels.get(message_id) in {None, "unknown"}
                and message_id not in async_messages
            }
        final_id_set.update(async_messages)
        final_ids = [
            message_id for message_id in text_order if message_id in final_id_set
        ]
        for message_id in text_order:
            if message_id not in final_id_set and any(texts.get(message_id, ())):
                detail_items.add(message_id)
                if channels.get(message_id) == "commentary":
                    process_evidence[f"text:{message_id}"] = {
                        "visible": True,
                        "terminal": message_id in text_done,
                        "first_ms": text_first_ms.get(message_id),
                        "last_ms": text_last_ms.get(message_id),
                        "terminal_ms": text_done_ms.get(message_id),
                    }
        # Codex reconstructs summary-only process/text envelopes while parsing
        # a rollout. For an assistant-only continuation those synthetic rows
        # can carry the parse time because there is no UserMsg to provide the
        # authoritative start. Never persist the impossible `ts > doneTs`
        # ordering: derive the start from the terminal and its duration instead.
        if (not has_user and done_ms is not None
                and (started_ms is None or started_ms > done_ms)):
            started_ms = max(0, done_ms - (duration_ms or 0))
        blocks = []
        # A turn may contain arbitrarily many native answers/questions. The
        # wire summary is bounded by both characters and block count; full
        # source events remain available through GetTurnDetail.
        final_ids = [message_id for message_id in final_ids
                     if any(texts.get(message_id, ()))]
        answer_limit = _SUMMARY_BLOCK_MAX - len(task_receipts)
        summary_truncated = return_links_truncated or (not complete_text and len(final_ids) > answer_limit)
        if not complete_text:
            final_ids = final_ids[-answer_limit:]
        final_block_count = len(final_ids)
        notice_limit = max(0, _SUMMARY_BLOCK_MAX - final_block_count - len(task_receipts))
        notices = list(model_notices.values())[-notice_limit:] if notice_limit else []
        image_limit = max(0, notice_limit - len(notices))
        image_summaries = list(generated_images.values())[-image_limit:] if image_limit else []
        if include_live_detail:
            final_id_set = set(final_ids)
            live_block_limit = max(
                0,
                min(_SUMMARY_LIVE_BLOCK_MAX,
                    image_limit - len(image_summaries)),
            )
            candidates: list[dict[str, Any]] = []
            for block in live_blocks:
                if block.get("processKind") == "reasoning" and (
                    done or not (block.get("summary") or "").strip()
                ):
                    continue
                if block.get("tool") == "model_refusal_fallback":
                    continue
                if (block.get("tool") == "image_generation"
                        and block.get("status") == "succeeded"):
                    continue
                if (block.get("kind") == "text"
                        and block.get("message_id") in final_id_set):
                    continue
                candidate = dict(block)
                if candidate.get("kind") == "text":
                    text = str(candidate.get("text") or "")
                    if not text:
                        continue
                    candidate["done"] = (
                        candidate.get("message_id") in text_done or done)
                candidates.append(candidate)
            if done:
                terminal_status = (
                    "interrupted" if interrupted
                    else "failed" if error
                    else "succeeded"
                )
                for block in candidates:
                    if block.get("done") or block.get("tool_use_id") in background_tool_ids:
                        continue
                    if (
                        steered
                        and ((block.get("kind") == "process" and block.get("processKind") == "plan")
                             or (preserve_steered_tools and block.get("kind") == "tool"))
                    ):
                        continue
                    block["done"] = True
                    if block.get("kind") == "process":
                        block["phase"] = "end"
                        block["status"] = terminal_status
                    elif block.get("kind") == "tool":
                        block["result"] = {
                            "content": "",
                            "is_error": terminal_status != "succeeded",
                            "status": terminal_status,
                        }
            if live_block_limit == 0:
                candidates = []
            elif len(candidates) > live_block_limit:
                tail_size = max(0, live_block_limit - 1)
                tail = candidates[-tail_size:] if tail_size else []
                first_text = next(
                    (block for block in candidates
                     if block.get("kind") == "text"),
                    None,
                )
                candidates = (
                    [first_text, *tail]
                    if first_text is not None and first_text not in tail
                    else candidates[-live_block_limit:]
                )
            remaining_live_chars = _SUMMARY_LIVE_TEXT_MAX_CHARS
            for block in candidates:
                if block.get("kind") != "text":
                    continue
                text = str(block.get("text") or "")
                keep = min(
                    len(text),
                    _SUMMARY_LIVE_MESSAGE_MAX_CHARS,
                    remaining_live_chars,
                )
                block["text"] = text[:keep]
                remaining_live_chars -= keep
            blocks.extend(block for block in candidates
                          if block.get("item_id") not in task_receipts)
        blocks.extend(notices)
        blocks.extend(image_summaries)
        remaining_summary_chars = None if complete_text else _SUMMARY_TEXT_MAX_CHARS
        for message_id in final_ids:
            text = "".join(texts.get(message_id, ()))
            if text:
                if remaining_summary_chars is not None and remaining_summary_chars <= 0:
                    summary_truncated = True
                    continue
                if remaining_summary_chars is not None and len(text) > remaining_summary_chars:
                    suffix = "\n\n…（完整内容请展开本轮过程）"
                    if remaining_summary_chars <= len(suffix):
                        text = suffix[:remaining_summary_chars]
                    else:
                        keep = remaining_summary_chars - len(suffix)
                        text = text[:keep] + suffix
                    summary_truncated = True
                if remaining_summary_chars is not None:
                    remaining_summary_chars -= len(text)
                text_block = {
                    "kind": "text",
                    "message_id": message_id,
                    "text": text,
                    "done": done,
                    "channel": "final",
                }
                metadata = async_messages.get(message_id)
                if metadata:
                    text_block["delivery"] = "async"
                    metadata_chars = len(json.dumps(metadata, ensure_ascii=False))
                    if remaining_summary_chars is None or metadata_chars <= remaining_summary_chars:
                        text_block["questions"] = metadata["questions"]
                        if remaining_summary_chars is not None:
                            remaining_summary_chars -= metadata_chars
                    else:
                        # Detail retains the complete native card. Summary
                        # budgets must also count its structured text/options.
                        summary_truncated = True
                if message_id in text_background:
                    text_block["background"] = True
                    started_ts = text_first_ms.get(message_id)
                    done_ts = text_done_ms.get(message_id)
                    if started_ts is not None:
                        text_block["startedTs"] = started_ts
                    if done_ts is not None:
                        text_block["doneTs"] = done_ts
                blocks.append(text_block)
        blocks.extend(task_receipts.values())
        if preserve_block_order:
            # First appearance, even when a later tool result or text delta
            # updates an item. Keep absolute positions across summary caps.
            for block in blocks:
                identity = block.get("item_id") or block.get("tool_use_id") or block.get("message_id")
                if identity in source_order:
                    block["sourceOrder"] = source_order[identity]
        if task_receipts or preserve_block_order:
            blocks.sort(key=lambda block: source_order.get(
                block.get("item_id") or block.get("tool_use_id")
                or block.get("message_id"), -1))
        visible_process = [
            row for row in process_evidence.values()
            if row.get("visible")
        ]
        process_started_ms = None
        if visible_process and all(
                isinstance(row.get("first_ms"), int)
                for row in visible_process):
            process_started_ms = min(
                int(row["first_ms"]) for row in visible_process)
        process_done_ms = None
        if process_started_ms is not None and visible_process:
            if all(
                    row.get("terminal")
                    and isinstance(row.get("terminal_ms"), int)
                    for row in visible_process):
                process_done_ms = max(
                    int(row["terminal_ms"]) for row in visible_process)
            elif done and done_ms is not None:
                # TurnEnd is the final trustworthy fence for any process item
                # whose producer omitted its own terminal timestamp.
                process_done_ms = done_ms
            if process_done_ms is not None:
                process_done_ms = max(process_started_ms, process_done_ms)
        detail_reasons = []
        if visible_process:
            detail_reasons.append("process")
        if prompt_truncated:
            detail_reasons.append("prompt_truncated")
        if summary_truncated:
            detail_reasons.append("answer_truncated")
        if deferred_image_count:
            detail_reasons.append("image_deferred")
        turn: dict[str, Any] = {
            "id": turn_id,
            "prompt": prompt,
            "blocks": blocks,
            "done": done,
            "processDetailState": (
                "present" if visible_process else "none"),
            "detailReasons": detail_reasons,
            "detailEventCount": (
                len(detail_items)
                + int(prompt_truncated)
                + int(summary_truncated)
                + deferred_image_count
            ),
            "detailLoaded": False,
        }
        for receipt in questions.values():
            receipt.pop("_ids", None)
            receipt["questions"] = [
                text if len(text) <= 1024 else text[:1023] + "…" for text in receipt["questions"]
            ]
        # A steer can end a response before it has a final answer. Keep only
        # the last foreground progress message, never thinking or child text.
        if ((include_claude_questions or include_codex_questions) and done and has_user
                and not any(mid not in text_background and mid not in async_messages for mid in final_ids)):
            for mid in reversed(text_order):
                if (channels.get(mid) != "commentary" or mid in text_background
                        or mid in async_messages):
                    continue
                note = "".join(texts[mid]).strip()
                if note:
                    turn["claudeLastCommentary"] = note if len(note) <= 2048 else note[:2047] + "…"
                    break
        optional = {
            "clientMsgId": client_msg_id,
            "sourceThreadId": source_thread_id,
            "timedTask": timed_task,
            "sessionMessages": list(session_messages.values()) or None,
            "claudeQuestions": list(questions.values()) or None,
            "continuation": continuation if not has_user else None,
            "forkPointId": fork_point,
            "checkpointId": checkpoint_id,
            "imageRefs": image_refs or None,
            "files": files,
            "ts": started_ms,
            "doneTs": done_ms,
            "durationMs": duration_ms,
            **({"dshTurn": dsh_turn} if dsh_turn is not None else {}),
            "tokenUsage": token_usage,
            "processStartedTs": process_started_ms,
            "processDoneTs": process_done_ms,
            "error": error,
            "responseProcesses": response_process_summaries(group, turn_id, {
                b["message_id"] for b in blocks if b.get("kind") == "text"
            }, question_ids=questions.keys()),
        }
        turn.update({key: value for key, value in optional.items() if value is not None})
        if interrupted:
            turn["interrupted"] = True
        turns.append(turn)
    return tuple(turns)


class _CompactIndexChanged(Exception):
    """A concurrent scan committed a different source prefix."""


class HistoryIndexStore:
    """Small SQLite LRU for source-bound materialized conversation pages.

    Connections are intentionally short lived.  History parsing runs in worker
    threads, and opening a connection per store operation avoids sharing one
    sqlite handle across the wrapper event loop and those workers.
    """

    def __init__(
        self,
        state_dir: Path,
        *,
        max_entries: int = _DEFAULT_MAX_ENTRIES,
        max_bytes: int = _DEFAULT_MAX_BYTES,
    ) -> None:
        self.path = Path(state_dir) / "history-index.sqlite3"
        self.max_entries = max(1, int(max_entries))
        self.max_bytes = max(1024, int(max_bytes))
        self._summary_json_sql_available: bool | None = None
        self._compact_memory: OrderedDict[tuple, tuple] = OrderedDict()
        self._compact_memory_bytes = 0
        self._compact_memory_lock = RLock()
        # One SHA-256 continuation per source, never transcript bytes.
        self._verified_prefixes: OrderedDict[str, tuple] = OrderedDict()
        self._ensure_schema()
        self._load_prefix_rejections()

    @contextmanager
    def _connect(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            os.chmod(self.path.parent, 0o700)
        except OSError:
            pass
        connection = sqlite3.connect(self.path, timeout=5)
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA busy_timeout=5000")
            connection.execute("PRAGMA journal_mode=WAL")
            with connection:
                if write:
                    connection.execute("BEGIN IMMEDIATE")
                yield connection
        finally:
            connection.close()

    def _select_page_row(
        self,
        connection: sqlite3.Connection,
        *,
        summary_only: bool,
        projected_sql: str,
        raw_sql: str,
        parameters: tuple[Any, ...],
    ) -> sqlite3.Row | None:
        """Read one page without turning unrelated SQLite faults into retries."""
        if not summary_only or self._summary_json_sql_available is False:
            return connection.execute(raw_sql, parameters).fetchone()
        try:
            row = connection.execute(
                projected_sql, parameters,
            ).fetchone()
        except sqlite3.OperationalError as exc:
            fallback = _summary_projection_fallback(exc)
            if fallback is None:
                raise
            if fallback == "unsupported":
                # A custom SQLite build without JSON1 would otherwise throw on
                # every summary read before doing the same full-payload query.
                self._summary_json_sql_available = False
            return connection.execute(raw_sql, parameters).fetchone()
        self._summary_json_sql_available = True
        return row

    def _load_prefix_rejections(self) -> None:
        with _PUBLISH_LOCK, self._connect() as connection:
            for path, rejected in connection.execute(
                    "SELECT source_path, rejections FROM claude_prefix_rejections"):
                _PREFIX_REJECTIONS[path] = max(rejected, prefix_rejections(path))

    def _ensure_schema(self) -> None:
        with self._connect() as connection:
            current = int(connection.execute("PRAGMA user_version").fetchone()[0])
            if current in range(60, 69):
                # Older translators could discard the entire Extension, so
                # even a completed turn without a tool name can be stale.
                for table in ("history_pages", "history_turn_details"):
                    connection.execute(
                        f"DELETE FROM {table} WHERE engine='codex' AND "
                        "(instr(payload_json, ?) OR instr(payload_json, ?) OR instr(payload_json, ?))",
                        (b'"type":"turn_end"', b'"tool":"webSearch"', b'tools.web__run('),
                    )
            if current in range(61, 68):
                # Direct-answer pages cannot acquire a process receipt. Keep
                # them and all source-bound details across the migration.
                connection.execute(
                    "DELETE FROM history_pages WHERE engine='codex' AND "
                    "(instr(payload_json, ?) OR instr(payload_json, ?) OR instr(payload_json, ?) "
                    "OR instr(payload_json, ?))",
                    (b'"processDetailState":"present"', b'"tool":"ask_user"',
                     b'"tool":"request_user_input"', b'"channel":"commentary"'),
                )
            if current in range(62, 67):
                # Only the derived Claude summary changed. Retain source-bound
                # detail, the compact graph and all other engines.
                connection.execute("DELETE FROM history_pages WHERE engine='claude'")
            if current in range(60, 64):
                # The old translation lost the cause. Only rebuild Codex pages
                # and details with a generic failure, never the native history.
                for table in ("history_pages", "history_turn_details"):
                    connection.execute(
                        f"DELETE FROM {table} WHERE engine='codex' AND "
                        "(instr(payload_json, ?) > 0 OR instr(payload_json, ?) > 0)",
                        (f'"error":"{_GENERIC_HISTORY_TURN_FAILURE}"'.encode(),
                         '"message":"Codex 本次回复未完成，请重试。"'.encode()),
                    )
            if current == 60:
                connection.execute("DELETE FROM history_pages WHERE engine='codex'")
            if current in range(10, 60):
                for table in ("history_pages", "history_turn_details"):
                    connection.execute(f"DELETE FROM {table} WHERE engine='codex'")
            if current in range(10, 62):
                # Source bytes are unchanged. Rebuild only derived Claude
                # narrative; retain native indexes, binary assets and engines.
                for table in ("history_pages", "history_turn_details"):
                    connection.execute(f"DELETE FROM {table} WHERE engine='claude'")
            if current in range(10, 44):
                # Accepted human attachments change Claude turn ownership and
                # cursors without changing transcript bytes. Rebuild only its
                # derived narrative/graph; preserve other engines and assets.
                for table in ("history_pages", "history_turn_details"):
                    connection.execute(f"DELETE FROM {table} WHERE engine='claude'")
                for table in ("claude_compact_sources", "claude_compact_records", "claude_compact_queue"):
                    connection.execute(f"DROP TABLE IF EXISTS {table}")
            if current in range(10, 56):
                # v56: native /goal is now a visible command turn. The graph's
                # visible-user cursors must agree with the rebuilt pages.
                for table in ("claude_compact_sources", "claude_compact_records", "claude_compact_queue"):
                    connection.execute(f"DROP TABLE IF EXISTS {table}")
            if current in range(10, 43):
                # /compact is now a visible native command. Its graph boundary
                # and the derived pages must agree; retain source-bound assets.
                for table in ("history_pages", "history_turn_details"):
                    connection.execute(f"DELETE FROM {table} WHERE engine='claude'")
                for table in ("claude_compact_sources", "claude_compact_records", "claude_compact_queue"):
                    connection.execute(f"DROP TABLE IF EXISTS {table}")
            if current in range(10, 42):
                # v42 bounds answer summaries and handles recovered prefixes.
                # Full source events, images and native graph indexes remain
                # valid; only materialized pages require a fresh projection.
                connection.execute(
                    "DELETE FROM history_pages WHERE engine IN ('claude', 'codex')")
            if current in range(10, 41):
                # isMeta changes both turn boundaries and the visible-user
                # graph without changing native bytes. Rebuild Claude's derived
                # narrative/index only; retain Codex and source-bound assets.
                for table in ("history_pages", "history_turn_details"):
                    connection.execute(f"DELETE FROM {table} WHERE engine='claude'")
                for table in (
                    "claude_compact_sources", "claude_compact_records", "claude_compact_queue",
                ):
                    connection.execute(f"DROP TABLE IF EXISTS {table}")
            if current in range(10, 40):
                # Real background replies had the original answer's timestamp.
                # Only Claude narrative changes; keep all source-bound assets.
                for table in ("history_pages", "history_turn_details"):
                    connection.execute(f"DELETE FROM {table} WHERE engine='claude'")
            if current in range(10, 39):
                # Native /compact envelopes are not human turns. Rebuild the
                # Claude narrative and cached visible-user graph together.
                for table in ("history_pages", "history_turn_details"):
                    connection.execute(f"DELETE FROM {table} WHERE engine='claude'")
                for table in (
                    "claude_compact_sources", "claude_compact_records", "claude_compact_queue",
                ):
                    connection.execute(f"DROP TABLE IF EXISTS {table}")
            if current in range(10, 38):
                # RPC-accepted steers could cache a phantom process. Invalidate
                # only derived Codex narrative; retain other engines and assets.
                for table in ("history_pages", "history_turn_details"):
                    connection.execute(f"DELETE FROM {table} WHERE engine='codex'")
            if current in range(10, 37):
                # Both earlier branch histories may cache generic policy errors.
                # Keep source bytes, other engines and binary assets intact.
                for table in ("history_pages", "history_turn_details"):
                    connection.execute(f"DELETE FROM {table} WHERE engine='codex'")
            if current in range(10, 36):
                # Native quota errors used to collapse into a generic failure.
                # Rebuild only Codex narrative projections, once; source bytes,
                # other engines, and binary assets remain untouched.
                for table in ("history_pages", "history_turn_details"):
                    connection.execute(f"DELETE FROM {table} WHERE engine='codex'")
            if current in range(10, 35):
                # Existing source bytes do not change when the translator starts
                # honoring task_complete.error. Rebuild Codex narrative only.
                for table in ("history_pages", "history_turn_details"):
                    connection.execute(f"DELETE FROM {table} WHERE engine='codex'")
            if current in range(10, 34):
                # v34 separates 64-row wire pages from the full native file
                # index. Rebuild derived summaries, not transcripts or archives.
                connection.execute("DELETE FROM history_pages")
                connection.execute("DELETE FROM history_turn_details WHERE engine='codex'")
            if current in range(10, 33):
                # v33 carries Codex per-tool diff/file-count truncation into
                # the archive. Old source fingerprints cannot reveal that
                # translator fix. Rebuild only derived Codex pages/details;
                # native rollouts, immutable archives and images stay intact.
                for table in ("history_pages", "history_turn_details"):
                    connection.execute(f"DELETE FROM {table} WHERE engine='codex'")
            if current == 31:
                # v32 rebuilt page presentation only; v33 separately rebuilds
                # Codex details above. Native transcripts, archives and images
                # are independent of both projection migrations.
                connection.execute("DELETE FROM history_pages")
            if current in range(10, 31):
                # v31 retains model fallback notes and per-turn file summaries.
                # Binary assets and native graph indexes are unaffected.
                connection.execute("DELETE FROM history_pages")
                connection.execute("DELETE FROM history_turn_details")
            if current in range(10, 30):
                for table in ("history_pages", "history_turn_details"):
                    connection.execute(
                        f"DELETE FROM {table} WHERE engine='codex'")
            if current in range(10, 28):
                # v28 retains native async questions. Rollout bytes and source
                # fingerprints are unchanged; rebuild Codex narrative only.
                # Claude state, binary assets and Agent/compact indexes survive.
                for table in ("history_pages", "history_turn_details"):
                    connection.execute(
                        f"DELETE FROM {table} WHERE engine='codex'")
            if current == 28:
                # v29 changes only the summary selection. The source token is
                # unchanged, so old pages need an explicit invalidation; keep
                # complete details, Claude history and all independent assets.
                connection.execute(
                    "DELETE FROM history_pages WHERE engine='codex'")
            if current in (10, 11, 12, 13, 14):
                # v14 corrected Claude browser-message identity and v15
                # narrowly restores completed tails bypassed by delayed
                # request-retry branches. Exact transcript fingerprints cannot
                # reveal either projection change, so invalidate only Claude's
                # rebuildable pages/details/images. Preserve expensive Codex
                # projections and the independent compact-chain graph index.
                for table in (
                    "history_pages",
                    "history_turn_details",
                    "history_image_assets",
                ):
                    connection.execute(
                        f"DELETE FROM {table} WHERE engine='claude'")
            if current in range(10, 27):
                # v22 changes Claude turn identity, v26 changes its terminal
                # clock, and v27 changes image Read projection without changing
                # transcript bytes. Rebuild only Claude narrative rows so every
                # repair reaches History;
                # source-bound images, compact ancestry, and Agent detail
                # payloads stay valid.
                for table in ("history_pages", "history_turn_details"):
                    connection.execute(
                        f"DELETE FROM {table} WHERE engine='claude'")
            if current in (21, 22, 23, 24):
                # v23 restores the first real public-process timestamp from an
                # omitted oversized prefix. v24 additionally overlays a
                # source-bound live clock which can appear without changing
                # rollout bytes. v25 repairs leading compaction ownership.
                # Only Codex narrative projections need rebuilding; Claude
                # history and binary assets remain valid.
                for table in ("history_pages", "history_turn_details"):
                    connection.execute(
                        f"DELETE FROM {table} WHERE engine='codex'")
            if 0 < current < 48:
                # v47 projects native Codex cross-thread input envelopes;
                # v48 retains async task receipt boundaries in summary pages.
                for table in ("history_pages", "history_turn_details"):
                    connection.execute(f"DELETE FROM {table} WHERE engine='codex'")
            if current in (10, 11, 12, 13, 14, 15, 16):
                # v16 makes browser/native ownership durable; v17 reuses the
                # adjacent native response-item id for legacy Codex user rows.
                # Source fingerprints reveal neither projection change, so
                # rebuild pages and source-complete details once. Image assets
                # contain no turn-owner identity and remain valid/source-bound.
                for table in (
                    "history_pages",
                    "history_turn_details",
                ):
                    connection.execute(
                        f"DELETE FROM {table} WHERE engine='codex'")
            elif current in (17, 18):
                # Page payloads are rebuildable and may contain either the old
                # pre-summary size truncation or no v36 process-detail state.
                # v21 additionally invalidates Codex details whose official
                # events may contain parser-time timestamps; the independent
                # v22 block above has already invalidated Claude details. All
                # source-bound image assets remain valid.
                connection.execute("DELETE FROM history_pages")
                connection.execute(
                    "DELETE FROM history_turn_details WHERE engine='codex'")
            elif current in (19, 20):
                # v20 adds an independent source-bound Claude Agent detail LRU.
                # v21 rebuilds timestamp-bearing Codex projections; the v22
                # block above rebuilds Claude narrative identity. Images and
                # Agent detail payloads remain byte-for-byte valid.
                for table in ("history_pages", "history_turn_details"):
                    connection.execute(
                        f"DELETE FROM {table} WHERE engine='codex'")
            elif current in range(21, _SCHEMA_VERSION):
                # The independent projection invalidations above suffice.
                pass
            elif current not in (0, _SCHEMA_VERSION):
                # v9 changes the invariant of history_turn_details: those rows
                # must contain the source-complete translated turn, never the
                # transport-compacted History frame.  Both Claude and Codex v8
                # pages could have populated details from the wire payload, and
                # a retained page would then prevent the source from being
                # translated again.  This database is entirely derived, so one
                # full rebuild is the only safe migration.
                connection.execute("DROP TABLE IF EXISTS history_pages")
                connection.execute("DROP TABLE IF EXISTS history_turn_details")
                connection.execute("DROP TABLE IF EXISTS history_image_assets")
                connection.execute("DROP TABLE IF EXISTS history_agent_details")
                connection.execute("DROP TABLE IF EXISTS claude_compact_sources")
                connection.execute("DROP TABLE IF EXISTS claude_compact_records")
                connection.execute("DROP TABLE IF EXISTS claude_compact_queue")
                current = 0
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS history_pages (
                    session_id TEXT NOT NULL,
                    engine TEXT NOT NULL,
                    source_token TEXT NOT NULL,
                    source_path TEXT NOT NULL,
                    source_device INTEGER NOT NULL,
                    source_inode INTEGER NOT NULL,
                    source_size INTEGER NOT NULL,
                    source_head_sha256 TEXT NOT NULL,
                    source_tail_sha256 TEXT NOT NULL,
                    before_cursor TEXT NOT NULL,
                    page_limit INTEGER NOT NULL,
                    payload_json BLOB NOT NULL,
                    payload_bytes INTEGER NOT NULL,
                    created_at REAL NOT NULL,
                    accessed_at REAL NOT NULL,
                    PRIMARY KEY (
                        session_id, engine, source_token,
                        before_cursor, page_limit
                    )
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS codex_history_readouts (
                    session_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    stamp TEXT NOT NULL,
                    payload BLOB NOT NULL,
                    PRIMARY KEY (session_id, kind)
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS history_turn_details (
                    session_id TEXT NOT NULL,
                    engine TEXT NOT NULL,
                    source_token TEXT NOT NULL,
                    source_path TEXT NOT NULL,
                    turn_id TEXT NOT NULL,
                    payload_json BLOB NOT NULL,
                    payload_bytes INTEGER NOT NULL,
                    created_at REAL NOT NULL,
                    accessed_at REAL NOT NULL,
                    PRIMARY KEY (session_id, engine, source_token, turn_id)
                )
                """
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS history_turn_details_lookup "
                "ON history_turn_details(session_id, engine, source_path, "
                "turn_id, created_at DESC)"
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS history_agent_details (
                    session_id TEXT NOT NULL,
                    source_token TEXT NOT NULL,
                    source_path TEXT NOT NULL,
                    run_id TEXT NOT NULL,
                    payload_json BLOB NOT NULL,
                    payload_bytes INTEGER NOT NULL,
                    created_at REAL NOT NULL,
                    accessed_at REAL NOT NULL,
                    PRIMARY KEY (session_id, source_token, run_id)
                )
                """
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS history_agent_details_lookup "
                "ON history_agent_details(session_id, source_path, run_id, created_at DESC)"
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS history_image_assets (
                    session_id TEXT NOT NULL,
                    engine TEXT NOT NULL,
                    source_token TEXT NOT NULL,
                    source_path TEXT NOT NULL,
                    turn_id TEXT NOT NULL,
                    image_id TEXT NOT NULL,
                    variant TEXT NOT NULL,
                    media_type TEXT NOT NULL,
                    width INTEGER NOT NULL,
                    height INTEGER NOT NULL,
                    data BLOB NOT NULL,
                    payload_bytes INTEGER NOT NULL,
                    created_at REAL NOT NULL,
                    accessed_at REAL NOT NULL,
                    PRIMARY KEY (
                        session_id, engine, source_token,
                        turn_id, image_id, variant
                    )
                )
                """
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS history_image_assets_lookup "
                "ON history_image_assets(session_id, engine, source_path, "
                "turn_id, image_id, variant, created_at DESC)"
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS claude_compact_sources (
                    source_path TEXT PRIMARY KEY,
                    source_device INTEGER NOT NULL,
                    source_inode INTEGER NOT NULL,
                    indexed_size INTEGER NOT NULL,
                    source_head_sha256 TEXT NOT NULL,
                    source_tail_sha256 TEXT NOT NULL,
                    prefix_digest TEXT NOT NULL DEFAULT '',
                    checked_ctime_ns INTEGER NOT NULL DEFAULT 0,
                    linear INTEGER NOT NULL DEFAULT 0,
                    snapshot_floor INTEGER NOT NULL DEFAULT 0,
                    record_count INTEGER NOT NULL,
                    updated_at REAL NOT NULL,
                    prefix_turn INTEGER NOT NULL DEFAULT 0,
                    prefix_pending INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS claude_compact_records (
                    source_path TEXT NOT NULL,
                    source_device INTEGER NOT NULL,
                    source_inode INTEGER NOT NULL,
                    uuid TEXT NOT NULL,
                    row_type TEXT,
                    subtype TEXT,
                    parent_uuid TEXT,
                    logical_parent_uuid TEXT,
                    is_sidechain INTEGER,
                    source_offset INTEGER NOT NULL,
                    record_bytes INTEGER NOT NULL,
                    visible_user INTEGER NOT NULL,
                    public_user_id TEXT,
                    flags INTEGER NOT NULL DEFAULT 0,
                    batch TEXT,
                    links TEXT,
                    PRIMARY KEY (source_path, source_device, source_inode, uuid)
                )
                """
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS claude_compact_records_offset "
                "ON claude_compact_records(source_path, source_device, "
                "source_inode, source_offset)"
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS claude_compact_queue (
                    source_path TEXT NOT NULL,
                    source_device INTEGER NOT NULL,
                    source_inode INTEGER NOT NULL,
                    content_length INTEGER NOT NULL,
                    content_sha256 TEXT NOT NULL,
                    source_end INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (
                        source_path, source_device, source_inode,
                        content_length, content_sha256
                    )
                )
                """
            )
            connection.execute(
                "CREATE TABLE IF NOT EXISTS claude_prefix_rejections "
                "(source_path TEXT PRIMARY KEY, rejections INTEGER NOT NULL)")
            # Count bytes and find LRU victims without fetching overflow pages
            # from large BLOBs. Build before dropping the old ordering index.
            for table in _PRUNED_TABLES:
                connection.execute(
                    f"CREATE INDEX IF NOT EXISTS {table}_usage "
                    f"ON {table}(accessed_at, payload_bytes)"
                )
                connection.execute(f"DROP INDEX IF EXISTS {table}_lru")
            if current:
                # Rebuild only on first use of each affected source. Keep
                # unrelated pages, attachments and other engines intact.
                added_facts = False
                for table, fields in (
                    ("claude_compact_sources", ("prefix_digest TEXT NOT NULL DEFAULT ''",
                                                "checked_ctime_ns INTEGER NOT NULL DEFAULT 0",
                                                "linear INTEGER NOT NULL DEFAULT 0",
                                                "snapshot_floor INTEGER NOT NULL DEFAULT 0",
                                                "prefix_turn INTEGER NOT NULL DEFAULT 0",
                                                "prefix_pending INTEGER NOT NULL DEFAULT 0")),
                    ("claude_compact_queue", ("source_end INTEGER NOT NULL DEFAULT 0",)),
                    ("claude_compact_records", ("flags INTEGER NOT NULL DEFAULT 0",
                                                "batch TEXT", "links TEXT")),
                ):
                    columns = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
                    for field in fields:
                        if field.split()[0] not in columns:
                            connection.execute(f"ALTER TABLE {table} ADD COLUMN {field}")
                            added_facts = True
                # The file checksum can be valid even if a prior index
                # truncated a task fingerprint or moved a replayed UUID.
                if added_facts or current in (70, 71):
                    connection.execute("UPDATE claude_compact_sources SET prefix_digest=''")
            connection.execute(
                "CREATE INDEX IF NOT EXISTS claude_public_cursors "
                "ON claude_compact_records(source_path, source_device, source_inode, public_user_id) "
                "WHERE visible_user=1"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS claude_plan_candidates "
                "ON claude_compact_records(source_path, source_device, source_inode, source_offset) "
                f"WHERE (flags & {PLAN_ROWS}) != 0"
            )
            if 0 < current < 46:
                # v46 reads public command lifecycle records and source clocks in
                # Codex rollouts. Rebuild only the derived Codex projections;
                # native sources, other engines and binary assets stay valid.
                for table in ("history_pages", "history_turn_details"):
                    connection.execute(f"DELETE FROM {table} WHERE engine='codex'")
            if 0 < current < 50:
                # Return links retain native IDs without becoming process work.
                # Only rebuild chat projections; preserve binary/image assets,
                # child detail and the raw Claude compact ancestry index.
                for table in ("history_pages", "history_turn_details"):
                    connection.execute(f"DELETE FROM {table} WHERE engine IN ('claude', 'codex', 'dsh')")
            if 0 < current < 52:
                # Old graph indexes skipped last-prompt rewind anchors. Rebuild
                # Claude narrative and ancestry even when source bytes have not
                # changed; retain other engines, images and Agent detail assets.
                for table in ("history_pages", "history_turn_details"):
                    connection.execute(f"DELETE FROM {table} WHERE engine='claude'")
                for table in ("claude_compact_sources", "claude_compact_records", "claude_compact_queue"):
                    connection.execute(f"DELETE FROM {table}")
            if 0 < current < 72:
                # A missing block or a task mistaken for a prompt can also
                # move the page boundary. Keep images, agent detail and other engines.
                for table in ("history_pages", "history_turn_details"):
                    connection.execute(f"DELETE FROM {table} WHERE engine='claude'")
            if current != _SCHEMA_VERSION:
                if current < 69:
                    connection.execute("DELETE FROM codex_history_readouts")
                connection.execute(f"PRAGMA user_version={_SCHEMA_VERSION}")
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    @staticmethod
    def _page_cursor(engine: str, before: str | None) -> str:
        # Only the Codex page projection changed. Version its private cache
        # key so old summary-only turns cannot appear as direct answers.
        # Source-bound details, images and wire cursors remain unchanged.
        cursor = before or ""
        return f"summary-v1|{cursor}" if engine == "codex" else cursor

    def check_pending_prefix(self, source_path: str) -> None:
        """One step of a deferred check, for a caller that reads no index."""
        self._verify_pending_prefix(source_path)

    def _verify_pending_prefix(self, source_path: str) -> None:
        """Check one more chunk of a prefix that a change left partly unverified.

        Runs ahead of every cache, so unchanged reads finish the job. A mismatch
        drops the digest and everything derived from the file, forcing a rebuild.
        """
        resolved = os.path.realpath(source_path)
        try:
            with self._connect() as connection:
                state = connection.execute(
                    "SELECT * FROM claude_compact_sources WHERE source_path=?",
                    (resolved,),
                ).fetchone()
            if state is None or not state["prefix_pending"]:
                return
            with open(resolved, "rb") as source:
                stat = os.fstat(source.fileno())
                if ((stat.st_dev, stat.st_ino) != (state["source_device"], state["source_inode"])
                        or stat.st_size < state["indexed_size"]):
                    return  # A replaced or shortened file is rebuilt by the reader.
                intact = verify_chunk(source, state["indexed_size"], state["prefix_digest"],
                                      state["prefix_turn"])
            with _PUBLISH_LOCK:
                with self._connect(write=True) as connection:
                    if intact:
                        # Readers that checked the same chunk count it only once.
                        connection.execute(
                            "UPDATE claude_compact_sources SET prefix_turn=prefix_turn+1, "
                            "prefix_pending=MAX(prefix_pending-1, 0) "
                            "WHERE source_path=? AND prefix_digest=? AND prefix_turn=?",
                            (resolved, state["prefix_digest"], state["prefix_turn"]),
                        )
                    else:
                        rejected = prefix_rejections(resolved) + 1
                        connection.execute(
                            "INSERT OR REPLACE INTO claude_prefix_rejections VALUES (?, ?)",
                            (resolved, rejected))
                        connection.execute(
                            "UPDATE claude_compact_sources SET prefix_digest='', "
                            "prefix_pending=0 WHERE source_path=? AND prefix_digest=?",
                            (resolved, state["prefix_digest"]),
                        )
                        # Pages keep the unchanged file's token, so they go too.
                        for table in ("history_pages", "history_turn_details",
                                      "history_image_assets"):
                            connection.execute(
                                f"DELETE FROM {table} WHERE source_path=?", (resolved,))
                if not intact:
                    # Only after the commit: whoever captures the new count
                    # must not be able to read the rejected rows.
                    _PREFIX_REJECTIONS[resolved] = rejected
        except (OSError, sqlite3.Error):
            return  # Still pending: the next read retries.
        if not intact:
            with self._compact_memory_lock:
                self._compact_memory.clear()
                self._compact_memory_bytes = 0
                self._verified_prefixes.pop(resolved, None)

    def get_claude_compact_index(
        self,
        source_path: str,
        *,
        snapshot_size: int | None,
        max_record_bytes: int,
        max_entries: int,
        visible_user: Callable[[dict[str, Any]], bool | str | None],
    ) -> ClaudeCompactChainIndex | None:
        """Reuse bounded metadata across readers of the exact same snapshot.

        Pagination, delayed-result recovery and native metadata restoration all
        need this graph. Reconstructing it from SQLite for each reader can cost
        more than reading the selected turn bodies. No message payloads are
        cached, and callers receive their own mutable row dictionary.
        """
        self._verify_pending_prefix(source_path)
        try:
            source = HistorySourceFingerprint.capture(source_path)
        except OSError:
            return None
        key = (source, snapshot_size, max_record_bytes, max_entries, id(visible_user))
        with self._compact_memory_lock:
            cached = self._compact_memory.get(key)
            if cached is not None and cached[0] is visible_user:
                self._compact_memory.move_to_end(key)
                index = cached[1]
                return ClaudeCompactChainIndex(
                    index.leaf, dict(index.rows), index.queued_notifications,
                    index.indexed_size,
                )
        for _ in range(3):
            try:
                index = self._read_claude_compact_index(
                    source_path, snapshot_size=snapshot_size,
                    max_record_bytes=max_record_bytes, max_entries=max_entries,
                    visible_user=visible_user,
                )
                break
            except _CompactIndexChanged:
                # Reuse the winning prefix, still restricted to this reader's
                # requested snapshot. A cache race is not a missing history.
                continue
        else:
            return None
        if index is None:
            return None
        try:
            if HistorySourceFingerprint.capture(source_path) != source:
                return index
        except OSError:
            return index
        # Count referenced strings conservatively even when SQLite reused them.
        size = sys.getsizeof(index.rows) + sys.getsizeof(index.queued_notifications)
        size += sum(sys.getsizeof(uid) + sys.getsizeof(row)
                    + sum(sys.getsizeof(value) for value in row)
                    for uid, row in index.rows.items())
        size += sum(sys.getsizeof(row) + sum(sys.getsizeof(value) for value in row)
                    for row in index.queued_notifications)
        if size <= _COMPACT_MEMORY_BYTES:
            saved = ClaudeCompactChainIndex(
                index.leaf, dict(index.rows), index.queued_notifications,
                index.indexed_size,
            )
            with self._compact_memory_lock:
                previous = self._compact_memory.pop(key, None)
                if previous is not None:
                    self._compact_memory_bytes -= previous[2]
                self._compact_memory[key] = (visible_user, saved, size)
                self._compact_memory_bytes += size
                while (len(self._compact_memory) > _COMPACT_MEMORY_ENTRIES
                       or self._compact_memory_bytes > _COMPACT_MEMORY_BYTES):
                    self._compact_memory_bytes -= self._compact_memory.popitem(last=False)[1][2]
        return index

    def read_claude_window(
        self, source_path, *, snapshot_size, max_record_bytes, max_entries, visible_user, select,
    ):
        """Project a bounded result within the same WAL snapshot as the offsets."""
        lock = _CLAUDE_PATH_LOCKS[hash(os.path.realpath(source_path)) % len(_CLAUDE_PATH_LOCKS)]
        with lock, _CLAUDE_READERS:
            self._verify_pending_prefix(source_path)
            for _ in range(3):
                try:
                    return self._read_claude_compact_index(
                        source_path, snapshot_size=snapshot_size,
                        max_record_bytes=max_record_bytes, max_entries=max_entries,
                        visible_user=visible_user, select=select,
                    )
                except _CompactIndexChanged:
                    continue
        return None

    def _read_claude_compact_index(
        self,
        source_path: str,
        *,
        snapshot_size: int | None,
        max_record_bytes: int,
        max_entries: int,
        visible_user: Callable[[dict[str, Any]], bool | str | None],
        select=None,
    ):
        """Incrementally index compact ancestry without retaining row payloads.

        The SQLite rows are rebuildable metadata. An append verifies the exact
        previously indexed prefix, parses only new complete JSONL records, and
        lets every history page seek directly to its selected payload offsets.
        """
        resolved = os.path.realpath(source_path)
        bounded_record = max(1024, int(max_record_bytes))
        bounded_entries = max(1, int(max_entries))
        try:
            source = open(resolved, "rb")
        except OSError:
            return None
        new_records, new_queue = PendingRows(), PendingRows()
        with source, closing(new_records.file), closing(new_queue.file):
            try:
                stat = os.fstat(source.fileno())
            except OSError:
                return None
            device = int(stat.st_dev)
            inode = int(stat.st_ino)
            target_size = int(stat.st_size)
            if snapshot_size is not None:
                if select is not None and snapshot_size > target_size:
                    return None
                target_size = min(target_size, max(0, int(snapshot_size)))
            with self._connect() as connection:
                state = connection.execute(
                    "SELECT * FROM claude_compact_sources WHERE source_path=?",
                    (resolved,),
                ).fetchone()
                last = connection.execute(
                    "SELECT uuid FROM claude_compact_records WHERE source_path=? "
                    "AND source_device=? AND source_inode=? ORDER BY source_offset DESC LIMIT 1",
                    (resolved, device, inode),
                ).fetchone()
            rebuild = state is None
            indexed_size = 0
            record_count = 0
            if state is not None:
                indexed_size = int(state["indexed_size"])
                record_count = int(state["record_count"])
                rebuild = (
                    not state["prefix_digest"]
                    or int(state["source_device"]) != device
                    or int(state["source_inode"]) != inode
                    or int(stat.st_size) < indexed_size
                )
                if not rebuild:
                    head, tail = history_prefix_samples(source, indexed_size)
                    rebuild = (
                        head != state["source_head_sha256"]
                        or tail != state["source_tail_sha256"]
                    )
            # Samples alone cannot detect an interior reparent followed by
            # an append. Verify the old bytes once on change; never decode
            # them again on a genuine append. Unchanged reads use no scan.
            version = (device, inode, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
            digest = None
            if not rebuild and (stat.st_ctime_ns != state["checked_ctime_ns"]
                                or stat.st_size != indexed_size):
                # An older page can verify the prefix before the head reader
                # extends it. Reuse only this exact file version and prefix.
                with self._compact_memory_lock:
                    saved = self._verified_prefixes.get(resolved)
                if saved and saved[:3] == (version, indexed_size, state["prefix_digest"]):
                    digest = saved[3].copy()
                else:
                    digest = verify_prefix(source, indexed_size, state["prefix_digest"],
                                           state["prefix_turn"])
                    rebuild = digest is None
                    pending = 0 if rebuild else unverified_chunks(state["prefix_digest"], indexed_size)
                    if pending:
                        # Later reads check the rest, even of an unchanged file.
                        with self._connect(write=True) as connection:
                            row = (resolved, state["prefix_digest"])
                            moved = connection.execute(
                                "UPDATE claude_compact_sources SET prefix_turn=prefix_turn+1, "
                                "prefix_pending=? WHERE source_path=? AND prefix_digest=? "
                                "AND prefix_turn=?",
                                (pending, *row, state["prefix_turn"]),
                            ).rowcount
                            if not moved:
                                # Another reader advanced the cursor, so the chunk
                                # checked here is not behind it: go all the way round.
                                connection.execute(
                                    "UPDATE claude_compact_sources SET prefix_pending=? "
                                    "WHERE source_path=? AND prefix_digest=?",
                                    (whole_chunks(state["prefix_digest"], indexed_size), *row),
                                )
                    converted = state["prefix_digest"] if rebuild else digest.hexdigest()
                    if converted != state["prefix_digest"]:
                        # A digest saved whole was just checked and rechunked.
                        # A read with nothing new to publish compares against
                        # the row, so the row has to carry the new form now.
                        with self._connect() as connection:
                            connection.execute(
                                "UPDATE claude_compact_sources SET prefix_digest=? "
                                "WHERE source_path=? AND prefix_digest=?",
                                (converted, resolved, state["prefix_digest"]),
                            )
                        state = {**dict(state), "prefix_digest": converted}
            if rebuild:
                digest = new_prefix_digest(target_size)
                indexed_size = 0
                record_count = 0

            linear = rebuild or bool(state["linear"])
            snapshot_floor = 0 if rebuild else state["snapshot_floor"]
            if target_size < snapshot_floor:
                # Branches are safe to restrict by byte offset. Only an upsert
                # that replaced a UUID can erase a row from an older snapshot.
                if select is None:
                    return None
                raise sqlite3.OperationalError("Claude snapshot predates a UUID replacement")
            previous = None if rebuild or not last else last[0]
            expected_count = record_count
            partial = False
            # Parsing a cold/replaced transcript can take seconds. Keep file
            # I/O and JSON decoding outside the database writer transaction.
            sampled_size = max(target_size, indexed_size)
            scan_samples = history_prefix_samples(source, sampled_size)
            scan_offset = indexed_size
            scan_needed = target_size > indexed_size
            scan_complete = not scan_needed
            if scan_needed:
                source.seek(indexed_size)
                while source.tell() < target_size:
                    offset = source.tell()
                    remaining = target_size - offset
                    next_digest = digest.copy()
                    queue = QueueContent()
                    line = index_line(source, min(remaining, bounded_record + 1), next_digest, queue)
                    record_bytes = source.tell() - offset
                    if not line or record_bytes > bounded_record:
                        break
                    try:
                        row = json.loads(line)
                    except (ValueError, RecursionError):
                        if not line.endswith(b"\n"):
                            # A page may show the last committed newline while
                            # a writer flushes. Never accept a short or capped read.
                            partial = (select is not None and offset > 0
                                       and source.tell() == target_size == stat.st_size)
                            break
                        row = None
                    digest = next_digest
                    scan_offset = source.tell()
                    if not isinstance(row, dict):
                        continue
                    row = rewind_anchor_row(row, offset)
                    if (row.get("type") == "queue-operation"
                            and row.get("operation") == "enqueue"):
                        evidence = queue.fingerprint(row.get("content"))
                        if evidence is not None:
                            new_queue.append((resolved, device, inode, *evidence, scan_offset))
                    uid = row.get("uuid")
                    if not (isinstance(uid, str)
                            and _SAFE_COMPACT_ID.fullmatch(uid)):
                        continue
                    def text_field(name: str) -> str | None:
                        value = row.get(name)
                        return value if isinstance(value, str) else None
                    visible = visible_user(row)
                    # Accepted attachment edges use a different UUID from
                    # the native user echo. Index that public cursor without
                    # retaining/re-reading potentially large prompt bodies.
                    public_uid = (visible if isinstance(visible, str)
                                  else uid if visible else None)
                    facts = row_facts(row)
                    logical = row.get("type") == "system" and row.get("subtype") == "compact_boundary"
                    parent = text_field("logicalParentUuid" if logical else "parentUuid")
                    linear = (linear and previous == parent and row.get("isSidechain") is not True
                              and not facts[0] & NEED_WALK)
                    previous = uid
                    expected_count += 1
                    new_records.append((
                        resolved, device, inode, uid,
                        text_field("type"), text_field("subtype"),
                        text_field("parentUuid"),
                        text_field("logicalParentUuid"),
                        (1 if row.get("isSidechain") is True else 0
                         if row.get("isSidechain") is False else None),
                        offset, record_bytes, int(bool(visible)), public_uid,
                        *facts,
                    ))
                scan_complete = scan_offset >= target_size
            indexed_size = max(indexed_size, scan_offset)
            if history_prefix_samples(source, sampled_size) != scan_samples:
                return None
            try:
                current_stat = os.stat(resolved)
            except OSError:
                return None
            if (current_stat.st_dev != device or current_stat.st_ino != inode
                    or current_stat.st_size < sampled_size):
                return None
            if current_stat.st_ctime_ns != stat.st_ctime_ns:
                raise _CompactIndexChanged
            checksum = digest.hexdigest() if digest is not None else state["prefix_digest"]
            if digest is not None and (not scan_needed or indexed_size < stat.st_size):
                # Publish a continuation only after checking the source didn't
                # change during the read. The next append invalidates it.
                with self._compact_memory_lock:
                    self._verified_prefixes[resolved] = (version, indexed_size, checksum, digest.copy())
                    self._verified_prefixes.move_to_end(resolved)
                    if len(self._verified_prefixes) > _COMPACT_SOURCE_LIMIT:
                        self._verified_prefixes.popitem(last=False)
            head, tail = history_prefix_samples(source, indexed_size)

            # An unchanged snapshot (including older pagination) needs no
            # writer. Release a publishing writer before materializing the
            # entire graph, then verify the exact prefix in one WAL snapshot.
            def read_snapshot():
                with self._connect() as connection:
                    if select is not None:
                        connection.execute("PRAGMA temp_store=FILE")
                        connection.execute("PRAGMA temp.cache_size=-1024")
                    connection.execute("BEGIN")
                    published = connection.execute(
                        """
                        SELECT 1 FROM claude_compact_sources
                        WHERE source_path=? AND source_device=? AND source_inode=?
                          AND indexed_size=? AND source_head_sha256=? AND source_tail_sha256=?
                          AND prefix_digest=?
                        """,
                        (resolved, device, inode, indexed_size, head, tail, checksum),
                    ).fetchone()
                    if published is None:
                        raise _CompactIndexChanged
                    if select is not None:
                        result = select(connection, source, (resolved, device, inode),
                                        min(target_size, indexed_size), linear)
                        if os.stat(resolved).st_ctime_ns != stat.st_ctime_ns:
                            raise _CompactIndexChanged
                        return result
                    rows = connection.execute(
                        """
                        SELECT * FROM claude_compact_records
                        WHERE source_path=? AND source_device=? AND source_inode=?
                          AND source_offset + record_bytes <= ?
                        ORDER BY source_offset
                        """,
                        (resolved, device, inode, min(target_size, indexed_size)),
                    ).fetchall()
                    if len(rows) > bounded_entries:
                        return None
                    queued = connection.execute(
                        """
                        SELECT content_length, content_sha256
                        FROM claude_compact_queue
                        WHERE source_path=? AND source_device=? AND source_inode=? AND source_end<=?
                        """,
                        (resolved, device, inode, min(target_size, indexed_size)),
                    ).fetchall()
                leaf = next((str(row["uuid"]) for row in reversed(rows)
                             if row["is_sidechain"] != 1), None)
                if leaf is None:
                    return None
                metadata = {
                    str(row["uuid"]): (
                        row["row_type"], row["subtype"], row["parent_uuid"],
                        row["logical_parent_uuid"],
                        (True if row["is_sidechain"] == 1 else False
                         if row["is_sidechain"] == 0 else None),
                        int(row["source_offset"]), bool(row["visible_user"]),
                        int(row["record_bytes"]),
                        row["public_user_id"],
                    )
                    for row in rows
                }
                return ClaudeCompactChainIndex(
                    leaf=leaf,
                    rows=metadata,
                    queued_notifications=frozenset(
                        (int(row["content_length"]), str(row["content_sha256"]))
                        for row in queued
                    ),
                    indexed_size=indexed_size,
                )

            if not rebuild and not scan_needed:
                return read_snapshot()
            with self._connect() as connection:
                # Publishing this rebuildable cache is optional. If another
                # writer is busy, let the caller read the bounded graph from
                # source promptly. Keep the normal timeout for all other writes.
                connection.execute("PRAGMA busy_timeout=250")
                connection.execute("BEGIN IMMEDIATE")
                current = connection.execute(
                    "SELECT * FROM claude_compact_sources WHERE source_path=?",
                    (resolved,),
                ).fetchone()
                # Another reader may have committed a newer prefix while this
                # scan was outside SQLite. Never overwrite its graph/offsets.
                if ((current is None) != (state is None)
                        or (current is not None and state is not None and any(
                            current[key] != state[key]
                            for key in state.keys()
                            if key not in ("updated_at", "prefix_turn", "prefix_pending")
                        ))):
                    raise _CompactIndexChanged
                if rebuild:
                    connection.execute(
                        "DELETE FROM claude_compact_records WHERE source_path=?",
                        (resolved,),
                    )
                    connection.execute(
                        "DELETE FROM claude_compact_queue WHERE source_path=?",
                        (resolved,),
                    )
                    connection.execute(
                        "DELETE FROM claude_compact_sources WHERE source_path=?",
                        (resolved,),
                    )
                if new_records:
                    # Native history may re-emit an earlier UUID verbatim. It
                    # must not advance the active leaf. Check only conflicts,
                    # against the original bytes (index_line elides payloads).
                    # A real edit, including a reparent, must still replace it.
                    def same_record(left, right, size):
                        while size:
                            count = min(size, 128 * 1024)
                            source.seek(left)
                            chunk = source.read(count)
                            source.seek(right)
                            if len(chunk) != count or chunk != source.read(count):
                                return False
                            left += count
                            right += count
                            size -= count
                        return True

                    connection.create_function("same_record", 3, same_record)
                    prior_changes = connection.total_changes
                    connection.executemany(
                        """
                        INSERT INTO claude_compact_records (
                            source_path, source_device, source_inode, uuid,
                            row_type, subtype, parent_uuid,
                            logical_parent_uuid, is_sidechain,
                            source_offset, record_bytes, visible_user, public_user_id,
                            flags, batch, links
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT (
                            source_path, source_device, source_inode, uuid
                        ) DO UPDATE SET
                            row_type=excluded.row_type,
                            subtype=excluded.subtype,
                            parent_uuid=excluded.parent_uuid,
                            logical_parent_uuid=excluded.logical_parent_uuid,
                            is_sidechain=excluded.is_sidechain,
                            source_offset=excluded.source_offset,
                            record_bytes=excluded.record_bytes,
                            visible_user=excluded.visible_user,
                            public_user_id=excluded.public_user_id,
                            flags=excluded.flags,
                            batch=excluded.batch,
                            links=excluded.links
                        WHERE record_bytes != excluded.record_bytes
                           OR NOT same_record(source_offset, excluded.source_offset, record_bytes)
                        """,
                        new_records,
                    )
                    changed = connection.total_changes - prior_changes
                    if record_count + changed != expected_count:
                        # Even a no-op replay breaks physical append order.
                        linear = False
                        expected_count = record_count + changed
                if new_queue:
                    connection.executemany(
                        """
                        INSERT OR IGNORE INTO claude_compact_queue (
                            source_path, source_device, source_inode,
                            content_length, content_sha256, source_end
                        ) VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        new_queue,
                    )
                if scan_needed:
                    record_count = int(connection.execute(
                        """
                        SELECT COUNT(*) FROM claude_compact_records
                        WHERE source_path=? AND source_device=? AND source_inode=?
                        """,
                        (resolved, device, inode),
                    ).fetchone()[0])
                    if record_count > bounded_entries:
                        connection.execute(
                            "DELETE FROM claude_compact_records "
                            "WHERE source_path=?",
                            (resolved,),
                        )
                        connection.execute(
                            "DELETE FROM claude_compact_queue "
                            "WHERE source_path=?",
                            (resolved,),
                        )
                        connection.execute(
                            "DELETE FROM claude_compact_sources "
                            "WHERE source_path=?",
                            (resolved,),
                        )
                        return None
                # ON CONFLICT may have replaced an old UUID. A physically
                # linear suffix alone does not prove the parent chain.
                if record_count != expected_count:
                    linear = False
                    snapshot_floor = indexed_size
                now = time.time()
                connection.execute(
                    """
                    INSERT INTO claude_compact_sources (
                        source_path, source_device, source_inode, indexed_size,
                        source_head_sha256, source_tail_sha256,
                        prefix_digest, checked_ctime_ns, linear, snapshot_floor, record_count, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (source_path) DO UPDATE SET
                        source_device=excluded.source_device,
                        source_inode=excluded.source_inode,
                        indexed_size=excluded.indexed_size,
                        source_head_sha256=excluded.source_head_sha256,
                        source_tail_sha256=excluded.source_tail_sha256,
                        prefix_digest=excluded.prefix_digest,
                        checked_ctime_ns=excluded.checked_ctime_ns,
                        linear=excluded.linear,
                        snapshot_floor=excluded.snapshot_floor,
                        record_count=excluded.record_count,
                        updated_at=excluded.updated_at
                    """,
                    (resolved, device, inode, indexed_size, head, tail,
                     checksum, stat.st_ctime_ns, int(linear), snapshot_floor, record_count, now),
                )
                if not rebuild and current is not None and current["prefix_pending"]:
                    # The rotation counts chunks of the published size, so an
                    # unfinished one starts a full cycle over the new count.
                    connection.execute(
                        "UPDATE claude_compact_sources SET prefix_pending=? "
                        "WHERE source_path=?",
                        (whole_chunks(checksum, indexed_size), resolved),
                    )
                # A partial writer row or a record above the configured cap
                # leaves a useful resumable prefix in SQLite, but that prefix
                # is not an authoritative view of this snapshot. In
                # particular, never return the previous leaf as if the unseen
                # suffix did not exist.
                if not scan_complete and not partial:
                    return None
                stale_sources = connection.execute(
                    """
                    SELECT source_path FROM claude_compact_sources
                    ORDER BY updated_at DESC LIMIT -1 OFFSET ?
                    """,
                    (_COMPACT_SOURCE_LIMIT,),
                ).fetchall()
                for stale in stale_sources:
                    stale_path = str(stale["source_path"])
                    connection.execute(
                        "DELETE FROM claude_compact_records WHERE source_path=?",
                        (stale_path,),
                    )
                    connection.execute(
                        "DELETE FROM claude_compact_queue WHERE source_path=?",
                        (stale_path,),
                    )
                    connection.execute(
                        "DELETE FROM claude_compact_sources WHERE source_path=?",
                        (stale_path,),
                    )
            return read_snapshot()

    def get_page(
        self,
        session_id: str,
        engine: str,
        source: HistorySourceFingerprint,
        *,
        before: str | None,
        limit: int,
        summary_only: bool = False,
    ) -> MaterializedHistoryPage | None:
        self._verify_pending_prefix(source.path)
        parameters = (
            session_id, engine, source.token,
            self._page_cursor(engine, before), int(limit),
        )
        raw_sql = """
            SELECT payload_json FROM history_pages
            WHERE session_id=? AND engine=? AND source_token=?
              AND before_cursor=? AND page_limit=?
        """
        now = time.time()
        with self._connect() as connection:
            row = self._select_page_row(
                connection,
                summary_only=summary_only,
                projected_sql=f"""
                    SELECT {_SUMMARY_PAGE_PAYLOAD_SQL} AS payload_json
                    FROM history_pages
                    WHERE session_id=? AND engine=? AND source_token=?
                      AND before_cursor=? AND page_limit=?
                """,
                raw_sql=raw_sql,
                parameters=parameters,
            )
            if row is None:
                return None
            connection.execute(
                """
                UPDATE history_pages SET accessed_at=?
                WHERE session_id=? AND engine=? AND source_token=?
                  AND before_cursor=? AND page_limit=?
                """,
                (now, *parameters),
            )
        try:
            raw_payload = row["payload_json"]
            payload = json.loads(
                raw_payload
                if isinstance(raw_payload, str)
                else bytes(raw_payload).decode("utf-8")
            )
            if not isinstance(payload, dict):
                return None
            return MaterializedHistoryPage.from_payload(payload)
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError, TypeError):
            self.invalidate_session(session_id)
            return None

    def get_append_page(
        self,
        session_id: str,
        engine: str,
        source: HistorySourceFingerprint,
        *,
        before: str | None,
        limit: int,
        summary_only: bool = False,
    ) -> MaterializedHistoryPage | None:
        """Return a cached page whose source is a verified file prefix.

        The caller may paint this page while rebuilding the exact appended
        snapshot. Device/inode/size checks plus both sampled ends of the old
        source reject truncation, replacement and in-place rewrites.
        """
        parameters = (
            session_id, engine, source.path, source.device,
            source.inode, source.size, self._page_cursor(engine, before), int(limit),
        )
        raw_sql = """
            SELECT payload_json, source_size, source_head_sha256,
                   source_tail_sha256
            FROM history_pages
            WHERE session_id=? AND engine=? AND source_path=?
              AND source_device=? AND source_inode=?
              AND source_size<? AND before_cursor=? AND page_limit=?
            ORDER BY source_size DESC, created_at DESC
            LIMIT 1
        """
        with self._connect() as connection:
            row = self._select_page_row(
                connection,
                summary_only=summary_only,
                projected_sql=f"""
                    SELECT {_SUMMARY_PAGE_PAYLOAD_SQL} AS payload_json,
                           source_size, source_head_sha256,
                           source_tail_sha256
                    FROM history_pages
                    WHERE session_id=? AND engine=? AND source_path=?
                      AND source_device=? AND source_inode=?
                      AND source_size<? AND before_cursor=? AND page_limit=?
                    ORDER BY source_size DESC, created_at DESC
                    LIMIT 1
                """,
                raw_sql=raw_sql,
                parameters=parameters,
            )
        if row is None:
            return None
        old_size = int(row["source_size"])
        try:
            with rollout_open(source.path, "rb") as current:
                stat = rollout_fstat(current)
                if (int(stat.st_dev) != source.device
                        or int(stat.st_ino) != source.inode
                        or int(stat.st_size) < source.size):
                    return None
                sample_size = min(old_size, _FINGERPRINT_SAMPLE_BYTES)
                head = current.read(sample_size)
                current.seek(max(0, old_size - sample_size))
                tail = current.read(sample_size)
        except OSError:
            return None
        if (hashlib.sha256(head).hexdigest() != row["source_head_sha256"]
                or hashlib.sha256(tail).hexdigest()
                != row["source_tail_sha256"]):
            return None
        try:
            raw_payload = row["payload_json"]
            payload = json.loads(
                raw_payload
                if isinstance(raw_payload, str)
                else bytes(raw_payload).decode("utf-8")
            )
            if not isinstance(payload, dict):
                return None
            return MaterializedHistoryPage.from_payload(payload)
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError, TypeError):
            self.invalidate_session(session_id)
            return None

    def put_page(
        self,
        session_id: str,
        engine: str,
        source: HistorySourceFingerprint,
        *,
        before: str | None,
        limit: int,
        page: MaterializedHistoryPage,
        detail_events: (
            tuple[dict[str, Any], ...] | list[dict[str, Any]] | None
        ) = None,
    ) -> bool:
        payload = json.dumps(
            page.as_payload(), ensure_ascii=False, separators=(",", ":"),
        ).encode("utf-8")
        details = self._prepare_turn_details(
            detail_events if detail_events is not None else page.events,
            claude_parts=page.claude_parts,
        )
        now = time.time()
        with _PUBLISH_LOCK, self._connect() as connection:
            if source.superseded():
                return False
            self._put_turn_details(
                connection,
                session_id,
                engine,
                source,
                details,
                now,
            )
            self._prune_details(connection)
            if len(payload) > self.max_bytes:
                return False
            connection.execute(
                """
                INSERT INTO history_pages (
                    session_id, engine, source_token, source_path,
                    source_device, source_inode, source_size,
                    source_head_sha256, source_tail_sha256,
                    before_cursor, page_limit, payload_json, payload_bytes,
                    created_at, accessed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (
                    session_id, engine, source_token, before_cursor, page_limit
                ) DO UPDATE SET
                    source_path=excluded.source_path,
                    source_device=excluded.source_device,
                    source_inode=excluded.source_inode,
                    source_size=excluded.source_size,
                    source_head_sha256=excluded.source_head_sha256,
                    source_tail_sha256=excluded.source_tail_sha256,
                    payload_json=excluded.payload_json,
                    payload_bytes=excluded.payload_bytes,
                    created_at=excluded.created_at,
                    accessed_at=excluded.accessed_at
                """,
                (session_id, engine, source.token, source.path,
                 source.device, source.inode, source.size,
                 source.head_sha256, source.tail_sha256,
                 self._page_cursor(engine, before), int(limit), payload, len(payload), now, now),
            )
            # A changed source makes every older snapshot for this session
            # unreachable.  Delete it eagerly rather than waiting for global LRU.
            connection.execute(
                """
                DELETE FROM history_pages
                WHERE session_id=? AND engine=? AND source_token<>?
                """,
                (session_id, engine, source.token),
            )
            self._prune(connection)
        return True

    def _prepare_turn_details(
        self,
        events: tuple[dict[str, Any], ...] | list[dict[str, Any]],
        *, claude_parts: int = 1,
    ) -> list[tuple[str, bytes]]:
        """Encode source-complete detail before taking the writer lock."""
        prepared: list[tuple[str, bytes]] = []
        for group in group_history_events(events):
            turn_id = history_turn_id(group)
            if turn_id is None:
                continue
            detail_payload = json.dumps(
                {"claude_parts": claude_parts, "events": group} if claude_parts > 1 else group,
                ensure_ascii=False, separators=(",", ":"),
            ).encode("utf-8")
            if len(detail_payload) > self.max_bytes:
                continue
            prepared.append((turn_id, detail_payload))
        return prepared

    @staticmethod
    def _put_turn_details(
        connection: sqlite3.Connection,
        session_id: str,
        engine: str,
        source: HistorySourceFingerprint,
        details: list[tuple[str, bytes]],
        now: float,
    ) -> None:
        """Write prepared detail independently from the wire-safe page."""
        for turn_id, detail_payload in details:
            connection.execute(
                """
                INSERT INTO history_turn_details (
                    session_id, engine, source_token, source_path,
                    turn_id, payload_json, payload_bytes,
                    created_at, accessed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (session_id, engine, source_token, turn_id)
                DO UPDATE SET
                    source_path=excluded.source_path,
                    payload_json=excluded.payload_json,
                    payload_bytes=excluded.payload_bytes,
                    created_at=excluded.created_at,
                    accessed_at=excluded.accessed_at
                """,
                (session_id, engine, source.token, source.path, turn_id,
                 detail_payload, len(detail_payload), now, now),
            )

    def put_turn_details(
        self,
        session_id: str,
        engine: str,
        source: HistorySourceFingerprint,
        events: tuple[dict[str, Any], ...] | list[dict[str, Any]],
    ) -> None:
        """Replace compact page detail with the full translated turn groups.

        The page cache must remain bounded by the WebSocket frame budget.  Its
        per-turn expansion rows, however, are derived from the coherent source
        snapshot before any transport-only compaction.
        """
        details = self._prepare_turn_details(events)
        now = time.time()
        with _PUBLISH_LOCK, self._connect() as connection:
            if source.superseded():
                return
            self._put_turn_details(
                connection,
                session_id,
                engine,
                source,
                details,
                now,
            )
            self._prune_details(connection)

    @staticmethod
    def _decode_turn_detail_payload(
        payload_json: Any,
        turn_id: str,
    ) -> tuple[tuple[dict[str, Any], ...], int] | None:
        try:
            payload = json.loads(bytes(payload_json).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError, TypeError):
            return None
        parts = 1
        if isinstance(payload, dict):
            parts = payload.get("claude_parts")
            if type(parts) is not int or parts < 2:
                return None
            payload = payload.get("events")
        if (
            not isinstance(payload, list)
            or not all(isinstance(event, dict) for event in payload)
            or history_turn_id(payload) != turn_id
        ):
            return None
        return tuple(payload), parts

    def get_turn_detail_snapshot(
        self,
        session_id: str,
        engine: str,
        source: HistorySourceFingerprint,
        turn_id: str,
        *,
        exact_source: bool = False,
    ) -> MaterializedTurnDetail | None:
        """Return one materialized turn without reading a complete page.

        The previous detail is available for callers that can reuse it. Claude
        can append background replies to an already completed turn, so its
        first detail page can require an exact source match.
        """
        self._verify_pending_prefix(source.path)
        now = time.time()
        source_token = source.token
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT source_token, payload_json FROM history_turn_details
                WHERE session_id=? AND engine=? AND source_path=? AND turn_id=?
                  AND (? = 0 OR source_token = ?)
                ORDER BY (source_token = ?) DESC, created_at DESC
                LIMIT 1
                """,
                (session_id, engine, source.path, turn_id, exact_source,
                 source_token, source_token),
            ).fetchone()
            if row is not None:
                events = self._decode_turn_detail_payload(
                    row["payload_json"], turn_id)
                if events is not None:
                    connection.execute(
                        """
                        UPDATE history_turn_details SET accessed_at=?
                        WHERE session_id=? AND engine=?
                          AND source_token=? AND turn_id=?
                        """,
                        (now, session_id, engine,
                         row["source_token"], turn_id),
                    )
                    return MaterializedTurnDetail(
                        events=events[0],
                        claude_parts=events[1],
                        turn_id=turn_id,
                        source_token=str(row["source_token"]),
                    )

                # A malformed derived row must not mask the canonical page
                # fallback below.
                connection.execute(
                    """
                    DELETE FROM history_turn_details
                    WHERE session_id=? AND engine=?
                      AND source_token=? AND turn_id=?
                    """,
                    (session_id, engine, row["source_token"], turn_id),
                )

            # Detail has a deliberately tighter LRU than complete pages.  A
            # browser may still be displaying a retained summary after its
            # standalone detail row was evicted, so recover the group from the
            # canonical page instead of returning a permanently retryable miss.
            pages = connection.execute(
                """
                SELECT rowid, payload_json FROM history_pages
                WHERE session_id=? AND engine=? AND source_path=?
                  AND (? = 0 OR source_token = ?)
                ORDER BY (source_token = ?) DESC,
                         accessed_at DESC, created_at DESC
                """,
                (session_id, engine, source.path, exact_source,
                 source_token, source_token),
            )
            for page_row in pages:
                try:
                    page_payload = json.loads(
                        bytes(page_row["payload_json"]).decode("utf-8"))
                    page = MaterializedHistoryPage.from_payload(page_payload)
                except (UnicodeDecodeError, json.JSONDecodeError,
                        ValueError, TypeError):
                    connection.execute(
                        "DELETE FROM history_pages WHERE rowid=?",
                        (page_row["rowid"],),
                    )
                    continue
                for group in group_history_events(page.events):
                    if history_turn_id(group) != turn_id:
                        continue
                    summary = next((
                        turn for turn in page.turns
                        if turn.get("id") == turn_id
                        or turn.get("historyTurnId") == turn_id
                    ), None)
                    expected_detail = (
                        summary.get("detailEventCount")
                        if isinstance(summary, dict) else None
                    )
                    actual_detail = sum(
                        _turn_detail_identity(event) is not None
                        for event in group
                    )
                    if (isinstance(expected_detail, int)
                            and expected_detail > actual_detail):
                        # This page is intentionally transport-compacted. Its
                        # synthetic Error/terminal envelope is not a valid
                        # replacement for an evicted source-complete detail row.
                        return None
                    connection.execute(
                        "UPDATE history_pages SET accessed_at=? WHERE rowid=?",
                        (now, page_row["rowid"]),
                    )
                    return MaterializedTurnDetail(
                        events=tuple(group),
                        turn_id=turn_id,
                        claude_parts=page.claude_parts,
                        source_token=source_token if exact_source and page.claude_parts > 1 else None,
                    )
        return None

    def get_turn_detail(
        self,
        session_id: str,
        engine: str,
        source: HistorySourceFingerprint,
        turn_id: str,
    ) -> tuple[dict[str, Any], ...] | None:
        """Compatibility wrapper returning only the materialized events."""
        detail = self.get_turn_detail_snapshot(
            session_id, engine, source, turn_id)
        return detail.events if detail is not None else None

    def get_turn_detail_by_snapshot(
        self,
        session_id: str,
        engine: str,
        source_token: str,
        turn_hash: str,
    ) -> MaterializedTurnDetail | None:
        """Resolve one immutable detail row from an opaque scoped cursor.

        Query turn ids before payloads so a hash collision fails closed without
        decoding multiple potentially large detail blobs.
        """
        if (
            _DETAIL_SNAPSHOT_TOKEN.fullmatch(source_token) is None
            or _DETAIL_SNAPSHOT_TURN_HASH.fullmatch(turn_hash) is None
        ):
            return None
        now = time.time()
        with self._connect() as connection:
            turn_ids = connection.execute(
                """
                SELECT turn_id FROM history_turn_details
                WHERE session_id=? AND engine=? AND source_token=?
                """,
                (session_id, engine, source_token),
            )
            matches = [
                str(row["turn_id"])
                for row in turn_ids
                if history_turn_snapshot_hash(str(row["turn_id"])) == turn_hash
            ]
            if len(matches) != 1:
                return None
            turn_id = matches[0]
            row = connection.execute(
                """
                SELECT payload_json FROM history_turn_details
                WHERE session_id=? AND engine=?
                  AND source_token=? AND turn_id=?
                """,
                (session_id, engine, source_token, turn_id),
            ).fetchone()
            if row is None:
                return None
            events = self._decode_turn_detail_payload(
                row["payload_json"], turn_id)
            if events is None:
                connection.execute(
                    """
                    DELETE FROM history_turn_details
                    WHERE session_id=? AND engine=?
                      AND source_token=? AND turn_id=?
                    """,
                    (session_id, engine, source_token, turn_id),
                )
                return None
            connection.execute(
                """
                UPDATE history_turn_details SET accessed_at=?
                WHERE session_id=? AND engine=?
                  AND source_token=? AND turn_id=?
                """,
                (now, session_id, engine, source_token, turn_id),
            )
            return MaterializedTurnDetail(
                events=events[0],
                claude_parts=events[1],
                turn_id=turn_id,
                source_token=source_token,
            )

    def put_agent_detail(
        self,
        session_id: str,
        source: HistorySourceFingerprint,
        run_id: str,
        events: tuple[dict[str, Any], ...] | list[dict[str, Any]],
    ) -> None:
        payload = json.dumps(
            events, ensure_ascii=False, separators=(",", ":"),
        ).encode("utf-8")
        if len(payload) > self.max_bytes:
            return
        now = time.time()
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO history_agent_details (
                    session_id, source_token, source_path, run_id,
                    payload_json, payload_bytes, created_at, accessed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (session_id, source_token, run_id) DO UPDATE SET
                    source_path=excluded.source_path,
                    payload_json=excluded.payload_json,
                    payload_bytes=excluded.payload_bytes,
                    created_at=excluded.created_at,
                    accessed_at=excluded.accessed_at
                """,
                (session_id, source.token, source.path, run_id,
                 payload, len(payload), now, now),
            )
            connection.execute(
                """
                DELETE FROM history_agent_details
                WHERE session_id=? AND run_id=? AND source_path=?
                  AND source_token<>?
                """,
                (session_id, run_id, source.path, source.token),
            )
            self._prune_agent_details(connection)

    def get_agent_detail(
        self,
        session_id: str,
        source: HistorySourceFingerprint,
        run_id: str,
    ) -> tuple[dict[str, Any], ...] | None:
        now = time.time()
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT payload_json FROM history_agent_details
                WHERE session_id=? AND source_token=? AND run_id=?
                """,
                (session_id, source.token, run_id),
            ).fetchone()
            if row is None:
                return None
            try:
                payload = json.loads(bytes(row["payload_json"]).decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError, TypeError):
                payload = None
            if not (isinstance(payload, list)
                    and all(isinstance(event, dict) for event in payload)):
                connection.execute(
                    """
                    DELETE FROM history_agent_details
                    WHERE session_id=? AND source_token=? AND run_id=?
                    """,
                    (session_id, source.token, run_id),
                )
                return None
            connection.execute(
                """
                UPDATE history_agent_details SET accessed_at=?
                WHERE session_id=? AND source_token=? AND run_id=?
                """,
                (now, session_id, source.token, run_id),
            )
            return tuple(payload)

    def get_image_asset(
        self,
        session_id: str,
        engine: str,
        source: HistorySourceFingerprint,
        turn_id: str,
        image_id: str,
        variant: str,
        *,
        exact_source: bool = False,
    ) -> tuple[str, int, int, bytes] | None:
        now = time.time()
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT source_token, media_type, width, height, data
                FROM history_image_assets
                WHERE session_id=? AND engine=? AND source_path=?
                  AND turn_id=? AND image_id=? AND variant=?
                  AND (? = 0 OR source_token = ?)
                ORDER BY (source_token = ?) DESC, created_at DESC
                LIMIT 1
                """,
                (session_id, engine, source.path, turn_id, image_id,
                 variant, int(exact_source), source.token, source.token),
            ).fetchone()
            if row is None:
                return None
            connection.execute(
                """
                UPDATE history_image_assets SET accessed_at=?
                WHERE session_id=? AND engine=? AND source_token=?
                  AND turn_id=? AND image_id=? AND variant=?
                """,
                (now, session_id, engine, row["source_token"], turn_id,
                 image_id, variant),
            )
        return (
            str(row["media_type"]), int(row["width"]), int(row["height"]),
            bytes(row["data"]),
        )

    def put_image_asset(
        self,
        session_id: str,
        engine: str,
        source: HistorySourceFingerprint,
        turn_id: str,
        image_id: str,
        variant: str,
        media_type: str,
        width: int,
        height: int,
        data: bytes,
    ) -> None:
        self.put_image_assets(session_id, engine, source, [(
            turn_id, image_id, variant, media_type, width, height, data)])

    def put_image_assets(
        self,
        session_id: str,
        engine: str,
        source: HistorySourceFingerprint,
        images: list[tuple[str, str, str, str, int, int, bytes]],
    ) -> None:
        """Cache one page's images in a single transaction.

        Every commit waits for the disk, so an image-heavy page must not pay
        that once per image.
        """
        if not images:
            return
        now = time.time()
        with _PUBLISH_LOCK, self._connect() as connection:
            if source.superseded():
                return
            connection.executemany(
                """
                INSERT INTO history_image_assets (
                    session_id, engine, source_token, source_path,
                    turn_id, image_id, variant, media_type, width, height,
                    data, payload_bytes, created_at, accessed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (
                    session_id, engine, source_token,
                    turn_id, image_id, variant
                ) DO UPDATE SET
                    media_type=excluded.media_type,
                    width=excluded.width,
                    height=excluded.height,
                    data=excluded.data,
                    payload_bytes=excluded.payload_bytes,
                    created_at=excluded.created_at,
                    accessed_at=excluded.accessed_at
                """,
                [
                    (session_id, engine, source.token, source.path, turn_id,
                     image_id, variant, media_type, width, height, data,
                     len(data), now, now)
                    for (turn_id, image_id, variant, media_type, width, height,
                         data) in images
                ],
            )
            self._prune_image_assets(connection)

    def _prune(self, connection: sqlite3.Connection) -> None:
        row = connection.execute(
            "SELECT COUNT(*) AS entries, COALESCE(SUM(payload_bytes), 0) AS bytes "
            "FROM history_pages"
        ).fetchone()
        entries = int(row["entries"])
        total_bytes = int(row["bytes"])
        while entries > self.max_entries or total_bytes > self.max_bytes:
            victim = connection.execute(
                """
                SELECT session_id, engine, source_token, before_cursor,
                       page_limit, payload_bytes
                FROM history_pages ORDER BY accessed_at ASC LIMIT 1
                """
            ).fetchone()
            if victim is None:
                break
            connection.execute(
                """
                DELETE FROM history_pages
                WHERE session_id=? AND engine=? AND source_token=?
                  AND before_cursor=? AND page_limit=?
                """,
                tuple(victim[key] for key in (
                    "session_id", "engine", "source_token",
                    "before_cursor", "page_limit")),
            )
            entries -= 1
            total_bytes -= int(victim["payload_bytes"])

    def _prune_details(self, connection: sqlite3.Connection) -> None:
        row = connection.execute(
            "SELECT COUNT(*) AS entries, COALESCE(SUM(payload_bytes), 0) AS bytes "
            "FROM history_turn_details"
        ).fetchone()
        entries = int(row["entries"])
        total_bytes = int(row["bytes"])
        max_entries = self.max_entries * 4
        while entries > max_entries or total_bytes > self.max_bytes:
            victim = connection.execute(
                """
                SELECT session_id, engine, source_token, turn_id, payload_bytes
                FROM history_turn_details ORDER BY accessed_at ASC LIMIT 1
                """
            ).fetchone()
            if victim is None:
                break
            connection.execute(
                """
                DELETE FROM history_turn_details
                WHERE session_id=? AND engine=? AND source_token=? AND turn_id=?
                """,
                tuple(victim[key] for key in (
                    "session_id", "engine", "source_token", "turn_id")),
            )
            entries -= 1
            total_bytes -= int(victim["payload_bytes"])

    def _prune_image_assets(self, connection: sqlite3.Connection) -> None:
        row = connection.execute(
            "SELECT COUNT(*) AS entries, COALESCE(SUM(payload_bytes), 0) AS bytes "
            "FROM history_image_assets"
        ).fetchone()
        entries = int(row["entries"])
        total_bytes = int(row["bytes"])
        max_entries = self.max_entries * 8
        max_bytes = max(1024 * 1024, self.max_bytes // 2)
        while entries > max_entries or total_bytes > max_bytes:
            victim = connection.execute(
                """
                SELECT session_id, engine, source_token, turn_id,
                       image_id, variant, payload_bytes
                FROM history_image_assets ORDER BY accessed_at ASC LIMIT 1
                """
            ).fetchone()
            if victim is None:
                break
            connection.execute(
                """
                DELETE FROM history_image_assets
                WHERE session_id=? AND engine=? AND source_token=?
                  AND turn_id=? AND image_id=? AND variant=?
                """,
                tuple(victim[key] for key in (
                    "session_id", "engine", "source_token", "turn_id",
                    "image_id", "variant")),
            )
            entries -= 1
            total_bytes -= int(victim["payload_bytes"])

    def _prune_agent_details(self, connection: sqlite3.Connection) -> None:
        row = connection.execute(
            "SELECT COUNT(*) AS entries, COALESCE(SUM(payload_bytes), 0) AS bytes "
            "FROM history_agent_details"
        ).fetchone()
        entries = int(row["entries"])
        total_bytes = int(row["bytes"])
        max_entries = self.max_entries * 4
        while entries > max_entries or total_bytes > self.max_bytes:
            victim = connection.execute(
                """
                SELECT session_id, source_token, run_id, payload_bytes
                FROM history_agent_details ORDER BY accessed_at ASC LIMIT 1
                """
            ).fetchone()
            if victim is None:
                break
            connection.execute(
                """
                DELETE FROM history_agent_details
                WHERE session_id=? AND source_token=? AND run_id=?
                """,
                (victim["session_id"], victim["source_token"], victim["run_id"]),
            )
            entries -= 1
            total_bytes -= int(victim["payload_bytes"])

    def get_codex_readout(
        self, session_id: str, kind: str, stamp: str | None = None,
    ) -> tuple[str, bytes] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT stamp, payload FROM codex_history_readouts "
                "WHERE session_id=? AND kind=? AND (? IS NULL OR stamp=?) "
                "AND typeof(payload)='blob' AND length(payload)<=?",
                (session_id, kind, stamp, stamp, _CODEX_READOUT_MAX_BYTES),
            ).fetchone()
        return (row["stamp"], row["payload"]) if row is not None else None

    def has_codex_readout(self, session_id: str, kind: str) -> bool:
        with self._connect() as connection:
            return connection.execute(
                "SELECT 1 FROM codex_history_readouts WHERE session_id=? AND kind=?",
                (session_id, kind),
            ).fetchone() is not None

    def put_codex_readout(
        self, session_id: str, kind: str, stamp: str, payload: bytes,
    ) -> None:
        if len(payload) > _CODEX_READOUT_MAX_BYTES:
            return
        with self._connect(write=True) as connection:
            connection.execute(
                "DELETE FROM codex_history_readouts WHERE session_id=? AND kind=?",
                (session_id, kind),
            )
            connection.execute(
                "INSERT INTO codex_history_readouts(session_id, kind, stamp, payload) VALUES(?, ?, ?, ?)",
                (session_id, kind, stamp, payload),
            )
            entries = connection.execute(
                "SELECT rowid, length(payload) FROM codex_history_readouts ORDER BY rowid DESC",
            ).fetchall()
            used = 0
            for index, (rowid, size) in enumerate(entries):
                used += size
                if used > _CODEX_READOUT_MAX_BYTES or index >= _CODEX_READOUT_MAX_ROWS:
                    connection.execute("DELETE FROM codex_history_readouts WHERE rowid<=?", (rowid,))
                    break

    def invalidate_session(self, session_id: str) -> None:
        with self._compact_memory_lock:
            self._compact_memory.clear()
            self._compact_memory_bytes = 0
        with self._connect() as connection:
            connection.execute(
                "DELETE FROM codex_history_readouts WHERE session_id=?", (session_id,))
            connection.execute(
                "DELETE FROM history_pages WHERE session_id=?", (session_id,))
            connection.execute(
                "DELETE FROM history_turn_details WHERE session_id=?",
                (session_id,),
            )
            connection.execute(
                "DELETE FROM history_image_assets WHERE session_id=?",
                (session_id,),
            )
            connection.execute(
                "DELETE FROM history_agent_details WHERE session_id=?",
                (session_id,),
            )

    def close(self) -> None:
        """Compatibility hook for WrapperMachine shutdown.

        The store uses operation-scoped connections, so there is no live handle
        to close.  Keeping an explicit hook makes future connection pooling safe.
        """
        with self._compact_memory_lock:
            self._compact_memory.clear()
            self._compact_memory_bytes = 0
