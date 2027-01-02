"""Avoid reusing a just-written Linux inode timestamp as a file version."""
import sys
import time

# Matches CLOCK_REALTIME_COARSE in the Linux UAPI. Many local filesystems
# assign this exact same ctime to all writes in a single kernel clock tick.
_COARSE = getattr(time, "CLOCK_REALTIME_COARSE", 5) if sys.platform == "linux" else None


def settle_file_version(ctime_ns: int) -> None:
    """Read the contents only after the inode's timestamp tick has ended.

    This runs before acquiring a new snapshot, never per streaming chunk.
    The reader must still compare file identity again after reading.
    """
    if _COARSE is None:
        return
    if time.clock_gettime_ns(_COARSE) != ctime_ns:
        return
    deadline = time.monotonic() + 0.050
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ValueError("file timestamp has not settled")
        time.sleep(min(0.001, remaining))
        if time.clock_gettime_ns(_COARSE) != ctime_ns:
            return
