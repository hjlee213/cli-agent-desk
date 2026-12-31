"""The desk-cli settings screen: a short list of values, each saved to config.json as it is changed.

``desk-cli --settings`` runs it on the terminal it is given. The desk opens it in a tmux popup, from the ``,`` key or the
Set button (``App._open_settings``). It reads keys and clicks itself. The desk's panes pick the saved values up from
config.json without a restart (``App._sync_settings``); the layout waits for the next start.
"""

from __future__ import annotations

import codecs
import os
import select
import sys
import termios
import tty
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from .app import ENTER_SCREEN, LEAVE_SCREEN, REFRESH_SECONDS, SETTINGS_POPUP_SIZE
from .desk import ACCENTS, DEFAULT_ACCENT, LAYOUT_BOTTOM, LAYOUT_COLUMNS, read_settings, resolve_default_provider, write_config
from .keys import MOUSE_OFF, MOUSE_ON, MouseEvent, incomplete_tail, tokenize_keys
from .tmux_launcher import IDLE_CAP, IDLE_TTL_MINUTES
from .ui import DIM, REVERSE, YELLOW, Row, _line, _text, emit, fit_line

ITEMS = (  # (config.json key, label), in screen order
    ("layout", "Layout"),
    ("interval", "Refresh"),
    ("mascot", "Mascot"),
    ("accent", "Accent"),
    ("default_provider", "New provider"),
    ("idle_ttl", "Idle reclaim"),
    ("idle_cap", "Idle cap"),
)
LAYOUTS = (LAYOUT_BOTTOM, LAYOUT_COLUMNS)
INTERVALS = (15, 30, 60, 120, 300)  # seconds
IDLE_TTLS = (0, 1, 2, 5, 10, 30)  # minutes; 0 leaves the age rule off
IDLE_CAPS = (0, 2, 4, 8, 12)
HINT = "↑/↓ Move  Enter Change  Esc Close"


def current_values(config_dir: Path, installed: Sequence[str]) -> dict[str, object]:
    """The values the screen shows: the saved ones, else the ones the desk would start with."""
    saved = read_settings(config_dir)
    return {
        "layout": saved.layout or LAYOUT_BOTTOM,
        "interval": REFRESH_SECONDS if saved.interval is None else saved.interval,
        "mascot": saved.mascot is not False,
        "accent": saved.accent or DEFAULT_ACCENT,
        "default_provider": resolve_default_provider(None, installed, config_dir),
        "idle_ttl": IDLE_TTL_MINUTES if saved.idle_ttl is None else saved.idle_ttl,
        "idle_cap": IDLE_CAP if saved.idle_cap is None else saved.idle_cap,
    }


def _options(key: str, installed: Sequence[str]) -> tuple[object, ...]:
    return {
        "layout": LAYOUTS,
        "interval": INTERVALS,
        "mascot": (True, False),
        "accent": tuple(ACCENTS),
        "default_provider": tuple(installed),
        "idle_ttl": IDLE_TTLS,
        "idle_cap": IDLE_CAPS,
    }[key]


def value_text(key: str, value: object) -> str:
    if key == "layout":
        return "bottom" if value == LAYOUT_BOTTOM else "columns"
    if key == "interval":
        return f"{value:g} s"
    if key == "mascot":
        return "on" if value else "off"
    if key == "accent":
        return f"■ {value}"
    if key == "idle_ttl":
        return "never by age" if value == 0 else f"{value:g} min"
    return str(value)


def _note(key: str, values: dict[str, object]) -> str:
    if key == "layout":
        return "next start"
    if key == "mascot" and values["layout"] == LAYOUT_BOTTOM:
        return "columns only"  # the bottom strip has no mascot
    return ""


def _saved_message(key: str, label: str, value: object, aside: Path | None) -> str:
    if aside is not None:
        return f"config.json was unreadable: kept as {aside.name}"
    if key == "layout":
        return "layout: applies at desk-cli --restart"
    if key == "default_provider":
        return f"new conversations start with {value}"
    return f"{label}: saved"


@dataclass
class SettingsScreen:
    """What the popup edits. ``cursor`` is the highlighted row; ``message`` is the line under the list."""

    config_dir: Path
    installed: tuple[str, ...]
    cursor: int = 0
    message: str = ""

    def values(self) -> dict[str, object]:
        return current_values(self.config_dir, self.installed)

    def move(self, step: int) -> None:
        self.cursor = min(max(0, self.cursor + step), len(ITEMS) - 1)

    def change(self, step: int) -> None:
        """Step the highlighted value ``step`` places through its options (wrapping), and save it."""
        key, label = ITEMS[self.cursor]
        options = list(_options(key, self.installed))
        current = self.values()[key]
        if current not in options:
            options.append(current)  # a value set by hand is kept as one of the choices
        if len(options) < 2:
            self.message = f"{label}: only {current} is installed"
            return
        new = options[(options.index(current) + step) % len(options)]
        try:
            aside = write_config(self.config_dir, {key: new})
        except OSError as exc:
            self.message = f"could not save: {exc.strerror or exc}"
            return
        self.message = _saved_message(key, label, new, aside)


def screen_rows(screen: SettingsScreen) -> list[Row]:
    values = screen.values()
    rows: list[Row] = []
    for index, (key, label) in enumerate(ITEMS):
        value = values[key]
        codes = ACCENTS[str(value)][0] if key == "accent" else ""  # the name is drawn in its own colour
        segs = [(f"{label:<13}", ""), (value_text(key, value), codes)]
        note = _note(key, values)
        if note:
            segs.append((f"  {note}", DIM))
        rows.append(_line(segs, REVERSE if index == screen.cursor else ""))
    rows.append(_text(""))
    rows.append(_text(HINT, DIM))
    rows.append(_text(screen.message, YELLOW if screen.message else DIM))
    return rows


def render_settings(screen: SettingsScreen, cols: int, rows: int) -> str:
    """One frame of ``rows`` lines, none wider than ``cols``."""
    lines = [emit(fit_line(segs, cols, base)) for segs, base in screen_rows(screen)]
    return "\n".join(lines[:rows])


def row_index(y: int) -> int | None:
    """The settings row at 0-based row ``y`` of the frame, or None below the list."""
    return y if 0 <= y < len(ITEMS) else None


def _size(fd: int) -> tuple[int, int]:
    try:
        size = os.get_terminal_size(fd)
    except OSError:
        return SETTINGS_POPUP_SIZE
    return size.columns, size.lines


def run_settings(config_dir: Path, installed: Sequence[str]) -> int:
    """Show the screen on the terminal until Esc, q or Ctrl+C. Returns 0."""
    fd = sys.stdin.fileno()
    saved = termios.tcgetattr(fd)
    tty.setraw(fd)
    sys.stdout.write(ENTER_SCREEN + MOUSE_ON + "\x1b[2J")
    try:
        _event_loop(fd, SettingsScreen(config_dir, tuple(installed)))
    finally:
        sys.stdout.write(MOUSE_OFF + LEAVE_SCREEN)
        sys.stdout.flush()
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)
    return 0


def _event_loop(fd: int, screen: SettingsScreen) -> None:
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    pending = ""
    last = ""
    while True:
        cols, rows = _size(fd)
        frame = render_settings(screen, cols, rows)
        if frame != last:
            last = frame
            sys.stdout.write("\x1b[H" + "\x1b[K\r\n".join(frame.split("\n")) + "\x1b[K\x1b[J")
            sys.stdout.flush()
        if not select.select([fd], [], [], 1.0)[0]:
            continue
        data = os.read(fd, 256)
        if not data:
            return
        text = pending + decoder.decode(data)
        cut = incomplete_tail(text)
        pending = text[cut:]
        for key in tokenize_keys(text[:cut]):
            if isinstance(key, MouseEvent):
                index = row_index(key.row - 1)
                if key.is_left_press and index is not None:
                    screen.cursor = index
                    screen.change(1)
            elif key in ("esc", "q", "\x03"):
                return
            elif key in ("up", "k"):
                screen.move(-1)
            elif key in ("down", "j"):
                screen.move(1)
            elif key in ("\r", "\n", " ", "right", "l"):
                screen.change(1)
            elif key in ("left", "h"):
                screen.change(-1)
