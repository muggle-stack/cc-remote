"""Bound filesystem discovery independently of WebSocket connections and DNS.

Cancelling a to_thread() awaiter doesn't unblock openat(). Run each metadata
batch in its own process, retaining its slot until the process has been reaped.
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import signal
import sys

from cc_remote.log import logger
from cc_remote.viewer import load_sites
from cc_remote.viewer_home import HomePages
from cc_remote.viewer_pages import locate_pages, verify_page

log = logger("cc_remote.wrapper.viewer")
MAX_PROBES = 4
PROBE_TIMEOUT = 6.0  # Leave room for a reply before the Relay's 15s timeout.
_running: set[asyncio.Task] = set()
_ROOT = Path(__file__).resolve().parents[2]
_WORKER = (
    "import sys; sys.path.insert(0, sys.argv[1]); "
    "from cc_remote.wrapper.viewer_probe import _main; _main()"
)


class ProbeBusy(Exception):
    pass


def resource_sites(registry: Path, pages: HomePages | None):
    manual = load_sites(registry)
    return {**(pages.sites() if pages else {}), **manual}


def _main() -> None:
    # Backstop if the Wrapper itself is killed mid-probe.
    signal.alarm(int(PROBE_TIMEOUT) + 2)
    # Only the parent supplies registry locations. Never accept a root or a
    # publication descriptor from the wire. Paths go through stdin, not argv.
    registry, home, action, items = json.load(sys.stdin.buffer)
    registry = Path(registry)
    pages = None
    if home is not None:
        path, root, enabled = home
        pages = HomePages(Path(path), home=Path(root), enabled=enabled)
        if pages.home != Path(root):
            raise PermissionError("home directory changed")
    if action == "locate":
        locate = pages.locate if pages else locate_pages
        result = locate(registry, items)
    elif action == "verify":
        sites = resource_sites(registry, pages)
        result = []
        for entry in items:
            site = sites.get(entry["site_id"])
            if site is None:
                continue
            try:
                result.append({**verify_page(site, entry["entry"]), "publication": site.public()})
            except (OSError, ValueError):
                continue
    else:
        raise ValueError("invalid page operation")
    json.dump(result, sys.stdout)


def _finished(task: asyncio.Task) -> None:
    _running.discard(task)
    if not task.cancelled():
        task.exception()  # A timed-out caller may have already returned.


async def probe_pages(registry: Path, pages: HomePages | None, action: str, items: list) -> list[dict]:
    if not items:
        return []
    if len(_running) >= MAX_PROBES:
        raise ProbeBusy
    home = [str(pages.path), str(pages.home), pages.enabled] if pages else None
    payload = json.dumps([str(registry), home, action, items]).encode()
    loop = asyncio.get_running_loop()
    started = loop.time()
    proc = None
    stopped = False

    def stop():
        if proc is not None and proc.returncode is None:
            try:
                # Static listener inspection can have a short-lived child too.
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    async def run():
        nonlocal proc
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-I", "-B", "-c", _WORKER, str(_ROOT),
            env={key: os.environ[key] for key in ("HOME", "PATH", "LANG", "LC_CTYPE") if key in os.environ},
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, start_new_session=True,
        )
        try:
            if stopped:  # Cancellation raced subprocess creation.
                stop()
            output, _ = await proc.communicate(payload)
            if proc.returncode:
                raise RuntimeError("page probe failed")
            return json.loads(output)
        finally:
            if proc.returncode is None:
                stop()
                await proc.wait()

    # All callers run on the Wrapper event loop. A new Viewer connection
    # cannot reset this cap or inherit a previous connection's pending work.
    task = asyncio.create_task(run())
    _running.add(task)
    task.add_done_callback(_finished)
    try:
        async with asyncio.timeout(PROBE_TIMEOUT):
            return await asyncio.shield(task)
    except (TimeoutError, asyncio.CancelledError) as exc:
        stopped = True
        stop()
        elapsed_ms = round((loop.time() - started) * 1000)
        report = log.warning if isinstance(exc, TimeoutError) or elapsed_ms >= 1000 else log.debug
        report("Viewer page probe stopped", operation=action, count=len(items),
               reason=type(exc).__name__, elapsed_ms=elapsed_ms, pid=proc.pid if proc else None)
        # Never hold the Viewer connection open on an uninterruptible syscall.
        # The shielded task still owns its slot and reaps the child on exit.
        await asyncio.wait({task}, timeout=0.5)
        raise
