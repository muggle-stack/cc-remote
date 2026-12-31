"""Private Gemini gateway profiles. Never take paths or credentials from the wire."""
from __future__ import annotations

import os
from pathlib import Path
import re
import stat

from cc_remote.update import UpdateError
from cc_remote.update_jobs import read_json
from cc_remote.wrapper.antigravity_client import AcpError, AntigravityLaunch
from cc_remote.wrapper.antigravity_stream import wire_session_id


def read_profiles(state_dir: Path) -> dict[str, str]:
    """Each additional ID always names the same isolated CLI home, even after a restart."""
    try:
        registry = read_json(state_dir / "antigravity-profiles.json", os.getuid())
    except FileNotFoundError:
        return {}
    profiles = registry.get("profiles")
    if set(registry) != {"profiles"} or not isinstance(profiles, list) or len(profiles) > 7:
        raise ValueError("invalid Gemini profile registry")
    labels = {}
    for item in profiles:
        if not isinstance(item, dict) or item.keys() - {"id", "label"}:
            raise ValueError("invalid Gemini profile entry")
        key = item.get("id")
        label = item.get("label", key)
        if (not isinstance(key, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,30}", key)
                or key in {"all", "default"} or key in labels
                or not isinstance(label, str) or not label.isprintable() or not 1 <= len(label.strip()) <= 48):
            raise ValueError("invalid Gemini profile id or label")
        labels[key] = label.strip()
    return labels


def session_account(sid: str) -> str:
    """Legacy agy@native IDs always belong to default. Reject aliases and malformed IDs."""
    account, _, native = sid.removeprefix("agy@").rpartition("@")
    if wire_session_id(native, account or "default") != sid:
        raise AcpError("scope", "Gemini 会话标识无效。")
    return account or "default"


def gateway_home(account: str) -> Path:
    # account has already been looked up in the local registry. Disallow
    # symlinks aliasing another account's history or native settings.
    home = Path.home() / (".antigravity-" + account)
    try:
        for directory in (home, home / ".antigravity", home / ".gemini",
                          home / ".gemini/antigravity-cli", home / ".gemini/antigravity-cli/brain"):
            try:
                info = directory.lstat()
            except FileNotFoundError:
                if directory == home:
                    raise
                continue
            if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_mode & (0o077 if directory == home else 0o022)):
                raise ValueError
        return home
    except (OSError, ValueError):
        raise AcpError("profile", "Gemini 账号目录不存在或权限异常，请检查本机账号配置。") from None


def gateway_launch(base: AntigravityLaunch, account: str) -> AntigravityLaunch:
    home = gateway_home(account)
    try:
        path = home / ".antigravity/settings.json"
        if path.lstat().st_mode & 0o077:
            raise ValueError
        settings = read_json(path, os.getuid(), limit=1024 * 1024)
        gateway = settings.get("gateway")
        if not isinstance(gateway, dict) or gateway.get("enabled") is not True:
            raise ValueError
        url, key, protocol = gateway.get("url"), gateway.get("apiKey"), gateway.get("wireProtocol", "genai")
        if not all(isinstance(v, str) and v.strip() and "\0" not in v for v in (url, key, protocol)):
            raise ValueError
    except (OSError, ValueError, UpdateError, RecursionError):
        raise AcpError("profile", "Gemini 网关账号配置不可用，请检查本机独立目录中的 settings.json。") from None

    env = {k: v for k, v in base.environment.items()
           if not k.startswith(("AGY_", "GEMINI_", "GOOGLE_", "CLOUDSDK_", "GCLOUD_", "XDG_", "ANTIGRAVITY_"))}
    env.update(HOME=str(home), AGY_LLM_GATEWAY_URL=url, AGY_LLM_GATEWAY_API_KEY=key,
               AGY_LLM_GATEWAY_WIRE_PROTOCOL=protocol)
    models = settings.get("models")
    default = models.get("defaultModelId") if isinstance(models, dict) else None
    return AntigravityLaunch(base.binary, env, default if isinstance(default, str) and 0 < len(default) <= 256 else None)
