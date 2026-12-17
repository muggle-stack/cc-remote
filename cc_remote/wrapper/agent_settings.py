"""Bounded display fields from a verified child's own execution records."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re

from cc_remote.protocol import AgentRuntimeSettings

_TAIL_BYTES = 512 * 1024
_MODEL = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.:@/+\-]{0,127}")
_EFFORT = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.\-]{0,31}")


def observed(model, effort) -> AgentRuntimeSettings:
    """Never copy settings objects, aliases such as 'inherit', or prompts."""
    def field(value, pattern):
        if (isinstance(value, str) and pattern.fullmatch(value)
                and value.lower() not in {"inherit", "default", "auto", "unknown"}):
            return value
        return None

    return AgentRuntimeSettings(model=field(model, _MODEL), effort=field(effort, _EFFORT))


def _claude_tail(source: Path, agent_id: str, session_id: str):
    with source.open("rb") as stream:
        size = stream.seek(0, os.SEEK_END)
        start = max(0, size - _TAIL_BYTES)
        stream.seek(start)
        lines = stream.read(_TAIL_BYTES).split(b"\n")
    # Omit a partial first line and an uncommitted final line.
    for raw in reversed(lines[int(start > 0):-1]):
        if b'"assistant"' not in raw:
            continue
        try:
            row = json.loads(raw)
        except (ValueError, RecursionError):
            continue
        if (not isinstance(row, dict) or row.get("type") != "assistant"
                or row.get("agentId") != agent_id or row.get("sessionId") != session_id
                or row.get("isSidechain") is not True):
            continue
        message = row.get("message")
        if not isinstance(message, dict) or message.get("error") or message.get("model") == "<synthetic>":
            continue
        return row.get("uuid"), observed(
            message.get("model"), row.get("perTurnEffort") or row.get("effort"))
    return None, None


def claude_settings(session_id: str, main_path: str | None, run_ids, live):
    """Resolve the sidecar index once for a batch. No full history or SDK reads."""
    from cc_remote.wrapper.claude_agents import _source_agent_files, _source_agent_metadata
    from cc_remote.wrapper.stream import public_agent_run_id

    result = {key: observed(model, None) for key, (model, _, _) in live.items() if model}
    if not main_path:
        return result
    root = Path(main_path).with_suffix("") / "subagents"
    if root.is_symlink():
        return result
    files = _source_agent_files(session_id, main_path=main_path)
    targets = {}
    for agent_id, path in files.items():
        source = Path(path)
        if (source.is_symlink() or source.with_suffix(".meta.json").is_symlink()
                or not source.resolve().is_relative_to(root.resolve())):
            continue
        tool, _, _ = _source_agent_metadata(path)
        if not tool:
            continue
        key = public_agent_run_id(tool)
        if key not in run_ids:
            continue
        known = live.get(key)
        if known and known[2] and known[2] != agent_id:
            continue
        targets[key] = (source, agent_id) if key not in targets else None
    for key, target in targets.items():
        if not target:
            continue
        try:
            row_id, settings = _claude_tail(*target, session_id)
        except OSError:
            continue
        if settings is None:
            continue
        # AssistantMessage may beat the transcript flush. Do not splice
        # effort from an older observation into a newer live response.
        model, uuid, _ = live.get(key, (None, None, None))
        if model and ((uuid and row_id != uuid) or model != settings.model):
            continue
        result[key] = settings
    return result
