"""The shortcut help: the keys of the desk, in tabs.

F1 opens it in a tmux popup over the desk (``tmux_launcher._bind_toggles`` binds it on every desk server). The popup runs
``desk-cli --shortcuts`` on the terminal it is given; that works out the focused pane (``tmux_launcher.focused_pane_role``) and
opens on that pane's tab. The settings screen's Help row, and F1 inside it, open the same help on the List tab; closing it returns
to the settings. The F1-F4 keys at the top are the desk's own, shown on every tab. A click on a tab, the arrows or h/l, Tab and the
digits 1-5 switch tabs. Esc, q, F1, Ctrl+C or a click elsewhere close it; the wheel, the arrows or j/k and Space scroll it.

Each list follows the code that handles the key: ``App._handle_key`` and its helpers for the panes and the pickers,
``folder_browser.py`` for the folder browser, and the root bindings of ``tmux_launcher`` (``_bind_toggles``,
``_configure_copy_mode``) for the agent's pane. A key is listed only where the code handles it. The agent's own keys are never
listed.
"""

from __future__ import annotations

import codecs
import os
import select
import sys
import termios
import textwrap
import tty
from dataclasses import dataclass, field

from .folder_browser import ENTER_SCREEN, LEAVE_SCREEN
from .keys import MOUSE_OFF, MOUSE_ON, MouseEvent, incomplete_tail, tokenize_keys
from .ui import BOLD, DIM, REVERSE, display_width, emit, fit_line

LEFT, CENTER, SELECTORS, RIGHT, CLI = "left", "center", "selectors", "right", "cli"  # the tabs: a pane's role, or the pickers
TAB_ROLES = (LEFT, CENTER, SELECTORS, RIGHT, CLI)  # the tab bar, left to right
TAB_LABELS = {LEFT: "List", CENTER: "Viewer", SELECTORS: "Selectors", RIGHT: "Context", CLI: "Agent"}
PINNED_KEYS = (("F1", "Help"), ("F2", "List"), ("F3", "Context"), ("F4", "Zen"))  # the desk's keys, shown on every tab
FOOTER_HINTS = ("←/→ or click a tab", "↑/↓ scroll", "Esc, q, F1 or click: close")
KEY_COLUMN_MAX = 16
KEY_GAP = 2
MIN_DESC_WIDTH = 8  # narrower than this, a row stacks its description under its key
WHEEL_LINES = 3
TAB_DIGITS = "12345"

Row = list[tuple[str, str]]  # one text row of the popup: styled segments

DESK_KEYS = (  # the desk's keys in the desk panes: App._handle_key checks them before the pane's own keys
    ("F2  Alt+1", "Show or hide the conversation list"),
    ("F3  Alt+2", "Show or hide the context pane"),
    ("F4  Alt+0", "Zen: hide both side panes, or show both"),
    ("F8", "Shell in the conversation's folder, in place of the context pane; F8 again hides it and brings the context back"),
    (",", "Settings: layout, refresh, accent and more"),
    ("m", "Mouse on or off; when on, Shift+drag selects text"),
    ("Ctrl+C", "Detach this desk; the agents keep running"),
)
LIST_KEYS = (  # the conversation list: App._handle_key (list mode)
    ("↑/↓  k/j", "Move through the list"),
    ("Enter", "Open the selected conversation (viewer desk: resume it)"),
    ("n", "Start a new conversation"),
    ("N", "Agent for new conversations, when several are installed"),
    ("o", "Open it in a new terminal window (needs xfce4-terminal)"),
    ("←/→  p", "Previous / next workspace"),
    ("/", "Filter by title; Enter also searches the message text; Esc clears"),
    ("P", "Pin or unpin the selected conversation"),
    ("r", "Refresh now, and fetch the current quota (at most every 30 s)"),
    ("Click", "Select a row (viewer desk: show its transcript)"),
    ("Double-click", "Open the row (viewer desk: resume it)"),
    ("Click New", "Start a new conversation (the first row)"),
    ("Click mark", "Pin or unpin: the mark at a row's left edge"),
    ("Click [Set]", "Open settings"),
    ("Click [>_]", "Shell panel, or hide it (the same as F8): here, unless the context pane is hidden"),
    ("Click «", "Hide the conversation list"),
    ("Wheel", "Scroll the list"),
)
LIST_RESIZE_KEYS = (("[ ]", "Narrow or widen this pane by one step"), ("=", "Reset all pane widths"))
SELECTOR_KEYS = (  # the workspace picker (w) and the agents filter (f): App._handle_dropdown_key takes every key while open
    ("w", "Open the workspace picker from the list; w or Esc closes it"),
    ("↑/↓  k/j", "Move through the workspaces"),
    ("Enter", "Pick the highlighted workspace"),
    ("/", "Search the workspaces: typing filters, Enter picks; Esc clears the text, then Esc closes"),
    ("a", "Add a folder: opens the folder browser (below)"),
    ("d  x", "Remove the highlighted folder you added"),
    ("h", "Hide the highlighted workspace"),
    ("H", "Show the hidden workspaces: h unhides one, Esc goes back"),
    ("f", "Agents filter, when several are installed: Space or Enter toggles one; Esc or f closes"),
    ("Click box", "The Workspace or Agents box in the list's header: open its picker"),
)
FOLDER_KEYS = (  # the folder browser (folder_browser.py), opened by a in the picker: a popup of its own
    ("↑/↓  k/j", "Move through the folders"),
    ("Enter  → l", "Open the highlighted folder; the .. row goes up"),
    ("←  h  Backspace", "Up one level"),
    ("a", "Add the folder on screen as a workspace, then close"),
    (".", "Show or hide the hidden folders"),
    ("/", "Type a path: Tab completes it, Enter goes there, Esc stops typing"),
    ("Esc  q  Ctrl+C", "Close without adding"),
    ("Click", "Top row: Up, Add this folder, Hidden. Path row: type a path. A folder row: open it"),
    ("Wheel", "Scroll the folder list"),
)
VIEWER_RESIZE_KEYS = (("=", "Reset all pane widths"),)
VIEWER_KEYS = (  # the transcript viewer: App._handle_viewer_key (centre mode)
    ("Enter", "Resume this conversation here (starts its agent)"),
    ("n", "Start a new conversation here"),
    ("↑/↓  k/j", "Scroll the transcript one line"),
    ("K/J", "Scroll it five lines up / down"),
    ("r", "Refresh now, and fetch the current quota (at most every 30 s)"),
    ("Click bar", "Resume: click the [ Resume ] bar"),
    ("Wheel", "Scroll the transcript"),
)
CONTEXT_KEYS = (  # the context pane: App._handle_key (right mode) and its mouse hits
    ("r", "Refresh now, and fetch the current quota (at most every 30 s)"),
    ("Click", "Refresh now: the Refresh row, or the quota in the bottom strip (its row, or the quota part of a one-row strip)"),
    ("Click [>_]", "Shell panel, or hide it (the same as F8): here, unless the list pane is hidden"),
    ("Click [Set]", "Open settings: here, when the list pane is hidden"),
)
CONTEXT_RESIZE_KEYS = (
    ("[ ]", "Narrow or widen this pane (bottom layout: use [ ] in the sidebar)"),
    ("=", "Reset all pane widths"),
)
CLI_NOTE = "The agent runs in this pane and takes its own keys. The desk adds these:"
CLI_KEYS = (  # the agent's pane: root bindings of tmux_launcher and the copy-mode table of _configure_copy_mode
    ("F2  F3  F4", "Show or hide the sidebar, the context pane, or both (zen)"),
    ("F8", "Show or hide the shell panel beside the centre"),
    ("Alt+1/2/0", "The same as F2, F3 and F4"),
    ("F6  Alt+3", "Touch mode: drag selects and copies, or drags scroll (the message says which)"),
    ("Ctrl+C", "Goes to the agent. In scroll view it copies the selection, or leaves the view"),
    ("Ctrl+B d", "Detach the desk; its agents keep running"),
    ("Drag", "Select text, copied when you let go (touch mode: scroll)"),
    ("Double/triple", "Select and copy a word / a line"),
    ("Wheel", "Scroll back through the output"),
    ("Scrollbar", "Drag the bar at the right edge to scroll"),
    ("Enter  y", "In scroll view: copy the selection and leave it"),
    ("Status bar", "Click a hidden side pane's button to show it again"),
)

TAB_SECTIONS = {  # tab -> its headed lists
    LEFT: (("Conversation list", LIST_KEYS + LIST_RESIZE_KEYS), ("Every desk pane", DESK_KEYS)),
    CENTER: (("Transcript viewer", VIEWER_KEYS + VIEWER_RESIZE_KEYS), ("Every desk pane", DESK_KEYS)),
    SELECTORS: (("Workspace and Agents pickers", SELECTOR_KEYS), ("Folder browser (opened with a)", FOLDER_KEYS)),
    RIGHT: (("Context pane", CONTEXT_KEYS + CONTEXT_RESIZE_KEYS), ("Every desk pane", DESK_KEYS)),
    CLI: (("Agent pane", CLI_KEYS),),
}
TAB_NOTES = {CLI: CLI_NOTE}  # a line under a tab's first heading


def tab_for(role: str) -> str:
    """The tab a pane's role opens on. An unknown role (no desk found, or the settings' Help row) opens the List tab."""
    return role if role in TAB_ROLES else LEFT


def _wrap(text: str, width: int) -> list[str]:
    return textwrap.wrap(text, width=max(1, width), break_long_words=True, break_on_hyphens=False) or [""]


def _key_width(rows: tuple[tuple[str, str], ...], cols: int) -> int:
    widest = max((len(keys) for keys, _desc in rows), default=0)
    return max(1, min(widest, KEY_COLUMN_MAX, max(4, cols // 3)))


def _row_lines(keys: str, desc: str, cols: int, key_width: int) -> list[str]:
    """One listed key as text lines: the keys in a left column, the description wrapped beside them."""
    if not keys:
        return _wrap(desc, cols)
    desc_width = cols - key_width - KEY_GAP
    if desc_width < MIN_DESC_WIDTH:  # a very narrow popup: the description goes under the keys
        return _wrap(keys, cols) + [f"  {line}" for line in _wrap(desc, cols - 2)]
    key_lines, desc_lines = _wrap(keys, key_width), _wrap(desc, desc_width)
    height = max(len(key_lines), len(desc_lines))
    key_lines += [""] * (height - len(key_lines))
    desc_lines += [""] * (height - len(desc_lines))
    return [f"{key:<{key_width}}{' ' * KEY_GAP}{text}".rstrip() for key, text in zip(key_lines, desc_lines)]


def tab_rows(tab: str, cols: int) -> list[Row]:
    """The lists of one tab, wrapped to ``cols``."""
    rows: list[Row] = []
    for index, (heading, listed) in enumerate(TAB_SECTIONS[tab]):
        if index:
            rows.append([("", "")])
        rows.append([(heading, BOLD)])
        if index == 0 and tab in TAB_NOTES:
            rows.extend([(text, DIM)] for text in _wrap(TAB_NOTES[tab], cols))
        key_width = _key_width(listed, cols)
        for keys, desc in listed:
            rows.extend([(text, "")] for text in _row_lines(keys, desc, cols, key_width))
    return rows


def _place(widths: list[int], cols: int, gap: int) -> list[list[tuple[int, int]]]:
    """Set items ``widths`` wide in lines ``cols`` wide, ``gap`` apart: for each line, (item, first column) per item on it.
    An item wider than a line gets a line of its own, and is cut when drawn."""
    lines: list[list[tuple[int, int]]] = []
    end = 0
    for index, width in enumerate(widths):
        if lines and end + gap + width <= cols:
            lines[-1].append((index, end + gap))
            end += gap + width
        else:
            lines.append([(index, 0)])
            end = width
    return lines


def _flow(items: list[Row], cols: int, gap: int) -> tuple[list[Row], list[tuple[int, int, int, int]]]:
    """``items`` set in lines ``cols`` wide. Returns the rows, and for each item (line, first column, column after, item)."""
    widths = [sum(display_width(text) for text, _codes in item) for item in items]
    rows: list[Row] = []
    places: list[tuple[int, int, int, int]] = []
    for line, placed in enumerate(_place(widths, cols, gap)):
        row: Row = []
        end = 0
        for index, start in placed:
            if start > end:
                row.append((" " * (start - end), ""))
            row.extend(items[index])
            end = start + widths[index]
            places.append((line, start, end, index))
        rows.append(row)
    return rows, places


def _head(tab: str, cols: int) -> tuple[list[Row], list[tuple[int, int, int, str]]]:
    """The pinned keys, then the tab bar. Also where each tab label is: (row, first column, column after, tab)."""
    pinned, _places = _flow([[(key, BOLD), (f" {label}", "")] for key, label in PINNED_KEYS], cols, KEY_GAP)
    labels = [[(f" {TAB_LABELS[each]} ", f"{BOLD};{REVERSE}" if each == tab else "")] for each in TAB_ROLES]
    bar, places = _flow(labels, cols, 1)
    hits = [(len(pinned) + line, start, end, TAB_ROLES[index]) for line, start, end, index in places]
    return [*pinned, *bar], hits


def _footer(cols: int) -> list[Row]:
    return _flow([[(hint, DIM)] for hint in FOOTER_HINTS], cols, KEY_GAP)[0]


@dataclass
class ShortcutsScreen:
    """What the popup shows: one tab, scrolled to ``offset``, in a ``cols`` x ``rows`` popup."""

    tab: str = LEFT
    cols: int = 80
    rows: int = 24
    offset: int = 0
    _lines: list[Row] = field(default_factory=list, repr=False)
    _lines_key: tuple[str, int] = field(default=("", -1), repr=False)

    def resize(self, cols: int, rows: int) -> None:
        self.cols, self.rows = max(1, cols), max(2, rows)
        self.clamp()

    def lines(self) -> list[Row]:
        """The rows of the current tab's lists, cached per tab and width."""
        if self._lines_key != (self.tab, self.cols):
            self._lines = tab_rows(self.tab, self.cols)
            self._lines_key = (self.tab, self.cols)
        return self._lines

    def body_rows(self) -> int:
        """The rows left for the lists once the pinned keys, the tab bar and the footer are drawn (at least one)."""
        head, _hits = _head(self.tab, self.cols)
        return max(1, self.rows - len(head) - len(_footer(self.cols)))

    def _max_offset(self) -> int:
        return max(0, len(self.lines()) - self.body_rows())

    def clamp(self) -> None:
        self.offset = min(max(0, self.offset), self._max_offset())

    def scroll(self, step: int) -> None:
        self.offset = min(max(0, self.offset + step), self._max_offset())

    def select(self, tab: str) -> None:
        if tab != self.tab:
            self.tab, self.offset = tab, 0

    def move_tab(self, step: int) -> None:
        index = min(max(0, TAB_ROLES.index(self.tab) + step), len(TAB_ROLES) - 1)
        self.select(TAB_ROLES[index])

    def tab_at(self, x: int, y: int) -> str | None:
        """The tab whose label is at 0-based column ``x`` and row ``y`` of the popup, or None."""
        _head_rows, hits = _head(self.tab, self.cols)
        for line, start, end, tab in hits:
            if line == y and start <= x < end:
                return tab
        return None

    def key(self, key: str) -> bool:
        """Apply one key. True when the help should close."""
        if key in ("esc", "q", "f1", "\x03"):
            return True
        if key in ("left", "h"):
            self.move_tab(-1)
        elif key in ("right", "l", "\t"):
            self.move_tab(1)
        elif len(key) == 1 and key in TAB_DIGITS and int(key) <= len(TAB_ROLES):
            self.select(TAB_ROLES[int(key) - 1])
        elif key in ("up", "k"):
            self.scroll(-1)
        elif key in ("down", "j"):
            self.scroll(1)
        elif key == " ":
            self.scroll(self.body_rows())
        return False

    def mouse(self, event: MouseEvent) -> bool:
        """The wheel scrolls; a click on a tab label switches to it; any other left click closes. True when it should close."""
        if event.is_wheel_up:
            self.scroll(-WHEEL_LINES)
        elif event.is_wheel_down:
            self.scroll(WHEEL_LINES)
        elif event.is_left_press:
            tab = self.tab_at(event.col - 1, event.row - 1)  # SGR columns and rows are 1-based
            if tab is None:
                return True
            self.select(tab)
        return False


def screen_rows(screen: ShortcutsScreen) -> list[Row]:
    """The rows of one frame: the pinned keys and the tab bar, the lists from the offset, then the footer."""
    head, _hits = _head(screen.tab, screen.cols)
    footer = _footer(screen.cols)
    count = screen.body_rows()
    body = screen.lines()[screen.offset:screen.offset + count]
    body += [[("", "")]] * (count - len(body))
    return [*head, *body, *footer]


def render_shortcuts(screen: ShortcutsScreen, cols: int, rows: int) -> str:
    """One frame of ``rows`` lines, none wider than ``cols``."""
    frame = [emit(fit_line(row, cols)) for row in screen_rows(screen)]
    return "\n".join(frame[:rows])


def _size(fd: int) -> tuple[int, int]:
    try:
        size = os.get_terminal_size(fd)
    except OSError:
        return 60, 20
    return size.columns, size.lines


def _event_loop(fd: int, screen: ShortcutsScreen) -> None:
    """Draw and read keys until the help closes. Frames repaint in place, so it also works inside the settings screen."""
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    pending = ""
    last = ""
    while True:
        cols, rows = _size(fd)
        screen.resize(cols, rows)
        frame = render_shortcuts(screen, cols, rows)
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
            closed = screen.mouse(key) if isinstance(key, MouseEvent) else screen.key(key)
            if closed:
                return


def run_shortcuts(role: str) -> int:
    """Show the help on the tab of ``role`` (``""`` gives the List tab) until it closes. Returns 0."""
    fd = sys.stdin.fileno()
    saved = termios.tcgetattr(fd)
    tty.setraw(fd)
    sys.stdout.write(ENTER_SCREEN + MOUSE_ON + "\x1b[2J")
    try:
        _event_loop(fd, ShortcutsScreen(tab=tab_for(role)))
    finally:
        sys.stdout.write(MOUSE_OFF + LEAVE_SCREEN)
        sys.stdout.flush()
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)
    return 0


def show_shortcuts(fd: int, role: str) -> None:
    """Show the help over the screen already on ``fd`` (the settings screen's Help row) until it closes."""
    _event_loop(fd, ShortcutsScreen(tab=tab_for(role)))
