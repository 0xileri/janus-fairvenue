"""systemd notify protocol (READY, WATCHDOG, STATUS, STOPPING) with the standard library only.

Outside systemd (no ``NOTIFY_SOCKET``) every call is a no-op. It never raises: a failed
notification must not stop trading, and the watchdog restarts JANUS if pings stop.
"""

from __future__ import annotations

import os
import socket


def notify(message: str) -> bool:
    """Send one datagram such as ``"WATCHDOG=1\\nSTATUS=..."``. True if it was sent."""
    address = os.environ.get("NOTIFY_SOCKET")
    family = getattr(socket, "AF_UNIX", None)
    if not address or family is None:
        return False
    if address.startswith("@"):  # Abstract socket namespace.
        address = "\0" + address[1:]
    try:
        with socket.socket(family, socket.SOCK_DGRAM) as sock:
            sock.connect(address)
            sock.sendall(message.encode("utf-8", "replace"))
        return True
    except OSError:
        return False
