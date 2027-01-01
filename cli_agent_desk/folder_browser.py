"""The folder browser: pick a folder on disk and add it as a workspace (``workspaces.json``).

``desk-cli --folder-browser [START]`` runs it on the terminal it is given. The desk opens it in a tmux popup
(``tmux_launcher.open_folder_browser``), the way the settings screen is opened. It lists folders only. Keys, the
mouse and touch move through them, and Tab completes a typed path. ``a`` (or the Add button) saves the folder on
screen with ``add_workspace`` and closes. Esc or q closes without saving. The sidebar re-reads workspaces.json on
its next refresh (``App.refresh_data``).
"""

from __future__ import annotations

import codecs
import os
import select
import sys
import termios
import tty
from dataclasses import dataclass, field
from pathlib import Path

from .keys import MOUSE_OFF, MOUSE_ON, MouseEvent, incomplete_tail, tokenize_keys
from .ui import (
    BOLD,
    DIM,
    REVERSE,
    SCROLL_THUMB,
    SCROLL_TRACK,
    YELLOW,
    Seg,
    _tail_fit,
    display_width,
    emit,
    fit_line,
    pad_width,
    sanitize,
    scroll_thumb,
)
from .workspace_store import (
    add_workspace,
    complete_directory,
    normalize_workspace_path,
    read_workspace_prefs,
    write_workspace_prefs,
)

FOLDER_POPUP_SIZE = (60, 20)  # columns and rows of the popup, border included (see tmux_launcher.open_folder_browser)
# The same sequences as app.ENTER_SCREEN and app.LEAVE_SCREEN; app imports tmux_launcher, which imports this module.
ENTER_SCREEN = "\x1b[?1049h\x1b[?25l"
LEAVE_SCREEN = "\x1b[?25h\x1b[?1049l"
HEADER_ROWS = 3  # the current folder, the buttons, the typed-path line
FOOTER_ROWS = 2  # the hint, the message
WHEEL_ROWS = 3  # rows the view moves per wheel notch
PARENT_LABEL = "../"
HINT = "↑/↓ Move  Enter Open  ← Up  a Add  . Hidden  / Path  Esc"
TYPING_HINT = "Type path  Tab Complete  Enter Go  Esc Clear"
RESULT_ADDED = "added"
RESULT_CANCELLED = "cancel"


@dataclass(frozen=True)
class Entry:
    """A row of the list: ``label`` is what is drawn, ``path`` where Enter goes."""

    label: str
    path: str
    parent: bool = False


def list_folders(path: str, show_hidden: bool) -> tuple[list[Entry], str]:
    """The subfolders of ``path`` sorted by name, and the error text when ``path`` cannot be read.

    Names that are not valid UTF-8 are left out: they can be neither drawn nor saved. Dotted names are left out
    unless ``show_hidden``. Symlinks count as folders when they point at one.
    """
    try:
        with os.scandir(path) as scan:
            names: list[str] = []
            for entry in scan:
                if not show_hidden and entry.name.startswith("."):
                    continue
                try:
                    if not entry.is_dir():
                        continue
                    entry.name.encode("utf-8")
                except (OSError, UnicodeEncodeError):
                    continue
                names.append(entry.name)
    except OSError as exc:
        return [], sanitize(exc.strerror or str(exc))
    names.sort(key=lambda name: (name.casefold(), name))
    return [Entry(label=sanitize(name), path=os.path.join(path, name)) for name in names], ""


@dataclass
class FolderBrowser:
    """What the popup shows. ``cursor`` is the highlighted row, ``offset`` the first row in view, ``text`` the typed path."""

    workspaces_path: Path
    path: str = os.path.abspath(os.sep)
    show_hidden: bool = False
    children: list[Entry] = field(default_factory=list)
    cursor: int = 0
    offset: int = 0
    cols: int = FOLDER_POPUP_SIZE[0]
    rows: int = FOLDER_POPUP_SIZE[1]
    typing: bool = False
    text: str = ""
    message: str = ""

    # ----- model -----------------------------------------------------------

    def entries(self) -> list[Entry]:
        """The parent row (not at the top of the file system) followed by the subfolders."""
        parent = os.path.dirname(self.path)
        rows = [Entry(label=PARENT_LABEL, path=parent, parent=True)] if parent != self.path else []
        return rows + self.children

    def list_height(self) -> int:
        return max(1, self.rows - HEADER_ROWS - FOOTER_ROWS)

    def resize(self, cols: int, rows: int) -> None:
        """A new terminal size, before each frame. The view only stays in range here; the wheel's position is kept."""
        self.cols, self.rows = cols, rows
        self.clamp()

    def go(self, path: str) -> bool:
        """Show the subfolders of ``path``. An unreadable folder is not entered: the message says why."""
        children, error = list_folders(path, self.show_hidden)
        if error:
            self.message = f"cannot open {sanitize(os.path.basename(path) or path)}: {error}"
            return False
        self.path, self.children = path, children
        self.cursor = self.offset = 0
        self.typing, self.text, self.message = False, "", ""
        return True

    def up(self) -> None:
        parent = os.path.dirname(self.path)
        if parent == self.path:
            self.message = "already at the top"
            return
        came_from = self.path
        if self.go(parent):  # the folder just left is highlighted, so going back down is one key
            for index, entry in enumerate(self.entries()):
                if entry.path == came_from:
                    self.cursor = index
            self.follow()

    def activate(self, index: int) -> None:
        entries = self.entries()
        if 0 <= index < len(entries):
            entry = entries[index]
            if entry.parent:
                self.up()
            else:
                self.go(entry.path)

    def toggle_hidden(self) -> None:
        self.show_hidden = not self.show_hidden
        children, error = list_folders(self.path, self.show_hidden)
        if error:
            self.message = f"cannot read this folder: {error}"
            return
        self.children = children
        self.cursor = self.offset = 0

    def save(self) -> bool:
        """Add the folder on screen to workspaces.json (``add_workspace``). False, with a message, when it cannot be saved."""
        try:
            prefs = read_workspace_prefs(self.workspaces_path)
            new, norm = add_workspace(prefs, self.path)
            if not norm:
                self.message = "nothing to add"
                return False
            write_workspace_prefs(new, self.workspaces_path)
        except OSError as exc:
            self.message = f"could not save: {sanitize(exc.strerror or str(exc))}"
            return False
        return True

    # ----- view position -----------------------------------------------------

    def _max_offset(self) -> int:
        return max(0, len(self.entries()) - self.list_height())

    def clamp(self) -> None:
        """Keep the cursor and the view's start inside the rows that exist."""
        self.cursor = min(max(0, self.cursor), max(0, len(self.entries()) - 1))
        self.offset = min(max(0, self.offset), self._max_offset())

    def follow(self) -> None:
        """After a key moves the cursor: bring its row into view."""
        self.clamp()
        height = self.list_height()
        if self.cursor < self.offset:
            self.offset = self.cursor
        elif self.cursor >= self.offset + height:
            self.offset = self.cursor - height + 1
        self.clamp()

    def move(self, step: int) -> None:
        self.cursor += step
        self.follow()

    def scroll(self, step: int) -> None:
        """The wheel moves the view; the cursor stays on its row."""
        self.offset = min(max(0, self.offset + step), self._max_offset())

    # ----- typed path --------------------------------------------------------

    def start_typing(self) -> None:
        self.typing = True
        self.text = self.path if self.path.endswith(os.sep) else self.path + os.sep
        self.message = ""

    def _go_typed(self) -> None:
        raw = self.text.strip()
        if not raw:
            self.typing = False
            return
        target = normalize_workspace_path(raw)
        if not os.path.isdir(target):
            self.message = f"not a folder: {sanitize(target)}"
            return
        self.go(target)

    def _type_key(self, key: str) -> None:
        if key == "esc":
            self.typing, self.text = False, ""
        elif key in ("\r", "\n"):
            self._go_typed()
        elif key == "\t":
            completed, matches = complete_directory(self.text)
            self.text = completed
            if not matches:
                self.message = "no matching folder"
            elif len(matches) > 1:
                shown = ", ".join(sanitize(name) for name in matches[:3]) + (", …" if len(matches) > 3 else "")
                self.message = f"{len(matches)} matches: {shown}"
        elif key in ("\x7f", "\x08"):
            self.text = self.text[:-1]
        elif key == "\x15":  # Ctrl+U clears the whole path
            self.text = ""
        elif key in ("up", "down"):
            self.move(-1 if key == "up" else 1)
        elif len(key) == 1 and key.isprintable():
            self.text += key

    # ----- input -------------------------------------------------------------

    def _button(self, action: str) -> str | None:
        if action == "up":
            self.up()
        elif action == "hidden":
            self.toggle_hidden()
        elif action == "add" and self.save():
            return RESULT_ADDED
        return None

    def key(self, key: str) -> str | None:
        """Handle one key. Returns RESULT_ADDED or RESULT_CANCELLED when the popup should close, else None."""
        self.message = ""
        if key == "\x03":
            return RESULT_CANCELLED
        if self.typing:
            self._type_key(key)
            return None
        if key in ("up", "k"):
            self.move(-1)
        elif key in ("down", "j"):
            self.move(1)
        elif key in ("\r", "\n", "right", "l"):
            self.activate(self.cursor)
        elif key in ("left", "h", "\x7f", "\x08"):
            self.up()
        elif key == "a":
            return RESULT_ADDED if self.save() else None
        elif key == ".":
            self.toggle_hidden()
        elif key == "/":
            self.start_typing()
        elif key in ("esc", "q"):
            return RESULT_CANCELLED
        return None

    def mouse(self, event: MouseEvent) -> str | None:
        self.message = ""
        if event.is_wheel_up:
            self.scroll(-WHEEL_ROWS)
        elif event.is_wheel_down:
            self.scroll(WHEEL_ROWS)
        elif event.is_left_press:
            return self.click(event.col - 1, event.row - 1)
        return None

    def click(self, x: int, y: int) -> str | None:
        """A left click at 0-based column ``x`` and row ``y`` of the popup."""
        if y == 1:
            for action, _label, start, end in self.buttons():
                if start <= x < end:
                    return self._button(action)
            return None
        if y == 2:
            if not self.typing:
                self.start_typing()
            return None
        if HEADER_ROWS <= y < self.rows - FOOTER_ROWS and x < self.cols - 1:  # the last column is the scrollbar
            index = self.offset + y - HEADER_ROWS
            if index < len(self.entries()):
                self.typing, self.text = False, ""
                self.cursor = index
                self.activate(index)
        return None

    # ----- drawing helpers -------------------------------------------------

    def buttons(self) -> list[tuple[str, str, int, int]]:
        """(action, label, first column, column after) of each button on row 1, left to right."""
        labels = [
            ("up", "[ Up ]"),
            ("add", "[ Add this folder ]"),
            ("hidden", f"[ Hidden: {'on' if self.show_hidden else 'off'} ]"),
        ]
        placed: list[tuple[str, str, int, int]] = []
        x = 1
        for action, label in labels:
            width = display_width(label)
            placed.append((action, label, x, x + width))
            x += width + 2
        return placed


def _scrollbar(total: int, offset: int, shown: int) -> list[str] | None:
    """One character per list row for the scrollbar; None while the whole list fits."""
    thumb = scroll_thumb(total, offset, shown)
    if thumb is None:
        return None
    top, length = thumb
    return [SCROLL_THUMB if top <= row < top + length else SCROLL_TRACK for row in range(shown)]


def screen_rows(screen: FolderBrowser, cols: int) -> list[list[Seg]]:
    """Segments of every row of the popup, in screen order."""
    entries = screen.entries()
    rows: list[list[Seg]] = []
    rows.append([(" " + _tail_fit(sanitize(screen.path), max(0, cols - 1)), BOLD)])

    buttons: list[Seg] = []
    cursor_x = 0
    for action, label, start, end in screen.buttons():
        buttons.append((" " * (start - cursor_x), ""))
        codes = BOLD if action == "add" else (DIM if action == "up" and os.path.dirname(screen.path) == screen.path else "")
        buttons.append((label, codes))
        cursor_x = end
    rows.append(buttons)

    if screen.typing:
        rows.append([(" Path: ", ""), (_tail_fit(screen.text + "_", max(0, cols - 8)), "")])
    else:
        rows.append([(" Path: ", DIM), ("/ to type a path", DIM)])

    height = screen.list_height()
    marks = _scrollbar(len(entries), screen.offset, height)
    for row in range(height):
        index = screen.offset + row
        bar = marks[row] if marks else " "
        if index < len(entries):
            entry = entries[index]
            label = entry.label if entry.parent else entry.label + "/"
            codes = REVERSE if index == screen.cursor else (DIM if entry.parent else "")
            rows.append([(pad_width(" " + label, max(0, cols - 1)), codes), (bar, DIM)])
        elif index == len(entries) and not screen.children:
            rows.append([(pad_width("  (no subfolders)", max(0, cols - 1)), DIM), (bar, DIM)])
        else:
            rows.append([(pad_width("", max(0, cols - 1)), ""), (bar, DIM)])

    rows.append([(TYPING_HINT if screen.typing else HINT, DIM)])
    rows.append([(sanitize(screen.message), YELLOW if screen.message else DIM)])
    return rows


def render_folder_browser(screen: FolderBrowser, cols: int, rows: int) -> str:
    """One frame of ``rows`` lines, none wider than ``cols``."""
    lines = [emit(fit_line(segs, cols)) for segs in screen_rows(screen, cols)]
    return "\n".join(lines[:rows])


def open_browser(workspaces_path: Path, start: str | None) -> FolderBrowser:
    """A browser that starts at ``start`` when it is a readable folder, else at HOME, else at the file system root."""
    screen = FolderBrowser(workspaces_path=workspaces_path)
    opened = False
    for candidate in (normalize_workspace_path(start or ""), os.path.expanduser("~"), os.path.abspath(os.sep)):
        if candidate and os.path.isdir(candidate) and screen.go(candidate):
            opened = True
            break
    if not opened:
        screen.path = os.path.abspath(os.sep)
    return screen


def _size(fd: int) -> tuple[int, int]:
    try:
        size = os.get_terminal_size(fd)
    except OSError:
        return FOLDER_POPUP_SIZE
    return size.columns, size.lines


def run_folder_browser(start: str | None, workspaces_path: Path) -> int:
    """Show the browser on the terminal until a folder is added or the browser is closed. Returns 0."""
    fd = sys.stdin.fileno()
    saved = termios.tcgetattr(fd)
    screen = open_browser(workspaces_path, start)
    tty.setraw(fd)
    sys.stdout.write(ENTER_SCREEN + MOUSE_ON + "\x1b[2J")
    try:
        _event_loop(fd, screen)
    finally:
        sys.stdout.write(MOUSE_OFF + LEAVE_SCREEN)
        sys.stdout.flush()
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)
    return 0


def _event_loop(fd: int, screen: FolderBrowser) -> None:
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    pending = ""
    last = ""
    while True:
        cols, rows = _size(fd)
        screen.resize(cols, rows)
        frame = render_folder_browser(screen, cols, rows)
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
            result = screen.mouse(key) if isinstance(key, MouseEvent) else screen.key(key)
            if result is not None:
                return
