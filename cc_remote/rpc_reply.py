"""Lifetime of a single caller's local RPC reply."""

import asyncio


def release_reply(pending: dict, key: str | int, reply: asyncio.Future) -> None:
    """Retire only this call's reply, even if a retry reused its key."""
    if pending.get(key) is reply:
        del pending[key]
    if not reply.done():
        reply.cancel()
    elif not reply.cancelled():
        # The reader can fail the reply during a write. If the write then
        # fails or is cancelled, the caller never reaches await reply.
        reply.exception()
