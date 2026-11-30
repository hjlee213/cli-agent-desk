"""Persisted pane widths (``layout.json``): side-pane sizes the user adjusted, kept across runs.

Reads are defensive: a missing, corrupt or wrongly typed file behaves like no
saved layout. Writes go through a temp file plus ``os.replace`` so a reader never
sees a half-written file.
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict, dataclass, replace
from pathlib import Path

DEFAULT_LAYOUT_PATH = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "agy-tui" / "layout.json"


@dataclass(frozen=True)
class SavedLayout:
    left_width: int | None = None  # tmux sidebar width in columns
    right_width: int | None = None  # tmux monitor width in columns
    left_delta: int = 0  # standalone: columns added to the default left width
    right_delta: int = 0  # standalone: columns added to the default right width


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
    )


def write_layout(layout: SavedLayout, path: Path = DEFAULT_LAYOUT_PATH) -> None:
    """Atomically replace the layout file (temp file in the same directory, then ``os.replace``)."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        "w", dir=str(target.parent), prefix=".layout-", suffix=".tmp", delete=False, encoding="utf-8"
    ) as handle:
        temp_name = handle.name
        try:
            json.dump(asdict(layout), handle, indent=2)
            handle.write("\n")
        except BaseException:
            handle.close()
            os.unlink(temp_name)
            raise
    try:
        os.replace(temp_name, target)
    except BaseException:
        os.unlink(temp_name)
        raise


def clear_layout(path: Path = DEFAULT_LAYOUT_PATH) -> None:
    """Forget every saved width and delta; a missing file is fine."""
    Path(path).unlink(missing_ok=True)


def with_widths(layout: SavedLayout, left_width: int | None, right_width: int | None) -> SavedLayout:
    return replace(layout, left_width=left_width, right_width=right_width)


def with_deltas(layout: SavedLayout, left_delta: int, right_delta: int) -> SavedLayout:
    return replace(layout, left_delta=left_delta, right_delta=right_delta)
