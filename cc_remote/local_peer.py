"""Same-account Unix socket checks shared by local control transports."""

import asyncio
import os
import socket
import struct
import sys


def same_user(writer: asyncio.StreamWriter) -> bool:
    sock = writer.get_extra_info("socket")
    if sys.platform == "darwin":
        # SOL_LOCAL / LOCAL_PEERCRED: xucred = version, uid, ngroups, groups.
        cred = sock.getsockopt(0, 1, 80)
        return struct.unpack_from("=I", cred, 4)[0] == os.getuid()
    cred = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
    return struct.unpack("3i", cred)[1] == os.getuid()
