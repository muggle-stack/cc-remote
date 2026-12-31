"""Resolve a local DSH Web CLI or stage a pinned, private macOS runtime."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import tarfile
import tempfile

from cc_remote.wrapper.dsh_client import DSH_030_VERSION, DSH_040_VERSION, TESTED_DSH_VERSION

DEPLOY = Path(__file__).resolve().parent
LOCKS = {DSH_030_VERSION: DEPLOY / "dsh-cli-030", DSH_040_VERSION: DEPLOY / "dsh-cli"}
CLI = Path("node_modules/@deepseek-ai/dsh/lib/bin.js")
NODE = "24.23.0"
# https://nodejs.org/dist/v24.23.0/SHASUMS256.txt
CHECKSUMS = {
    "arm64": "fceeebf57c1f4f18aa6aa92114e60e3a55fa8a31210fffac52a2886b24a957c6",
    "x64": "fea7684ed898b204119a840a8283e7062eb61c5a185c1965996d2ebfc36ef666",
}


class CliError(Exception):
    """Only fixed, operator-facing messages. Never log npm diagnostics."""


def compatible(node: Path, cli: Path, version: str) -> bool:
    if (not node.is_absolute() or node.name != "node" or not os.access(node, os.X_OK)
            or cli.parts[-4:] != CLI.parts[-4:] or not cli.is_file()):
        return False
    try:
        result = subprocess.run(
            [node, DEPLOY / "dsh_profiles.cjs"], text=True, capture_output=True, timeout=10,
            input=json.dumps(dict(cli=str(cli), version=version, probe=True)),
            env={"PATH": "/usr/bin:/bin"})
        return result.returncode == 0 and json.loads(result.stdout) == {"version": version}
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return False


def download_node(stage: Path, arch: str):
    name = f"node-v{NODE}-darwin-{arch}"
    archive = stage / "node.tar.gz"
    subprocess.run([
        "/usr/bin/curl", "--disable", "--fail", "--silent", "--show-error", "--proto", "=https",
        "--connect-timeout", "15", "--max-time", "150", "--max-filesize", str(96 << 20),
        "-o", archive, f"https://nodejs.org/dist/v{NODE}/{name}.tar.gz",
    ], capture_output=True, check=True, timeout=160)
    with archive.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != CHECKSUMS[arch]:
            raise CliError("Node.js 安装包校验失败，未运行下载的程序。")
    with tarfile.open(archive, "r:gz") as tar:
        tar.extractall(stage, filter="data")
    archive.unlink()
    (stage / name).rename(stage / "node")


def install_packages(stage: Path, arch: str, version: str):
    runtime = stage / "node"
    node = runtime / "bin/node"
    npm = runtime / "lib/node_modules/npm/bin/npm-cli.js"
    for filename in ("package.json", "package-lock.json"):
        shutil.copyfile(LOCKS[version] / filename, stage / filename)
    # Do not inherit user/global npm credentials, registries, NODE_OPTIONS or
    # lifecycle scripts. The published lock pins tarballs and their integrity.
    with tempfile.TemporaryDirectory(dir=stage) as home:
        subprocess.run([
            node, npm, "ci", "--ignore-scripts", "--no-audit", "--no-fund",
            "--registry=https://registry.npmjs.org/", "--fetch-retries=1", "--fetch-timeout=30000",
        ], cwd=stage, check=True, timeout=360, capture_output=True,
            env={"HOME": home, "PATH": f"{node.parent}:/usr/bin:/bin",
                 "npm_config_userconfig": os.devnull, "npm_config_globalconfig": str(Path(home) / "globalrc"),
                 "npm_config_cache": str(Path(home) / "cache")})
    # Same repair as dsh-subprocess-local's postinstall. Do not run arbitrary
    # dependency scripts or require the user to compile node-pty.
    pty = stage / f"node_modules/node-pty/prebuilds/darwin-{arch}"
    helper = pty / "spawn-helper"
    if (not (pty / "pty.node").is_file() or not helper.is_file() or helper.resolve() != helper):
        raise CliError("DSH 终端依赖不完整，已取消启用。")
    helper.chmod(0o700)


def command(base: Path, *, prepare: bool, version: str = TESTED_DSH_VERSION) -> tuple[str, str]:
    """Only the prepare phase (before Wrapper shutdown) may go online."""
    if version not in LOCKS:
        raise CliError("不支持此版本的 DSH 自动接管。")
    path = shutil.which("dsh")
    cli = Path(path).resolve() if path else None
    node = shutil.which("node")
    if cli and node and compatible(Path(node), cli, version):
        return node, str(cli)

    arch = {"arm64": "arm64", "x86_64": "x64"}.get(platform.machine())
    if not arch:
        raise CliError("此架构暂不支持自动补齐 DSH CLI。")
    digest = hashlib.sha256((LOCKS[version] / "package-lock.json").read_bytes()).hexdigest()[:16]
    target = base / f"runtime-{arch}-{NODE}-{digest}"
    private_node = target / "node/bin/node"
    if os.path.lexists(target):
        info = target.lstat()
        if (target.resolve() != target or info.st_uid != os.getuid() or info.st_mode & 0o077
                or not compatible(private_node, target / CLI, version)):
            raise CliError("已有的专用 DSH 运行环境校验失败，已保留原文件。")
    elif not prepare:
        raise CliError("缺少兼容的 DSH CLI，请先运行安装器的依赖准备步骤。")
    else:
        print(f"正在为 cc-remote 单独安装 Node.js {NODE} 和 DSH CLI {version}…", flush=True)
        try:
            with tempfile.TemporaryDirectory(dir=base, prefix=".cli-") as staging:
                stage = Path(staging) / "runtime"
                stage.mkdir(mode=0o700)
                download_node(stage, arch)
                install_packages(stage, arch, version)
                if not compatible(stage / "node/bin/node", stage / CLI, version):
                    raise CliError("专用 DSH CLI 的版本或依赖校验失败。")
                stage.rename(target)
        except (OSError, tarfile.TarError, subprocess.SubprocessError):
            raise CliError("无法安装专用 DSH CLI，请检查磁盘空间和到 nodejs.org、registry.npmjs.org 的网络连接。") from None
    return str(private_node), str(target / CLI)
