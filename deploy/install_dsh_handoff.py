"""Opt-in, same-user macOS DSH setup. Never launch or stop Desktop."""
from __future__ import annotations

import argparse
import asyncio
import contextlib
from dataclasses import dataclass
import fcntl
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import stat
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cc_remote.wrapper.dsh_client import (
    DshClient, DshConnection, DshDesktop, DshError, DSH_030_VERSION, DSH_040_VERSION, MODERN_DSH_VERSIONS, TESTED_DSH_VERSION,
)
from cc_remote.wrapper.dsh_pair import save_connection, verify, verify_handoff
from cc_remote.wrapper.dsh_watch import first
from deploy import dsh_cli

ROOT = Path(__file__).resolve().parents[1]
LABEL = "com.muggle.cc-remote.dsh-web"
PLUGINS = ("cc-remote.mjs", "desktop-shared.mjs", "web-handoff.mjs", "LICENSE")


class SetupError(Exception):
    """Safe for the operator. Do not forward native errors, argv or config."""


def directory(path: Path, *, private=False):
    if not path.is_absolute() or path.resolve() != path:
        raise SetupError("请使用不含符号链接的绝对配置路径。")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
            or info.st_mode & (0o077 if private else 0o022)):
        raise SetupError("DSH 配置目录的所有者或权限不安全。")


def read(path: Path, *, private=False) -> bytes | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & (0o077 if private else 0o022)
                or info.st_nlink != 1 or info.st_size > 1024 * 1024):
            raise SetupError("DSH 配置文件权限或类型异常。")
        return stream.read()


def write(path, before, after, mode=0o600):
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".dsh-", delete=False) as stream:
        tmp = Path(stream.name)
        try:
            if after is not None:
                stream.write(after)
                stream.flush()
                os.fchmod(stream.fileno(), mode)
                os.fsync(stream.fileno())
            if read(path) != before:
                raise SetupError("配置已被其他进程修改，已停止覆盖。")
            if after is None:
                path.unlink()
            elif before is None:
                os.link(tmp, path)
            else:
                os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def digest(data):
    return hashlib.sha256(data).hexdigest() if data is not None else None


def desktop_installed(home):
    for apps in (home / "Applications", Path("/Applications")):
        info = apps / "DeepSeek Harness.app/Contents/Info.plist"
        if info.exists():
            app = plistlib.loads(info.read_bytes())
            if (app.get("CFBundleIdentifier") != "com.deepseek.dsh"
                    or app.get("CFBundleShortVersionString") not in MODERN_DSH_VERSIONS):
                raise SetupError(f"桌面共享需要 DeepSeek Harness Desktop {' 或 '.join(MODERN_DSH_VERSIONS)}。")
            return app["CFBundleShortVersionString"]
    return None


def launchctl(*args, check=True):
    return subprocess.run(["/bin/launchctl", *args], capture_output=True, text=True,
                          check=check, timeout=20)


def loaded(plist):
    status = launchctl("print", f"gui/{os.getuid()}/{plist.stem}", check=False)
    if status.returncode == 113:  # launchd: service not found
        return False
    if status.returncode or not any(line.strip() == f"path = {plist}" for line in status.stdout.splitlines()):
        raise SetupError("无法确认 Web 服务的归属，请检查当前用户的 LaunchAgent。")
    return True


def stop(plist):
    launchctl("bootout", f"gui/{os.getuid()}/{plist.stem}")
    deadline = time.monotonic() + 12
    while loaded(plist):
        if time.monotonic() >= deadline:
            raise SetupError("原 Web 服务尚未退出。")
        time.sleep(.1)


def start(plist):
    launchctl("bootstrap", f"gui/{os.getuid()}", str(plist))


def other_web_running():
    result = subprocess.run(["/usr/bin/pgrep", "-u", str(os.getuid()), "-f",
                             r"dsh([^ ]*)? +(--profile +)?web( |$)"],
                            capture_output=True, timeout=5)
    return result.returncode != 1


@dataclass
class Web:
    path: Path
    before: bytes | None
    payload: dict
    layers: list[Path]
    port: int

    @property
    def argv(self):
        return self.payload["ProgramArguments"]


def web_service(home, native, overlay, paired, *, prepare, version):
    agents = home / "Library/LaunchAgents"
    directory(agents)
    matches = []
    for path in agents.glob("*.plist"):
        try:
            if path.is_symlink() or not path.is_file() or path.stat().st_size > 1024 * 1024:
                if "dsh" in path.name.lower():
                    raise SetupError("已有 DSH 服务定义不是常规文件。")
                continue
            data = plistlib.loads(path.read_bytes())
        except (OSError, plistlib.InvalidFileException, ValueError):
            if "dsh" in path.name.lower():
                raise SetupError("已有 DSH 服务定义不可读。") from None
            continue
        args = data.get("ProgramArguments", []) if isinstance(data, dict) else []
        if path.stem == LABEL or ("web" in args and any("dsh" in str(a).lower() for a in args[:2])):
            matches.append(path)
    if len(matches) > 1:
        raise SetupError("发现多个 DSH Web 服务，请先确认使用哪一个。")
    if not matches:
        if paired or other_web_running():
            raise SetupError("已有独立 Web 连接或进程，未新建第二个 Host。")
        if not version and native.exists() and any(p.name not in {"profiles", "cordis.patch.yml"} for p in native.iterdir()):
            # Never infer permission to migrate an existing home from the
            # Wrapper version or the CLI that happens to come first on PATH.
            raise SetupError("已有 DSH 数据，请先确认 Desktop 或已有 Web 服务的版本。")
        node, cli = dsh_cli.command(overlay.parent, prepare=prepare, version=version or TESTED_DSH_VERSION)
        path = agents / f"{LABEL}.plist"
        argv = [node, str(Path(cli).resolve()), "--profile", "web", "--patch", str(overlay),
                "--host", "127.0.0.1", "--port", "0", "--no-open"]
        return Web(path, None, {
            "Label": LABEL, "ProgramArguments": argv, "WorkingDirectory": str(home),
            "EnvironmentVariables": {"HOME": str(home), "DSH_HOME": str(native),
                                     "PATH": str(Path(node).parent) + ":/usr/local/bin:/usr/bin:/bin"},
            "RunAtLoad": True, "KeepAlive": {"SuccessfulExit": False}, "ThrottleInterval": 15,
            "Umask": 0o077, "StandardOutPath": "/dev/null", "StandardErrorPath": "/dev/null",
        }, [], 0)
    path = matches[0]
    before = read(path)
    data = plistlib.loads(before)
    args = data.get("ProgramArguments", [])
    env = data.get("EnvironmentVariables", {})
    if (data.get("Label") != path.stem or "cc-remote" not in path.stem or "Program" in data
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]+", path.stem)
            or env.get("HOME", str(home)) != str(home)
            or Path(env.get("DSH_HOME", home / ".dsh")) != native
            or args[2:4] != ["--profile", "web"] or not data.get("RunAtLoad")):
        raise SetupError("已有 Web 服务的启动方式或 DSH_HOME 不匹配，保留原配置。")
    i, layers = 4, []
    while args[i:i+1] == ["--patch"] and i + 1 < len(args):
        layer = Path(args[i+1])
        if not layer.is_absolute():
            raise SetupError("Web 启动配置需要绝对路径。")
        if layer != overlay:
            layers.append(layer)
        i += 2
    rest = args[i:]
    if (len(rest) != 5 or rest[:3] != ["--host", "127.0.0.1", "--port"]
            or not rest[3].isdigit() or rest[4] != "--no-open"):
        raise SetupError("只支持明确绑定 127.0.0.1 的本机 Web 服务。")
    args[4:i] = [part for layer in [*layers, overlay] for part in ("--patch", str(layer))]
    return Web(path, before, data, layers, int(rest[3]))


def official_cli(argv):
    try:
        node, cli = map(Path, argv[:2])
        if not node.is_absolute() or not cli.is_absolute() or node.name != "node":
            raise ValueError
        cli = cli.resolve()
        if cli.parts[-4:] != ("@deepseek-ai", "dsh", "lib", "bin.js"):
            raise ValueError
        return node, cli
    except (TypeError, OSError, ValueError, RuntimeError):
        raise SetupError("需要官方 npm 安装的 DSH CLI 和 Node.js。") from None


def web_version(argv):
    _, cli = official_cli(argv)
    try:
        data = json.loads((cli.parent.parent / "package.json").read_bytes())
        if (not isinstance(data, dict) or data.get("name") != "@deepseek-ai/dsh"
                or data.get("version") not in MODERN_DSH_VERSIONS):
            raise ValueError
        return data["version"]
    except (OSError, ValueError, RecursionError):
        raise SetupError("无法确认已有 Web Host 的 DSH 包名和版本，请检查安装。") from None


def profiles(argv, desktop, web, common, plugins, sockets, version=TESTED_DSH_VERSION):
    node, cli = official_cli(argv)
    payload = dict(cli=str(cli), version=version, desktop=desktop,
                   web=web, common=common, plugins=str(plugins), sockets=sockets)
    result = subprocess.run([str(node), str(ROOT / "deploy/dsh_profiles.cjs")],
                            input=json.dumps(payload), text=True, capture_output=True, timeout=10,
                            env={"PATH": "/usr/bin:/bin"})
    if result.returncode == 3:
        raise SetupError("DSH 配置格式异常或已有冲突的 cc-remote 插件。")
    if result.returncode:
        raise SetupError(f"请检查 Node.js 版本及 DSH {version} 的完整依赖。")
    prepared = json.loads(result.stdout)
    if version == DSH_040_VERSION:
        check_web_config(node, cli, web, common, prepared["web"])
    return prepared


def check_web_config(node, cli, layers, common, overlay):
    # Compose the actual Web layers offline. Do not open the live store, start
    # plugins or emit config (including credentials) to stdout or diagnostics.
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp)
        native = home / ".dsh"
        profile = native / "profiles/web"
        profile.mkdir(parents=True)
        if common:
            (native / "cordis.patch.yml").write_text(common)
        if layers[0]:
            (profile / "cordis.patch.yml").write_text(layers[0])
        argv = [node, cli, "--profile", "web"]
        for i, text in enumerate([*layers[1:], overlay]):
            patch = home / f"patch-{i}.yml"
            patch.write_text(text)
            argv.extend(["--patch", patch])
        result = subprocess.run([*argv, "--dump-config"], cwd=home, timeout=15,
                                env={"PATH": "/usr/bin:/bin", "HOME": tmp, "DSH_HOME": str(native)},
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if result.returncode:
            raise SetupError("DSH Web 配置合并失败，请先核对本机模型和插件配置。")


async def idle(connection, version=None):
    client = DshClient(connection)
    try:
        async with asyncio.timeout(12):
            actual = await client.host_version()
            if actual not in MODERN_DSH_VERSIONS or (version and actual != version):
                raise SetupError("原 Web Host 版本不匹配。")
            for row in await client.list_sessions():
                if row.get("running") is not False:
                    raise SetupError("Web 会话仍在运行或状态未知，请空闲后重试。")
                if row.get("agentAvailable") is False:
                    continue
                if row.get("agentAvailable") is not True:
                    raise SetupError("无法确认现有 Web 会话的状态。")
                key = {"sessionId": row["sessionId"]}
                state = await client.rpc("session/state", {"request": key})
                jobs = await first(client, "job/list", {"request": key})
                terminals = await client.rpc("terminal/list", key)
                if (state.get("running") is not False or state.get("queue") != [] or state.get("pendingInput")
                        or jobs.get("type") != "rows"
                        or any(j.get("status") not in ("completed", "failed", "killed") for j in jobs["jobs"])
                        or any(t.get("state") not in ("exited", "failed") for t in terminals)):
                    raise SetupError("Web 还有待处理的输入、后台任务或终端，请空闲后重试。")
    finally:
        await client.close()


async def ready(binding, *, starting=False, version=None):
    desktop = DshDesktop(Path(binding["socket"]))
    web = DshDesktop(Path(binding["handoff_socket"]))
    async with asyncio.timeout(30):
        while True:
            try:
                await verify_handoff(web)
                break
            except DshError as exc:
                if not starting or exc.code != "desktop_offline":
                    raise
                await asyncio.sleep(.2)
        web_version = await verify(web)
        if version and web_version != version:
            raise SetupError("Web Host 与指定的 DSH 版本不同。")
        try:
            desktop_version = await verify(desktop)
        except DshError as exc:
            if exc.code != "desktop_offline":
                raise
            return False
        if desktop_version != web_version:
            raise SetupError("Desktop 与 Web Host 版本不同，请先统一版本。")
        return True


def private_log(path):
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    info = os.fstat(fd)
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or info.st_mode & 0o077 or info.st_nlink != 1):
        os.close(fd)
        raise SetupError("原服务缺少可安全恢复配对的私有启动日志。")
    return os.fdopen(fd, "rb")


async def restart_paired(service, pairing):
    # Web generates a new local control token for every process. Only consume
    # the *new* announcement from the original job's private stdout during
    # rollback. Neither the token nor an old log line goes into the journal.
    data = plistlib.loads(read(service))
    previous = DshConnection.load(pairing)
    with private_log(data["StandardOutPath"]) as log:
        log.seek(0, os.SEEK_END)
        start(service)
        buf = b""
        async with asyncio.timeout(25):
            while len(buf) < 256 * 1024:
                buf += log.read(8192)
                match = re.search(rb"(?m)^dsh web: (http://127\.0\.0\.1:\d+/\?token=[\w-]{43})\r?\n", buf)
                if match:
                    login = DshConnection.from_launch_url(match[1].decode())
                    if login.origin != previous.origin:
                        break
                    await verify(login)
                    if DshConnection.load(pairing) != previous:
                        raise SetupError("原配对已变化，未覆盖。")
                    save_connection(login, pairing)
                    return
                await asyncio.sleep(.15)
    raise SetupError("原 Web 服务恢复后未能验证本机连接。")


def restore(backup):
    """Undo only our own writes, including a failure of the enclosing activation."""
    record = read(backup / "changes.json", private=True)
    if not record:
        return
    changes = json.loads(record)
    undo = []
    for index, item in enumerate(changes["files"]):
        path = Path(item["path"])
        old = read(backup / f"{index}.before", private=True)
        current = read(path)
        if digest(old) != item["old"] or digest(current) not in {item["old"], item["new"]}:
            raise SetupError("配置已发生变化，保留备份供人工恢复。")
        if current != old:
            undo.append((path, current, old, item["mode"]))
    service = Path(changes["service"]) if changes["service"] else None
    if service and any(path == service for path, *_ in undo) and loaded(service):
        if (backup / "ready").exists():
            asyncio.run(idle(DshDesktop(Path(changes["web"]))))
        stop(service)
    for change in reversed(undo):
        write(*change)
    if service and changes["pairing"]:
        pairing = Path(changes["pairing"])
        if not loaded(service):
            asyncio.run(restart_paired(service, pairing))
        else:
            asyncio.run(verify(DshConnection.load(pairing)))
    (backup / "changes.json").rename(backup / "restored.json")


def apply(backup, edits, service, pairing, binding, version):
    backup.mkdir(mode=0o700)
    changes = {"service": str(service) if service else None, "pairing": pairing,
               "web": binding["handoff_socket"], "files": []}
    for index, (path, before, after) in enumerate(edits):
        mode = 0o600
        if before is not None:
            mode = stat.S_IMODE(path.lstat().st_mode) & 0o777
            write(backup / f"{index}.before", None, before)
        changes["files"].append(dict(path=str(path), old=digest(before), new=digest(after), mode=mode))
    write(backup / "changes.json", None, json.dumps(changes).encode())
    # Make the registration visible last, after a successful private handshake.
    if service and pairing:
        stop(service)
    for change in edits[:-1]:
        write(*change)
    if service:
        start(service)
    online = asyncio.run(ready(binding, starting=bool(service), version=version))
    write(backup / "ready", None, b"")
    write(*edits[-1])
    return online


def install(home, state, env, backup, *, check=False, prepare=False):
    if {"CC_REMOTE_DSH_DESKTOP_SOCKET", "CC_REMOTE_DSH_HANDOFF_SOCKET"}.intersection(env):
        raise SetupError("已手动指定 DSH 套接字，保留手动设置。")
    if env.get("HOME", str(home)) != str(home):
        raise SetupError("Wrapper 与桌面用户不一致。")
    native = Path(os.environ.get("DSH_HOME") or home / ".dsh")
    if not native.is_absolute() or native.resolve() != native:
        raise SetupError("DSH_HOME 需要使用绝对路径且不能经过符号链接。")
    version = desktop_installed(home)
    desktop = bool(version)
    base = state / "dsh-handoff"
    binding = {"socket": str(base / "desktop.sock"), "handoff_socket": str(base / "web.sock")}
    if any(len(os.fsencode(path)) > 103 for path in binding.values()):
        raise SetupError("DSH 套接字路径超过 macOS 的 103 字节限制。")
    registration = state / "dsh-service.json"
    registered = read(registration, private=True)
    pinned = None
    if registered is not None:
        try:
            saved = json.loads(registered)
            if not isinstance(saved, dict):
                raise ValueError
            pinned = saved.pop("host_version", DSH_030_VERSION)
            if saved != binding or pinned not in MODERN_DSH_VERSIONS:
                raise ValueError
        except (ValueError, RecursionError):
            raise SetupError("已有其他或无效的 DSH 服务登记，保留原绑定。") from None
        if version and pinned != version:
            raise SetupError("DSH Desktop 与已登记的 Host 版本不同，请先核对升级方案。")
    if check:
        if registered is None:
            raise SetupError("当前 Wrapper 未登记 DSH 自动接管。")
        return desktop, asyncio.run(ready(binding, version=version or pinned))

    overlay = base / "web.patch.yml"
    pairing = env.get("CC_REMOTE_DSH_CONNECTION_FILE")
    web = web_service(home, native, overlay, bool(pairing or registered), prepare=prepare, version=version)
    if not version and web.before is None:
        version = TESTED_DSH_VERSION
    if not version:
        # For a pre-existing Web-only installation use the CLI selected by launchd.
        version = web_version(web.argv)
    if pinned and version != pinned:
        raise SetupError("DSH Web 与已登记的 Host 版本不同，请先核对升级方案。")
    assets = {name: (ROOT / "integrations/dsh" / name).read_bytes() for name in PLUGINS}
    if registered and version == DSH_030_VERSION:
        # v6.0.26 pinned these assets by content. Reuse only that exact set
        # on its original 0.3 Host, without rewriting either live overlay.
        previous_hash = "53fe99d489ab6dcbd86a49890c92eba57c9715b798b604c0c573bed2fdf8d69d"
        previous_assets = {name: read(base / previous_hash[:20] / name) for name in PLUGINS}
        if all(previous_assets.values()) and digest(b"".join(previous_assets.values())) == previous_hash:
            assets = previous_assets
    plugins = base / digest(b"".join(assets.values()))[:20]
    patch = native / "profiles/desktop/cordis.patch.yml"
    previous = read(patch) if desktop else None
    layers = [(read(native / "profiles/web/cordis.patch.yml") or b"").decode()]
    for layer in web.layers:
        content = read(layer)
        if content is None:
            raise SetupError("已有 Web 服务的附加配置不存在。")
        layers.append(content.decode())
    prepared = profiles(web.argv, (previous or b"").decode() if desktop else None, layers,
                        (read(native / "cordis.patch.yml") or b"").decode(), plugins, binding, version)
    if prepare:
        return
    edits = []
    for name, content in assets.items():
        target = plugins / name
        old = read(target)
        if old is not None and old != content:
            raise SetupError("已安装插件内容异常，保留原配置。")
        if old is None:
            edits.append((target, None, content))
    old_overlay = read(overlay)
    if old_overlay is not None and old_overlay != prepared["web"].encode():
        raise SetupError("已有 Web 接管配置不匹配，保留原配置。")
    if old_overlay is None:
        edits.append((overlay, None, prepared["web"].encode()))
    if desktop and prepared["desktop"].encode() != previous:
        edits.append((patch, previous, prepared["desktop"].encode()))
    changed = web.before is None or web.payload != plistlib.loads(web.before)
    if registered is not None:
        if changed or any(path != patch for path, *_ in edits):
            raise SetupError("已登记的 Web 服务发生变化，未覆盖已有设置。")
        if not edits:
            return desktop, asyncio.run(ready(binding, version=version))
    elif not changed or old_overlay is not None or any(os.path.lexists(p) for p in binding.values()):
        raise SetupError("发现未登记的 DSH 接管文件，请先核对上一次安装。")

    running = loaded(web.path)
    if changed:
        if not running and web.before and other_web_running():
            raise SetupError("已有其他 Web 进程，未启动第二个 Host。")
        if running:
            if not web.before or not pairing or not Path(pairing).is_absolute():
                raise SetupError("无法确认原 Web 服务是否空闲，保留原服务。")
            connection = DshConnection.load(Path(pairing))
            if connection.origin != f"http://127.0.0.1:{web.port}":
                raise SetupError("Web 配对与现有服务端口不匹配。")
            log = web.payload.get("StandardOutPath")
            if not log or not Path(log).is_absolute():
                raise SetupError("无法保证原 Web 服务回退后重新配对。")
            with private_log(log):
                pass
            asyncio.run(idle(connection, version))
        edits.append((web.path, web.before, plistlib.dumps(web.payload)))
    directory(plugins, private=True)
    if desktop:
        for folder in (native, native / "profiles", patch.parent):
            directory(folder)
    edits.append((registration, registered, registered or json.dumps({**binding, "host_version": version}).encode()))
    return desktop, apply(backup, edits, web.path if changed else None,
                          pairing if changed and running else None, binding, version)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wrapper-plist", required=True, type=Path)
    parser.add_argument("--backup", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--prepare", action="store_true",
                      help="Check prerequisites and stage missing CLI dependencies before activation")
    mode.add_argument("--restore", action="store_true")
    mode.add_argument("--check", action="store_true")
    args = parser.parse_args()
    if sys.platform != "darwin" or os.getuid() == 0:
        parser.error("请在 macOS 上以桌面用户运行。")
    if args.restore and not args.backup:
        parser.error("--restore requires --backup")
    from deploy.work_registry_snapshot import resolve_wrapper_state_dir

    home = Path.home()
    state = resolve_wrapper_state_dir(home, plist=args.wrapper_plist)
    base = state / "dsh-handoff"
    if not args.check and not args.restore:
        directory(state)
        directory(base, private=True)
    backup = args.backup or base / f"backup-{time.time_ns()}"
    if args.restore and not (backup / "changes.json").exists():
        return 0
    with contextlib.ExitStack() as stack:
        if not args.check:
            fd = os.open(base, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            stack.callback(os.close, fd)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.restore:
            restore(backup)
            print("已恢复原 DSH 配置。")
            return 0
        raw = read(args.wrapper_plist)
        env = {} if raw is None and args.prepare else plistlib.loads(raw).get("EnvironmentVariables", {})
        if args.prepare:
            install(home, state, env, backup, prepare=True)
            print("DSH 版本和运行依赖验证通过。")
            return 0
        if not args.check and backup.exists():
            raise SetupError("备份路径已存在，请核对之前的安装。")
        try:
            desktop, online = install(home, state, env, backup, check=args.check)
        except BaseException:
            if not args.check:
                try:
                    restore(backup)
                except Exception:
                    print(f"DSH 自动恢复未完成，请检查私有备份 {backup}", file=sys.stderr)
                    return 2
            raise
    print("DSH Web 接管连接验证通过。")
    if online:
        print("DSH Desktop 共享连接验证通过。")
    elif desktop:
        print("桌面共享配置已就绪。下次完全退出再打开 Desktop 后自动连接，目前由 Web 提供服务。")
    else:
        print("未发现 Desktop，当前独立使用 Web。安装 Desktop 后可重新启用共享。")
    if (backup / "changes.json").exists():
        print(f"DSH 配置备份保存在 {backup}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (SetupError, DshError, dsh_cli.CliError) as exc:
        print(f"DSH 未启用或检查未通过。{exc}", file=sys.stderr)
    except Exception as exc:
        print(f"DSH 配置或连接检查失败（{type(exc).__name__}），请检查服务和用户权限。", file=sys.stderr)
    sys.exit(1)
