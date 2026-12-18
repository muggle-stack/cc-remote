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


def result_model(result: dict) -> str | None:
    """Only native Agent results carry a resolved model. Inputs are requests."""
    models = result.get("modelsUsed")
    model = models[-1] if isinstance(models, list) and models else result.get("resolvedModel")
    return observed(model, None).model


def _tail_rows(source: Path, marker: bytes):
    if source.is_symlink() or not source.is_file():
        return
    with source.open("rb") as stream:
        size = stream.seek(0, os.SEEK_END)
        start = max(0, size - _TAIL_BYTES)
        stream.seek(start)
        lines = stream.read(_TAIL_BYTES).split(b"\n")
    # Omit a partial first line and an uncommitted final line.
    for raw in reversed(lines[int(start > 0):-1]):
        if marker not in raw:
            continue
        try:
            row = json.loads(raw)
        except (ValueError, RecursionError):
            continue
        if isinstance(row, dict) and not row.get("isMeta") and not row.get("isApiErrorMessage"):
            yield row


def _claude_tail(source: Path, agent_id: str, session_id: str):
    for row in _tail_rows(source, b'"assistant"'):
        if (row.get("type") != "assistant"
                or row.get("agentId") != agent_id or row.get("sessionId") != session_id
                or row.get("isSidechain") is not True):
            continue
        message = row.get("message")
        if not isinstance(message, dict) or message.get("error") or message.get("model") == "<synthetic>":
            continue
        return row.get("uuid"), observed(
            message.get("model"), row.get("perTurnEffort") or row.get("effort"))
    return None, None


def _parent_results(path: Path, session_id: str, wanted: set[str]):
    """Recover missing sidecars in one bounded pass, never by title or chronology."""
    from cc_remote.wrapper.claude_agents import _SAFE_AGENT_ID
    from cc_remote.wrapper.stream import public_agent_run_id

    matches: dict[str, tuple[str, str | None] | None] = {}
    by_agent = {}
    for row in _tail_rows(path, b'"toolUseResult"'):
        if row.get("sessionId") != session_id or row.get("type") != "user" or row.get("isSidechain"):
            continue
        result, message = row.get("toolUseResult"), row.get("message")
        if not isinstance(result, dict) or not isinstance(message, dict):
            continue
        agent = result.get("agentId")
        blocks = message.get("content")
        if not isinstance(agent, str) or not _SAFE_AGENT_ID.fullmatch(agent) or not isinstance(blocks, list):
            continue
        tools = [b.get("tool_use_id") for b in blocks if isinstance(b, dict) and b.get("type") == "tool_result"]
        if len(tools) != 1 or not isinstance(tools[0], str) or not tools[0]:
            continue
        key = public_agent_run_id(tools[0])
        previous = by_agent.setdefault(agent, key)
        if previous != key:
            # A resumed agent may be referenced by different tool calls.
            # Without the sidecar we cannot attribute its tail to either.
            if previous in wanted:
                matches[previous] = None
            if key in wanted:
                matches[key] = None
            continue
        if key not in wanted:
            continue
        if key not in matches:
            matches[key] = (agent, result_model(result))
        elif matches[key] and matches[key][0] != agent:
            matches[key] = None
    return matches


def claude_settings(session_id: str, main_path: str | None, run_ids, live, *, resolved=None):
    """Resolve one batch. Observed child messages take precedence over launch results."""
    from cc_remote.wrapper.claude_agents import _source_agent_files, _source_agent_metadata
    from cc_remote.wrapper.stream import public_agent_run_id

    result = {key: observed(model, None) for key, model in (resolved or {}).items() if model}
    result.update({key: observed(model, None) for key, (model, _, _) in live.items() if model})
    if not main_path:
        return result
    root = Path(main_path).with_suffix("") / "subagents"
    if root.is_symlink():
        return result
    files = _source_agent_files(session_id, main_path=main_path)
    targets: dict[str, tuple[Path, str] | None] = {}
    unbound: dict[str, Path] = {}
    for agent_id, path in files.items():
        source = Path(path)
        if (source.is_symlink() or source.with_suffix(".meta.json").is_symlink()
                or not source.resolve().is_relative_to(root.resolve())):
            continue
        tool, _, _ = _source_agent_metadata(path)
        if not tool:
            unbound[agent_id] = source
            continue
        key = public_agent_run_id(tool)
        if key not in run_ids:
            continue
        known = live.get(key)
        if known and known[2] and known[2] != agent_id:
            targets[key] = None
            continue
        targets[key] = (source, agent_id) if key not in targets else None
    # A resident task_started binding is independent of the optional sidecar.
    for key, (_, _, agent) in live.items():
        if agent in unbound and key not in targets:
            targets[key] = (unbound[agent], agent)

    def read_child(key: str, source: Path, agent: str):
        try:
            row_id, settings = _claude_tail(source, agent, session_id)
        except OSError:
            return
        if settings is None:
            return
        # AssistantMessage may beat the transcript flush. Do not splice
        # effort from an older observation into a newer live response.
        model, uuid, _ = live.get(key, (None, None, None))
        if model and ((uuid and row_id != uuid) or model != settings.model):
            return
        result[key] = settings

    for key, target in targets.items():
        if target:
            read_child(key, *target)

    # The parent result can outlive either file. Never override a conflicting
    # binding, and never combine a result model with a different row's effort.
    missing = {key for key in run_ids if key not in result and (key not in targets or targets[key])}
    if not missing:
        return result
    try:
        parents = _parent_results(Path(main_path), session_id, missing)
    except OSError:
        return result
    for key, binding in parents.items():
        if not binding:
            continue
        agent, model = binding
        known = live.get(key)
        target = targets.get(key)
        if known and known[2] and known[2] != agent:
            continue
        if target and target[1] != agent:
            continue
        if not target and agent in files and agent not in unbound:
            continue
        if model:
            result[key] = observed(model, None)
        if not target and agent in unbound:
            read_child(key, unbound[agent], agent)
    return result
