"""Talking to `fleetixd`, or doing the work directly when we are already root.

Every privileged command takes the same path: if this process is root, act; if it
is not, ask the daemon. One function so the two never drift, and so an operator
cannot tell which happened except by the error when neither is possible.
"""

from __future__ import annotations

import json
import os
import socket
from pathlib import Path
from typing import Any

SOCKET = Path("/run/fleetix/fleetixd.sock")
TIMEOUT = 120.0


class Unreachable(Exception):
    """The daemon is not there, and we are not root either."""


def am_root() -> bool:
    return os.geteuid() == 0


def ask(request: dict[str, Any], path: Path = SOCKET, timeout: float = TIMEOUT) -> dict:
    """Send one request, read one reply.

    A failure to reach the socket is distinct from a refusal by the daemon: the
    first means this machine is not set up for unprivileged operation, the second
    means it is and the answer was no. They want different fixes, so they are
    different exceptions.
    """
    if not path.exists():
        raise Unreachable(
            f"{path} is not there — fleetixd is not installed, or not running. "
            "Run `fleetix init` as root, or run this command as root."
        )
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            sock.connect(str(path))
            sock.sendall((json.dumps(request) + "\n").encode("utf-8"))
            chunks = []
            while True:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                chunks.append(chunk)
                if chunks[-1].endswith(b"\n"):
                    break
    except PermissionError as exc:
        raise Unreachable(
            f"{path} refused the connection — membership of the operator group is "
            "what opens it, and a group joined in this session does not apply "
            "until the next login"
        ) from exc
    except OSError as exc:
        raise Unreachable(f"{path}: {exc}") from exc
    raw = b"".join(chunks).decode("utf-8").strip()
    if not raw:
        raise Unreachable(f"{path} closed without replying")
    return json.loads(raw)
