"""Pure stdlib ANSI renderer for the desk-agy panels.

Rendering and mouse hit-testing both read the same ``compute_geometry``
result, so a click can never land on a different region than the one drawn.
Frames are plain text with ``\\n`` separators and never touch the terminal,
so the layout can be checked directly in tests. Colours are the standard
16-colour SGR codes only (no hardcoded white or black), so light and dark
terminal themes both stay readable. The one exception is the provider accent (``UiLabels.accent_sgr``),
a 256-colour code that paints the chrome so each provider's workspace looks different.
The mascot blocks (``UiLabels.brand_art``) and the conversation meta-line ``GRAY`` are 256-colour codes too.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from . import __version__
from .data import (
    ALL_WORKSPACES,
    ContextStats,
    ConversationSummary,
    QuotaInfo,
    TranscriptMessage,
    filter_conversations,
    workspace_label,
    workspace_labels,
)
from .desk import BRAND_ACCENT, LAYOUT_BOTTOM, LAYOUT_COLUMNS
from .providers.agy import AGY_LABELS
from .providers.base import UiLabels

# Default wording that names the agent on screen. ViewState.labels carries the provider's own wording.
LABELS: UiLabels = AGY_LABELS

BOLD = "1"
DIM = "2"
GRAY = "38;5;245"  # the age and workspace under a conversation title; reads on light and dark backgrounds alike
AMBER = "38;5;178"  # a conversation waiting on the user; the 16-colour yellow is often a dull olive that reads as gray
REVERSE = "7"
RED = "31"
GREEN = "32"
YELLOW = "33"
CYAN = "36"  # no longer used for chrome; the accent comes from ``ViewState.labels.accent_sgr``

RESET = "\x1b[0m"
ELLIPSIS = "…"
HLINE = "─"
VLINE = "│"
PROVIDER_KEY = "f Agents"  # opens the Agents dropdown (the provider filter); shown in the footer only when the desk has several providers
NEXT_PROVIDER_KEY = "N Next provider"  # rotates the New row's provider; shown next to PROVIDER_KEY in a multi-provider desk
PIN_KEY = "P Pin"  # pins the selected conversation's pane; shown in the sidebar footer only when the desk can pin
NEW_PROVIDER_MARK = "▾"  # ends the New row's provider selector, which reads as a button
FOOTER_KEYS = (
    "↑/↓ Select  Tab Focus  ←/→ Workspace  w Menu  / Search  Enter Launch  "
    "o NewWin  n NewChat  m Mouse  r Refresh"
)
PANE_LEFT_KEYS = (
    "↑/↓ Select  Enter/dbl-click Switch centre  w Workspace  / Search  n New  [ ] Widths  = Reset  m Mouse  r Refresh"
)
PANE_LEFT_VIEWER_KEYS = (
    "↑/↓ Select  click View  Enter/dbl-click Resume  w Workspace  / Search  n New  [ ] Widths  = Reset  m Mouse  r Refresh"
)
PANE_RIGHT_KEYS = "r or click Refresh  [ ] Widths  = Reset  m Mouse"
SEARCH_KEYS = "Type to filter  Enter search text  Esc clear  ↑/↓ Select"
DROPDOWN_KEYS = "↑/↓ Move  Enter Apply  / Search  a Add  d Remove  h Hide  H Hidden  Esc/w Close"
DROPDOWN_SEARCH_KEYS = "Type to filter  ↑/↓ Move  Enter Apply  Esc Clear"
AGENTS_KEYS = "↑/↓ Move  Enter/Space Toggle  Esc/f Close"
DROPDOWN_ADD_KEYS = "Type path  Tab Complete  Enter Save  Esc Back"
DROPDOWN_HIDDEN_KEYS = "↑/↓ Move  Enter/h Unhide  Esc Back  w Close"
FOCUS_NAMES = {"list": "conversations", "center": "transcript", "right": "context"}
WIDE_LAYOUT_COLS = 95
TWO_PANEL_COLS = 60
RESIZE_STEP = 3  # columns per [ / ] press, both standalone and tmux
MIN_PANE_WIDTH = 20
PILL_WIDTH = 3  # the "[«]" / "[»]" collapse buttons drawn at the right edge of a pane header
RESUME_LABEL = "[ Resume ]"  # the viewer's bar: starts the CLI of the conversation it shows
VIEWER_HINT = "n new · ↑/↓ J/K scroll"
VIEWER_HINT_ROWS = 4  # the viewer shows its key hint under the Resume bar only from this many rows up
VIEWER_EMPTY = "No conversation selected. Pick one on the left, or press n for a new one."
BUTTON_ROW = 1  # the list panel's workspace button, under its title row; the workspace dropdown opens under it
AGENTS_ROW = 2  # the Agents row of a multi-provider desk, under the button, when no selector is open
BOX_MIN_ROWS = 4  # the shortest open selector box: its edges and one entry with its path line, plus the fixed rows (``_box_head``)
SCROLL_TRACK = "░"  # the scrollbar of an overflowing selector box, in its right-hand column; the thumb is the block
SCROLL_THUMB = "█"  # also the conversation list's scrollbar, in its right-hand column (``_list_bar``)
ADD_BUTTON = "[+ Add]"  # the search row's button at its right end: opens the add-path box
ADD_BOX_ROWS = 5  # the add-path box at its full height (see _add_box_height)
MARKER_COLS = 2  # the list marker and the space after it, at the start of a conversation's title line (the pin hit zone)
BRAND_W = 6  # columns of the mascot: three cells, each two columns wide (terminal cells are about twice as tall)
BOTTOM_WIDE_COLS = 100  # the bottom pane shows token counts from this many columns; narrower, it leaves them out
BOTTOM_ONE_ROW_COLS = 160  # from this many columns the conversation and every quota fit one row
BOTTOM_PILL = "[▼]"  # collapses the bottom pane (F3): the context column's pill points right, this one points down
SETTINGS_PILL = "[Set]"  # opens the settings screen (the , key): on the list pane's title row, or the context pane's when the list is hidden
TERMINAL_PILL = "[>_]"  # shows or hides the shell panel (F8): on the context pane's title row, or the list pane's when the context is hidden
TERMINAL_OPEN_PILL = "[>_\u00d7]"  # the same button while the shell panel is shown: the same click hides it
BUTTONS_MIN_WIDTH = (14, 28)  # the room a header row needs for one button, then for two; the first button listed is kept longest
BOTTOM_CTX_CELLS = 5  # cells of the context bar in the bottom pane

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

# A segment is (text, SGR parameters); a row is (segments, row-wide base style).
Seg = tuple[str, str]
Row = tuple[list[Seg], str]


@dataclass
class ViewState:
    """Everything the renderer needs; the app layer owns and mutates it."""

    conversations: list[ConversationSummary] = field(default_factory=list)
    workspaces: list[str] = field(default_factory=lambda: [ALL_WORKSPACES])
    workspace_index: int = 0
    selected: int = 0
    current_id: str | None = None  # conversation open in the centre pane, highlighted apart from the focus
    list_offset: int = 0
    list_follow: bool = True  # False after a wheel scroll: the list view moves on its own while the focus stays put
    transcript_scroll: int = 0
    focus: str = "list"  # list | center | right
    query: str = ""
    search_mode: bool = False
    body_hits: dict[tuple[str, str], str] = field(default_factory=dict)  # (provider, id) -> matching sentence, for ``body_query``
    body_query: str = ""  # the query the body search ran for (Enter); its hits stay until the query changes
    searching: bool = False  # a body search is running
    transcript_anchor: int | None = None  # viewer: index of the message to show at the top, consumed by the next render
    quota: QuotaInfo | None = None
    quota_hint: str = ""  # shown under the quota title while there is no quota data, e.g. the hook is not set up
    transcript: tuple[list[TranscriptMessage], ContextStats] | None = None
    message: str = ""
    refresh_in: int = 60
    interval: float = 60.0
    now: datetime | None = None
    dropdown_open: bool = False
    dropdown_cursor: int = 0
    dropdown_offset: int = 0
    dropdown_follow: bool = True  # False after a wheel scroll: the box view moves on its own while the highlight stays put
    dropdown_mode: str = "list"  # list | add | hidden | agents (the Agents dropdown under its row)
    workspace_input: str = ""  # the typed path while dropdown_mode is "add"
    added_workspaces: tuple[str, ...] = ()  # user-added folders, from the workspaces file
    hidden_workspaces: tuple[str, ...] = ()  # hidden workspaces, from the workspaces file
    mouse_enabled: bool = True
    pinned: ConversationSummary | None = None  # Right pane target from the tmux state file
    pinned_note: str = ""  # shown while the Right pane waits for a new conversation
    left_delta: int = 0  # columns added to the default left width (standalone 3-column layout)
    right_delta: int = 0  # columns added to the default right width (standalone 3-column layout)
    show_left: bool = True  # standalone: False collapses the sidebar and gives its columns to the centre
    show_right: bool = True  # standalone: False collapses the context monitor likewise
    labels: UiLabels = LABELS  # wording for the provider in use; set from the provider by the app layer
    bin_name: str = "desk-agy"  # launcher name in the top bar; set from the provider by the app layer
    current_provider: str = ""  # provider of ``current_id``
    new_provider: str = ""  # provider a New row starts a session with
    provider_filter: tuple[str, ...] = ()  # providers picked in the Agents dropdown; see ``selected_providers``
    show_full_path: bool = False  # the workspace dropdown shows each workspace's full path under its name
    scrollbar: bool = True  # the workspace dropdown and the conversation list draw a scrollbar while they overflow
    workspace_query: str = ""  # the workspace dropdown's search text: matches the shown name and the full path
    workspace_search: bool = False  # the search text takes the keys (after ``/`` or a click on its row)
    workspace_sort: str = "recent"  # order of the workspace list: WORKSPACE_SORTS, from config.json
    desk_providers: tuple[str, ...] = ()  # providers the desk shows, in order; empty for a single-provider desk
    quotas: dict[str, QuotaInfo | None] = field(default_factory=dict)  # quota of every provider of the desk
    quota_hints: dict[str, str] = field(default_factory=dict)  # why a provider's quota block is empty
    provider_labels: dict[str, UiLabels] = field(default_factory=dict)  # wording of every provider of the desk
    pinning: bool = False  # a conversation can be pinned (its marker, or P); every desk with a profile
    viewer: bool = False  # a click on a conversation shows it, a double click resumes it; every desk with a profile
    pinned_keys: frozenset[tuple[str, str]] = frozenset()  # (provider, conversation id) pairs pinned in the shared pins file
    layout: str = LAYOUT_COLUMNS  # LAYOUT_BOTTOM: the right pane is a full-width strip under the others (see _bottom_rows)
    accent: str = BRAND_ACCENT  # name of the chrome accent (desk.ACCENTS, or the provider's own); ``labels`` carries its colours
    mascot: bool = True  # the Right pane draws the provider mascot (columns layout only)
    settings_button: bool = False  # the settings screen is offered (a desk with a profile); where it sits: settings_home
    terminal_button: bool = False  # the shell panel's [>_] is offered (a desk in tmux only); where it sits: terminal_home
    terminal_open: bool = False  # the shell panel is shown now: its button reads "[>_\u00d7]" (the same click hides it)
    settings_home: str = "left"  # pane whose title row holds [Set]: "right" while the list pane is hidden, "" while both are
    terminal_home: str = "right"  # pane whose title row holds [>_]: "left" while the context pane is hidden, "" while both are

    def labels_for(self, provider: str) -> UiLabels:
        """Wording of ``provider``; the desk's own labels when it is unknown or empty."""
        return self.provider_labels.get(provider, self.labels) if provider else self.labels

    def quota_for(self, provider: str) -> tuple[QuotaInfo | None, str]:
        """Quota and hint of ``provider``; the desk's own block when that provider has none recorded."""
        if provider and provider in self.quotas:
            return self.quotas[provider], self.quota_hints.get(provider, "")
        return self.quota, self.quota_hint

    @property
    def workspace(self) -> str:
        if 0 <= self.workspace_index < len(self.workspaces):
            return self.workspaces[self.workspace_index]
        return ALL_WORKSPACES


# --------------------------------------------------------------------------
# Width helpers (display columns, not code points)
# --------------------------------------------------------------------------

def strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


def sanitize(text: str) -> str:
    """Make arbitrary transcript text safe to place in a single cell."""
    return _CONTROL_RE.sub("", text.replace("\r", "").replace("\t", "    ")).replace("\n", " ")


def char_width(ch: str) -> int:
    if not ch:
        return 0
    if " " <= ch <= "~":  # printable ASCII is always one column; skip the Unicode lookups
        return 1
    if unicodedata.combining(ch) or unicodedata.category(ch) in ("Cc", "Cf", "Mn", "Me"):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def display_width(text: str) -> int:
    """Terminal columns occupied by ``text``; ANSI escape sequences count as zero."""
    return sum(char_width(ch) for ch in strip_ansi(text))


def truncate_width(text: str, max_w: int, ellipsis: str = ELLIPSIS) -> str:
    """Cut plain ``text`` to at most ``max_w`` columns, adding ``ellipsis`` when cut."""
    if max_w <= 0:
        return ""
    if display_width(text) <= max_w:
        return text
    tail = ellipsis if display_width(ellipsis) <= max_w else ""
    budget = max_w - display_width(tail)
    kept: list[str] = []
    used = 0
    for ch in text:
        cw = char_width(ch)
        if used + cw > budget:
            break
        kept.append(ch)
        used += cw
    return "".join(kept) + tail


def pad_width(text: str, target_w: int) -> str:
    """Truncate or right-pad plain ``text`` to exactly ``target_w`` columns."""
    if target_w <= 0:
        return ""
    text = truncate_width(text, target_w)
    return text + " " * (target_w - display_width(text))


def _break_from(text: str, start: int, max_w: int) -> int | None:
    """End index of the wrapped line that begins at ``start``, or None when ``text[start:]`` fits.

    Scans only as far as the line goes, so wrapping a paragraph costs time linear in its length.
    """
    width = 0
    fit = start
    for i in range(start, len(text)):
        width += char_width(text[i])
        if width > max_w:
            break
        fit = i + 1
    else:
        return None
    fit = max(fit, start + 1)
    if fit >= len(text):
        return len(text)
    if text[fit] == " ":
        return fit
    space = text.rfind(" ", start + 1, fit)
    return space if space > start else fit


def wrap_width(text: str, max_w: int) -> list[str]:
    """Word-wrap plain ``text`` to ``max_w`` columns; hard-breaks words that are too long."""
    if max_w <= 0:
        return [""]
    lines: list[str] = []
    for para in text.split("\n"):
        para = para.rstrip()
        if not para:
            lines.append("")
            continue
        start = 0
        while (cut := _break_from(para, start, max_w)) is not None:
            lines.append(para[start:cut].rstrip())
            start = cut
            while start < len(para) and para[start] == " ":
                start += 1
        lines.append(para[start:])
    return lines or [""]


# --------------------------------------------------------------------------
# Cell composition
# --------------------------------------------------------------------------

def _join_codes(*codes: str) -> str:
    return ";".join(code for code in codes if code)


def fit_line(segs: list[Seg], width: int, base: str = "") -> list[Seg]:
    """Fit styled segments to exactly ``width`` columns, ending with ``…`` when cut."""
    if width <= 0:
        return []
    chars: list[tuple[str, str]] = []
    for text, codes in segs:
        merged = _join_codes(base, codes)
        chars.extend((ch, merged) for ch in text)
    total = sum(char_width(ch) for ch, _ in chars)
    if total > width:
        budget = width - display_width(ELLIPSIS)
        kept: list[tuple[str, str]] = []
        used = 0
        for ch, codes in chars:
            cw = char_width(ch)
            if used + cw > budget:
                break
            kept.append((ch, codes))
            used += cw
        tail_codes = kept[-1][1] if kept else _join_codes(base)
        chars = kept + [(ELLIPSIS, tail_codes)]
        used += display_width(ELLIPSIS)
    else:
        used = total
    if used < width:
        chars.append((" " * (width - used), base))
    grouped: list[Seg] = []
    buf: list[str] = []
    buf_codes = ""
    for ch, codes in chars:
        if buf and codes != buf_codes:
            grouped.append(("".join(buf), buf_codes))
            buf = []
        buf_codes = codes
        buf.append(ch)
    if buf:
        grouped.append(("".join(buf), buf_codes))
    return grouped


def emit(segs: list[Seg]) -> str:
    return "".join(f"\x1b[{codes}m{text}{RESET}" if codes else text for text, codes in segs)


def _text(text: str, codes: str = "", base: str = "") -> Row:
    return ([(sanitize(text), codes)], base)


def _line(segs: list[tuple[str, str]], base: str = "") -> Row:
    return ([(sanitize(text), codes) for text, codes in segs], base)


def _compose(columns: list[tuple[list[Row], int]], height: int) -> list[str]:
    separator = emit([(VLINE, DIM)])
    lines: list[str] = []
    for i in range(height):
        parts: list[str] = []
        for n, (rows, width) in enumerate(columns):
            segs, base = rows[i] if i < len(rows) else ([], "")
            parts.append(emit(fit_line(segs, width, base)))
            if n < len(columns) - 1:
                parts.append(separator)
        lines.append("".join(parts))
    return lines


# --------------------------------------------------------------------------
# Domain helpers shared with the app layer
# --------------------------------------------------------------------------

def selected_providers(state: ViewState) -> tuple[str, ...]:
    """Providers the list shows, in the desk's order. () shows every provider: nothing picked, or every one picked."""
    picked = tuple(name for name in state.desk_providers if name in state.provider_filter)
    return () if len(picked) == len(state.desk_providers) else picked


def workspace_names(state: ViewState) -> dict[str, str]:
    """Label of every known workspace: its folder name, with parent folders where two share a name (``workspace_labels``)."""
    return workspace_labels([*state.workspaces, *state.hidden_workspaces])


def _workspace_text(names: Mapping[str, str], path: str) -> str:
    """Label of ``path`` from ``names``; a path it does not list is labelled by its folder name."""
    return names.get(path, workspace_label(path))


def visible_items(state: ViewState) -> list[ConversationSummary | None]:
    """Left-panel items: ``None`` is the ``[+ New Conversation]`` entry at index 0."""
    return [None, *filter_conversations(state.conversations, state.workspace, state.query, selected_providers(state),
                                        state.body_hits)]


def _item_rows(state: ViewState, item: ConversationSummary | None) -> int:
    """Rows an item takes in the list: title and info line, and the matching sentence between them for a body match."""
    return 3 if item is not None and (item.provider, item.conversation_id) in state.body_hits else 2


def _clamp_to(state: ViewState, count: int) -> int:
    state.selected = min(max(0, state.selected), count - 1)
    return state.selected


def clamp_selection(state: ViewState) -> int:
    return _clamp_to(state, len(visible_items(state)))


def selected_item(state: ViewState) -> ConversationSummary | None:
    items = visible_items(state)
    return items[_clamp_to(state, len(items))]


def target_workspace(state: ViewState) -> str:
    """Directory a new agy session starts in: the filtered workspace, else home."""
    if state.workspace != ALL_WORKSPACES:
        return state.workspace
    return str(Path.home())


def list_window(selected: int, offset: int, visible: int, total: int) -> int:
    """First item index to show so that ``selected`` stays on screen."""
    if visible <= 0 or total <= 0:
        return 0
    offset = min(max(0, offset), max(0, total - visible))
    if selected < offset:
        offset = selected
    elif selected >= offset + visible:
        offset = selected - visible + 1
    return max(0, min(offset, max(0, total - visible)))


def fit_window(heights: Sequence[int], selected: int, offset: int, room: int, follow: bool) -> int:
    """First item to list, in rows: ``heights`` gives each item's rows. With ``follow``, ``selected`` stays on screen;
    without it the view stays where ``offset`` puts it. The list never leaves rows empty below its last item.
    With every item two rows high this is ``list_window`` with ``room // 2`` items."""
    total = len(heights)
    if total == 0:
        return 0
    bottom, used = total, 0  # the first index from which the rest of the list still fits in ``room``
    while bottom > 0 and used + heights[bottom - 1] <= room:
        bottom -= 1
        used += heights[bottom]
    start = min(max(0, offset), bottom, total - 1)
    if follow:
        if selected < start:
            start = selected
        while start < selected and sum(heights[start:selected + 1]) > room:
            start += 1
    return start


def relative_time(when: datetime | None, now: datetime) -> str:
    if when is None:
        return "unknown"
    seconds = int((now - when).total_seconds())
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{seconds // 60}m ago"
    if seconds < 86400:
        return f"{seconds // 3600}h ago"
    if seconds < 30 * 86400:
        return f"{seconds // 86400}d ago"
    return f"{when.astimezone():%Y-%m-%d}"


def format_tokens(count: int) -> str:
    if count >= 1_000_000:
        return f"{count / 1_000_000:.1f}M"
    if count >= 1_000:
        return f"{count / 1_000:.1f}k"
    return str(count)


def layout_mode(cols: int) -> str:
    if cols >= WIDE_LAYOUT_COLS:
        return "three"
    if cols >= TWO_PANEL_COLS:
        return "two"
    return "one"


@dataclass(frozen=True)
class DropdownEntry:
    """One row of a selector box. ``kind`` is full_path | workspace | add | hidden_menu | back | hidden_ws | provider."""

    kind: str
    value: str
    label: str


def dropdown_entries(state: ViewState) -> list[DropdownEntry]:
    """Rows the dropdown shows in its current mode; the add mode draws a text box instead."""
    if state.dropdown_mode == "agents":
        return [DropdownEntry("provider", name, name) for name in state.desk_providers]
    names = workspace_names(state)
    if state.dropdown_mode == "hidden":
        return [DropdownEntry("back", "", "← Back")] + [
            DropdownEntry("hidden_ws", ws, _workspace_text(names, ws)) for ws in state.hidden_workspaces
        ]
    if state.dropdown_mode == "list":
        # ALL is the first entry and stays on top with the search row (``_box_head``); the workspaces below it scroll
        entries = [DropdownEntry("workspace", ALL_WORKSPACES, "ALL workspaces")]
        needle = state.workspace_query.strip().casefold()  # the search filters the rows, never the labels (``names``)
        for ws in state.workspaces:
            if ws == ALL_WORKSPACES:
                continue
            label = _workspace_text(names, ws)
            if needle and (needle not in label.casefold() and needle not in ws.casefold()):
                continue
            entries.append(DropdownEntry("workspace", ws, label))
        if state.hidden_workspaces:
            entries.append(DropdownEntry("hidden_menu", "", f"Hidden ({len(state.hidden_workspaces)})…"))
        return entries
    return []


def _entry_rows(state: ViewState, entry: DropdownEntry) -> int:
    """Rows a dropdown entry takes: a workspace shows its full path on a second line while the option is on."""
    shows_path = entry.kind in ("workspace", "hidden_ws") and entry.value != ALL_WORKSPACES
    return 2 if state.show_full_path and shows_path else 1


# --------------------------------------------------------------------------
# Geometry shared by rendering and mouse hit-testing
# --------------------------------------------------------------------------

@dataclass
class Geometry:
    top_h: int  # 1 in the standalone screen, 0 in tmux pane modes
    body_y: int
    body_h: int
    footer: list[Row]
    columns: list[tuple[str, int, int]]  # (panel name, x, width); panel: list | center | right


@dataclass(frozen=True)
class Hit:
    """What a mouse position refers to. ``index`` is an item / dropdown option index when relevant."""

    kind: str
    index: int = -1


def _footer_keys(state: ViewState, mode: str) -> str:
    if state.dropdown_open:
        if state.dropdown_mode == "add":
            return DROPDOWN_ADD_KEYS
        if state.dropdown_mode == "hidden":
            return DROPDOWN_HIDDEN_KEYS
        if state.dropdown_mode == "agents":
            return AGENTS_KEYS
        if state.workspace_search:
            return DROPDOWN_SEARCH_KEYS
        return DROPDOWN_KEYS
    if state.search_mode:
        return SEARCH_KEYS
    if mode == "pane-right":
        return PANE_RIGHT_KEYS
    keys = (PANE_LEFT_VIEWER_KEYS if state.viewer else PANE_LEFT_KEYS) if mode == "pane-left" else FOOTER_KEYS
    if state.pinning and mode == "pane-left":
        anchor = "click View" if state.viewer else "Switch centre"
        keys = keys.replace(anchor, f"{anchor}  {PIN_KEY}", 1)
    if state.desk_providers:
        keys = keys.replace("/ Search", f"/ Search  {PROVIDER_KEY}  {NEXT_PROVIDER_KEY}", 1)
    return keys


def _footer_rows(state: ViewState, cols: int, mode: str) -> list[Row]:
    rows: list[Row] = []
    if state.message:
        rows.append(_text(state.message, YELLOW))
    if mode == "pane-center":  # the viewer's keys are in its own hint line
        return rows
    if mode in ("two", "one"):
        rows.append(_text(f"Narrow terminal ({cols} cols): Tab switches panels; 95+ columns shows all three.", YELLOW))
    rows += [_text(line, DIM) for line in wrap_width(_footer_keys(state, mode), cols)[:2]]
    return rows


def three_column_widths(cols: int, left_delta: int = 0, right_delta: int = 0) -> tuple[int, int, int, int, int]:
    """Standalone 3-column widths as ``(left, centre, right, left_delta, right_delta)``.

    The deltas are applied to the default side width and clamped so that no
    column drops below ``MIN_PANE_WIDTH``. The returned deltas are the clamped
    values, so callers can store them and repeated key presses stop at the limit.
    """
    base = max(24, cols * 28 // 100)
    left = min(max(MIN_PANE_WIDTH, base + left_delta), cols - 2 * MIN_PANE_WIDTH - 2)
    right = min(max(MIN_PANE_WIDTH, base + right_delta), cols - left - 2 - MIN_PANE_WIDTH)
    center = cols - left - right - 2
    return left, center, right, left - base, right - base


def compute_geometry(state: ViewState, cols: int, rows: int, pane: str | None = None) -> Geometry:
    """Regions for one frame. ``pane`` is ``"left"``/``"right"`` for tmux pane renderers."""
    cols = max(1, int(cols))
    rows = max(1, int(rows))
    if pane is not None:
        mode = f"pane-{pane}"
        # The bottom strip has no room for key hints, so all of its rows are content.
        footer = [] if pane == "right" and state.layout == LAYOUT_BOTTOM else _footer_rows(state, cols, mode)
        footer = footer[max(0, len(footer) - rows):]
        body_h = rows - len(footer)
        panel = {"left": "list", "right": "right"}.get(pane, "center")
        return Geometry(0, 0, body_h, footer, [(panel, 0, cols)])

    mode = layout_mode(cols)
    footer = _footer_rows(state, cols, mode)
    footer = footer[max(0, len(footer) - max(0, rows - 1)):]
    body_h = rows - 1 - len(footer)
    return Geometry(1, 1, body_h, footer, _standalone_columns(state, cols, mode))


def _standalone_columns(state: ViewState, cols: int, mode: str) -> list[tuple[str, int, int]]:
    """Visible standalone columns as ``(panel, x, width)``.

    Hidden side panels are left out entirely and the centre takes the freed
    columns, so with both sides hidden it spans the full width. Fixed widths
    come from ``three_column_widths``; the centre absorbs the remainder.
    """
    sequence: list[tuple[str, int | None]]
    if mode == "three":
        left_w, _centre, right_w, _, _ = three_column_widths(cols, state.left_delta, state.right_delta)
        sequence = [("list", left_w)] if state.show_left else []
        sequence.append(("center", None))
        if state.show_right:
            sequence.append(("right", right_w))
    elif mode == "two":
        left_w = cols * 45 // 100
        detail = "right" if state.focus == "right" and state.show_right else "center"
        sequence = [("list", left_w)] if state.show_left else []
        sequence.append((detail, None))
    else:
        panel = state.focus if state.focus in ("list", "center", "right") else "list"
        if (panel == "list" and not state.show_left) or (panel == "right" and not state.show_right):
            panel = "center"
        sequence = [(panel, None)]
    fixed = sum(width for _name, width in sequence if width is not None)
    flex = cols - fixed - (len(sequence) - 1)
    columns: list[tuple[str, int, int]] = []
    x = 0
    for name, width in sequence:
        actual = flex if width is None else width
        columns.append((name, x, actual))
        x += actual + 1
    return columns


def _box_plan(state: ViewState, height: int, fixed: int) -> tuple[list[tuple[str, int]], int]:
    """Rows of the open selector box, edges included, and the first entry it shows.

    The box takes its natural height, capped at half the pane so the conversation list below keeps room, and at what
    is left beside the ``fixed`` rows (never under ``BOX_MIN_ROWS``). Rows are (kind, index): an ``entry`` or ``path``
    row carries the index of its entry, an ``add`` row its position in the add box.
    """
    head = _box_head(state)
    message = _box_message(state)
    cap = max(BOX_MIN_ROWS + len(head), min(height // 2, height - fixed))
    if state.dropdown_mode == "add":
        return [("add", i) for i in range(_add_box_height(min(ADD_BOX_ROWS, cap)))], 0
    entries = dropdown_entries(state)
    scrolled = entries[_fixed_entries(state):]
    room = min(2 + len(head) + len(message) + sum(_entry_rows(state, entry) for entry in scrolled), cap)
    offset, shown = _dropdown_window(state, room)
    rows: list[tuple[str, int]] = [("top", -1), *head, *message]
    for index in dict.fromkeys(shown):  # an entry with two rows appears twice in ``shown``
        rows.append(("entry", index))
        if _entry_rows(state, entries[index]) == 2:
            rows.append(("path", index))
    return rows + [("bottom", -1)], offset


def _fixed_entries(state: ViewState) -> int:
    """Leading entries kept at the top of the box: ALL in the workspace list, none in the other modes."""
    return 1 if state.dropdown_mode == "list" else 0


def _box_head(state: ViewState) -> list[tuple[str, int]]:
    """Plan rows fixed under the top edge of the workspace box: the search row with [+ Add] at its right end, then ALL.
    Everything below them scrolls."""
    if state.dropdown_mode != "list":
        return []
    return [("search", -1), ("entry", 0)]


def _box_message(state: ViewState) -> list[tuple[str, int]]:
    """The "no match" line a search with no hit shows as the first scrolling row."""
    return [("nomatch", -1)] if state.dropdown_mode == "list" and search_misses(state) else []


def search_misses(state: ViewState) -> bool:
    """True while the workspace search text matches no workspace (ALL does not count as a match)."""
    return bool(state.workspace_query.strip()) and not any(
        entry.kind == "workspace" and entry.value != ALL_WORKSPACES for entry in dropdown_entries(state))


def scroll_thumb(total: int, start: int, shown: int) -> tuple[int, int] | None:
    """Thumb of a scrollbar ``shown`` rows tall over ``total`` rows, of which ``start`` are above the view: (top, length).

    None when everything fits, so there is no bar to draw.
    """
    if shown <= 0 or total <= shown:
        return None
    length = max(1, round(shown * shown / total))
    top = min(round(start * (shown - length) / (total - shown)), shown - length)
    return max(0, top), length


def _bar_marks(total: int, start: int, shown: int) -> list[str] | None:
    """One character per row of a scrollbar ``shown`` rows tall over ``total`` rows, ``start`` of them above the view;
    None when everything fits."""
    thumb = scroll_thumb(total, start, shown)
    if thumb is None:
        return None
    top, length = thumb
    return [SCROLL_THUMB if top <= row < top + length else SCROLL_TRACK for row in range(shown)]


def _scroll_marks(state: ViewState, shown: int) -> list[str] | None:
    """One character per scrolling row of the box (``shown`` of them) for its scrollbar; None while every entry fits
    or the scrollbar is off."""
    if not state.scrollbar:
        return None
    fixed = _fixed_entries(state)
    heights = [_entry_rows(state, entry) for entry in dropdown_entries(state)[fixed:]]
    return _bar_marks(sum(heights), sum(heights[:max(0, state.dropdown_offset - fixed)]), shown)


def _list_bar(state: ViewState, room: int, offset: int) -> list[str] | None:
    """One character per row of the conversation list (``room`` rows, from item ``offset``) for its scrollbar; None while
    the items fit or the scrollbar is off."""
    if not state.scrollbar:
        return None
    heights = [_item_rows(state, item) for item in visible_items(state)]
    return _bar_marks(sum(heights), sum(heights[:offset]), room)


def _header_plan(state: ViewState, height: int) -> tuple[list[tuple[str, int]], int]:
    """The rows above the conversation list, top to bottom, as (kind, index), and the first entry the open box shows.

    Drawing and hit testing both read this plan. An open box hangs from its row and pushes the rows below it down: the
    workspace box sits between the button and the Agents row, the Agents box between the Agents row and the rule.
    """
    fixed = 3 + (1 if state.desk_providers else 0)  # title, button, rule, and the Agents row of a multi-provider desk
    box, offset = _box_plan(state, height, fixed) if state.dropdown_open else ([], 0)
    plan = [("title", -1), ("button", -1)]
    if state.dropdown_open and state.dropdown_mode != "agents":
        plan += box
    if state.desk_providers:
        plan.append(("agents", -1))
    if state.dropdown_open and state.dropdown_mode == "agents":
        plan += box
    plan.append(("rule", -1))
    return plan, offset


_PLAN_HITS = {"title": "list_header", "rule": "list_header", "button": "button", "agents": "agents",
              "top": "dropdown_edge", "bottom": "dropdown_edge", "add": "dropdown_edge", "nomatch": "dropdown_edge",
              "search": "dropdown_search"}


def _plan_hit(row: tuple[str, int]) -> Hit:
    kind, index = row
    if kind in ("entry", "path"):
        return Hit("dropdown", index)  # a path line belongs to the entry above it
    return Hit(_PLAN_HITS[kind])


def _dropdown_window(state: ViewState, room: int) -> tuple[int, list[int]]:
    """First entry the box shows, and the entry index of each interior row, for a box ``room`` rows tall (edges included).

    Entries take one row, or two for a workspace with its full path shown, so the window moves in rows.
    """
    entries = dropdown_entries(state)
    fixed = _fixed_entries(state)
    inner = room - 2 - len(_box_head(state)) - len(_box_message(state))  # the rows above the window are not part of it
    scrolled = entries[fixed:]
    if not scrolled or inner < 1:
        return 0, []
    heights = [_entry_rows(state, entry) for entry in scrolled]
    cursor = min(max(0, state.dropdown_cursor - fixed), len(scrolled) - 1)  # on a fixed row, the window goes to its top
    start = fit_window(heights, cursor, max(0, state.dropdown_offset - fixed), inner, follow=state.dropdown_follow)
    rows: list[int] = []
    for index in range(start, len(scrolled)):
        if len(rows) + heights[index] > inner:
            break
        rows += [fixed + index] * heights[index]
    return fixed + start, rows


def hit_test(state: ViewState, cols: int, rows: int, x: int, y: int, pane: str | None = None) -> Hit:
    """Map a 0-based screen cell to the UI element drawn there."""
    if x < 0 or y < 0:
        return Hit("outside")
    geometry = compute_geometry(state, cols, rows, pane=pane)
    if y < geometry.top_h:
        return _hit_top_bar(state, cols, x)
    if y >= geometry.body_y + geometry.body_h:
        return Hit("footer")
    for panel, x0, width in geometry.columns:
        if x0 <= x < x0 + width:
            return _hit_panel(panel, state, x - x0, y - geometry.body_y, width, geometry.body_h, pane)
    return Hit("outside")


def _hit_top_bar(state: ViewState, cols: int, x: int) -> Hit:
    left_pill, right_pill = top_pills(state)
    if x < display_width(left_pill):
        return Hit("collapse_left")
    if x >= cols - display_width(right_pill):
        return Hit("collapse_right")
    return Hit("top")


def _row_item(state: ViewState, row: int) -> tuple[int, int] | None:
    """(item index, row within that item) of list row ``row`` (0 is the first row under the header); None past the last item."""
    items = visible_items(state)
    index, top = state.list_offset, 0
    while index < len(items):
        height = _item_rows(state, items[index])
        if row < top + height:
            return index, row - top
        top += height
        index += 1
    return None


def _hit_panel(
    panel: str,
    state: ViewState,
    local_x: int,
    local_y: int,
    width: int,
    height: int,
    pane: str | None,
) -> Hit:
    on_pill = _pill_fits(width) and local_x >= width - PILL_WIDTH
    if panel == "center":
        if pane == "center" and local_y == viewer_bar_row(height):
            return Hit("resume")  # the viewer's Resume bar: the whole row
        return Hit("center")
    if panel == "right":
        if local_y == 0 and pane == "right" and on_pill:
            return Hit("collapse_right")
        kind = _on_button(state, "right", width, local_x) if local_y == 0 and pane == "right" else None
        if kind:
            return Hit(kind)
        if local_y == 0 and pane == "right" and state.layout == LAYOUT_BOTTOM and height <= 1 and _on_quota(state, width, local_x):
            return Hit("right_refresh")  # the one-row strip: its quota part refreshes, as the quota row of the two-row strip does
        return Hit("right_refresh") if local_y == 1 else Hit("right")
    if local_y == 0:
        if pane == "left" and on_pill:
            return Hit("collapse_left")
        kind = _on_button(state, "left", width, local_x) if pane == "left" else None
        if kind:
            return Hit(kind)
        return Hit("list_header")
    plan, _offset = _header_plan(state, height)
    if local_y < len(plan):
        start, end = _search_add_span(width)
        if plan[local_y][0] == "search" and start <= local_x < end:
            return Hit("dropdown_add")  # the [+ Add] button; the rest of the search row starts typing
        return _plan_hit(plan[local_y])  # the title, button, selector boxes and Agents row, as drawn
    items = visible_items(state)
    if local_x == width - 1 and _list_bar(state, max(0, height - len(plan)), state.list_offset) is not None:
        return Hit("list_bar")  # the conversation list's scrollbar: no action of its own
    located = _row_item(state, local_y - len(plan))
    if located is not None:
        index, within = located
        title_line = within == 0
        if items[index] is None and state.desk_providers and title_line:
            start, end = _provider_selector_span(state, width)
            if start <= local_x < end:
                return Hit("new_provider_cycle")  # the New row's provider selector steps to the next provider
        if pane == "left" and state.pinning and title_line and items[index] is not None and local_x < MARKER_COLS:
            return Hit("item_marker", index)  # the status marker: a click pins or unpins, it does not switch
        return Hit("item", index)
    return Hit("list_blank")


# --------------------------------------------------------------------------
# Panels
# --------------------------------------------------------------------------

def _tail_fit(text: str, max_w: int) -> str:
    """The end of ``text`` that fits in ``max_w`` columns, led by ``…`` when its start was cut."""
    if max_w <= 0:
        return ""
    if display_width(text) <= max_w:
        return text
    budget = max_w - display_width(ELLIPSIS)
    kept: list[str] = []
    used = 0
    for ch in reversed(text):
        cw = char_width(ch)
        if used + cw > budget:
            break
        kept.append(ch)
        used += cw
    return ELLIPSIS + "".join(reversed(kept))


def _add_box_height(room: int) -> int:
    """Rows the add-path box takes: its edges and input line, plus a header and hint when there is room."""
    return 0 if room < 3 else min(5, room)


def _add_box_rows(state: ViewState, width: int, room: int) -> list[Row]:
    box_h = _add_box_height(room)
    if box_h == 0 or width < 4:
        return []
    inner = width - 2
    accent = state.labels.accent_sgr

    def boxed(text: str, codes: str = "") -> Row:
        return _line([(VLINE, accent), (pad_width(text, inner), codes), (VLINE, accent)])

    rows: list[Row] = [_text("┌" + HLINE * inner + "┐", accent)]
    if box_h >= 4:
        rows.append(boxed("Add workspace path:", BOLD))
    rows.append(boxed("> " + _tail_fit(state.workspace_input, max(0, inner - 3)) + "_"))
    if box_h >= 5:
        rows.append(boxed("Tab complete · Enter save", DIM))
    rows.append(_text("└" + HLINE * inner + "┘", accent))
    return rows


def _box_line(segs: list[Seg], base: str) -> Row:
    """A row of the selector box: ``base`` (the focus bar) covers what is between the borders, not the right-hand column."""
    inside = [(text, _join_codes(base, codes)) for text, codes in segs[1:-1]]
    return _line([segs[0], *inside, segs[-1]])


def _dropdown_entry_row(state: ViewState, entry: DropdownEntry, inner: int, base: str, edge: Seg | None = None) -> Row:
    """One entry of the box. ``edge`` replaces the right-hand border cell: a scrolling row's scrollbar mark."""
    accent = state.labels.accent_sgr
    highlighted = bool(base)
    end = edge or (VLINE, accent)
    if entry.kind == "provider":  # a checkbox, then the provider's glyph in its colour and its name
        mark = "[x] " if entry.value in state.provider_filter else "[ ] "
        glyph, glyph_codes = _glyph(state, entry.value)
        used = display_width(mark) + display_width(glyph) + 1 + display_width(entry.value)
        return _box_line([(VLINE, accent), (mark, ""), (glyph, glyph_codes), (f" {entry.value}", ""),
                          (" " * max(0, inner - used), ""), end], base)
    if entry.kind == "workspace":
        mark = "● " if entry.value == state.workspace else "  "
        suffix = " *" if entry.value in state.added_workspaces else ""
        text, codes = pad_width(mark + entry.label + suffix, inner), ""
    elif entry.kind == "back":
        text, codes = pad_width(entry.label, inner), "" if highlighted else accent
    else:  # hidden_menu and hidden_ws are indented under the list
        text, codes = pad_width("  " + entry.label, inner), DIM
    return _box_line([(VLINE, accent), (text, codes), end], base)


def _dropdown_path_row(state: ViewState, path: str, inner: int, base: str, edge: Seg | None = None) -> Row:
    """The second line of a workspace entry: its full path, gray and indented under the name, cut at the front."""
    accent = state.labels.accent_sgr
    return _box_line([(VLINE, accent), (pad_width("  " + _tail_fit(path, inner - 2), inner), GRAY),
                      edge or (VLINE, accent)], base)


def _search_add_span(width: int) -> tuple[int, int]:
    """Columns of the [+ Add] button on the search row: flush before the right border."""
    end = width - 1
    return end - display_width(ADD_BUTTON), end


def _search_row(state: ViewState, inner: int) -> Row:
    """The top row of the workspace box: ``/`` and the search text, with a cursor while it takes the keys, and [+ Add]
    at its right end."""
    accent = state.labels.accent_sgr
    room = max(0, inner - 2 - 1 - display_width(ADD_BUTTON))
    if state.workspace_search:
        text, codes = state.workspace_query + "_", ""
    elif state.workspace_query:
        text, codes = state.workspace_query, ""
    else:
        text, codes = "Search", DIM
    return _line([(VLINE, accent), ("/ ", accent), (pad_width(_tail_fit(text, room), room), codes), (" ", ""),
                  (ADD_BUTTON, accent), (VLINE, accent)])


def _header_rows(state: ViewState, width: int, plan: list[tuple[str, int]], title: Row, button: Row) -> list[Row]:
    """Draw the rows of ``plan`` (see ``_header_plan``): the title and button, an open selector box, the Agents row, the rule."""
    accent = state.labels.accent_sgr
    inner = max(0, width - 2)
    entries = dropdown_entries(state)
    if entries:  # keep the cursor on an existing entry; the add box keeps it as it is
        state.dropdown_cursor = min(max(0, state.dropdown_cursor), len(entries) - 1)
    add_rows = _add_box_rows(state, width, sum(1 for kind, _index in plan if kind == "add"))
    fixed = _fixed_entries(state)
    scrolling = sum(1 for kind, index in plan if kind in ("entry", "path") and index >= fixed)
    marks = _scroll_marks(state, scrolling) if scrolling else None  # the scrollbar, in the right-hand column of the window
    seen = 0  # scrolling rows drawn so far
    rows: list[Row] = []
    for kind, index in plan:
        base = REVERSE if kind in ("entry", "path") and index == state.dropdown_cursor else ""
        if kind == "title":
            rows.append(title)
        elif kind == "button":
            rows.append(button)
        elif kind == "agents":
            rows.append(_agents_row(state))
        elif kind == "rule":  # the query line stays while a body search runs after Enter
            if state.search_mode or state.searching:
                text = state.query + ("_" if state.search_mode else "")
                rows.append(_line([("/ ", accent), (text, "")] + ([("  searching…", DIM)] if state.searching else [])))
            else:
                rows.append(_text(HLINE * width, accent if state.focus == "list" else DIM))
        elif kind == "top":
            rows.append(_text("┌" + HLINE * inner + "┐", accent))
        elif kind == "bottom":
            rows.append(_text("└" + HLINE * inner + "┘", accent))
        elif kind == "add":
            rows.append(add_rows[index] if index < len(add_rows) else _text(""))
        elif kind == "search":
            rows.append(_search_row(state, inner))
        elif kind == "nomatch":
            rows.append(_line([(VLINE, accent), (pad_width("  no match", inner), DIM), (VLINE, accent)]))
        else:  # entry or path
            edge = None
            if index >= fixed:  # a scrolling row: its right-hand column is the scrollbar, when the entries overflow
                if marks is not None:
                    edge = (marks[seen], accent if marks[seen] == SCROLL_THUMB else GRAY)
                seen += 1
            if kind == "entry":
                rows.append(_dropdown_entry_row(state, entries[index], inner, base, edge))
            else:
                rows.append(_dropdown_path_row(state, entries[index].value, inner, base, edge))
    return rows


def _agents_row(state: ViewState) -> Row:
    """The Agents row of a multi-provider desk: ``Agents: All [▼]``, or the glyphs of the picked providers in their colours."""
    accent = state.labels.accent_sgr
    picked = selected_providers(state)
    segs: list[Seg] = [("Agents: ", BOLD)] + ([("All", "")] if not picked else [])
    for index, name in enumerate(picked):
        if index:
            segs.append((" ", ""))
        segs.append(_glyph(state, name))
    segs.append((" [▼]", accent))
    return (segs, REVERSE if state.dropdown_open and state.dropdown_mode == "agents" else "")


def _list_header_rows(state: ViewState) -> int:
    """Rows above the list while no selector is open: title, workspace button, the Agents row (multi-provider desks), the rule.

    An open selector box adds its rows here; ``_header_plan`` is the count that includes them.
    """
    return 4 if state.desk_providers else 3


def _provider_selector(state: ViewState) -> list[Seg]:
    """The New row's provider selector, ``[✻ claude ▾]``: the glyph in the provider's own colour, the rest in the accent."""
    accent = state.labels.accent_sgr
    glyph, glyph_codes = _glyph(state, state.new_provider)
    return [("[", accent), (glyph, glyph_codes), (f" {state.new_provider} {NEW_PROVIDER_MARK}]", accent)]


def _provider_selector_span(state: ViewState, width: int) -> tuple[int, int]:
    """Columns of the selector on the New row's first line: flush right, so it is found at any pane width."""
    selector_w = sum(display_width(text) for text, _codes in _provider_selector(state))
    return width - selector_w, width


def _new_row_title(state: ViewState, width: int, base: str) -> Row:
    """First line of the New row in a multi-provider desk: the title on the left, the provider selector on the right."""
    title = "+ New Conversation"
    selector = _provider_selector(state)
    selector_w = sum(display_width(text) for text, _codes in selector)
    gap = max(0, width - display_width(title) - selector_w)
    return _line([(title, state.labels.accent_sgr), (" " * gap, ""), *selector], base)


def _glyph(state: ViewState, provider: str) -> tuple[str, str]:
    """The provider's one-character marker and its colour."""
    labels = state.labels_for(provider)
    return labels.glyph or provider[:1], _join_codes(BOLD, labels.glyph_sgr)


def _is_current(state: ViewState, item: ConversationSummary) -> bool:
    return (
        state.current_id == item.conversation_id
        and (not state.current_provider or not item.provider or state.current_provider == item.provider)
    )


def _left_panel(state: ViewState, width: int, height: int, now: datetime, collapse_pill: bool = False) -> list[Row]:
    items = visible_items(state)
    selected = clamp_selection(state)
    accent = state.labels.accent_sgr
    title_segs = [(state.bin_name, BOLD)]
    if collapse_pill:
        title: Row = _header_with_pill(title_segs, width, "[«]", _join_codes(BOLD, accent),
                                       buttons=_header_buttons(state, "left", _join_codes(BOLD, accent)))
    else:
        title = (title_segs, "")
    names = workspace_names(state)
    button: Row = ([("Workspace: ", BOLD), (_workspace_text(names, state.workspace), BOLD), (" [▼]", accent)],
                   REVERSE if state.dropdown_open and state.dropdown_mode != "agents" else "")
    # An open selector box is part of the header: the list below it keeps the rows the box leaves.
    plan, offset = _header_plan(state, height)
    if state.dropdown_open:
        state.dropdown_offset = offset
    header = _header_rows(state, width, plan, title, button)[:height]
    room = height - len(header)
    if room <= 0:
        return header

    # Items take two rows (title line + info line), three for a body match; the window moves in rows.
    heights = [_item_rows(state, item) for item in items]
    offset = fit_window(heights, selected, state.list_offset, room, state.list_follow)
    state.list_offset = offset
    bar = _list_bar(state, room, offset)  # the scrollbar takes the last column; the rows are fitted to the columns before it
    inner = width - 1 if bar else width
    target = _workspace_text(names, target_workspace(state))
    rows: list[Row] = []
    used = 0
    for index in range(offset, len(items)):
        if used and used + heights[index] > room:
            break
        used += heights[index]
        item = items[index]
        base = REVERSE if index == selected else ""
        if item is None:
            if state.desk_providers:
                rows.append(_new_row_title(state, inner, base))
            else:
                rows.append(_line([("+ New Conversation", accent)], base))
            if state.desk_providers:
                glyph, glyph_codes = _glyph(state, state.new_provider)
                rows.append(_line([("  ", ""), (glyph, glyph_codes), (f" {state.new_provider} · in {target}", DIM)], base))
            else:
                rows.append(_line([(f"  in {target}", DIM)], base))
            continue
        dot, dot_codes = _marker(item, (item.provider, item.conversation_id) in state.pinned_keys)
        title_codes = _join_codes(BOLD, accent) if _is_current(state, item) else ""
        rows.append(_line([(f"{dot} ", dot_codes), (item.title, title_codes)], base))
        if heights[index] == 3:  # a body match: the sentence that matched, cut so the match shows in a narrow sidebar
            rows.append(_line([(f"  {state.body_hits[(item.provider, item.conversation_id)]}", GRAY)], base))
        age = relative_time(item.last_modified_time, now)
        if state.desk_providers:
            glyph, glyph_codes = _glyph(state, item.provider)
            rows.append(_line([("  ", ""), (glyph, glyph_codes), (f" {age} · {_workspace_text(names, item.workspace_path)}", GRAY)], base))
        else:
            rows.append(_line([(f"  {age} · {_workspace_text(names, item.workspace_path)}", GRAY)], base))
    if bar:  # each row is fitted to ``inner`` columns, then its cell of the bar; the bar is never part of the focus band
        rows += [([], "")] * (len(bar) - len(rows))  # a three-row item that does not fit leaves a short window: blank rows
        rows = [(fit_line(segs, inner, base) + [(mark, accent if mark == SCROLL_THUMB else GRAY)], "")
                for (segs, base), mark in zip(rows, bar)]
    return header + rows


def _marker(item: ConversationSummary, pinned: bool = False) -> tuple[str, str]:
    """The list marker: busy, waiting on the user, idle or idle with a background shell running, or closed.

    Running is ``◉`` and waiting ``◆``, background ``◐``, idle ``●``. A pinned conversation whose process is open is
    red whatever it is doing; a closed one is ``○`` even when pinned.
    """
    if item.is_running:
        return "◉", RED if pinned else GREEN
    if item.is_waiting:
        return "◆", RED if pinned else AMBER
    if not item.is_alive:
        return "○", DIM
    if item.is_background:
        return "◐", RED if pinned else GREEN
    return "●", RED if pinned else GRAY


def _run_state(item: ConversationSummary) -> tuple[str, str]:
    if item.is_running:
        return "RUNNING", GREEN
    if item.is_waiting:
        return "WAITING", AMBER
    return "IDLE", DIM


def _new_session_rows(state: ViewState, width: int, rule_codes: str) -> list[Row]:
    target = target_workspace(state)
    accent = state.labels.accent_sgr
    rows = [_text(state.labels.new_session_title, _join_codes(BOLD, accent)), _text(HLINE * width, rule_codes), _text("")]
    rows += [_text(line) for line in wrap_width(f"Workspace: {target}", width)]
    rows.append(_text(""))
    rows += [
        _text(line, DIM)
        for line in wrap_width(
            state.labels.new_session_hint,
            width,
        )
    ]
    if state.workspace == ALL_WORKSPACES:
        rows += [_text(line, DIM) for line in wrap_width("ALL is selected, so the home directory is used.", width)]
    return rows


def _prefixed_rows(text: str, prefix: str, codes: str, width: int) -> list[Row]:
    indent = " " * display_width(prefix)
    body_w = max(1, width - display_width(prefix))
    rows: list[Row] = []
    for index, line in enumerate(wrap_width(text, body_w)):
        if index == 0:
            rows.append(_line([(prefix, codes), (line, "")]))
        else:
            rows.append(_text(indent + line))
    return rows


def _transcript_rows(messages: list[TranscriptMessage], width: int, accent: str) -> list[Row]:
    rows: list[Row] = []
    for message in messages:
        if message.role == "user":
            rows += _prefixed_rows(message.text, "You: ", BOLD, width)
        elif message.role == "assistant":
            rows += _prefixed_rows(message.text, "Agent: ", _join_codes(BOLD, accent), width)
        if message.tool_names:
            rows.append(_text(f"[tools: {', '.join(message.tool_names)}]", DIM))
        rows.append(_text(""))
    return rows


def viewer_bar_row(height: int) -> int:
    """Row of the viewer's Resume bar: the second-to-last row, or the last one when the pane is too short for a hint."""
    return height - 2 if height >= VIEWER_HINT_ROWS else height - 1


def _resume_bar(width: int, accent: str) -> Row:
    """The viewer's full-width Resume bar: reverse video in the accent colour, clickable across its whole width."""
    text = truncate_width(f"{RESUME_LABEL}  Enter", width)
    return _text(text + " " * max(0, width - display_width(text)), _join_codes(REVERSE, BOLD, accent))


def _rule_codes(state: ViewState, accent: str) -> str:
    """Colour of the rule under a panel header: the accent while the panel has focus."""
    return accent if state.focus == "center" else DIM


def _center_panel(state: ViewState, width: int, height: int, now: datetime, viewer: bool = False) -> list[Row]:
    """The transcript of the selected conversation (standalone centre), or of the one the state file names (``viewer``).

    The viewer is the centre pane while no CLI runs: its header holds the title and the conversation's info,
    and its ``RESUME_LABEL`` bar is the row above the key hint at the bottom (``viewer_bar_row``).
    """
    item = state.pinned if viewer else selected_item(state)
    if item is None:
        if viewer:
            return [_text(line, DIM) for line in wrap_width(VIEWER_EMPTY, width)][:height]
        return _new_session_rows(state, width, _rule_codes(state, state.labels.accent_sgr))[:height]
    accent = (state.labels_for(item.provider) if viewer else state.labels).accent_sgr
    rule_codes = _rule_codes(state, accent)

    status_text, status_codes = _run_state(item)
    info = (f"{_workspace_text(workspace_names(state), item.workspace_path)} · {item.conversation_id[:8]} · ", DIM)
    if viewer:
        header: list[Row] = [_text(truncate_width(item.title, width), BOLD)]
    else:
        header = [_text(line, BOLD) for line in wrap_width(item.title, width)[:2]]
    header.append(_line([info, (status_text, status_codes)]))
    header.append(_text(HLINE * width, rule_codes))
    show_hint = not viewer or height >= VIEWER_HINT_ROWS
    tail_h = 2 if viewer and show_hint else 1  # the bar and its hint, or the single hint line of the standalone centre
    header = header[: max(0, height - tail_h)]

    messages = state.transcript[0] if state.transcript else []
    if state.transcript is None:
        lines = [_text("(no transcript found for this conversation)", DIM)]
    elif not messages:
        lines = [_text("(transcript has no readable messages yet)", DIM)]
    else:
        lines = _transcript_rows(messages, width, accent)

    content_h = max(0, height - len(header) - tail_h)
    if state.transcript_anchor is not None:
        # A body search: the matching message goes to the top, once; the scroll is the user's after that.
        anchor, state.transcript_anchor = state.transcript_anchor, None
        if messages:
            state.transcript_scroll = max(0, len(lines) - content_h - len(_transcript_rows(messages[:anchor], width, accent)))
    back = min(max(0, state.transcript_scroll), max(0, len(lines) - content_h))
    state.transcript_scroll = back
    start = max(0, len(lines) - content_h - back)
    shown = lines[start:start + content_h]
    hint = VIEWER_HINT if viewer else "Enter resume · o window · n new · J/K scroll"
    if back:
        hint += f" · ↑{back} lines"
    if not viewer:
        return (header + shown + [_text(hint, DIM)])[:height]
    tail = [_resume_bar(width, accent)] + ([_text(hint, DIM)] if show_hint else [])
    shown = shown + [_text("") for _ in range(content_h - len(shown))]  # the bar stays on the pane's bottom rows
    return (header + shown + tail)[:height]


def _usage_color(pct: float) -> str:
    """Colour of a context percentage: it turns yellow at 60 and red at 85."""
    return GREEN if pct < 60 else YELLOW if pct < 85 else RED


def _quota_color(pct: float) -> str:
    """Colour of a remaining quota percentage: it turns yellow below 50 and red below 20."""
    return GREEN if pct >= 50 else YELLOW if pct >= 20 else RED


def _usage_rows(stats: ContextStats, width: int) -> list[Row]:
    pct = stats.usage_pct
    bar_w = max(4, min(24, width - 9))
    filled = round(bar_w * pct / 100)
    color = _usage_color(pct)
    return [
        _text("Context usage", BOLD),
        _line(
            [
                ("[", DIM),
                ("█" * filled + "░" * (bar_w - filled), color),
                ("] ", DIM),
                (f"{pct:.1f}%", color),
            ]
        ),
        _text(f"{format_tokens(stats.context_tokens)} / {format_tokens(stats.estimated_window)} est.", DIM),
    ]


def _quota_rows(quota: QuotaInfo | None, now: datetime, labels: UiLabels = LABELS, hint: str = "") -> list[Row]:
    if quota is None:
        return [_text(labels.quota_title, BOLD), _text(hint, DIM)] if hint else []

    def remaining(label: str, pct: float | None) -> Row | None:
        if pct is None:
            return None
        return _line([(f"{label} ", ""), (f"{pct:.1f}%", _quota_color(pct))])

    rows = [_text(labels.quota_title, BOLD)]
    for row in (
        remaining("5h rem:", quota.five_hour_remaining_pct),
        remaining("Weekly rem:", quota.weekly_remaining_pct),
    ):
        if row is not None:
            rows.append(row)
    if quota.updated_at is not None:
        rows.append(_text(f"updated {relative_time(quota.updated_at, now)}", DIM))
    return rows


def _brand_rows(labels: UiLabels, width: int) -> list[Row]:
    """Provider mascot: three rows of blocks and a dim name under them, centred in ``width``.

    Empty when the provider has no art or the pane is narrower than the art.
    """
    if not labels.brand_art or width < BRAND_W:
        return []
    left = (width - BRAND_W) // 2
    rows: list[Row] = [
        _line([(" " * left, "")] + [("██", code) if code else ("  ", "") for code in cells])
        for cells in labels.brand_art
    ]
    name_left = left + (BRAND_W - display_width(labels.brand_name)) // 2
    rows.append(_line([(" " * max(0, name_left), ""), (labels.brand_name, DIM)]))
    return rows


def _right_panel(
    state: ViewState,
    width: int,
    height: int,
    now: datetime,
    item: ConversationSummary | None,
    empty_text: str = "No conversation selected. Pick one to see its context.",
    collapse_pill: bool = False,
) -> list[Row]:
    # The provider of the conversation shown decides the wording, the mascot and the quota block.
    labels = state.labels if item is None else state.labels_for(item.provider)
    accent = labels.accent_sgr
    rule_codes = accent if state.focus == "right" else DIM
    title: Row = (
        _header_with_pill([("Context Monitor", BOLD)], width, "[»]", _join_codes(BOLD, accent),
                          buttons=_header_buttons(state, "right", _join_codes(BOLD, accent)))
        if collapse_pill
        else _text("Context Monitor", BOLD)
    )
    head: list[Row] = [
        title,
        _text(f"Refresh in {state.refresh_in}s [r]", DIM),
        _text(HLINE * width, rule_codes),
    ]
    body: list[Row] = []
    if item is None:
        body += [_text(line, DIM) for line in wrap_width(empty_text, width)]
    else:
        stats = state.transcript[1] if state.transcript else None
        body.append(_line([("Model: ", ""), ((stats.model if stats and stats.model else "unknown"), BOLD)]))
        run_text, run_codes = _run_state(item)
        body.append(_line([(f"{labels.run_status}: ", ""), (run_text, run_codes)]))
        if item.is_waiting and item.waiting_for:
            body.append(_text(f"  {item.waiting_for}", DIM))
        body.append(_text(""))
        if stats is not None and stats.has_data:
            body += _usage_rows(stats, width)
            body.append(_text(""))
            labelled = [
                ("Input tokens", format_tokens(stats.input_tokens)),
                (labels.cache_read, format_tokens(stats.cache_read_tokens)),
                ("Output tokens", format_tokens(stats.output_tokens)),
                ("Context total", format_tokens(stats.context_tokens)),
            ]
        else:
            body.append(_text("No token data yet", DIM))
            body.append(_text(""))
            labelled = []
        labelled.append(("Steps", str(item.step_count)))
        if stats is not None and stats.last_turn_at is not None:
            last = f"{stats.last_turn_at.astimezone():%H:%M} ({relative_time(stats.last_turn_at, now)})"
        else:
            last = "—"
        labelled.append(("Last turn", last))
        body += [_text(f"{label:<14}{value}") for label, value in labelled]

    # Priority: head and body, then the quota (with a blank row above it), then the mascot. Each block is all or nothing.
    quota_figures, quota_hint = state.quota_for("" if item is None else item.provider)
    quota = _quota_rows(quota_figures, now, labels, quota_hint)
    room = height - len(head) - len(body)
    if quota and room < len(quota) + 1:
        quota = []  # no room for the quota block, so it is left out
    bottom = quota
    brand = _brand_rows(labels, width) if state.mascot else []
    if brand:
        mascot = brand + [_text("")] + quota  # 4 rows, a blank separator, then the quota
        if room >= len(mascot) + (1 if quota else 0):
            bottom = mascot
    if not bottom:
        return (head + body)[:height]
    return (head + body + [_text("")] * (room - len(bottom)) + bottom)[:height]


def _build_panel(name: str, state: ViewState, width: int, height: int, now: datetime, pane: str | None) -> list[Row]:
    if name == "list":
        return _left_panel(state, width, height, now, collapse_pill=pane == "left")
    if name == "center":
        return _center_panel(state, width, height, now, viewer=pane == "center")
    if pane == "right":
        return _right_panel(
            state, width, height, now, state.pinned,
            state.pinned_note or "Waiting for a conversation…", collapse_pill=True,
        )
    return _right_panel(state, width, height, now, selected_item(state))


# --------------------------------------------------------------------------
# Bottom strip: the current conversation over every provider's quota
# --------------------------------------------------------------------------

def _join_fit(parts: list[list[Seg]], width: int, sep: str = " · ") -> list[Seg]:
    """The leading ``parts`` that fit in ``width`` columns, joined by ``sep``. The first part is always kept (``fit_line`` cuts it
    if it is too wide); after it, the first part that does not fit ends the row."""
    return _join_spans(parts, width, sep)[0]


def _join_spans(parts: list[list[Seg]], width: int, sep: str = " · ") -> tuple[list[Seg], list[tuple[int, int]]]:
    """``_join_fit`` and the columns each kept part covers, as ``(start, end)`` pairs in part order."""
    segs: list[Seg] = []
    spans: list[tuple[int, int]] = []
    used = 0
    for index, part in enumerate(parts):
        lead: list[Seg] = [(sep, DIM)] if index else []
        lead_width = sum(display_width(text) for text, _codes in lead)
        size = sum(display_width(text) for text, _codes in part)
        if index and used + lead_width + size > width:
            break
        spans.append((used + lead_width, used + lead_width + size))
        segs += lead + part
        used += lead_width + size
    return segs, spans


def _bottom_conversation(state: ViewState, now: datetime, age: bool = True) -> tuple[list[list[Seg]], list[list[Seg]]]:
    """Parts of the conversation, most important first, as ``(core, detail)``: model, run state with its age, context, then the token counts."""
    item = state.pinned
    if item is None:
        return [[("No conversation", DIM)]], []
    stats = state.transcript[1] if state.transcript else None
    run_text, run_codes = _run_state(item)
    # The age sits beside the run state: how long it has been so. Without a state change time it is the last turn's.
    last = item.status_since or (stats.last_turn_at if stats is not None else None) or item.last_modified_time
    core: list[list[Seg]] = [
        [(stats.model if stats and stats.model else "unknown", BOLD)],
        [(run_text, run_codes)] + ([(f" {relative_time(last, now)}", GRAY)] if age else []),
    ]
    has_data = stats is not None and stats.has_data
    if has_data:
        pct = stats.usage_pct
        filled = round(BOTTOM_CTX_CELLS * pct / 100)
        color = _usage_color(pct)
        core.append([("ctx ", ""), ("█" * filled + "░" * (BOTTOM_CTX_CELLS - filled), color), (f" {pct:.0f}%", color)])
    detail: list[list[Seg]] = []
    if has_data:
        detail.append([(f"{format_tokens(stats.context_tokens)}/{format_tokens(stats.estimated_window)}", "")])
        detail.append([(f"in {format_tokens(stats.input_tokens)} out {format_tokens(stats.output_tokens)}", DIM)])
    return core, detail


def _bottom_quota(state: ViewState, name: str, now: datetime, label: bool = True, age: bool = True) -> list[Seg]:
    """One provider's quota in the bottom strip: its mark and name, the 5-hour and weekly remaining, and the age of the reading."""
    glyph, glyph_codes = _glyph(state, name)
    quota, hint = state.quota_for(name)
    head: list[Seg] = [(glyph, glyph_codes)] + ([(f" {name}", BOLD)] if label else [])
    if quota is None:
        return head + [(" not set up" if hint else " no data", DIM)]
    figures: list[list[Seg]] = [
        [(f"{label} ", ""), (f"{pct:.0f}%", _quota_color(pct))]
        for label, pct in (("5h", quota.five_hour_remaining_pct), ("wk", quota.weekly_remaining_pct))
        if pct is not None
    ]
    if age and quota.updated_at is not None:
        figures.append([(relative_time(quota.updated_at, now), DIM)])
    segs = head + [(" ", "")]
    for index, figure in enumerate(figures):
        if index:
            segs.append((" · ", DIM))
        segs += figure
    return segs


def _quota_parts(state: ViewState, names: tuple[str, ...], now: datetime, room: int, sep: str) -> list[list[Seg]]:
    """Every provider's quota in the longest form that fits ``room``: in full, without names (the mark stays), then without ages."""
    for label, age in ((True, True), (False, True), (False, False)):
        parts = [_bottom_quota(state, name, now, label, age) for name in names]
        if sum(display_width(text) for part in parts for text, _codes in part) + len(sep) * (len(parts) - 1) <= room:
            break
    return parts


def _bottom_rows(state: ViewState, now: datetime, width: int, height: int) -> list[Row]:
    """Rows of the bottom strip. Two rows: the conversation, then every provider's quota. One row (a short window) holds both.

    Parts that do not fit are dropped from the end, so a narrow strip keeps the first ones. The collapse pill sits at
    the right end of the first row.
    """
    budget = width - _header_reserve(state, width)
    names = state.desk_providers or ((state.new_provider,) if state.new_provider else ())
    core, detail = _bottom_conversation(state, now)
    if sum(display_width(text) for part in core for text, _codes in part) + 3 * (len(core) - 1) > budget:
        core, detail = _bottom_conversation(state, now, age=False)  # the age goes before the context does
    detail = detail if width >= BOTTOM_WIDE_COLS else []
    sep = f"  {VLINE}  "
    if state.message and height > 1:  # a notice takes the quota's place: the strip has no footer to show it in
        rows = [_join_fit(core + detail, budget), _join_fit([[(state.message, YELLOW)]], width)]
    elif state.message:  # one row: the conversation stays, the notice takes only the quota's place
        notice = [(state.message, YELLOW)]
        room = budget - display_width(state.message) - len(sep)
        talk = _join_fit(core + detail, room) if room > 0 and width >= BOTTOM_ONE_ROW_COLS else []
        rows = [_join_fit([talk, notice] if talk else [notice], budget, sep=sep)]
    elif height <= 1:  # one row: the conversation, then each provider's quota (the token counts go first when narrow)
        rows = [_strip_row(state, now, width)[0]]
    else:
        rows = [_join_fit(core + detail, budget), _join_fit(_quota_parts(state, names, now, width, sep), width, sep=sep)]
    codes = _join_codes(BOLD, state.labels.accent_sgr)
    first = _header_with_pill(rows[0], width, BOTTOM_PILL, codes, buttons=_header_buttons(state, "right", codes))
    return [first] + [(segs, "") for segs in rows[1:]]


def _strip_row(state: ViewState, now: datetime, width: int) -> tuple[list[Seg], tuple[int, int] | None]:
    """The one row of the bottom strip (no notice in its place) and the columns its quota part covers, None when it has none.

    A wide strip holds everything. A narrow one keeps the quota before the token counts, which are the first thing to go.
    """
    budget = width - _header_reserve(state, width)
    names = state.desk_providers or ((state.new_provider,) if state.new_provider else ())
    core, detail = _bottom_conversation(state, now)
    if sum(display_width(text) for part in core for text, _codes in part) + 3 * (len(core) - 1) > budget:
        core, detail = _bottom_conversation(state, now, age=False)  # the age goes before the context does
    detail = detail if width >= BOTTOM_WIDE_COLS else []
    if width >= BOTTOM_ONE_ROW_COLS:  # everything fits: the conversation, then each provider's quota
        sep = f"  {VLINE}  "
        talk = _join_fit(core + detail, budget)
        room = budget - sum(display_width(text) for text, _codes in talk) - len(sep)
        quota = _quota_parts(state, names, now, room, sep)
        segs, spans = _join_spans([talk] + quota, budget, sep)
        first = 1  # the quota parts follow the conversation
    else:
        used = sum(display_width(text) for part in core for text, _codes in part) + 3 * len(core)
        quota = _quota_parts(state, names, now, budget - used, " · ")
        segs, spans = _join_spans(core + quota + detail, budget)
        first = len(core)
    if not quota or first + len(quota) > len(spans):
        return segs, None
    return segs, (spans[first][0], spans[first + len(quota) - 1][1])


def _on_quota(state: ViewState, width: int, x: int) -> bool:
    """True when column ``x`` of the one-row bottom strip is on its quota part. A notice in that place is not a quota."""
    if state.message:
        return False
    span = _strip_row(state, state.now or datetime.now(timezone.utc), width)[1]
    return span is not None and span[0] <= x < span[1]


def _header_reserve(state: ViewState, width: int) -> int:
    """Columns the buttons and the pill take at the right end of the context pane's first row (0 when there is no room)."""
    if not _pill_fits(width):
        return 0
    kept = _button_spans(width, [(kind, label) for kind, label, _codes in _header_buttons(state, "right", "")])
    return PILL_WIDTH + sum(display_width(label) for _kind, label, _start, _end in kept)


# --------------------------------------------------------------------------
# Screen assembly
# --------------------------------------------------------------------------

def top_pills(state: ViewState) -> tuple[str, str]:
    """Collapse / expand buttons at the left and right ends of the standalone top bar."""
    left = " [« Left] " if state.show_left else " [◀ Left] "
    right = " [Right »] " if state.show_right else " [Context ▶] "
    return left, right


def _pill_fits(width: int) -> bool:
    return width >= PILL_WIDTH + 3


def _button_spans(width: int, kinds: list[tuple[str, str]]) -> list[tuple[str, str, int, int]]:
    """(kind, label, start, end) of the header buttons a row ``width`` wide keeps, placed left of the collapse pill.

    ``kinds`` lists (kind, label) by priority: the first sits next to the collapse pill and is kept longest. A row too
    narrow for all of them drops the last ones first, so the [>_] button goes before [Set].
    """
    if not _pill_fits(width):
        return []
    kept = 0
    for count in range(1, min(len(kinds), len(BUTTONS_MIN_WIDTH)) + 1):
        if width >= BUTTONS_MIN_WIDTH[count - 1]:
            kept = count
    spans: list[tuple[str, str, int, int]] = []
    end = width - PILL_WIDTH
    for kind, label in kinds[:kept]:
        start = end - display_width(label)
        spans.append((kind, label, start, end))
        end = start
    return spans


def _header_buttons(state: ViewState, home: str, codes: str) -> list[tuple[str, str, str]]:
    """The buttons on pane ``home``'s title row ("left" or "right"), by priority: [Set], then [>_]. Each is (kind, label, codes)."""
    buttons: list[tuple[str, str, str]] = []
    if state.settings_button and state.settings_home == home:
        buttons.append(("settings", SETTINGS_PILL, codes))
    if state.terminal_button and state.terminal_home == home:
        buttons.append(("terminal", TERMINAL_OPEN_PILL if state.terminal_open else TERMINAL_PILL, codes))
    return buttons


def _on_button(state: ViewState, home: str, width: int, x: int) -> str | None:
    """The kind of the header button of pane ``home`` under column ``x`` on a row ``width`` wide, or None."""
    for kind, _label, start, end in _button_spans(width, [(k, label) for k, label, _codes in _header_buttons(state, home, "")]):
        if start <= x < end:
            return kind
    return None


def button_homes(left_shown: bool, right_shown: bool) -> tuple[str, str]:
    """(settings home, terminal home): the pane whose title row holds [Set], and the one that holds [>_].

    Each button is drawn once: [Set] on the list pane and [>_] on the context pane, and a hidden pane hands both to the other.
    With both panes hidden, neither button is drawn: ("", "").
    """
    if left_shown:
        return "left", "right" if right_shown else "left"
    if right_shown:
        return "right", "right"
    return "", ""


def _header_with_pill(
    segs: list[Seg], width: int, pill: str, pill_codes: str,
    buttons: list[tuple[str, str, str]] | None = None,
) -> Row:
    """A pane header row: its text on the left, the collapse pill flush right, and the buttons just left of it.

    ``buttons`` are (kind, label, codes) by priority; the ones the row has no room for are left out (``_button_spans``).
    """
    if not _pill_fits(width):
        return (fit_line(segs, width), "")
    listed = buttons or []
    spans = _button_spans(width, [(kind, label) for kind, label, _codes in listed])
    codes = {kind: button_codes for kind, _label, button_codes in listed}
    reserve = sum(display_width(label) for _kind, label, _start, _end in spans)
    body = fit_line(segs, width - PILL_WIDTH - reserve)
    left = [(label, codes[kind]) for kind, label, _start, _end in reversed(spans)]
    return (body + left + [(pill, pill_codes)], "")


def _top_bar(state: ViewState, cols: int) -> list[Seg]:
    mouse = "on" if state.mouse_enabled else "off"
    parts = [
        f" {state.bin_name} {__version__}",
        f"ws: {_workspace_text(workspace_names(state), state.workspace)}",
        f"focus: {FOCUS_NAMES[state.focus]}",
        f"mouse: {mouse}",
    ]
    if state.query:
        parts.append(f"filter: /{state.query}")
    picked = selected_providers(state)
    if picked:
        parts.append(f"provider: {', '.join(picked)}")
    parts.append(f"[{state.interval:g}s auto-refresh]")
    left_pill, right_pill = top_pills(state)
    middle = pad_width(" │ ".join(parts) + " ", max(0, cols - display_width(left_pill) - display_width(right_pill)))
    return fit_line([(left_pill, BOLD), (middle, ""), (right_pill, BOLD)], cols, base=REVERSE)


def _render_panels(state: ViewState, geometry: Geometry, now: datetime, pane: str | None = None) -> list[str]:
    columns = [
        (_build_panel(name, state, width, geometry.body_h, now, pane), width)
        for name, _x, width in geometry.columns
    ]
    return _compose(columns, geometry.body_h)


def render_screen(state: ViewState, cols: int, rows: int) -> str:
    """Render one full standalone frame of exactly ``rows`` lines, none wider than ``cols``.

    Scroll bookkeeping (``list_offset``, ``dropdown_offset``, ``transcript_scroll``,
    ``selected``) is clamped back into ``state`` so the next key press starts
    from a valid position.
    """
    cols = max(1, int(cols))
    rows = max(1, int(rows))
    now = state.now or datetime.now(timezone.utc)
    geometry = compute_geometry(state, cols, rows)
    lines = [emit(_top_bar(state, cols))]
    lines += _render_panels(state, geometry, now)
    lines += [emit(fit_line(segs, cols, base)) for segs, base in geometry.footer]
    return "\n".join(lines[:rows])


def render_pane(pane: str, state: ViewState, cols: int, rows: int) -> str:
    """Render the Left (``"left"``) or Right (``"right"``) tmux pane as a full-size frame."""
    cols = max(1, int(cols))
    rows = max(1, int(rows))
    now = state.now or datetime.now(timezone.utc)
    if pane == "right" and state.layout == LAYOUT_BOTTOM:
        return "\n".join(emit(fit_line(segs, cols, base)) for segs, base in _bottom_rows(state, now, cols, rows))
    geometry = compute_geometry(state, cols, rows, pane=pane)
    lines = _render_panels(state, geometry, now, pane=pane)
    lines += [emit(fit_line(segs, cols, base)) for segs, base in geometry.footer]
    return "\n".join(lines[:rows])
