"""Shrink a freshly installed release before it is activated.

Installers run this with the new release's own interpreter:

  slim_release.py trim RELEASE                   before permissions are sealed
  slim_release.py share RELEASE PREVIOUS         after permissions are sealed

``trim`` drops the Claude Code binary bundled inside claude-agent-sdk (the
Wrapper always drives the user's own CLI) and precompiles bytecode, so services
started with ``-B`` do not recompile every module into memory on each start.

``share`` hard-links files that are identical to the rollback release, so the
two retained releases do not each pay for them. Both steps only save space: a
failure to share a file leaves the ordinary copy in place.
"""
from __future__ import annotations

import compileall
import filecmp
import os
from pathlib import Path
import stat
import sys

# claude_runtime falls back to an external CLI once this is absent.
_BUNDLED_CLI = "lib/python*/site-packages/claude_agent_sdk/_bundled/claude*"
_COMPILED_TREES = ("cc_remote", "plugins", ".venv/lib")
_SHARED_TREES = ("bin", ".venv")
_SHARE_MIN_BYTES = 64 * 1024
# A link takes the older file's mtime, which would invalidate fresh bytecode.
_UNSHARED_SUFFIXES = frozenset({".py", ".pyc"})


def prune_bundled_cli(release: Path) -> int:
    freed = 0
    for path in (release / ".venv").glob(_BUNDLED_CLI):
        if path.is_file() and not path.is_symlink():
            freed += path.stat().st_size
            path.unlink()
    return freed


def precompile(release: Path) -> None:
    for name in _COMPILED_TREES:
        tree = release / name
        if not tree.is_dir() or tree.is_symlink():
            continue
        # A module that cannot compile here would not be imported either.
        compileall.compile_dir(tree, quiet=2, workers=1)
        for cache in tree.rglob("__pycache__"):
            # Created under the installer's umask; match the package directory.
            cache.chmod(stat.S_IMODE(cache.parent.stat().st_mode))


def share_identical_files(release: Path, previous: Path) -> int:
    """Hard-link unchanged files to the previous release; return bytes saved.

    Linux only: retention identifies files in use by path, and macOS lsof may
    report another of a hard-linked file's names.
    """
    if not sys.platform.startswith("linux") or release.resolve() == previous.resolve():
        return 0
    saved = 0
    for name in _SHARED_TREES:
        for root, _directories, files in os.walk(release / name):
            for filename in files:
                path = Path(root) / filename
                if path.suffix in _UNSHARED_SUFFIXES:
                    continue
                saved += _share(path, previous / path.relative_to(release))
    return saved


def _share(path: Path, older: Path) -> int:
    temporary = path.with_name(f".{path.name}.share")
    try:
        new, old = path.lstat(), older.lstat()
        if (not stat.S_ISREG(new.st_mode) or new.st_size < _SHARE_MIN_BYTES
                or new.st_ino == old.st_ino or older.resolve() != older
                or (new.st_dev, new.st_size, new.st_mode, new.st_uid, new.st_gid)
                != (old.st_dev, old.st_size, old.st_mode, old.st_uid, old.st_gid)
                or not filecmp.cmp(path, older, shallow=False)):
            return 0
        os.link(older, temporary)
        os.replace(temporary, path)
        return new.st_size
    except OSError:
        temporary.unlink(missing_ok=True)
        return 0


def main(arguments: list[str]) -> int:
    if len(arguments) == 2 and arguments[0] == "trim":
        release = Path(arguments[1]).resolve(strict=True)
        freed = prune_bundled_cli(release)
        precompile(release)
        print(f"==> removed {freed // 1_000_000} MB of unused bundled CLI")
        return 0
    if len(arguments) == 3 and arguments[0] == "share":
        release = Path(arguments[1]).resolve(strict=True)
        previous = Path(arguments[2]).resolve(strict=True)
        saved = share_identical_files(release, previous)
        print(f"==> shared {saved // 1_000_000} MB with the previous release")
        return 0
    print("usage: slim_release.py trim RELEASE | share RELEASE PREVIOUS", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
