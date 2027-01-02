"""Per-device cache targets and opt-in Claude idle thresholds."""
from __future__ import annotations

import os
from dataclasses import dataclass, replace
from pathlib import Path

from cc_remote.log import logger
from cc_remote.protocol import ResourceMode
from cc_remote.update import UpdateError
from cc_remote.update_jobs import read_json, write_json

log = logger("cc_remote.resources")
RESOURCE_PROFILE_COMMANDS = frozenset({"get_resource_profile", "set_resource_profile"})
_MIB = 1024 * 1024


@dataclass(frozen=True)
class ResourceBudget:
    mode: ResourceMode
    replay_target: int | None
    codex_detail_bytes: int
    prefetch: bool
    observe_idle_seconds: int | None = None
    dsh_page_bytes: int = 32 * _MIB  # Per pool: main turns and agent pages.
    gemini_history_bytes: int = 48 * _MIB
    claude_idle_reclaim: bool = False
    search_cache_bytes: int = 12 * _MIB
    search_idle_seconds: int = 90

    def replay_bytes(self, ceiling: int) -> int:
        return min(self.replay_target or ceiling, ceiling)


# An explicit operator setting remains the hard frame ceiling in all modes.
RESOURCE_PROFILES = {p.mode: p for p in (
    ResourceBudget("performance", None, 64 * _MIB, True),
    ResourceBudget("balanced", 12 * _MIB, 32 * _MIB, True, 60 * 60,
                   dsh_page_bytes=16 * _MIB, gemini_history_bytes=32 * _MIB,
                   search_cache_bytes=6 * _MIB, search_idle_seconds=45),
    ResourceBudget("low_memory", 8 * _MIB, 16 * _MIB, False, 15 * 60,
                   dsh_page_bytes=8 * _MIB, gemini_history_bytes=24 * _MIB,
                   search_cache_bytes=0, search_idle_seconds=0),
)}


def read_budget(path: Path) -> ResourceBudget:
    try:
        record = read_json(path, os.geteuid(), limit=1024)
        if record.get("schema") != 1:
            raise ValueError("unknown resource profile format")
        budget = RESOURCE_PROFILES[record["mode"]]
        if record.get("claude_idle_reclaim") is True:
            return replace(budget, claude_idle_reclaim=True)
        return budget
    except FileNotFoundError:
        pass
    except (KeyError, TypeError, OSError, ValueError, UpdateError) as exc:
        log.warning("invalid resource profile, using defaults", error_type=type(exc).__name__)
    return RESOURCE_PROFILES["performance"]


def save_budget(path: Path, budget: ResourceBudget) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    write_json(path, {"schema": 1, "mode": budget.mode, "claude_idle_reclaim": budget.claude_idle_reclaim}, mode=0o600)
