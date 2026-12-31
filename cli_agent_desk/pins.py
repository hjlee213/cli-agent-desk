"""Pinned conversations: one file shared by every desk, so a pin holds wherever the conversation runs.

The file is ``<config dir>/cli-agent-desk/pins.json``: ``{"pins": [{"provider": ..., "conversation_id": ...}]}``.
A missing, unreadable or malformed file pins nothing. Flipping a pin moves a malformed file aside to
``pins.json.corrupt-<time>`` before writing, so its contents survive; a file that cannot be read at all is left
alone and ``flip_pin`` raises OSError. Flips hold an ``flock`` on ``pins.json.lock``, so two desks flipping at
once do not overwrite each other's change.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from ._storage import APP_DIR, atomic_write_json, config_dir

try:
    import fcntl
except ImportError:  # not a Unix system: no lock, each write is still atomic
    fcntl = None  # type: ignore[assignment]

PINS_FILE = "pins.json"
PinKey = tuple[str, str]  # (provider name, conversation id)


def pins_path(config: Path | None = None) -> Path:
    """The shared pins file under the user config directory (``XDG_CONFIG_HOME``, else ``~/.config``)."""
    return (config_dir() if config is None else config) / APP_DIR / PINS_FILE


def _parse(raw: bytes) -> set[PinKey]:
    """The pins in ``raw``. Raises ValueError when it is not a pins file; one malformed entry makes the whole file malformed."""
    data = json.loads(raw.decode("utf-8"))
    entries = data.get("pins") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        raise ValueError("no pins list")
    keys: set[PinKey] = set()
    for entry in entries:
        provider = entry.get("provider") if isinstance(entry, dict) else None
        conv_id = entry.get("conversation_id") if isinstance(entry, dict) else None
        if not isinstance(provider, str) or not isinstance(conv_id, str) or not conv_id:
            raise ValueError(f"malformed pin entry: {entry!r}")
        keys.add((provider, conv_id))
    return keys


def load_pins(path: Path) -> frozenset[PinKey]:
    """The pinned (provider, conversation id) pairs in ``path``. A missing, unreadable or malformed file pins nothing."""
    try:
        return frozenset(_parse(path.read_bytes()))
    except (OSError, ValueError):
        return frozenset()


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


def flip_pin(path: Path, provider: str, conv_id: str) -> tuple[bool, Path | None]:
    """Pin or unpin (provider, conv_id) in ``path``. Returns (pinned now, where a malformed file was moved to or None).

    Raises OSError when the file exists but cannot be read, or cannot be written; an unreadable file is left as it was.
    """
    key = (provider, conv_id)
    with _locked(path):
        try:
            raw: bytes | None = path.read_bytes()
        except FileNotFoundError:
            raw = None
        keys: set[PinKey] = set()
        moved = None
        if raw is not None:
            try:
                keys = _parse(raw)
            except ValueError:
                moved = _set_aside(path)  # keep the malformed bytes next to the new file
        pinned = key not in keys
        keys ^= {key}
        atomic_write_json(path, {"pins": [{"provider": p, "conversation_id": c} for p, c in sorted(keys)]}, prefix=".pins-")
    return pinned, moved
