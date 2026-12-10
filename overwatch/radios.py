"""Every radio at once (#26): what each radio pod and the web pods share.

Each scanner and Wi-Fi watch runs on every node with its radio (DaemonSets),
names itself by its node (NODE_NAME), and hashes addresses with one salt
from the overwatch-salt Secret (OVERWATCH_SALT), so the web pods can tell one
device heard by two radios from two devices without an address leaving a
radio's process. Without the salt each process draws its own, as before:
the radios still merge, but a device both hear counts twice.

A headless Service names every radio pod: `addresses` resolves it to one
address per pod (a plain Service gives its one cluster address, so a feed
with a single pod works the same way).
"""

from __future__ import annotations

import os
import socket
import urllib.parse
from collections.abc import Mapping


def salt(env: Mapping[str, str] = os.environ) -> bytes | None:
    """The shared salt, or None (each watch then draws its own)."""
    return env.get("OVERWATCH_SALT", "").encode() or None


def name(env: Mapping[str, str] = os.environ) -> str:
    """This radio's name: its node, or the host outside Kubernetes."""
    return env.get("NODE_NAME") or socket.gethostname()


def addresses(url: str) -> set[str] | None:
    """Every address the URL's host resolves to (one per pod behind a headless
    Service), or None when it can't be resolved now."""
    parts = urllib.parse.urlsplit(url)
    try:
        infos = socket.getaddrinfo(parts.hostname, parts.port or 80, type=socket.SOCK_STREAM)
    except OSError:  # not resolvable now: the caller keeps what it has and asks again
        return None
    return {info[4][0] for info in infos}


def at(url: str, address: str) -> str:
    """The URL with its host swapped for one of its addresses."""
    parts = urllib.parse.urlsplit(url)
    host = f"[{address}]" if ":" in address else address
    netloc = f"{host}:{parts.port}" if parts.port else host
    return urllib.parse.urlunsplit(parts._replace(netloc=netloc))
