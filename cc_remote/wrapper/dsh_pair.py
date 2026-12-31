"""Pair a Wrapper with DSH Web or check a private Desktop sharing socket.

Run locally: python -m cc_remote.wrapper.dsh_pair --file <private-file>
The URL is read without echo, never placed in argv or sent to the relay.
"""
from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import os
import stat
import tempfile
from pathlib import Path

from cc_remote.wrapper.dsh_client import (
    DshClient, DshConnection, DshDesktop, DshError, model_catalog,
)


def save_connection(connection: DshConnection, path: Path) -> None:
    path = path.expanduser().absolute()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.parent.stat()
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o022:
        raise DshError("invalid_connection", "配对文件所在目录必须由当前用户拥有且其他用户不可写。")
    fd, staging = tempfile.mkstemp(prefix=".dsh-pair-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump({"schema": 1, "origin": connection.origin, "token": connection.token}, stream)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(staging, path)
    finally:
        if os.path.exists(staging):
            os.unlink(staging)


async def verify(connection: DshConnection | DshDesktop) -> str:
    client = DshClient(connection)
    try:
        # Read-only contract validation. Pairing must not create/resume an Agent.
        roster = await client.rpc("agentPresets/list")
        metadata = await client.draft_catalog(str(Path.cwd()))
        catalog = await model_catalog(client)
        await client.list_sessions()
        if (not isinstance(roster, dict) or not isinstance(roster.get("presets"), list)
                or not isinstance(catalog, dict) or not isinstance(catalog.get("groups"), list)):
            raise DshError("unsupported", "DSH 未提供兼容的模型与 Preset 接口。")
        return metadata["version"]
    finally:
        await client.close()


async def verify_handoff(connection: DshDesktop) -> None:
    from cc_remote.wrapper.dsh_handoff import WebOwner

    # Only inspect the ownership list. Never claim or release a session.
    client = WebOwner(connection, None)
    try:
        await client.ownership()
    finally:
        await client.close()


async def pair(launch_url: str, path: Path) -> None:
    connection = DshConnection.from_launch_url(launch_url)
    await verify(connection)
    save_connection(connection, path)


def main() -> int:
    parser = argparse.ArgumentParser(description="Pair cc-remote with local DSH")
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--file", type=Path, help="Private Wrapper connection file")
    target.add_argument("--desktop-socket", type=Path, help="Check an existing DSH Desktop sharing socket")
    target.add_argument("--handoff-socket", type=Path, help="Check the private Web Host ownership plugin")
    args = parser.parse_args()
    try:
        if args.handoff_socket:
            asyncio.run(verify_handoff(DshDesktop(args.handoff_socket)))
            print("DSH Web Host 交接插件验证通过。")
            return 0
        if args.desktop_socket:
            asyncio.run(verify(DshDesktop(args.desktop_socket)))
            print("DSH 桌面端共享连接验证通过。")
            return 0
        url = getpass.getpass("DSH 本机登录地址（输入不回显）：")
        asyncio.run(pair(url, args.file))
    except (EOFError, KeyboardInterrupt):
        return 130
    except DshError as exc:
        print(str(exc))
        return 1
    print("DSH 本机配对完成；配对文件已保存。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
