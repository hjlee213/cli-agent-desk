"""Persisted pane widths (``layout.json``): side-pane sizes the user adjusted, kept across runs.

Reads are defensive: a missing, corrupt or wrongly typed file behaves like no
saved layout. Writes go through a temp file plus ``os.replace`` so a reader never
sees a half-written file.
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from ._storage import atomic_write_json
from .providers import Provider, get_provider


def default_layout_path(provider: Provider | None = None) -> Path:
    """``layout.json`` inside the provider's state directory (agy's by default)."""
    return (get_provider() if provider is None else provider).state_dir / "layout.json"


DEFAULT_LAYOUT_PATH = default_layout_path()


@dataclass(frozen=True)
class SavedLayout:
    left_width: int | None = None  # tmux sidebar width in columns
    right_width: int | None = None  # tmux monitor width in columns
    left_delta: int = 0  # standalone: columns added to the default left width
    right_delta: int = 0  # standalone: columns added to the default right width
    tool_width: int | None = None  # bottom layout: columns of the shell panel beside the centre


def _width(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return None
    return value


def _delta(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return value


def read_layout(path: Path = DEFAULT_LAYOUT_PATH) -> SavedLayout:
    """The saved layout, or ``SavedLayout()`` when the file is missing or unusable."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return SavedLayout()
    if not isinstance(data, dict):
        return SavedLayout()
    return SavedLayout(
        left_width=_width(data.get("left_width")),
        right_width=_width(data.get("right_width")),
        left_delta=_delta(data.get("left_delta")),
        right_delta=_delta(data.get("right_delta")),
        tool_width=_width(data.get("tool_width")),
    )


def write_layout(layout: SavedLayout, path: Path = DEFAULT_LAYOUT_PATH) -> None:
    """Atomically replace the layout file (see ``atomic_write_json``)."""
    # replace_fn=os.replace is looked up here, at call time, so tests can patch it.
    atomic_write_json(Path(path), asdict(layout), prefix=".layout-", replace_fn=os.replace)


def clear_layout(path: Path = DEFAULT_LAYOUT_PATH) -> None:
    """Forget every saved width and delta; a missing file is fine."""
    Path(path).unlink(missing_ok=True)


def with_widths(layout: SavedLayout, left_width: int | None, right_width: int | None) -> SavedLayout:
    return replace(layout, left_width=left_width, right_width=right_width)


def with_tool_width(layout: SavedLayout, tool_width: int | None) -> SavedLayout:
    return replace(layout, tool_width=tool_width)


def with_deltas(layout: SavedLayout, left_delta: int, right_delta: int) -> SavedLayout:
    return replace(layout, left_delta=left_delta, right_delta=right_delta)
