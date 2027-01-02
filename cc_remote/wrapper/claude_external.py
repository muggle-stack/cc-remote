"""Detect Claude sessions owned by another local Claude Code process.

An idle Claude TUI does not keep its transcript open, so transcript growth is
not a stable ownership signal.  Prefer an explicit session id from the process
command line.  Fall back to the working directory only when it identifies one
watched session unambiguously.
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Callable, Collection, Literal, Mapping

from cc_remote.wrapper.codex_external import (
    HolderScan,
)
from cc_remote.wrapper.claude_registry import registered_pids, registered_session
from cc_remote.wrapper.process_scan import (
    MAX_PROC_SCAN,
    ProcessIdentity,
    _process_cmdline,
    _process_start_ticks,
    _process_stat,
    darwin_process_cwd,
    darwin_process_executable,
    darwin_process_snapshot,
    process_command_environment_value,
    process_command,
    process_identity,
)


_CLAUDE_COMMANDS = frozenset({"claude", "claude.exe"})
_SESSION_FLAGS = frozenset({b"--resume", b"-r", b"--session-id"})
_CONTINUE_FLAGS = frozenset({b"--continue", b"-c"})
_BACKGROUND_ROLES = frozenset({
    b"daemon", b"bg-pty-host", b"bg-spare", b"--bg-pty-host", b"--bg-spare",
})

_SDK_ENTRYPOINTS = frozenset({"sdk-py"})
_SDK_PROMPT_SOURCES = frozenset({"sdk"})
_BOOKKEEPING_TYPES = frozenset({
    "api-request",
    "api-request-blob",
    "api-request-route",
    "api-request-shape",
    "cost-state",
    "custom-title",
    "tools-used",
})
_NEUTRAL_METADATA_TYPES = _BOOKKEEPING_TYPES | {
    "ai-title",
    "atis-latch",
    "mode",
    "permission-mode",
    "queue-operation",
}
_TASK_NOTIFICATION_ID = re.compile(
    r"<task-id>\s*[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}\s*</task-id>")
_FORK_COPY_TASK_NOTICE = re.compile(
    r"<task-notification>\s*" + _TASK_NOTIFICATION_ID.pattern
    + r"\s*<note>\s*"
    + re.escape(
        "This conversation is a copy. This background work belongs to the "
        "original conversation, and its result goes there. Don't wait for it here."
    )
    + r"\s*</note>\s*</task-notification>"
)
_MAX_DARWIN_CLAUDE_CANDIDATES = 256


def _process_cwd(identity: ProcessIdentity, proc_root: str) -> str | None:
    if sys.platform == "darwin" and proc_root == "/proc":
        return darwin_process_cwd(identity)
    proc = Path(proc_root) / str(identity.pid)
    try:
        cwd = os.readlink(proc / "cwd")
    except OSError:
        return None
    if not os.path.isabs(cwd) or _process_start_ticks(proc) != identity.start_ticks:
        return None
    return os.path.realpath(cwd)


def _profile_scoped_process(
    identity: ProcessIdentity,
    args: tuple[bytes, ...],
    paths: Mapping[str, str],
    *,
    config_dirs: Mapping[str, str] | None,
    default_config_dir: str | None,
    proc_root: str = "/proc",
) -> tuple[bool, tuple[bytes, ...], set[str], str | None]:
    """Bind one exact Claude CLI process to one config-root namespace.

    The legacy single-account scanner deliberately skips environment reads.
    Once explicit profiles are configured, an unreadable or malformed
    ``CLAUDE_CONFIG_DIR`` is an incomplete ownership observation: assigning an
    identical native UUID to the wrong account would weaken the read-only
    boundary.
    """
    if config_dirs is None:
        return True, args, set(paths), default_config_dir
    complete, exact_args, configured = process_command_environment_value(
        identity, "CLAUDE_CONFIG_DIR", proc_root=proc_root)
    if not complete or exact_args is None:
        return False, args, set(), None
    if not _is_claude_cli(exact_args):
        return True, exact_args, set(), None
    raw_root = configured if configured is not None else default_config_dir
    if (
        not isinstance(raw_root, str)
        or not raw_root
        or "\x00" in raw_root
        or len(os.fsencode(raw_root)) > 4096
    ):
        return False, exact_args, set(), None
    if not os.path.isabs(raw_root):
        process_cwd = _process_cwd(identity, proc_root)
        if not process_cwd:
            return False, exact_args, set(), None
        raw_root = os.path.join(process_cwd, raw_root)
    root = os.path.realpath(raw_root)
    scoped = {
        sid for sid in paths
        if os.path.realpath(config_dirs[sid]) == root
    }
    return True, exact_args, scoped, root


def _scoped_sid_by_arg(
    sids: Collection[str],
    native_session_ids: Mapping[str, str] | None,
) -> dict[bytes, str]:
    return {
        (native_session_ids[sid] if native_session_ids is not None else sid).encode(): sid
        for sid in sids
    }


def _resolve_continue_target(
    resolver: Callable[..., str | None],
    cwd: str,
    config_root: str | None,
    *,
    profile_scoped: bool,
) -> str | None:
    if profile_scoped:
        return resolver(cwd, config_root)
    return resolver(cwd)


def _is_fork_copy_task_notice(row: dict) -> bool:
    if row.get("type") != "user" or row.get("isMeta") is not True:
        return False
    origin = row.get("origin")
    message = row.get("message")
    if (not isinstance(origin, dict) or origin.get("kind") != "task-notification"
            or not isinstance(message, dict) or message.get("role") != "user"):
        return False
    content = message.get("content")
    if isinstance(content, list) and len(content) == 1:
        block = content[0]
        if isinstance(block, dict) and block.get("type") == "text":
            content = block.get("text")
    return isinstance(content, str) and _FORK_COPY_TASK_NOTICE.fullmatch(content.strip()) is not None


def _is_metadata_only_row(row: dict) -> bool:
    row_type = row.get("type")
    if row_type == "last-prompt":
        # Ordinary resume/shutdown snapshots can reference a leaf already in
        # the watch baseline. Explicit rewinds can change the conversation head.
        return not row.get("explicit") and not row.get("rewound")
    if row_type != "queue-operation":
        return isinstance(row_type, str) and row_type in _BOOKKEEPING_TYPES

    operation = row.get("operation")
    content = row.get("content")
    # A dequeue can be flushed separately and carries no conversation content.
    if operation == "dequeue" and content is None:
        return True
    if operation not in ("enqueue", "dequeue", "remove") or not isinstance(content, str):
        return False

    text = content.strip()
    return (text.startswith("<task-notification>")
            and text.endswith("</task-notification>")
            and _TASK_NOTIFICATION_ID.search(text) is not None)


def classify_claude_growth(
    data: bytes,
    owned_message_ids: Collection[str] = (),
    *,
    idle_checkpoint_sid: str | None = None,
) -> tuple[Literal["sdk", "external", "metadata", "unknown"], tuple[str, ...]]:
    """Attribute complete Claude JSONL growth without a time heuristic.

    Agent SDK transcript rows carry ``entrypoint=sdk-py`` (and user rows also
    carry ``promptSource=sdk``), while native TUI rows carry ``entrypoint=cli``.
    A few metadata rows have no direct origin; ``last-prompt`` and file-history
    rows can still be attributed through the message UUID they reference.
    Request journals, cost/title/tool summaries and native task-queue bookkeeping
    can be flushed separately from SDK rows, including on a fork's resume.
    They advance no conversation and prove no ownership.

    Unknown or partial data deliberately remains unknown so the machine can
    fail closed unless an SDK operation is actively writing. An explicit
    foreign entrypoint always wins, even during an SDK operation.
    """
    if not data or not data.endswith(b"\n"):
        return "unknown", ()

    rows: list[dict] = []
    try:
        for raw_line in data.splitlines():
            if not raw_line.strip():
                continue
            value = json.loads(raw_line)
            if not isinstance(value, dict):
                return "unknown", ()
            rows.append(value)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return "unknown", ()
    if not rows:
        return "unknown", ()

    known_owned = {
        value for value in owned_message_ids
        if isinstance(value, str) and value
    }
    new_owned: list[str] = []
    sdk_evidence = False
    external_evidence = False
    unresolved_rows: list[dict] = []

    for row in rows:
        entrypoint = row.get("entrypoint")
        prompt_source = row.get("promptSource")
        if (isinstance(entrypoint, str) and entrypoint
                and entrypoint not in _SDK_ENTRYPOINTS):
            external_evidence = True
            continue
        # A native fork can repeatedly journal a placeholder for a task whose
        # result goes to the original conversation. This row owns no message.
        if (_is_fork_copy_task_notice(row)
                and (entrypoint in (None, "") or entrypoint in _SDK_ENTRYPOINTS)
                and (prompt_source in (None, "", "system") or prompt_source in _SDK_PROMPT_SOURCES)):
            continue
        if (isinstance(prompt_source, str) and prompt_source
                and prompt_source not in _SDK_PROMPT_SOURCES
                and not (entrypoint in _SDK_ENTRYPOINTS and prompt_source == "system")):
            external_evidence = True
            continue
        if entrypoint in _SDK_ENTRYPOINTS or prompt_source in _SDK_PROMPT_SOURCES:
            sdk_evidence = True
            message_id = row.get("uuid")
            if isinstance(message_id, str) and message_id:
                known_owned.add(message_id)
                new_owned.append(message_id)
            continue
        unresolved_rows.append(row)

    # Resolve origin-less metadata after collecting SDK ids from the entire
    # chunk: file snapshots can precede/follow their referenced user row.
    for row in unresolved_rows:
        row_type = str(row.get("type") or "")
        if row_type == "last-prompt" and _is_metadata_only_row(row):
            reference = row.get("leafUuid")
            if isinstance(reference, str) and reference in known_owned:
                sdk_evidence = True
            continue
        if row_type == "file-history-snapshot":
            reference = row.get("messageId")
        elif row_type in _NEUTRAL_METADATA_TYPES:
            continue
        else:
            return "external" if external_evidence else "unknown", ()
        if isinstance(reference, str) and reference in known_owned:
            sdk_evidence = True
        else:
            return "external" if external_evidence else "unknown", ()

    if external_evidence:
        return "external", ()
    if sdk_evidence:
        # Preserve insertion order while avoiding unbounded duplicate ids.
        return "sdk", tuple(dict.fromkeys(new_owned))
    # Claude may journal a task notification's enqueue/dequeue before writing
    # the attributed user row. Wait for that row to establish provenance.
    if all(_is_metadata_only_row(row) for row in unresolved_rows):
        return "metadata", ()
    # Some Claude Code exits also write the default mode and an empty latch
    # alongside the last prompt. Accept only this resident's complete, ordinary
    # checkpoint. A standalone mode change or a rewind remains inconclusive.
    if (idle_checkpoint_sid
            and any(row.get("type") == "last-prompt" for row in unresolved_rows)
            and all(row.get("sessionId") == idle_checkpoint_sid and (
                _is_metadata_only_row(row)
                or row == {"type": "mode", "mode": "normal", "sessionId": idle_checkpoint_sid}
                or row == {"type": "atis-latch", "atis": "", "sessionId": idle_checkpoint_sid}
            ) for row in unresolved_rows)):
        return "metadata", ()
    return "unknown", ()


_NODE_BINARY = re.compile(r"node(?:js)?(?:[-.]?[0-9]+(?:\.[0-9]+)*)?")
_NODE_FLAGS = frozenset({
    b"--preserve-symlinks", b"--preserve-symlinks-main", b"--no-warnings",
    b"--enable-source-maps", b"--no-deprecation", b"--throw-deprecation",
    b"--trace-deprecation", b"--trace-warnings", b"--trace-uncaught",
    b"--inspect", b"--inspect-brk", b"--expose-gc",
})
_NODE_VALUE_OPTIONS = frozenset({
    b"-r", b"--require", b"--import", b"--loader", b"--experimental-loader",
    b"-C", b"--conditions", b"--env-file", b"--env-file-if-exists",
})
_NODE_NON_SCRIPT = frozenset({
    b"-", b"-e", b"--eval", b"-p", b"--print", b"-c", b"--check", b"--test", b"--run",
})


def _command_path(path: str) -> str:
    # Use the same name rules for argv and the independently observed image.
    return path.lower() if sys.platform == "darwin" else path


def _native_claude(path: str) -> bool:
    return (os.path.basename(path) in _CLAUDE_COMMANDS
            or re.search(r"/claude/versions/\d+\.\d+\.\d+[\w.+-]*\Z", path) is not None)


def _installed_node_cli(script: str) -> bool:
    return (os.path.isabs(script)
            and re.search(r"/@anthropic-ai/claude-code/(?:cli|index)\.m?js\Z",
                          os.path.realpath(script)) is not None)


def _node_claude_script(arg: bytes) -> bool:
    raw = os.fsdecode(arg)
    script = _command_path(raw.replace("\\", "/"))
    # npm may keep the project's launcher in argv. Never resolve relative
    # scripts against the Wrapper's cwd or use them to authorize takeover.
    return (script.endswith("/bin/claude")
            or (script.endswith("/claude") and _installed_node_cli(raw))
            or (not os.path.isabs(raw)
                and re.search(r"(?:^|/)node_modules/\.bin/claude\Z", script) is not None)
            or re.search(r"(?:^|/)claude-code/(?:cli|index)\.m?js\Z", script) is not None)


def _claude_entrypoint(args: tuple[bytes, ...] | None) -> int | Literal["uncertain"] | None:
    if not args:
        return None
    # Filenames, editor arguments and prompts are not entry points. Only Node
    # may name the CLI in a separate script argument.
    command = _command_path(os.fsdecode(args[0]).replace("\\", "/"))
    index = 0
    if _NODE_BINARY.fullmatch(os.path.basename(command)):
        index = 1
        uncertain = False
        while index < len(args) and args[index].startswith(b"-"):
            option, equals, _ = args[index].partition(b"=")
            index += 1
            if option == b"--" and not equals:
                break
            if option in _NODE_NON_SCRIPT:
                return None
            if option in _NODE_VALUE_OPTIONS:
                if not equals:
                    index += 1
            elif equals and option in {b"--max-old-space-size", b"--max_old_space_size"}:
                continue
            elif option not in _NODE_FLAGS:
                # An unknown switch may consume a value. A plausible CLI
                # makes this profile uncertain, never a target for takeover.
                uncertain = True
                if (not equals and index < len(args) and not args[index].startswith(b"-")
                        and not _node_claude_script(args[index])):
                    index += 1
        if index >= len(args) or not _node_claude_script(args[index]):
            return None
        if uncertain:
            return "uncertain"
    elif not _native_claude(command):
        return None
    if len(args) > index + 1 and args[index + 1] in _BACKGROUND_ROLES:
        return None
    return index


def _is_claude_cli(args: tuple[bytes, ...] | None) -> bool:
    return _claude_entrypoint(args) is not None


def can_terminate_claude(identity: ProcessIdentity) -> bool:
    """A process can exec a different program without changing PID/start time."""
    args = process_command(identity)
    index = _claude_entrypoint(args)
    if not args or not isinstance(index, int):
        return False
    if sys.platform == "darwin":
        executable = darwin_process_executable(identity)
        if executable is None:
            return False
        image = str(executable)
    elif sys.platform == "linux":
        try:
            image = os.readlink(f"/proc/{identity.pid}/exe").removesuffix(" (deleted)")
        except OSError:
            return False
    else:
        return False
    image = _command_path(image)
    if index:
        # A script named "claude" is weak evidence. Only an installation
        # resolving to the actual npm package permits signalling Node.
        script = os.fsdecode(args[index])
        return (_NODE_BINARY.fullmatch(os.path.basename(image)) is not None
                and _installed_node_cli(script))
    return _native_claude(image)


def _explicit_session_ids(
    args: tuple[bytes, ...], sid_by_arg: Mapping[bytes, str],
) -> tuple[set[str], bool]:
    result: set[str] = set()
    has_explicit_target = False
    for index, arg in enumerate(args):
        if arg in _SESSION_FLAGS:
            if index + 1 < len(args):
                target = args[index + 1]
                if target and not target.startswith(b"-"):
                    has_explicit_target = True
                    sid = sid_by_arg.get(target)
                    if sid is not None:
                        result.add(sid)
            continue
        for prefix in (b"--resume=", b"--session-id="):
            if arg.startswith(prefix):
                target = arg[len(prefix):]
                if not target:
                    continue
                has_explicit_target = True
                sid = sid_by_arg.get(target)
                if sid is not None:
                    result.add(sid)
    return result, has_explicit_target


def _is_continue(args: tuple[bytes, ...]) -> bool:
    """Return whether this CLI asks Claude to continue the cwd's latest chat."""
    return any(
        arg in _CONTINUE_FLAGS or arg.startswith(b"--continue=")
        for arg in args
    )


def _is_descendant(
    pid: int,
    parent_pid: int,
    wrapper_pid: int,
    parent_by_pid: Mapping[int, int] | None = None,
    proc_root: Path | None = None,
    owned_roots: Collection[int] = (),
) -> bool:
    """Return whether pid belongs to the wrapper's complete SDK process tree."""
    seen = {pid}
    current = parent_pid
    for _ in range(64):
        if current == wrapper_pid or current in owned_roots:
            return True
        if current <= 1 or current in seen:
            return False
        seen.add(current)
        if parent_by_pid is not None:
            next_parent = parent_by_pid.get(current)
        elif proc_root is not None:
            stat = _process_stat(proc_root / str(current))
            next_parent = stat[0] if stat is not None else None
        else:
            next_parent = None
        if next_parent is None:
            return False
        current = next_parent
    return False


def _darwin_claude_session_holders(
    paths: Mapping[str, str],
    cwds: Mapping[str, str],
    *,
    wrapper_pid: int,
    continue_bindings: dict[ProcessIdentity, str],
    continue_candidates: dict[ProcessIdentity, str],
    continue_resolver: Callable[..., str | None] | None,
    config_dirs: Mapping[str, str] | None,
    native_session_ids: Mapping[str, str] | None,
    default_config_dir: str | None,
    owner_identities: Collection[ProcessIdentity] = (),
) -> HolderScan:
    holders = {sid: set() for sid in paths}
    snapshot, complete = darwin_process_snapshot()
    if not complete:
        return HolderScan(holders, False, failure_stage="process_snapshot")
    roots = set(config_dirs.values()) if config_dirs is not None else set()
    if default_config_dir:
        roots.add(default_config_dir)
    hinted_pids, registry_complete = registered_pids(roots)
    complete = complete and registry_complete
    # A directly launched native binary can have a version-number kernel name
    # (e.g. 2.1.311), so the generic name filter intentionally skips its argv.
    # Registry PIDs supply bounded hints; exact argv/account/identity checks
    # below still decide whether it is a genuine external Claude owner.
    expanded = []
    for identity, parent, tty, args in snapshot:
        if not args and identity.pid in hinted_pids:
            args = process_command(identity)
            if args is None:
                complete = False
                continue
        expanded.append((identity, parent, tty, args))
    snapshot = expanded
    parent_by_pid = {info[0].pid: info[1] for info in snapshot}
    owned_roots = {info[0].pid for info in snapshot if info[0] in owner_identities}
    candidates = [
        info for info in snapshot
        if _is_claude_cli(info[3])
        and not _is_descendant(
            info[0].pid, info[1], wrapper_pid, parent_by_pid=parent_by_pid,
            owned_roots=owned_roots)
    ]
    if len(candidates) > _MAX_DARWIN_CLAUDE_CANDIDATES:
        return HolderScan(holders, False)

    # Unknown profile or incomplete PID inventory affects every account. Once
    # a CLI's config root is known, restrict uncertainty to that namespace.
    incomplete: set[str] = set()
    cwd_sids: dict[str, set[str]] = {}
    for sid in paths:
        cwd = cwds.get(sid)
        if cwd:
            cwd_sids.setdefault(os.path.realpath(cwd), set()).add(sid)
    missing_cwds = set(paths).difference(
        sid for sids in cwd_sids.values() for sid in sids)
    seen_continue: set[ProcessIdentity] = set()

    for identity, _parent_pid, _tty_nr, snapshot_args in candidates:
        account_complete, args, account_sids, config_root = (
            _profile_scoped_process(
                identity,
                snapshot_args,
                paths,
                config_dirs=config_dirs,
                default_config_dir=default_config_dir,
            )
        )
        if not account_complete:
            complete = False
            continue
        if not account_sids:
            continue
        entry = _claude_entrypoint(args)
        if not isinstance(entry, int):
            incomplete.update(account_sids)
            continue
        # Node's -r preloads a module. Only Claude's own -r selects a session.
        args = args[entry:]
        sid_by_arg = _scoped_sid_by_arg(
            account_sids, native_session_ids)
        registered, native_sid = registered_session(identity, config_root)
        if not registered:
            incomplete.update(account_sids)
            continue
        if native_sid is not None:
            # The CLI can /resume a different session without changing argv.
            # A valid unwatched id also suppresses the startup/cwd fallback.
            sid = sid_by_arg.get(native_sid.encode())
            if sid is not None:
                holders[sid].add(identity)
            continue
        matched, has_explicit_session = _explicit_session_ids(
            args, sid_by_arg)
        continue_command = (
            not matched and not has_explicit_session and _is_continue(args))
        if continue_command:
            seen_continue.add(identity)
            bound_sid = continue_bindings.get(identity)
            if bound_sid is None:
                bound_sid = continue_candidates.get(identity)
            if bound_sid is None:
                process_cwd = darwin_process_cwd(identity)
                if process_cwd is None or continue_resolver is None:
                    incomplete.update(account_sids)
                    continue
                try:
                    bound_sid = _resolve_continue_target(
                        continue_resolver,
                        process_cwd,
                        config_root,
                        profile_scoped=config_dirs is not None,
                    )
                except Exception:
                    incomplete.update(account_sids)
                    continue
                if bound_sid is None:
                    incomplete.update(account_sids)
                    continue
                continue_candidates[identity] = bound_sid
            if bound_sid in account_sids:
                continue_bindings[identity] = bound_sid
                matched.add(bound_sid)
        elif not matched and not has_explicit_session:
            process_cwd = darwin_process_cwd(identity)
            if process_cwd is None:
                incomplete.update(account_sids)
                continue
            cwd_matches = set(cwd_sids.get(process_cwd, ())).intersection(
                account_sids)
            if len(cwd_matches) == 1:
                matched.update(cwd_matches)

        if not matched:
            if (missing_cwds.intersection(account_sids)
                    and not has_explicit_session):
                incomplete.update(missing_cwds.intersection(account_sids))
            continue
        if process_identity(identity.pid) != identity:
            continue_bindings.pop(identity, None)
            continue_candidates.pop(identity, None)
            incomplete.update(account_sids)
            continue
        for sid in matched:
            holders[sid].add(identity)

    if complete and not incomplete:
        for identity in set(continue_bindings).difference(seen_continue):
            continue_bindings.pop(identity, None)
        for identity in set(continue_candidates).difference(seen_continue):
            continue_candidates.pop(identity, None)
    return HolderScan(
        holders, complete and not incomplete,
        incomplete_sids=incomplete if complete else set(paths),
        failure_stage="process_profile" if not complete else (
            "session_binding" if incomplete else None),
    )


def claude_session_holders(
    paths: Mapping[str, str],
    cwds: Mapping[str, str],
    *,
    wrapper_pid: int,
    proc_root: str = "/proc",
    continue_bindings: dict[ProcessIdentity, str] | None = None,
    continue_candidates: dict[ProcessIdentity, str] | None = None,
    continue_resolver: Callable[..., str | None] | None = None,
    config_dirs: Mapping[str, str] | None = None,
    native_session_ids: Mapping[str, str] | None = None,
    default_config_dir: str | None = None,
    owner_identities: Collection[ProcessIdentity] = (),
) -> HolderScan:
    """Return stable external Claude process identities for watched sessions.

    Descendants of ``wrapper_pid`` are SDK processes owned by this wrapper and
    are excluded.  A foreign process with an explicit session flag
    owns only that session.  A foreign Claude process without a session id is
    associated by cwd only when exactly one watched session uses that cwd.
    Ambiguous same-cwd processes must not make every sibling session read-only.
    """
    holders = {sid: set() for sid in paths}
    if config_dirs is not None and set(config_dirs) != set(paths):
        return HolderScan(holders, False)
    if (
        native_session_ids is not None
        and set(native_session_ids) != set(paths)
    ):
        return HolderScan(holders, False)
    root = Path(proc_root)
    bindings = continue_bindings if continue_bindings is not None else {}
    candidates = (
        continue_candidates if continue_candidates is not None else {})
    if sys.platform == "darwin" and proc_root == "/proc":
        return _darwin_claude_session_holders(
            paths,
            cwds,
            wrapper_pid=wrapper_pid,
            continue_bindings=bindings,
            continue_candidates=candidates,
            continue_resolver=continue_resolver,
            config_dirs=config_dirs,
            native_session_ids=native_session_ids,
            default_config_dir=default_config_dir,
            owner_identities=owner_identities,
        )
    owned_roots = {
        identity.pid for identity in owner_identities
        if process_identity(identity.pid, proc_root=proc_root) == identity
    }
    cwd_sids: dict[str, set[str]] = {}
    for sid in paths:
        cwd = cwds.get(sid)
        if not cwd:
            continue
        cwd_sids.setdefault(os.path.realpath(cwd), set()).add(sid)
    missing_cwds = set(paths).difference(
        sid for sids in cwd_sids.values() for sid in sids)
    seen_continue: set[ProcessIdentity] = set()

    # Unknown identity/account affects the entire inventory. Once an absolute
    # config root is known, a missing session binding affects only that root.
    incomplete: set[str] = set()
    complete = True
    try:
        processes = (entry for entry in root.iterdir() if entry.name.isdigit())
        for index, proc_dir in enumerate(processes):
            if index >= MAX_PROC_SCAN:
                complete = False
                break
            process_stat = _process_stat(proc_dir)
            if process_stat is None:
                continue
            parent_pid, start_ticks, _tty_nr = process_stat
            args = _process_cmdline(proc_dir)
            if args is None:
                # A disappearing process is harmless. A stable process whose
                # command line is unreadable makes the ownership scan incomplete.
                if _process_start_ticks(proc_dir) == start_ticks:
                    complete = False
                continue
            if not _is_claude_cli(args):
                continue
            if _is_descendant(
                    int(proc_dir.name), parent_pid, wrapper_pid,
                    proc_root=root, owned_roots=owned_roots):
                continue
            identity = ProcessIdentity(int(proc_dir.name), start_ticks)
            account_complete, args, account_sids, config_root = (
                _profile_scoped_process(
                    identity,
                    args,
                    paths,
                    config_dirs=config_dirs,
                    default_config_dir=default_config_dir,
                    proc_root=proc_root,
                )
            )
            if not account_complete:
                complete = False
                continue
            if not account_sids:
                continue
            entry = _claude_entrypoint(args)
            if not isinstance(entry, int):
                incomplete.update(account_sids)
                continue
            args = args[entry:]
            sid_by_arg = _scoped_sid_by_arg(
                account_sids, native_session_ids)
            registered, native_sid = registered_session(
                identity, config_root, proc_root=proc_root)
            if not registered:
                incomplete.update(account_sids)
                continue
            if native_sid is not None:
                sid = sid_by_arg.get(native_sid.encode())
                if sid is not None:
                    holders[sid].add(identity)
                continue
            matched, has_explicit_session = _explicit_session_ids(
                args, sid_by_arg)
            continue_command = (
                not matched
                and not has_explicit_session
                and _is_continue(args)
            )
            if continue_command:
                seen_continue.add(identity)
                if identity in bindings:
                    bound_sid = bindings[identity]
                else:
                    if identity in candidates:
                        bound_sid = candidates[identity]
                    else:
                        process_cwd = _process_cwd(identity, proc_root)
                        if process_cwd is None or continue_resolver is None:
                            # The watched subset cannot prove Claude's cwd-global
                            # "latest" target. Treat missing catalog authority as
                            # incomplete, never as the sole watched sid.
                            incomplete.update(account_sids)
                            continue
                        try:
                            bound_sid = _resolve_continue_target(
                                continue_resolver,
                                process_cwd,
                                config_root,
                                profile_scoped=config_dirs is not None,
                            )
                        except Exception:
                            incomplete.update(account_sids)
                            continue
                        if bound_sid is None:
                            # A live `-c` process should have selected a native
                            # session. An empty/racing catalog is not proof that
                            # it owns none of the watched sessions; retry on the
                            # next scan while remaining fail-closed now.
                            incomplete.update(account_sids)
                            continue
                        # Cache the native startup selection even before Remote
                        # watches it, but do not call that an ownership binding.
                        # When the exact sid enters `paths`, promote it below.
                        candidates[identity] = bound_sid
                if bound_sid in account_sids:
                    bindings[identity] = bound_sid
                    matched.add(bound_sid)
            if (not matched and not has_explicit_session
                    and not continue_command):
                process_cwd = _process_cwd(identity, proc_root)
                if process_cwd is None:
                    incomplete.update(account_sids)
                    continue
                cwd_matches = set(cwd_sids.get(
                    process_cwd, ())).intersection(account_sids)
                if len(cwd_matches) == 1:
                    matched.update(cwd_matches)
            if not matched:
                if not has_explicit_session and not continue_command:
                    incomplete.update(missing_cwds.intersection(account_sids))
                continue
            if _process_start_ticks(proc_dir) != start_ticks:
                bindings.pop(identity, None)
                candidates.pop(identity, None)
                continue
            for sid in matched:
                holders[sid].add(identity)
    except OSError:
        return HolderScan(holders, False)
    if complete and not incomplete:
        for identity in set(bindings).difference(seen_continue):
            bindings.pop(identity, None)
        for identity in set(candidates).difference(seen_continue):
            candidates.pop(identity, None)
    return HolderScan(
        holders, complete and not incomplete,
        incomplete_sids=incomplete if complete else set(paths),
        failure_stage="process_profile" if not complete else (
            "session_binding" if incomplete else None),
    )
