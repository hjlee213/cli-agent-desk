"""Pinned Composer pane: a multiline prompt box under the centre ``agy`` pane.

``agy-tui --pane composer`` runs this in the bottom of the centre column. Enter
sends the text to the live centre pane through a dedicated tmux paste buffer, so
the user's own tmux buffers are never touched. Pure stdlib; 16-colour SGR only.
"""

from __future__ import annotations

import codecs
import os
import re
import select
import signal
import sys
import termios
import time
import tty
import unicodedata
from dataclasses import dataclass, field

from .keys import MOUSE_OFF, MOUSE_ON, MouseEvent, incomplete_tail
from .providers.base import UiLabels
from .tmux_launcher import Tmux, TmuxError
from .ui import BOLD, CYAN, DIM, GREEN, RED, LABELS, char_width, display_width, emit, fit_line, truncate_width

PASTE_START = "\x1b[200~"
PASTE_END = "\x1b[201~"
HISTORY_LIMIT = 100
WHEEL_LINES = 3
PREFIX = "❯ "
CONTINUATION_PREFIX = "  "
PLACEHOLDER = "Type prompt… (Enter send · Alt+Enter/Ctrl+J newline)"
HEADER_TITLE = "Composer"

def header_hint(labels: UiLabels = LABELS) -> str:
    return f"F5 Hide · {labels.switch_hint}"


def footer_hints(labels: UiLabels = LABELS) -> str:
    return f"Enter Send  ^J/M-Enter Line  ↑/↓ Hist  ^U Clear  {labels.switch_hint}  F5 Hide"


SENT_NOTICE = "Sent ✓"
HEADER_CODES = f"{BOLD};{CYAN}"

# Single control bytes that have a fixed meaning in the composer.
_NAMED_KEYS = {
    "\r": "enter",
    "\n": "newline",
    "\x7f": "backspace",
    "\x08": "backspace",
    "\x01": "home",
    "\x05": "end",
    "\x07": "ctrl_g",
    "\x0b": "ctrl_k",
    "\x15": "ctrl_u",
    "\x17": "ctrl_w",
    "\x03": "ctrl_c",
}
# Escape sequences with a fixed meaning. Matched longest first.
_ESC_SEQUENCES = {
    "\x1b\r": "newline",
    "\x1b\n": "newline",
    "\x1b[13;2u": "newline",
    "\x1b[27;2;13~": "newline",
    "\x1b[3~": "delete",
    "\x1b[A": "up", "\x1bOA": "up",
    "\x1b[B": "down", "\x1bOB": "down",
    "\x1b[C": "right", "\x1bOC": "right",
    "\x1b[D": "left", "\x1bOD": "left",
    "\x1b[H": "home", "\x1bOH": "home", "\x1b[1~": "home",
    "\x1b[F": "end", "\x1bOF": "end", "\x1b[4~": "end",
}
_ESC_SEQUENCES_LONGEST_FIRST = sorted(_ESC_SEQUENCES, key=len, reverse=True)
_SGR_MOUSE_RE = re.compile(r"\x1b\[<(\d+);(\d+);(\d+)([Mm])")


@dataclass(frozen=True)
class PasteEvent:
    """Text delivered by a bracketed paste; newlines inside it are content, not Enter."""

    text: str


def tokenize_composer_input(text: str) -> list[str | MouseEvent | PasteEvent]:
    """Split decoded terminal input into named keys, plain characters, mouse reports and pastes.

    Named keys are multi-character strings (``"enter"``, ``"ctrl_u"``); a plain
    character is always exactly one code point, so the two never collide.
    An unfinished bracketed paste at the end is left out; ``incomplete_composer_tail``
    tells the caller to keep those bytes until the end marker arrives.
    """
    tokens: list[str | MouseEvent | PasteEvent] = []
    i = 0
    n = len(text)
    while i < n:
        if text.startswith(PASTE_START, i):
            end = text.find(PASTE_END, i + len(PASTE_START))
            if end < 0:
                break
            tokens.append(PasteEvent(text[i + len(PASTE_START):end]))
            i = end + len(PASTE_END)
            continue
        if text[i] != "\x1b":
            tokens.append(_NAMED_KEYS.get(text[i], text[i]))
            i += 1
            continue
        mouse = _SGR_MOUSE_RE.match(text, i)
        if mouse:
            tokens.append(MouseEvent(int(mouse[1]), int(mouse[2]), int(mouse[3]), mouse[4] == "M"))
            i = mouse.end()
            continue
        sequence = next((seq for seq in _ESC_SEQUENCES_LONGEST_FIRST if text.startswith(seq, i)), None)
        if sequence is not None:
            tokens.append(_ESC_SEQUENCES[sequence])
            i += len(sequence)
            continue
        if text[i + 1:i + 2] in ("[", "O") and i + 2 < n:
            # Unknown CSI/SS3 sequence (F-keys, Insert, ...): swallow it through its final byte.
            j = i + 2
            while j < n and not ("@" <= text[j] <= "~"):
                j += 1
            i = j + 1
            continue
        tokens.append("esc")
        i += 1
    return tokens


def incomplete_composer_tail(text: str) -> int:
    """Index where input that is not yet complete starts (``len(text)`` when everything is complete)."""
    start = text.rfind(PASTE_START)
    if start >= 0 and text.find(PASTE_END, start + len(PASTE_START)) < 0:
        return start
    return incomplete_tail(text)


def _clean_text(text: str) -> str:
    """Normalise line endings to ``\\n`` and drop every other control character."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return "".join(ch for ch in text if ch == "\n" or unicodedata.category(ch) != "Cc")


@dataclass
class ComposerState:
    """The editable buffer, cursor, submit history and the footer notice."""

    lines: list[str] = field(default_factory=lambda: [""])
    row: int = 0
    col: int = 0  # index into lines[row], in code points (not display columns)
    scroll_row: int = 0
    history: list[str] = field(default_factory=list)
    history_index: int | None = None
    draft_backup: str = ""
    notice: str = ""
    notice_until: float = 0.0
    notice_is_error: bool = False

    @property
    def text(self) -> str:
        return "\n".join(self.lines)

    def set_text(self, text: str) -> None:
        self.lines = _clean_text(text).split("\n")
        self.row = len(self.lines) - 1
        self.col = len(self.lines[-1])

    def insert_text(self, text: str) -> None:
        pieces = _clean_text(text).split("\n")
        line = self.lines[self.row]
        before, after = line[:self.col], line[self.col:]
        if len(pieces) == 1:
            self.lines[self.row] = before + pieces[0] + after
            self.col += len(pieces[0])
            return
        self.lines[self.row:self.row + 1] = [before + pieces[0], *pieces[1:-1], pieces[-1] + after]
        self.row += len(pieces) - 1
        self.col = len(pieces[-1])

    def insert_newline(self) -> None:
        self.insert_text("\n")

    def backspace(self) -> None:
        if self.col > 0:
            line = self.lines[self.row]
            self.lines[self.row] = line[:self.col - 1] + line[self.col:]
            self.col -= 1
        elif self.row > 0:
            previous = self.lines[self.row - 1]
            self.col = len(previous)
            self.lines[self.row - 1] = previous + self.lines.pop(self.row)
            self.row -= 1

    def delete(self) -> None:
        line = self.lines[self.row]
        if self.col < len(line):
            self.lines[self.row] = line[:self.col] + line[self.col + 1:]
        elif self.row < len(self.lines) - 1:
            self.lines[self.row] = line + self.lines.pop(self.row + 1)

    def move_left(self) -> None:
        if self.col > 0:
            self.col -= 1
        elif self.row > 0:
            self.row -= 1
            self.col = len(self.lines[self.row])

    def move_right(self) -> None:
        if self.col < len(self.lines[self.row]):
            self.col += 1
        elif self.row < len(self.lines) - 1:
            self.row += 1
            self.col = 0

    def move_up(self) -> None:
        if self.row == 0:
            self.history_prev()
            return
        self.row -= 1
        self.col = min(self.col, len(self.lines[self.row]))

    def move_down(self) -> None:
        if self.row == len(self.lines) - 1:
            self.history_next()
            return
        self.row += 1
        self.col = min(self.col, len(self.lines[self.row]))

    def move_rows(self, delta: int) -> None:
        """Move the cursor ``delta`` lines inside the buffer (mouse wheel); history is not involved."""
        self.row = min(max(self.row + delta, 0), len(self.lines) - 1)
        self.col = min(self.col, len(self.lines[self.row]))

    def move_home(self) -> None:
        self.col = 0

    def move_end(self) -> None:
        self.col = len(self.lines[self.row])

    def clear_to_start(self) -> None:
        """Ctrl+U: drop the text before the cursor on this line, or the whole buffer when the cursor is at column 0."""
        if self.col == 0:
            self.clear_all()
            return
        self.lines[self.row] = self.lines[self.row][self.col:]
        self.col = 0

    def clear_to_end(self) -> None:
        self.lines[self.row] = self.lines[self.row][:self.col]

    def delete_word_back(self) -> None:
        if self.col == 0:
            self.backspace()
            return
        line = self.lines[self.row]
        start = self.col
        while start > 0 and line[start - 1].isspace():
            start -= 1
        while start > 0 and not line[start - 1].isspace():
            start -= 1
        self.lines[self.row] = line[:start] + line[self.col:]
        self.col = start

    def clear_all(self) -> None:
        self.lines = [""]
        self.row = 0
        self.col = 0
        self.scroll_row = 0
        self.history_index = None
        self.draft_backup = ""

    def history_prev(self) -> None:
        if not self.history:
            return
        if self.history_index is None:
            self.draft_backup = self.text
            self.history_index = len(self.history) - 1
        elif self.history_index > 0:
            self.history_index -= 1
        else:
            return
        self.set_text(self.history[self.history_index])

    def history_next(self) -> None:
        if self.history_index is None:
            return
        if self.history_index < len(self.history) - 1:
            self.history_index += 1
            self.set_text(self.history[self.history_index])
            return
        self.history_index = None
        self.set_text(self.draft_backup)
        self.draft_backup = ""

    def submit(self) -> str | None:
        """Return the whole buffer and clear it; None (buffer untouched) when it is blank."""
        text = self.text
        if not text.strip():
            return None
        if not self.history or self.history[-1] != text:
            self.history.append(text)
            del self.history[:-HISTORY_LIMIT]
        self.clear_all()
        return text

    def set_notice(self, msg: str, duration: float = 3.0, error: bool = False, now: float | None = None) -> None:
        self.notice = msg
        self.notice_is_error = error
        self.notice_until = (time.monotonic() if now is None else now) + duration


def _wrap_spans(line: str, width: int) -> list[tuple[int, int]]:
    """(start, end) index spans that split ``line`` into rows at most ``width`` columns wide.

    Breaks fall between characters, so a 2-column Hangul syllable moves whole to
    the next row. A character wider than ``width`` still gets a row of its own.
    An empty line still has one span.
    """
    spans: list[tuple[int, int]] = []
    start = 0
    used = 0
    for index, ch in enumerate(line):
        cw = char_width(ch)
        if index > start and used + cw > width:
            spans.append((start, index))
            start = index
            used = 0
        used += cw
    spans.append((start, len(line)))
    return spans


def wrap_composer_lines(
    lines: list[str], inner_width: int, cursor_row: int, cursor_col: int,
) -> tuple[list[tuple[int, str]], int, int]:
    """Wrap logical lines into visual rows; returns ``(rows, cursor_visual_row, cursor_visual_col)``.

    Each visual row is ``(logical_row_index, text)``. The cursor's visual column
    is a display-column count, so wide characters are measured correctly.
    """
    width = max(1, inner_width)
    visual: list[tuple[int, str]] = []
    cursor_vis_row = 0
    cursor_vis_col = 0
    cursor_found = False
    for row_index, line in enumerate(lines):
        spans = _wrap_spans(line, width)
        for k, (start, end) in enumerate(spans):
            last = k == len(spans) - 1
            on_row = row_index == cursor_row and not cursor_found and start <= cursor_col and (cursor_col < end or last)
            if on_row:
                cursor_found = True
                cursor_vis_row = len(visual)
                cursor_vis_col = display_width(line[start:min(cursor_col, end)])
            visual.append((row_index, line[start:end]))
    return visual, cursor_vis_row, cursor_vis_col


def _header_line(cols: int, labels: UiLabels = LABELS) -> str:
    title_w = display_width(HEADER_TITLE)
    room = cols - title_w - 1
    hint = truncate_width(header_hint(labels), room) if room > 0 else ""
    if not hint:
        return emit(fit_line([(HEADER_TITLE, HEADER_CODES)], cols))
    gap = cols - title_w - display_width(hint)
    return emit(fit_line([(HEADER_TITLE, HEADER_CODES), (" " * gap, ""), (hint, DIM)], cols))


def render_composer(
    state: ComposerState, cols: int, rows: int, now: float | None = None, labels: UiLabels = LABELS,
) -> tuple[str, tuple[int, int]]:
    """One frame of exactly ``rows`` lines, none wider than ``cols``; returns ``(frame, (cursor_row, cursor_col))``.

    Layout: rows >= 4 gives header, input viewport and footer; rows 2-3 give
    header and viewport; rows == 1 gives the viewport alone. ``state.scroll_row``
    is moved only as far as needed to keep the cursor on screen.
    """
    cols = max(1, int(cols))
    rows = max(1, int(rows))
    now = time.monotonic() if now is None else now
    has_header = rows >= 2
    has_footer = rows >= 4
    viewport = rows - int(has_header) - int(has_footer)
    prefix_w = display_width(PREFIX)
    visual, cursor_vis_row, cursor_vis_col = wrap_composer_lines(
        state.lines, cols - prefix_w, state.row, state.col,
    )

    if cursor_vis_row < state.scroll_row:
        state.scroll_row = cursor_vis_row
    elif cursor_vis_row >= state.scroll_row + viewport:
        state.scroll_row = cursor_vis_row - viewport + 1
    state.scroll_row = min(max(0, state.scroll_row), max(0, len(visual) - viewport))

    frame: list[str] = []
    if has_header:
        frame.append(_header_line(cols, labels))
    empty = state.text == ""
    for offset in range(viewport):
        index = state.scroll_row + offset
        if index >= len(visual):
            frame.append(emit(fit_line([], cols)))
            continue
        _row, segment = visual[index]
        if index == 0:
            segs = [(PREFIX, HEADER_CODES), (segment, "")]
            if empty:
                segs.append((PLACEHOLDER, DIM))
        else:
            segs = [(CONTINUATION_PREFIX, ""), (segment, "")]
        frame.append(emit(fit_line(segs, cols)))
    if has_footer:
        if state.notice and now < state.notice_until:
            footer = [(state.notice, RED if state.notice_is_error else GREEN)]
        else:
            footer = [(footer_hints(labels), DIM)]
        frame.append(emit(fit_line(footer, cols)))

    cursor_row = (1 if has_header else 0) + (cursor_vis_row - state.scroll_row) + 1
    cursor_col = prefix_w + cursor_vis_col + 1
    return "\n".join(frame), (min(max(cursor_row, 1), rows), min(max(cursor_col, 1), cols))


def _center_pane(tmux: Tmux) -> str:
    center_opt = tmux.names.opt("center")
    center = tmux.run("show-options", "-v", "-t", tmux.names.session, center_opt)
    if not center:
        raise TmuxError(f"workspace option {center_opt} is not set; start the workspace with {tmux.names.bin_name}")
    return center


def send_prompt_to_center(tmux: Tmux, text: str, *, submit_delay: float = 0.05, focus_center: bool = False) -> str:
    """Paste ``text`` into the live centre pane and press Enter; returns the centre pane id.

    The centre is looked up on every send, because switching conversations moves it.
    A centre in copy mode is returned to normal first, or the paste would land in
    the scrollback. The text goes through the dedicated ``agy-composer`` buffer,
    which ``-d`` removes after pasting, so the user's own paste buffers stay as they were.
    """
    center = _center_pane(tmux)
    if tmux.run("display-message", "-p", "-t", center, "#{pane_in_mode}") == "1":
        tmux.run("copy-mode", "-q", "-t", center)
    tmux.load_buffer(text)
    tmux.run("paste-buffer", "-p", "-d", "-r", "-b", tmux.names.composer_buffer, "-t", center)
    if submit_delay > 0:
        time.sleep(submit_delay)
    tmux.run("send-keys", "-t", center, "Enter")
    if focus_center:
        tmux.run("select-pane", "-t", center)
    return center


def focus_center_pane(tmux: Tmux) -> str:
    center = _center_pane(tmux)
    tmux.run("select-pane", "-t", center)
    return center


def _ignore_signal(signum: int, frame: object) -> None:
    """SIGWINCH needs no handler of its own: the wake-up byte makes the loop redraw."""


def _on_terminate(signum: int, frame: object) -> None:
    raise SystemExit(128 + signum)


_KEY_ACTIONS = {
    "backspace": ComposerState.backspace,
    "delete": ComposerState.delete,
    "left": ComposerState.move_left,
    "right": ComposerState.move_right,
    "up": ComposerState.move_up,
    "down": ComposerState.move_down,
    "home": ComposerState.move_home,
    "end": ComposerState.move_end,
    "newline": ComposerState.insert_newline,
    "ctrl_u": ComposerState.clear_to_start,
    "ctrl_k": ComposerState.clear_to_end,
    "ctrl_w": ComposerState.delete_word_back,
    "ctrl_c": ComposerState.clear_all,
}


class ComposerApp:
    """Raw-tty loop for the composer pane: edits the buffer and sends it to the centre pane on Enter."""

    def __init__(
        self, tmux: Tmux, state: ComposerState | None = None, fd: int | None = None, labels: UiLabels = LABELS,
    ) -> None:
        self.tmux = tmux
        self.labels = labels
        self.state = state or ComposerState()
        self.fd = sys.stdin.fileno() if fd is None else fd
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._pending = ""
        self._running = True
        self._saved_attrs: list | None = None
        self._wake_r: int | None = None
        self._last_frame: str | None = None
        self._last_size: tuple[int, int] | None = None

    # ----- lifecycle -------------------------------------------------------

    def run(self) -> None:
        if not os.isatty(self.fd):
            raise SystemExit(f"{self.tmux.names.bin_name} --pane composer needs an interactive terminal; "
                             "use --once for a static frame")
        self._saved_attrs = termios.tcgetattr(self.fd)
        previous = self._install_signals()
        # Signals write a byte here (via set_wakeup_fd), so select() wakes at once instead of waiting out its timeout.
        wake_r, wake_w = os.pipe()
        os.set_blocking(wake_r, False)
        os.set_blocking(wake_w, False)
        old_wakeup = signal.set_wakeup_fd(wake_w, warn_on_full_buffer=False)
        self._wake_r = wake_r
        try:
            self._enter()
            self._loop()
        finally:
            self._leave()
            self._wake_r = None
            signal.set_wakeup_fd(old_wakeup)
            os.close(wake_r)
            os.close(wake_w)
            for sig, handler in previous.items():
                signal.signal(sig, handler)

    def _install_signals(self) -> dict[int, object]:
        previous = {sig: signal.getsignal(sig) for sig in (signal.SIGWINCH, signal.SIGTERM, signal.SIGINT)}
        signal.signal(signal.SIGWINCH, _ignore_signal)
        signal.signal(signal.SIGTERM, _on_terminate)
        signal.signal(signal.SIGINT, _on_terminate)
        return previous

    def _enter(self) -> None:
        tty.setraw(self.fd)
        termios.tcflush(self.fd, termios.TCIFLUSH)
        sys.stdout.write("\x1b[?1049h\x1b[?25h\x1b[?2004h" + MOUSE_ON + "\x1b[2J")
        sys.stdout.flush()
        self._last_frame = None

    def _leave(self) -> None:
        sys.stdout.write(MOUSE_OFF + "\x1b[?2004l\x1b[?25h\x1b[?1049l")
        sys.stdout.flush()
        if self._saved_attrs is not None:
            termios.tcsetattr(self.fd, termios.TCSADRAIN, self._saved_attrs)

    # ----- main loop -------------------------------------------------------

    def _loop(self) -> None:
        while self._running:
            self._draw()
            # The timeout keeps the footer notice honest: it reverts to the hints once it expires.
            ready, _, _ = select.select([self.fd, self._wake_r], [], [], 0.5)
            if self.fd in ready:
                self._read_input()
            if self._wake_r in ready:
                os.read(self._wake_r, 64)

    def _size(self) -> tuple[int, int]:
        try:
            size = os.get_terminal_size(self.fd)
        except OSError:
            return 80, 24
        return size.columns, size.lines

    def _draw(self) -> None:
        cols, rows = self._size()
        frame, (cursor_row, cursor_col) = render_composer(self.state, cols, rows, labels=self.labels)
        out = ""
        if (cols, rows) != self._last_size:
            out += "\x1b[2J"  # a resize can leave stale rows behind, so clear once
            self._last_size = (cols, rows)
            self._last_frame = None
        if frame != self._last_frame:
            out += "".join(f"\x1b[{index};1H{line}" for index, line in enumerate(frame.split("\n"), start=1))
            self._last_frame = frame
        out += f"\x1b[{cursor_row};{cursor_col}H"
        sys.stdout.write(out)
        sys.stdout.flush()

    def _read_input(self) -> None:
        data = os.read(self.fd, 256)
        if not data:
            self._running = False
            return
        self.feed(self._decoder.decode(data))

    def feed(self, decoded: str) -> None:
        """Handle decoded terminal text; an incomplete escape or paste is kept for the next call."""
        text = self._pending + decoded
        cut = incomplete_composer_tail(text)
        self._pending = text[cut:]
        for token in tokenize_composer_input(text[:cut]):
            self._handle(token)

    # ----- keys ------------------------------------------------------------

    def _handle(self, token: str | MouseEvent | PasteEvent) -> None:
        state = self.state
        if isinstance(token, PasteEvent):
            state.insert_text(token.text)
            return
        if isinstance(token, MouseEvent):
            if token.is_wheel_up:
                state.move_rows(-WHEEL_LINES)
            elif token.is_wheel_down:
                state.move_rows(WHEEL_LINES)
            return
        if len(token) == 1:
            state.insert_text(token)  # plain character; control bytes are stripped by insert_text
            return
        if token == "enter":
            self._send()
        elif token == "ctrl_g":
            self._focus_center()
        elif token == "esc":
            state.notice_until = 0.0
        elif token in _KEY_ACTIONS:
            _KEY_ACTIONS[token](state)

    def _send(self) -> None:
        text = self.state.submit()
        if text is None:
            return
        try:
            send_prompt_to_center(self.tmux, text)
        except TmuxError as exc:
            # Nothing is lost: the text goes back into the buffer so the user can retry.
            if self.state.history and self.state.history[-1] == text:
                self.state.history.pop()
            self.state.set_text(text)
            self.state.set_notice(f"Not sent: {exc}", duration=6.0, error=True)
            return
        self.state.set_notice(SENT_NOTICE, duration=2.0)

    def _focus_center(self) -> None:
        try:
            focus_center_pane(self.tmux)
        except TmuxError as exc:
            self.state.set_notice(f"Focus failed: {exc}", duration=6.0, error=True)
