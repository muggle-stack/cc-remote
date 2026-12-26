"""Local aggregate telemetry. No identifiers, paths, prompts or process arguments."""
from __future__ import annotations

from collections import Counter
import os
from pathlib import Path
import shutil
import subprocess
import sys


def _number(path: Path) -> int | None:
    try:
        return int(path.read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        return None


def _linux_memory(proc: Path, cgroups: Path) -> dict:
    values = {"available_bytes": None, "cgroup_bytes": None, "cgroup_limit_bytes": None}
    try:
        for line in (proc / "meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                values["available_bytes"] = int(line.split()[1]) * 1024
                break
        for line in (proc / "self/cgroup").read_text().splitlines():
            if not line.startswith("0::/"):
                continue
            relative = Path(line[4:].lstrip("/"))
            if ".." in relative.parts:
                break
            group = cgroups / relative
            values["cgroup_bytes"] = _number(group / "memory.current")
            values["cgroup_limit_bytes"] = _number(group / "memory.max")
            break
    except (OSError, ValueError, IndexError):
        pass
    return values


def _tree_memory(rows: str, root: int, *, sampler: int | None = None) -> dict:
    children = {}
    rss = {}
    for line in rows.splitlines():
        try:
            pid, parent, kib = map(int, line.split())
        except ValueError:
            continue
        if pid == sampler:
            continue
        children.setdefault(parent, []).append(pid)
        rss[pid] = kib * 1024
    if root not in rss:
        return {}
    pending = [root]
    seen = set()
    while pending:
        pid = pending.pop()
        if pid not in seen:
            seen.add(pid)
            pending.extend(children.get(pid, ()))
    # RSS may count shared pages more than once. Unrelated shared services
    # are not descendants and are never charged per client connection.
    return {"rss_bytes": rss[root], "tree_rss_bytes": sum(rss[p] for p in seen),
            "descendants": len(seen) - 1}


def _ps_path() -> str | None:
    # Prefer the system copy. Nix and minimal installations may only expose
    # ps on PATH. Never execute a relative path from a session's working tree.
    for path in ("/bin/ps", "/usr/bin/ps"):
        if os.access(path, os.X_OK):
            return path
    found = shutil.which("ps")
    return found if found and os.path.isabs(found) else None


def host_snapshot(state_dir, index_path=None) -> dict:
    """Called on a worker thread. Missing counters must not look like free memory."""
    values = {"rss_bytes": None, "tree_rss_bytes": None, "descendants": None,
              "disk_free_bytes": None, "pressure_level": None,
              "history_index_bytes": None, "history_index_wal_bytes": None}
    if index_path is not None:
        for name, suffix in (("history_index_bytes", ""), ("history_index_wal_bytes", "-wal")):
            try:
                values[name] = os.stat(str(index_path) + suffix, follow_symlinks=False).st_size
            except OSError:
                pass
    try:
        values["disk_free_bytes"] = shutil.disk_usage(state_dir).free
    except OSError:
        pass
    if sys.platform.startswith("linux"):
        values.update(_linux_memory(Path("/proc"), Path("/sys/fs/cgroup")))
    elif sys.platform == "darwin":
        try:
            values["pressure_level"] = int(subprocess.check_output(
                ["/usr/sbin/sysctl", "-n", "kern.memorystatus_vm_pressure_level"],
                timeout=2, stderr=subprocess.DEVNULL))
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
    if os.name == "posix" and (ps := _ps_path()):
        try:
            with subprocess.Popen(
                [ps, "-axo", "pid=,ppid=,rss="], text=True,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            ) as process:
                try:
                    rows, _ = process.communicate(timeout=2)
                except subprocess.TimeoutExpired:
                    process.kill()
                    raise
                if process.returncode == 0:
                    values.update(_tree_memory(rows, os.getpid(), sampler=process.pid))
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
    return values


def _owner(ctx) -> str:
    if ctx.engine == "claude":
        if getattr(ctx.sdk, "is_claude_broker", False):
            return "claude_broker"
        if getattr(ctx.sdk, "service_metadata", None) is not None:
            return "claude_service"
        return "claude_sdk"
    if ctx.engine == "codex":
        return "codex_proxy" if getattr(ctx.sdk, "using_daemon_proxy", False) else "codex_stdio"
    return {"antigravity": "gemini_acp", "dsh": "dsh_client"}.get(ctx.engine, "unknown")


def session_snapshot(sessions, focused_sid, can_evict) -> dict:
    owners, reasons = Counter(), Counter()
    ring_bytes = 0
    for key, ctx in sessions.items():
        owners[_owner(ctx)] += 1
        ring_bytes += ctx.buffer.retained_bytes
        # Describe existing capacity checks only. In particular, an unfocused
        # session might still be visible on a different connected client.
        if key == focused_sid:
            reason = "focused"
        elif ctx.pending_asks:
            reason = "question"
        elif ctx.queued_queries:
            reason = "queued"
        elif ctx.state != "idle":
            reason = "active"
        elif can_evict(key, ctx):
            reason = "capacity_candidate"
        elif ctx.btw:
            reason = "side_chat"
        else:
            reason = "background_or_control"
        reasons[reason] += 1
    return {"resident": len(sessions), "owners": dict(owners), "capacity": dict(reasons),
            "ring_wire_bytes": ring_bytes}
