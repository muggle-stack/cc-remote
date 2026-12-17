"""Pair this machine with a cc-remote relay.

Usage:
    python -m cc_remote.device pair https://remote.example PAIR-CODE
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import platform
import socket
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from cc_remote.config import device_config_path


def _origin(value: str) -> str:
    parsed = urlsplit(value.strip().rstrip("/"))
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.netloc
        or parsed.hostname is None
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("relay must be an http(s) origin without a path")
    loopback = parsed.hostname in {"127.0.0.1", "::1", "localhost"}
    if parsed.scheme != "https" and not loopback:
        raise ValueError("relay must use https except on loopback")
    return value.strip().rstrip("/")


def _default_label() -> str:
    hostname = socket.gethostname().split(".", 1)[0].strip()
    return hostname[:64] or f"{platform.system()} device"


def _write_private_text(path: Path, content: str, *, replace: bool) -> None:
    path = path.expanduser()
    if path.exists() and not replace:
        raise FileExistsError(
            f"device config already exists: {path} (pass --replace to replace it)")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, staged_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    staged = Path(staged_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            fd = -1
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(staged, path)
        os.chmod(path, 0o600)
    except Exception:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        staged.unlink(missing_ok=True)
        raise


def _write_private_json(path: Path, payload: dict[str, str], *, replace: bool) -> None:
    _write_private_text(
        path,
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n",
        replace=replace,
    )


def _redeem(origin: str, label: str, code: str) -> dict:
    response = httpx.post(
        f"{origin}/api/devices/pair",
        json={
            "code": code,
            "label": label,
            "platform": platform.system().lower()[:32] or "unknown",
            "hostname": socket.gethostname()[:255] or "unknown",
        },
        timeout=20,
        follow_redirects=False,
    )
    try:
        result = response.json()
    except Exception as exc:
        raise RuntimeError(f"relay returned HTTP {response.status_code}") from exc
    if (response.status_code == 401 and isinstance(result, dict)
            and result.get("error") == "invalid_or_expired_code"):
        raise InvalidPairingCode("配对码无效或已过期，请在设备中心重新生成。")
    if response.status_code != 200 or not isinstance(result, dict) or not result.get("ok"):
        error = result.get("error", "pairing_failed") if isinstance(result, dict) else "pairing_failed"
        raise RuntimeError(f"pairing failed: {error}")
    required = ("relay_url", "token", "machine_id", "label")
    if any(not isinstance(result.get(key), str) or not result[key] for key in required):
        raise RuntimeError("relay returned an invalid device credential")
    return result


class InvalidPairingCode(RuntimeError):
    pass


def pair(args: argparse.Namespace) -> int:
    origin = _origin(args.relay)
    label = (args.name or _default_label()).strip()
    if not label or len(label) > 64 or any(ord(char) < 32 for char in label):
        raise ValueError("device name must be 1-64 printable characters")
    target = Path(args.env_file or args.config).expanduser() if args.env_file or args.config else device_config_path()
    if not args.replace and (target.exists() or target.is_symlink()):
        raise FileExistsError(f"已有设备凭据 {target}，未使用配对码。请复用原配置或明确指定替换。")
    if args.code is not None:
        result = _redeem(origin, label, args.code)
    else:
        if not sys.stdin.isatty():
            raise ValueError("请在交互式终端输入配对码，自动安装请显式提供配对码。")
        print(f"打开 {origin} → 设备中心 → 添加设备 → 生成配对码。", flush=True)
        for attempt in range(3):
            code = getpass.getpass("输入一次性配对码（不回显）: ").strip()
            if not code:
                raise ValueError("配对已取消。")
            try:
                result = _redeem(origin, label, code)
                break
            except InvalidPairingCode as exc:
                if attempt == 2:
                    raise
                print(exc, file=sys.stderr)
    if args.env_file:
        _write_private_text(
            target,
            "\n".join((
                f"RELAY_URL={result['relay_url']}",
                f"WRAPPER_TOKEN={result['token']}",
                f"CC_REMOTE_MACHINE_ID={result['machine_id']}",
                "",
            )),
            replace=args.replace,
        )
    else:
        _write_private_json(
            target,
            {
                "relay_url": result["relay_url"],
                "wrapper_token": result["token"],
                "machine_id": result["machine_id"],
                "label": result["label"],
            },
            replace=args.replace,
        )
    print(f"Paired {result['label']} as {result['machine_id']}.")
    print(f"Credential saved with mode 0600: {target}")
    print("Start or restart the cc-remote wrapper to connect this device.")
    return 0


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="cc-remote-device")
    commands = root.add_subparsers(dest="command", required=True)
    command = commands.add_parser("pair", help="pair this machine with a relay")
    command.add_argument("relay", help="relay origin, for example https://remote.example")
    command.add_argument("code", nargs="?", help="one-time code, prompted privately if omitted")
    command.add_argument("--name", help="friendly device name")
    output = command.add_mutually_exclusive_group()
    output.add_argument("--config", help="JSON credential file path")
    output.add_argument(
        "--env-file",
        help="systemd EnvironmentFile path (run with sudo for /etc)",
    )
    command.add_argument("--replace", action="store_true", help="replace an existing credential")
    command.set_defaults(handler=pair)
    return root


def main() -> int:
    args = parser().parse_args()
    try:
        return int(args.handler(args))
    except (KeyboardInterrupt, EOFError):
        print("配对已取消。", file=sys.stderr)
        return 130
    except (OSError, RuntimeError, ValueError, httpx.HTTPError) as exc:
        print(f"cc-remote-device: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
