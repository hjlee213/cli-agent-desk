"""The desk-cli settings screen: a short list of values, each saved to config.json as it is changed.

``desk-cli --settings`` (or ``desk-claude --settings``, ``desk-agy --settings``) runs it on the terminal it is given. The desk
opens it in a tmux popup, from the ``,`` key or the Set button (``App._open_settings``). It reads keys and clicks itself. The
desk's panes pick the saved values up from config.json without a restart (``App._sync_settings``); the layout waits for the
next start. A single-provider desk has no provider choice, so it has no "New provider" row and its accent can be its own colour.
The two quota hook rows are not saved to config.json: they add or remove the statusLine hook in the CLI's settings.json
(``statusline.toggle_hook``), and show the state found there.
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

from .app import ENTER_SCREEN, LEAVE_SCREEN, REFRESH_SECONDS
from .data import WORKSPACE_SORTS
from .desk import (
    ACCENTS,
    BRAND_ACCENT,
    DEFAULT_ACCENT,
    DESK_CLI_NAME,
    LAYOUT_BOTTOM,
    LAYOUT_COLUMNS,
    PIN_LIFETIME_ALWAYS,
    PIN_LIFETIME_RUNNING,
    accent_colours,
    read_settings,
    resolve_default_provider,
    write_config,
)
from .keys import MOUSE_OFF, MOUSE_ON, MouseEvent, incomplete_tail, tokenize_keys
from .providers import get_provider
from .providers.base import UiLabels
from .shortcuts import LEFT, show_shortcuts
from .statusline import hook_state, toggle_hook
from .tmux_launcher import AUTO_EXIT_SECONDS, IDLE_CAP, IDLE_TTL_MINUTES
from .ui import DIM, REVERSE, YELLOW, Row, _line, _text, emit, fit_line

ITEMS = (  # (config.json key, label), in screen order: every row of desk-cli, see ``screen_items`` for the others
    ("layout", "Layout"),
    ("centre_margin", "Centre margin"),
    ("interval", "Refresh"),
    ("mascot", "Mascot"),
    ("accent", "Accent"),
    ("default_provider", "New provider"),
    ("idle_ttl", "Idle reclaim"),
    ("idle_cap", "Idle cap"),
    ("pin_lifetime", "Pin lifetime"),
    ("workspace_sort", "Workspace sort"),
    ("show_full_path", "Show full path"),
    ("scrollbar", "Scrollbar"),
    ("auto_exit", "Auto exit"),
    ("claude_quota", "Claude quota hook"),
    ("agy_quota", "agy quota hook"),
)
HOOK_ROWS = {"claude_quota": "claude", "agy_quota": "agy"}  # a row -> the provider whose CLI settings.json holds its statusLine
LABEL_WIDTH = 18  # the longest label, "Claude quota hook", and one space before its value
LAYOUTS = (LAYOUT_BOTTOM, LAYOUT_COLUMNS)
INTERVALS = (15, 30, 60, 120, 300)  # seconds
IDLE_TTLS = (0, 1, 2, 5, 10, 30)  # minutes; 0 leaves the age rule off
IDLE_CAPS = (0, 2, 4, 8, 12)
CENTRE_MARGINS = (0, 4, 8, 12, 16, 24)  # blank columns per side of the centre; 0 leaves them off
HINT = "↑/↓ Move  Enter Change  Esc Close"
HELP_LABEL = "Help"
HELP_VALUE = "[ Show shortcuts ]"  # the row under the settings: Enter, a click or F1 shows the shortcut help (shortcuts.py)
SETTINGS_FALLBACK_SIZE = (60, 30)  # columns and rows when the input is not a terminal (the popup itself is a share of the client)


def screen_items(installed: Sequence[str], single: bool = False) -> tuple[tuple[str, str], ...]:
    """The rows this desk shows, in order. A single-provider desk has no provider choice, so no "New provider" row.
    A quota hook row is shown only when its CLI is installed."""
    hidden = {"default_provider"} if single else set()
    hidden |= {key for key, name in HOOK_ROWS.items() if name not in installed}
    return tuple(item for item in ITEMS if item[0] not in hidden)


def current_values(config_dir: Path, installed: Sequence[str], single: bool = False) -> dict[str, object]:
    """The values the screen shows: the saved ones, else the ones the desk would start with. The quota hook rows show the
    state of their CLI's statusLine (``statusline.hook_state``), which is not in config.json."""
    saved = read_settings(config_dir)
    values: dict[str, object] = {
        "layout": saved.layout or LAYOUT_BOTTOM,
        "centre_margin": saved.centre_margin or 0,
        "interval": REFRESH_SECONDS if saved.interval is None else saved.interval,
        "mascot": saved.mascot is not False,
        "accent": saved.accent or (BRAND_ACCENT if single else DEFAULT_ACCENT),
        "default_provider": resolve_default_provider(None, installed, config_dir),
        "idle_ttl": IDLE_TTL_MINUTES if saved.idle_ttl is None else saved.idle_ttl,
        "idle_cap": IDLE_CAP if saved.idle_cap is None else saved.idle_cap,
        "pin_lifetime": saved.pin_lifetime or PIN_LIFETIME_ALWAYS,
        "workspace_sort": saved.workspace_sort or WORKSPACE_SORTS[0],
        "show_full_path": saved.show_full_path is True,
        "scrollbar": saved.scrollbar is not False,
        "auto_exit": saved.auto_exit is True,
    }
    values.update({key: hook_state(name) for key, name in HOOK_ROWS.items() if name in installed})
    return values


def _options(key: str, installed: Sequence[str], single: bool = False) -> tuple[object, ...]:
    return {
        "layout": LAYOUTS,
        "centre_margin": CENTRE_MARGINS,
        "interval": INTERVALS,
        "mascot": (True, False),
        "accent": (BRAND_ACCENT, *ACCENTS) if single else tuple(ACCENTS),
        "default_provider": tuple(installed),
        "idle_ttl": IDLE_TTLS,
        "idle_cap": IDLE_CAPS,
        "pin_lifetime": (PIN_LIFETIME_ALWAYS, PIN_LIFETIME_RUNNING),
        "workspace_sort": WORKSPACE_SORTS,
        "show_full_path": (True, False),
        "scrollbar": (True, False),
        "auto_exit": (True, False),
    }[key]


def value_text(key: str, value: object) -> str:
    if key == "layout":
        return "bottom" if value == LAYOUT_BOTTOM else "columns"
    if key == "centre_margin":
        return "off" if value == 0 else f"{value} cols"
    if key == "interval":
        return f"{value:g} s"
    if key in ("mascot", "show_full_path", "scrollbar", "auto_exit"):
        return "on" if value else "off"
    if key == "accent":
        return f"■ {value}"
    if key == "idle_ttl":
        return "never by age" if value == 0 else f"{value:g} min"
    if key == "pin_lifetime":
        return "while running" if value == PIN_LIFETIME_RUNNING else "always"
    return str(value)


def _note(key: str, values: dict[str, object]) -> str:
    if key == "layout":
        return "next start"
    if key == "mascot" and values["layout"] == LAYOUT_BOTTOM:
        return "columns only"  # the bottom strip has no mascot
    if key == "pin_lifetime":
        return "new pins only"  # a pin keeps the lifetime it was made with
    if key == "auto_exit" and values["auto_exit"]:
        return f"stops this desk after {AUTO_EXIT_SECONDS / 60:g} min with no input"
    return ""


def _saved_message(key: str, label: str, value: object, aside: Path | None, bin_name: str) -> str:
    if aside is not None:
        return f"config.json was unreadable: kept as {aside.name}"
    if key == "layout":
        return f"layout: applies at {bin_name} --restart"
    if key == "default_provider":
        return f"new conversations start with {value}"
    return f"{label}: saved"


@dataclass
class SettingsScreen:
    """What the popup edits. ``cursor`` is the highlighted row; ``message`` is the line under the list."""

    config_dir: Path
    installed: tuple[str, ...]
    single: bool = False  # a single-provider desk: see ``screen_items``
    cursor: int = 0
    message: str = ""

    def items(self) -> tuple[tuple[str, str], ...]:
        return screen_items(self.installed, self.single)

    def help_row(self) -> int:
        """Index of the Help row, the one after the last setting."""
        return len(self.items())

    def values(self) -> dict[str, object]:
        return current_values(self.config_dir, self.installed, self.single)

    def bin_name(self) -> str:
        """The launcher the user restarts for a restart-only setting."""
        return get_provider(self.installed[0]).bin_name if self.single else DESK_CLI_NAME

    def labels(self) -> UiLabels:
        """Labels of the first installed provider: the accent names are drawn in the colour they stand for."""
        return get_provider(self.installed[0]).labels

    def move(self, step: int) -> None:
        self.cursor = min(max(0, self.cursor + step), self.help_row())

    def change(self, step: int) -> None:
        """Step the highlighted value ``step`` places through its options (wrapping), and save it. The Help row has none."""
        if self.cursor >= self.help_row():
            return
        key, label = self.items()[self.cursor]
        if key in HOOK_ROWS:  # not in config.json: the CLI's own settings.json, toggled on or off
            self.message = f"{label}: {toggle_hook(HOOK_ROWS[key])}"
            return
        options = list(_options(key, self.installed, self.single))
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
        self.message = _saved_message(key, label, new, aside, self.bin_name())


def screen_rows(screen: SettingsScreen) -> list[Row]:
    values = screen.values()
    rows: list[Row] = []
    for index, (key, label) in enumerate(screen.items()):
        value = values[key]
        codes = accent_colours(str(value), screen.labels())[0] if key == "accent" else ""  # the name is drawn in its own colour
        segs = [(f"{label:<{LABEL_WIDTH}}", ""), (value_text(key, value), codes)]
        note = _note(key, values)
        if note:
            segs.append((f"  {note}", DIM))
        rows.append(_line(segs, REVERSE if index == screen.cursor else ""))
    rows.append(_line([(f"{HELP_LABEL:<{LABEL_WIDTH}}", ""), (HELP_VALUE, "")], REVERSE if screen.cursor == screen.help_row() else ""))
    rows.append(_text(""))
    rows.append(_text(HINT, DIM))
    rows.append(_text(screen.message, YELLOW if screen.message else DIM))
    return rows


def render_settings(screen: SettingsScreen, cols: int, rows: int) -> str:
    """One frame of ``rows`` lines, none wider than ``cols``."""
    lines = [emit(fit_line(segs, cols, base)) for segs, base in screen_rows(screen)]
    return "\n".join(lines[:rows])


def row_index(y: int, count: int = len(ITEMS)) -> int | None:
    """The settings row at 0-based row ``y`` of the frame, or None below the list of ``count`` rows."""
    return y if 0 <= y < count else None


def _size(fd: int) -> tuple[int, int]:
    try:
        size = os.get_terminal_size(fd)
    except OSError:
        return SETTINGS_FALLBACK_SIZE
    return size.columns, size.lines


def run_settings(config_dir: Path, installed: Sequence[str], single: bool = False) -> int:
    """Show the screen on the terminal until Esc, q or Ctrl+C. Returns 0."""
    fd = sys.stdin.fileno()
    saved = termios.tcgetattr(fd)
    tty.setraw(fd)
    sys.stdout.write(ENTER_SCREEN + MOUSE_ON + "\x1b[2J")
    try:
        _event_loop(fd, SettingsScreen(config_dir, tuple(installed), single))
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
                index = row_index(key.row - 1, screen.help_row() + 1)
                if key.is_left_press and index is not None:
                    screen.cursor = index
                    if index == screen.help_row():
                        show_shortcuts(fd, LEFT)
                        last = ""
                    else:
                        screen.change(1)
            elif key == "f1":
                show_shortcuts(fd, LEFT)
                last = ""
            elif key in ("esc", "q", "\x03"):
                return
            elif key in ("up", "k"):
                screen.move(-1)
            elif key in ("down", "j"):
                screen.move(1)
            elif key in ("\r", "\n", " ", "right", "l"):
                if screen.cursor == screen.help_row():
                    show_shortcuts(fd, LEFT)
                    last = ""
                else:
                    screen.change(1)
            elif key in ("left", "h"):
                screen.change(-1)
