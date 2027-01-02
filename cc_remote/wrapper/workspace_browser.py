"""Bounded, non-recursive directory reads starting at a session's cwd."""

from __future__ import annotations

import heapq
import os
from pathlib import Path
import stat

MAX_DIRECTORY_ENTRIES = 20_000
_PICKER_PAGE_SIZE = 1000


def _wire_path(path: str) -> bool:
    # Surrogate-escaped filesystem bytes cannot be represented in JSON. Never
    # replace them with a different, potentially valid and selectable path.
    try:
        path.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return len(path) <= 4096


def list_subdirectories(path: str | None, after: str | None = None) -> dict:
    base = os.path.realpath(os.path.expanduser(path or "~"))
    if not _wire_path(base):
        raise ValueError("无法显示此目录路径")
    skipped = 0

    def names():
        nonlocal skipped
        with os.scandir(base) as entries:
            for entry in entries:
                if entry.name.startswith("."):
                    continue
                try:
                    if not entry.is_dir(follow_symlinks=True):
                        continue
                except OSError:
                    skipped += 1
                    continue
                if not _wire_path(entry.path) or len(entry.name) > 1024:
                    skipped += 1
                elif not after or entry.name > after:
                    yield entry.name

    # Keep only one page plus a lookahead. An inserted/deleted earlier name
    # must not shift the next page as it would with an offset.
    page = heapq.nsmallest(_PICKER_PAGE_SIZE + 1, names())
    more = len(page) > _PICKER_PAGE_SIZE
    if more:
        page.pop()
    parent = os.path.dirname(base)
    return {
        "path": base, "parent": parent if parent != base else None,
        "dirs": [{"name": name, "path": os.path.join(base, name)} for name in page],
        "next_after": page[-1] if more else None, "skipped": skipped,
    }


def browse_workspace(
    cwd: str, path: str, *, offset: int = 0, limit: int = 100,
    hidden: bool = False, revision: str | None = None,
    confine_to_cwd: bool = True,
) -> dict:
    start = os.path.realpath(cwd)
    root = start if confine_to_cwd else os.path.abspath(os.sep)
    candidate = os.path.abspath(os.path.join(start, os.path.expanduser(path or ".")))
    if not _wire_path(candidate) or not _wire_path(root):
        raise ValueError("无法显示此目录路径")
    if os.path.commonpath([root, candidate]) != root:
        raise ValueError("请选择当前会话目录内的文件或文件夹")
    parts = Path(os.path.relpath(candidate, root)).parts
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open(root, flags)
    try:
        for index, part in enumerate(parts):
            info = os.stat(part, dir_fd=fd, follow_symlinks=False)
            if stat.S_ISREG(info.st_mode) and index == len(parts) - 1:
                return {"root": root, "path": candidate, "kind": "file"}
            if not stat.S_ISDIR(info.st_mode):
                raise ValueError("不支持打开符号链接或特殊文件")
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        info = os.fstat(fd)
        current_revision = f"{info.st_dev}:{info.st_ino}:{info.st_mtime_ns}"
        if offset and revision != current_revision:
            raise ValueError("目录已变化，请刷新后重新查看")
        entries = []
        scanned = skipped = 0
        with os.scandir(fd) as iterator:
            for entry in iterator:
                scanned += 1
                if scanned > MAX_DIRECTORY_ENTRIES:
                    raise ValueError("目录条目过多，请输入更具体的子目录路径")
                if not hidden and entry.name.startswith("."):
                    continue
                item_path = os.path.join(candidate, entry.name)
                if not _wire_path(item_path) or len(entry.name) > 1024:
                    skipped += 1
                    continue
                try:
                    kind = ("directory" if entry.is_dir(follow_symlinks=False)
                            else "file" if entry.is_file(follow_symlinks=False)
                            else "unsupported")
                except OSError:
                    skipped += 1
                    continue
                entries.append({"name": entry.name, "path": item_path, "kind": kind})
        entries.sort(key=lambda entry: (
            entry["kind"] != "directory", entry["name"].casefold(), entry["name"]))
        return {
            "root": root, "path": candidate, "kind": "directory",
            "parent": os.path.dirname(candidate) if candidate != root else None,
            "entries": entries[offset:offset + limit],
            "revision": current_revision, "skipped": skipped,
            "next_offset": offset + limit if offset + limit < len(entries) else None,
        }
    finally:
        os.close(fd)
