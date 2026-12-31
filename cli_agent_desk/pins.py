"""Pinned conversations: one file shared by every desk, so a pin holds wherever the conversation runs.

The file is ``<config dir>/cli-agent-desk/pins.json``: ``{"pins": [{"provider": ..., "conversation_id": ...}]}``.
A pin made while its desk runs also names that desk's tmux socket and server start time (``tmux_socket``,
``tmux_started``). Such a pin counts as unpinned once that server is gone or was started again; this is checked on
every read, so nothing has to be cleaned up at exit. A pin without those keys lasts ("always").
A missing, unreadable or malformed file pins nothing. Flipping a pin moves a malformed file aside to
``pins.json.corrupt-<time>`` before writing, so its contents survive; a file that cannot be read at all is left
alone and ``flip_pin`` raises OSError. Flips hold an ``flock`` on ``pins.json.lock``, so two desks flipping at
once do not overwrite each other's change.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path

from ._storage import APP_DIR, atomic_write_json, config_dir

try:
    import fcntl
except ImportError:  # not a Unix system: no lock, each write is still atomic
    fcntl = None  # type: ignore[assignment]

PINS_FILE = "pins.json"
PinKey = tuple[str, str]  # (provider name, conversation id)
SOCKET_KEY = "tmux_socket"  # the desk's tmux socket, for a pin that lasts while that desk runs
STARTED_KEY = "tmux_started"  # the start time (epoch seconds) of that tmux server when the pin was made


def pins_path(config: Path | None = None) -> Path:
    """The shared pins file under the user config directory (``XDG_CONFIG_HOME``, else ``~/.config``)."""
    return (config_dir() if config is None else config) / APP_DIR / PINS_FILE


def server_started(socket: str) -> int | None:
    """Start time (epoch seconds) of the tmux server on the private ``socket``; None when no server runs there.

    ``TMUX`` is dropped from the environment, so a desk that runs inside tmux still asks the server named by the socket.
    """
    env = {key: value for key, value in os.environ.items() if key != "TMUX"}
    try:
        proc = subprocess.run(["tmux", "-L", socket, "display-message", "-p", "#{start_time}"], capture_output=True,
                              text=True, check=False, env=env, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    text = proc.stdout.strip()
    return int(text) if proc.returncode == 0 and text.isdigit() else None


def _parse(raw: bytes) -> dict[PinKey, dict[str, object]]:
    """The pins in ``raw``, each entry as written, keyed by (provider, id). Raises ValueError when it is not a pins
    file; one malformed entry makes the whole file malformed."""
    data = json.loads(raw.decode("utf-8"))
    entries = data.get("pins") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        raise ValueError("no pins list")
    pins: dict[PinKey, dict[str, object]] = {}
    for entry in entries:
        provider = entry.get("provider") if isinstance(entry, dict) else None
        conv_id = entry.get("conversation_id") if isinstance(entry, dict) else None
        if not isinstance(provider, str) or not isinstance(conv_id, str) or not conv_id:
            raise ValueError(f"malformed pin entry: {entry!r}")
        if SOCKET_KEY in entry or STARTED_KEY in entry:
            socket, started = entry.get(SOCKET_KEY), entry.get(STARTED_KEY)
            if not (isinstance(socket, str) and socket and isinstance(started, int) and not isinstance(started, bool)):
                raise ValueError(f"malformed pin lifetime: {entry!r}")
        pins[(provider, conv_id)] = entry
    return pins


def _live_keys(entries: Mapping[PinKey, Mapping[str, object]]) -> set[PinKey]:
    """The pins that still hold: every pin without a server, and each pin whose server is still the one it was made under."""
    started: dict[str, int | None] = {}  # one probe per socket
    live: set[PinKey] = set()
    for key, entry in entries.items():
        socket = entry.get(SOCKET_KEY)
        if not isinstance(socket, str):
            live.add(key)
            continue
        if socket not in started:
            started[socket] = server_started(socket)
        if started[socket] == entry[STARTED_KEY]:
            live.add(key)
    return live


def load_pins(path: Path) -> frozenset[PinKey]:
    """The pinned (provider, conversation id) pairs in ``path`` that still hold. A missing, unreadable or malformed file pins nothing."""
    try:
        entries = _parse(path.read_bytes())
    except (OSError, ValueError):
        return frozenset()
    return frozenset(_live_keys(entries))


@contextmanager
def _locked(path: Path) -> Iterator[None]:
    """Hold an exclusive lock, kept in ``<path>.lock``, for a read-modify-write of ``path``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_name(path.name + ".lock"), "a", encoding="utf-8") as handle:
        if fcntl is not None:
            fcntl.flock(handle, fcntl.LOCK_EX)  # released when the handle closes
        yield


def _set_aside(path: Path) -> Path:
    """Rename a malformed pins file to a free ``pins.json.corrupt-<time>`` name and return the new name."""
    stamp = time.strftime("%Y%m%d%H%M%S")
    candidate = path.with_name(f"{path.name}.corrupt-{stamp}")
    count = 1
    while candidate.exists():
        candidate = path.with_name(f"{path.name}.corrupt-{stamp}-{count}")
        count += 1
    os.replace(path, candidate)
    return candidate


def flip_pin(path: Path, provider: str, conv_id: str, server: str | None = None) -> tuple[bool, Path | None]:
    """Pin or unpin (provider, conv_id) in ``path``. Returns (pinned now, where a malformed file was moved to or None).

    ``server`` is the tmux socket of the desk making the pin. The pin then lasts only while that server runs under the
    start time read here; None makes a pin that lasts. Pins that no longer hold are dropped when the file is written.

    Raises OSError when the file exists but cannot be read, or cannot be written, or when ``server`` names no running
    tmux server; an unreadable file is left as it was.
    """
    key = (provider, conv_id)
    started = None
    if server is not None:
        started = server_started(server)
        if started is None:
            raise OSError(f"no tmux server is running on socket {server!r}")
    with _locked(path):
        try:
            raw: bytes | None = path.read_bytes()
        except FileNotFoundError:
            raw = None
        entries: dict[PinKey, dict[str, object]] = {}
        moved = None
        if raw is not None:
            try:
                entries = _parse(raw)
            except ValueError:
                moved = _set_aside(path)  # keep the malformed bytes next to the new file
        live = _live_keys(entries)
        pinned = key not in live
        kept = {each: entries[each] for each in live if each != key}
        if pinned:
            pin: dict[str, object] = {"provider": provider, "conversation_id": conv_id}
            if server is not None:
                pin.update({SOCKET_KEY: server, STARTED_KEY: started})
            kept[key] = pin
        atomic_write_json(path, {"pins": [kept[each] for each in sorted(kept)]}, prefix=".pins-")
    return pinned, moved
