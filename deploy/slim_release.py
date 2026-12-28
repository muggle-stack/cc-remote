"""Shrink a freshly installed release before it is activated.

Installers run this with the new release's own interpreter:

  slim_release.py trim RELEASE                   before permissions are sealed

``trim`` drops the Claude Code binary bundled inside claude-agent-sdk (the
Wrapper always drives the user's own CLI), stores playwright's Node.js
compressed behind a launcher, and precompiles bytecode, so services started
with ``-B`` do not recompile every module into memory on each start. On Linux it
also removes the shared libpython that the private, static interpreter and its
manylinux wheels never link. No feature depends on anything removed.
"""
from __future__ import annotations

import compileall
import contextlib
import gzip
import hashlib
import os
from pathlib import Path
import stat
import sys

# claude_runtime falls back to an external CLI once this is absent.
_BUNDLED_CLI = "lib/python*/site-packages/claude_agent_sdk/_bundled/claude*"
_COMPILED_TREES = ("cc_remote", "plugins", ".venv/lib")
_DRIVER_NODE = "lib/python*/site-packages/playwright/driver/node"
# playwright driver's package.json requires Node.js 20 or newer. A system Node
# that qualifies is used as is; otherwise the bundled one is unpacked once.
_NODE_LAUNCHER = """#!/bin/sh
for node in "$PLAYWRIGHT_NODEJS_PATH" /usr/bin/node /usr/local/bin/node /opt/homebrew/bin/node; do
  [ -n "$node" ] && [ -x "$node" ] || continue
  case "$("$node" --version 2>/dev/null)" in
    v2[0-9].*|v[3-9][0-9].*) exec "$node" "$@" ;;
  esac
done
cache="${XDG_CACHE_HOME:-$HOME/.cache}/cc-remote"
node="$cache/node-@DIGEST@"
if [ ! -x "$node" ]; then
  umask 077
  mkdir -p "$cache" && gzip -dc "$(dirname "$0")/node.gz" > "$node.$$" \\
    && chmod 700 "$node.$$" && mv "$node.$$" "$node" || exit 127
fi
exec "$node" "$@"
"""
# The managed interpreter is statically linked and manylinux wheels may not link
# libpython, so only programs embedding Python would load it.
_UNUSED_RUNTIME = ("lib/libpython3*.so*",)
_SHARE_MIN_BYTES = 64 * 1024


def prune_bundled_cli(release: Path) -> int:
    freed = 0
    for path in (release / ".venv").glob(_BUNDLED_CLI):
        if path.is_file() and not path.is_symlink():
            freed += path.stat().st_size
            path.unlink()
    return freed


def compress_driver_node(release: Path) -> int:
    """Keep playwright's Node.js as node.gz behind a launcher; return bytes saved."""
    freed = 0
    for path in (release / ".venv").glob(_DRIVER_NODE):
        # Already a launcher (a copied environment) is far below this size.
        if path.is_symlink() or path.stat().st_size < _SHARE_MIN_BYTES:
            continue
        archive = path.with_name("node.gz")
        digest = hashlib.sha256()
        # mtime=0 keeps the archive identical across releases, so it is shared.
        with path.open("rb") as source, archive.open("wb") as raw, gzip.GzipFile(
                filename="", mode="wb", fileobj=raw, mtime=0, compresslevel=6) as packed:
            while chunk := source.read(1024 * 1024):
                digest.update(chunk)
                packed.write(chunk)
        mode = stat.S_IMODE(path.stat().st_mode)
        freed += path.stat().st_size - archive.stat().st_size
        archive.chmod(mode & 0o666)
        path.unlink()
        path.write_text(_NODE_LAUNCHER.replace("@DIGEST@", digest.hexdigest()[:16]))
        path.chmod(mode | 0o100)
    return freed


def private_runtime(release: Path, base: Path) -> Path | None:
    """The interpreter tree this install may change, never a system or user Python.

    A runtime sealed by an earlier privileged install stays as it is when an
    unprivileged staging run cannot write to it.
    """
    base = base.resolve()
    owned = release.parent.parent / "runtimes"
    if owned not in base.parents or not os.access(base / "lib", os.W_OK):
        return None
    return base


def prune_runtime(runtime: Path) -> int:
    """Delete the embedding library a statically linked interpreter never loads."""
    interpreter = (runtime / "bin" / "python3").resolve()
    if (not sys.platform.startswith("linux") or not interpreter.is_file()
            or b"libpython3" in interpreter.read_bytes()):
        return 0
    freed = 0
    for pattern in _UNUSED_RUNTIME:
        for path in sorted(runtime.glob(pattern)):
            if path.is_symlink() or path.is_file():
                freed += path.lstat().st_size
                path.unlink()
    return freed


def _compile(tree: Path) -> None:
    if not tree.is_dir() or tree.is_symlink():
        return
    # A module that cannot compile here would not be imported either.
    compileall.compile_dir(tree, quiet=2, workers=1)
    for cache in tree.rglob("__pycache__"):
        # Created under the installer's umask; match the package directory.
        with contextlib.suppress(OSError):  # someone else's cache is already usable
            cache.chmod(stat.S_IMODE(cache.parent.stat().st_mode))


def precompile(release: Path, runtime: Path | None = None) -> None:
    for name in _COMPILED_TREES:
        _compile(release / name)
    if runtime is not None:
        for library in runtime.glob("lib/python3*"):
            _compile(library)


def main(arguments: list[str]) -> int:
    if len(arguments) == 2 and arguments[0] == "trim":
        release = Path(arguments[1]).resolve(strict=True)
        runtime = private_runtime(release, Path(sys.base_prefix))
        freed = prune_bundled_cli(release) + compress_driver_node(release)
        if runtime is not None:
            freed += prune_runtime(runtime)
        precompile(release, runtime)
        print(f"==> removed {freed // 1_000_000} MB of unused files")
        return 0
    print("usage: slim_release.py trim RELEASE", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
