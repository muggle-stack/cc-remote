"""Sanitized, expiring Claude account rate-limit projection.

The SDK has no supported pull API for account usage.  Claude Code emits
``RateLimitEvent`` records when its native quota state changes, so the wrapper
keeps only those public fields long enough to survive a browser reconnect or a
wrapper restart.  Model credentials, account identity and the SDK's raw payload
are never persisted. Claude Code's account-bound usage snapshot and the
optional usage helper both use percentages, unlike the SDK's fractions.
"""
from __future__ import annotations

import json
import math
import os
import stat
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from cc_remote.protocol import RateLimitUpdate, StatusRateLimitWindow
from cc_remote.wrapper.child_env import claude_profile_child_env


_VERSION = 1
_MAX_FILE_BYTES = 32 * 1024
_MAX_NATIVE_ACCOUNT_FILE_BYTES = 4 * 1024 * 1024
_FABLE_WINDOW = "seven_day_fable"
_NATIVE_FABLE_WINDOW = "seven_day_overage_included"
_RATE_LIMITS: dict[str, tuple[str, str, str, int | None]] = {
    "five_hour": ("claude", "Claude", "primary", 300),
    "seven_day": ("claude", "Claude", "secondary", 10_080),
    "monthly": ("claude", "Claude", "monthly", None),
    "seven_day_opus": (
        "claude-seven-day-opus", "Opus", "primary", 10_080,
    ),
    "seven_day_sonnet": (
        "claude-seven-day-sonnet", "Sonnet", "primary", 10_080,
    ),
    _FABLE_WINDOW: (
        "claude-seven-day-fable", "Fable", "primary", 10_080,
    ),
}
_PLAN_NAMES = {
    name.casefold(): name
    for name in ("Free", "Pro", "Max", "Ultra", "Team", "Enterprise")
}
_MAX_TIERS = {
    "default_claude_max_5x": "Max 5x",
    "default_claude_max_20x": "Max 20x",
}


class ClaudeRateLimitStoreError(RuntimeError):
    pass


def _plan_name(value: object) -> str | None:
    if isinstance(value, str):
        return _PLAN_NAMES.get(value.strip().casefold())
    return None


@dataclass(frozen=True)
class NativeClaudeUsage:
    """Public fields for one status response, never part of the event store."""

    plan_type: str | None = None
    windows: dict[str, dict[str, Any]] = field(default_factory=dict)


def read_cached_claude_usage(
    config_dir: str | None, *, isolate_account_env: bool,
) -> NativeClaudeUsage:
    """Read plan and usage from a single snapshot of the selected profile."""
    try:
        overlay = claude_profile_child_env(
            config_dir, isolate_account_env=isolate_account_env)
        selected_root = overlay.get("CLAUDE_CONFIG_DIR")
        if not isolate_account_env and selected_root is None:
            selected_root = os.environ.get("CLAUDE_CONFIG_DIR")
        root = Path(selected_root or Path.home())
        if not root.is_absolute():
            return NativeClaudeUsage()
        # Only a regular file in this account's layout is useful. In
        # particular, don't follow a metadata symlink to another profile.
        fd = os.open(root / ".claude.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_NATIVE_ACCOUNT_FILE_BYTES:
                return NativeClaudeUsage()
            raw = stream.read(_MAX_NATIVE_ACCOUNT_FILE_BYTES + 1)
        if len(raw) > _MAX_NATIVE_ACCOUNT_FILE_BYTES:
            return NativeClaudeUsage()
        payload = json.loads(raw)
    except (OSError, ValueError, RuntimeError):
        return NativeClaudeUsage()
    account = payload.get("oauthAccount") if isinstance(payload, dict) else None
    if not isinstance(account, dict):
        return NativeClaudeUsage()
    # subscriptionType is a coarse billing category and can say "pro" for Ultra.
    plan = _plan_name(account.get("planDisplayName"))
    tier = account.get("organizationRateLimitTier")
    if (not account.get("planDisplayName") and isinstance(tier, str)
            and account.get("organizationType") in (None, "claude_max")):
        plan = _MAX_TIERS.get(tier)

    # A login change can leave the previous account's /usage record in place.
    cached = payload.get("cachedUsageUtilization")
    account_id = account.get("accountUuid")
    if (not isinstance(cached, dict) or not isinstance(account_id, str)
            or not account_id.strip() or cached.get("accountUuid") != account_id):
        return NativeClaudeUsage(plan)
    fetched_ms = cached.get("fetchedAtMs")
    usage = cached.get("utilization")
    now_ms = time.time_ns() // 1_000_000
    if (type(fetched_ms) is not int or not 0 < fetched_ms <= now_ms
            or not isinstance(usage, dict)):
        return NativeClaudeUsage(plan)
    windows = {}
    for name, window in _usage_windows(usage).items():
        duration_mins = _RATE_LIMITS[name][3]
        if duration_mins is not None and now_ms - fetched_ms >= duration_mins * 60_000:
            continue
        try:
            entry = _parse_usage_window(name, window, fetched_ms // 1000)
        except ValueError:
            continue
        # A passive read can supplement an observation but never clear one
        # or extend the lifetime of a snapshot by re-reading it.
        if entry and entry["resets_at"] is not None and entry["resets_at"] > now_ms // 1000:
            windows[name] = entry
    return NativeClaudeUsage(plan, windows)


def read_cached_claude_plan(
    config_dir: str | None, *, isolate_account_env: bool,
) -> str | None:
    return read_cached_claude_usage(
        config_dir, isolate_account_env=isolate_account_env).plan_type


def _usage_windows(payload: dict) -> dict[str, Any]:
    windows = {key: payload[key] for key in _RATE_LIMITS if key in payload}
    scoped_limits = payload.get("limits")
    if _FABLE_WINDOW not in windows and isinstance(scoped_limits, list):
        for limit in scoped_limits:
            if not isinstance(limit, dict) or limit.get("kind") != "weekly_scoped":
                continue
            scope = limit.get("scope")
            model = scope.get("model") if isinstance(scope, dict) else None
            if isinstance(model, dict) and model.get("display_name") == "Fable":
                windows[_FABLE_WINDOW] = {
                    "utilization": limit.get("percent"),
                    "resets_at": limit.get("resets_at"),
                }
                break
    return windows


def _parse_usage_window(name: str, window: Any, observed_at: int) -> dict | None:
    if window is None:
        return None
    if not isinstance(window, dict):
        raise ValueError("invalid usage window")
    used = window.get("utilization")
    raw_reset = window.get("resets_at")
    if name == _FABLE_WINDOW and (used is None or raw_reset is None):
        return None
    if (isinstance(used, bool) or not isinstance(used, (int, float))
            or not 0 <= used <= 100):
        raise ValueError("invalid usage percentage")
    reset = None
    if raw_reset is not None:
        if not isinstance(raw_reset, str) or len(raw_reset) > 64:
            raise ValueError("invalid usage reset")
        try:
            stamp = datetime.fromisoformat(raw_reset.replace("Z", "+00:00"))
            if stamp.tzinfo is None:
                raise ValueError()
            reset = int(stamp.timestamp())
        except (ValueError, OverflowError, OSError):
            raise ValueError("invalid usage reset") from None
        if reset <= observed_at:
            return None
    return {
        "resets_at": reset, "used_percent": round(used),
        "status": "rejected" if used >= 100 else "allowed",
        "observed_at": observed_at,
    }


def _used_percent(value: Any) -> int | None:
    # claude-agent-sdk documents utilization as a consumed fraction in [0, 1].
    # Reject malformed future values instead of guessing whether they changed
    # units and accidentally presenting 0%/100% as authoritative.
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(float(value))
        or not 0 <= float(value) <= 1
    ):
        return None
    return round(float(value) * 100)


def _reset_timestamp(value: Any, now: int) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    # A reset at/before observation is already stale.  Keep the upper bound
    # comfortably beyond real billing windows while remaining JS-safe.
    if value <= now or value > 9_007_199_254_740_991:
        return None
    return value


def _resetless_entry_is_fresh(
    rate_type: str,
    entry: dict[str, Any],
    now: int,
) -> bool:
    """Bound a provider event whose reset time is legitimately unknown.

    The SDK permits ``resets_at=None``. Retaining such an observation forever
    would make a stale rejection survive an account/window change, so use the
    named window's own maximum duration as its conservative cache lifetime.
    """
    observed_at = entry.get("observed_at")
    if (
        isinstance(observed_at, bool)
        or not isinstance(observed_at, int)
        or observed_at < 0
        or observed_at > now + 300
    ):
        return False
    # A month has no fixed duration. Without an upstream reset, retain its
    # observation for only 15 minutes; this is freshness, not a billing cycle.
    duration_mins = _RATE_LIMITS[rate_type][3] or 15
    return observed_at + duration_mins * 60 > now


class ClaudeRateLimitStore:
    """Small machine/account cache of unexpired SDK quota windows."""

    def __init__(self, state_dir: str | os.PathLike[str]):
        self.path = Path(state_dir) / "claude-rate-limits.json"
        # A clear is also an observation. An older CLI snapshot must not
        # resurrect a window cleared by a live event or a helper response.
        self._last_observed: dict[str, int] = {}
        self._limits = self._load()
        self._plan_type: str | None = None
        self.revisions: dict[str, int] = {}

    def _load(self) -> dict[str, dict[str, Any]]:
        try:
            raw_bytes = self.path.read_bytes()
        except FileNotFoundError:
            return {}
        except OSError as exc:
            raise ClaudeRateLimitStoreError(
                "Claude rate-limit cache could not be read") from exc
        if len(raw_bytes) > _MAX_FILE_BYTES:
            raise ClaudeRateLimitStoreError(
                "Claude rate-limit cache exceeds size limit")
        try:
            raw = json.loads(raw_bytes)
        except (UnicodeDecodeError, ValueError) as exc:
            raise ClaudeRateLimitStoreError(
                "Claude rate-limit cache is invalid") from exc
        if not isinstance(raw, dict):
            raise ClaudeRateLimitStoreError(
                "Claude rate-limit cache has invalid shape")
        limits = raw.get("limits")
        if raw.get("version") != _VERSION or not isinstance(limits, dict):
            raise ClaudeRateLimitStoreError(
                "Claude rate-limit cache has invalid shape")
        loaded: dict[str, dict[str, Any]] = {}
        now = int(time.time())
        cleared = raw.get("cleared_at")
        if isinstance(cleared, dict):
            for name, stamp in cleared.items():
                if name in _RATE_LIMITS and type(stamp) is int and 0 < stamp <= now + 300:
                    self._last_observed[name] = stamp
        for rate_type, entry in limits.items():
            if rate_type not in _RATE_LIMITS or not isinstance(entry, dict):
                continue
            stamp = entry.get("observed_at")
            if type(stamp) is int and 0 < stamp <= now + 300:
                self._last_observed[rate_type] = stamp
            status = entry.get("status")
            if status not in {"allowed", "allowed_warning", "rejected"}:
                status = "allowed"
            raw_reset = entry.get("resets_at")
            if raw_reset is None:
                resets_at = None
                if not _resetless_entry_is_fresh(rate_type, entry, now):
                    continue
            else:
                resets_at = _reset_timestamp(raw_reset, now)
                if resets_at is None:
                    continue
            used = entry.get("used_percent")
            if (
                isinstance(used, bool)
                or not isinstance(used, int)
                or not 0 <= used <= 100
            ):
                used = None
            if status == "rejected":
                # Rejection is effective exhaustion even when the SDK omits
                # utilization. Showing an old non-zero remainder is worse than
                # the provider's authoritative availability state.
                used = 100
            loaded[rate_type] = {
                "resets_at": resets_at,
                "used_percent": used,
                "status": status,
                "observed_at": entry.get("observed_at"),
            }
        return loaded

    def _persist(self) -> None:
        parent = self.path.parent
        parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(parent, 0o700)
        # Older v1 readers ignore this optional map. Never persist /usage
        # windows or the account identity used to verify them.
        cleared = {name: stamp for name, stamp in self._last_observed.items()
                   if name not in self._limits}
        data = {"version": _VERSION, "limits": self._limits}
        if cleared:
            data["cleared_at"] = cleared
        payload = json.dumps(
            data,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
        if len(payload) > _MAX_FILE_BYTES:
            raise ClaudeRateLimitStoreError(
                "Claude rate-limit cache exceeds size limit")
        temporary = self.path.with_name(
            f".{self.path.name}.{os.getpid()}.{uuid4().hex}.tmp")
        try:
            fd = os.open(
                temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(payload)
                    stream.flush()
                    os.fsync(stream.fileno())
            except Exception:
                try:
                    os.close(fd)
                except OSError:
                    pass
                raise
            os.replace(temporary, self.path)
            os.chmod(self.path, 0o600)
            directory_fd = os.open(parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except Exception as exc:
            try:
                temporary.unlink()
            except OSError:
                pass
            raise ClaudeRateLimitStoreError(
                "Claude rate-limit cache could not be persisted") from exc

    @staticmethod
    def updates(limits: dict[str, dict[str, Any]], *,
                plan_type: str | None = None) -> tuple[RateLimitUpdate, ...]:
        grouped: dict[str, dict[str, Any]] = {}
        for rate_type in _RATE_LIMITS:
            entry = limits.get(rate_type)
            if entry is None:
                continue
            if rate_type == _FABLE_WINDOW and (
                entry.get("used_percent") is None or entry.get("resets_at") is None
            ):
                continue
            limit_id, name, slot, duration = _RATE_LIMITS[rate_type]
            update = grouped.setdefault(limit_id, {
                "limit_id": limit_id, "name": name, "reached_type": "",
            })
            update[slot] = StatusRateLimitWindow(
                used_percent=entry.get("used_percent"),
                resets_at=entry.get("resets_at"),
                window_duration_mins=duration,
            )
            # Account windows share a bucket. An allowed companion window
            # must not clear the rejection reported in this same observation.
            if entry.get("status") == "rejected" and not update["reached_type"]:
                update["reached_type"] = rate_type
        if plan_type:
            grouped.setdefault("claude", {
                "limit_id": "claude", "name": "Claude",
            })["plan_type"] = plan_type
        return tuple(RateLimitUpdate(**update) for update in grouped.values())

    def observe(self, info: Any, *, now: int | None = None) -> tuple[RateLimitUpdate, ...]:
        observed_at = int(time.time()) if now is None else int(now)
        rate_type = getattr(info, "rate_limit_type", None)
        # Claude Code's Fable event and the usage helper share one cached window.
        if rate_type == _NATIVE_FABLE_WINDOW:
            rate_type = _FABLE_WINDOW
        windows: dict[str, tuple[Any, Any, Any]] = {}
        if isinstance(rate_type, str) and rate_type in _RATE_LIMITS:
            windows[rate_type] = (
                getattr(info, "resets_at", None),
                getattr(info, "utilization", None),
                getattr(info, "status", None),
            )
        # The pinned SDK preserves newer CLI fields in raw. Read only known
        # public windows; never persist the rest of that payload. Top-level
        # status belongs to rateLimitType, not every unified window.
        raw = getattr(info, "raw", None)
        unified = raw.get("unifiedWindows") if isinstance(raw, dict) else None
        if isinstance(unified, dict):
            for name in _RATE_LIMITS:
                window = unified.get(name)
                if name == _FABLE_WINDOW and not isinstance(window, dict):
                    window = unified.get(_NATIVE_FABLE_WINDOW)
                if not isinstance(window, dict) or not (
                    "utilization" in window or "resetsAt" in window
                ):
                    continue
                reset, used, status = windows.get(name, (None, None, "allowed"))
                windows[name] = (
                    window.get("resetsAt", reset),
                    window.get("utilization", used),
                    status,
                )
        changed = False
        observed: dict[str, dict[str, Any]] = {}
        for name, (raw_reset, used, status) in windows.items():
            self.revisions[name] = self.revisions.get(name, 0) + 1
            self._last_observed[name] = observed_at
            resets_at = _reset_timestamp(raw_reset, observed_at)
            if raw_reset is not None and resets_at is None:
                self._limits.pop(name, None)
                changed = True
                continue
            if status not in {"allowed", "allowed_warning", "rejected"}:
                status = "allowed"
            entry = {
                "resets_at": resets_at,
                "used_percent": 100 if status == "rejected" else _used_percent(used),
                "status": status,
                "observed_at": observed_at,
            }
            changed = self._limits.get(name) != entry or changed
            self._limits[name] = observed[name] = entry
        if changed:
            self._persist()
        return self.updates(observed)

    def observe_usage(self, payload: dict, revisions: dict[str, int], *,
                      now: int | None = None) -> None:
        """Apply a GET snapshot without overwriting a newer native event.

        OAuth usage percentages are 0..100 (SDK utilization is 0..1). Null
        windows remove their old observation; absent windows are not invented.
        Validate everything before changing or persisting any cache entry.
        """
        observed_at = int(time.time()) if now is None else int(now)
        plan_type = _plan_name(payload.get("plan_display_name"))
        parsed = {
            name: _parse_usage_window(name, window, observed_at)
            for name, window in _usage_windows(payload).items()
        }
        if not parsed and plan_type is None:
            raise ValueError("usage windows missing")
        for name, entry in parsed.items():
            if self.revisions.get(name, 0) != revisions.get(name, 0):
                continue
            self._last_observed[name] = observed_at
            if entry is None:
                self._limits.pop(name, None)
            else:
                self._limits[name] = entry
        if parsed:
            self._persist()
        self._plan_type = plan_type

    def snapshot(self, *, now: int | None = None,
                 include_plan: bool = False,
                 native: NativeClaudeUsage | None = None) -> tuple[RateLimitUpdate, ...]:
        observed_at = int(time.time()) if now is None else int(now)
        expired = [
            rate_type
            for rate_type, entry in self._limits.items()
            if (
                (
                    isinstance(entry.get("resets_at"), int)
                    and entry["resets_at"] <= observed_at
                )
                or (
                    entry.get("resets_at") is None
                    and not _resetless_entry_is_fresh(
                        rate_type, entry, observed_at)
                )
                or (
                    entry.get("resets_at") is not None
                    and not isinstance(entry.get("resets_at"), int)
                )
            )
        ]
        if expired:
            for rate_type in expired:
                self._limits.pop(rate_type, None)
            self._persist()
        plan = self._plan_type if include_plan else None
        limits = self._limits
        if native is not None:
            plan = plan or native.plan_type
            # Merge per window, not per file. The SDK often reports only
            # 5h/weekly while /usage also includes the Fable window.
            limits = self._limits.copy()
            for name, entry in native.windows.items():
                if (entry["observed_at"] > self._last_observed.get(name, 0)
                        and entry["resets_at"] > observed_at):
                    limits[name] = entry
        return self.updates(limits, plan_type=plan)
