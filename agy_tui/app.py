"""Interactive event loop, mouse handling and launcher for agy-tui.

One loop serves three modes:

* ``standalone`` - the full screen; ``agy`` runs inline with the terminal restored.
* ``left`` - the tmux sidebar; switching conversations goes through ``bridge``,
  which rewrites the shared state file and respawns the centre pane.
* ``right`` - the tmux context monitor, pinned to the conversation in the shared
  state file and locking onto a brand-new conversation when one appears.
"""

from __future__ import annotations

import codecs
import math
import os
import select
import shutil
import signal
import subprocess
import sys
import termios
import time
import tty
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from subprocess import DEVNULL
from typing import Callable, Protocol

from .active_state import (
    DEFAULT_STATE_PATH,
    ActiveState,
    read_active_state,
    resolve_new_conversation,
    write_active_state,
)
from .data import (
    ContextStats,
    ConversationSummary,
    TranscriptMessage,
    discover_workspaces,
    existing_dir,
    load_conversations,
    load_quota,
    load_transcript,
)
from .keys import DOUBLE_CLICK_SECONDS, MOUSE_OFF, MOUSE_ON, MouseEvent, incomplete_tail, tokenize_keys
from .layout_store import clear_layout, read_layout, with_deltas, write_layout
from .tmux_launcher import Tmux, TmuxError, reset_pane_widths, save_current_tmux_widths, toggle_pane
from .ui import (
    RESIZE_STEP,
    ViewState,
    clamp_selection,
    hit_test,
    layout_mode,
    render_pane,
    render_screen,
    selected_item,
    target_workspace,
    three_column_widths,
    visible_items,
)

__all__ = ["App", "build_pane_snapshot", "build_snapshot", "reload_state", "tokenize_keys"]

ENTER_SCREEN = "\x1b[?1049h\x1b[?25l"
LEAVE_SCREEN = "\x1b[?25h\x1b[?1049l"
REFRESH_SECONDS = 15.0
NOTICE_SECONDS = 4.0
SCROLL_STEP = 5
WHEEL_LINES = 3
NEXT_FOCUS = {"list": "center", "center": "right", "right": "list"}
Transcript = tuple[list[TranscriptMessage], ContextStats]


class CenterBridge(Protocol):
    """Switches the tmux centre pane to a conversation (or a fresh session when ``item`` is None)."""

    def switch(self, item: ConversationSummary | None, workspace: str, known_ids: list[str]) -> None: ...


def reload_state(state: ViewState) -> None:
    """Re-read conversations, workspaces and quota while keeping the current workspace if possible."""
    previous = state.workspace
    state.conversations = load_conversations()
    state.workspaces = discover_workspaces(state.conversations)
    state.workspace_index = state.workspaces.index(previous) if previous in state.workspaces else 0
    state.quota = load_quota()


def pinned_for(active: ActiveState, conversations: list[ConversationSummary]) -> ConversationSummary | None:
    """The conversation named by the state file, or a placeholder while the database has not caught up."""
    if active.conversation_id is None:
        return None
    for conv in conversations:
        if conv.conversation_id == active.conversation_id:
            return conv
    return ConversationSummary(
        conversation_id=active.conversation_id,
        title=active.title or active.conversation_id[:8],
        preview="",
        step_count=0,
        last_modified_time=None,
        workspace_path=active.workspace_path,
        project_id="",
        status="",
        parent_conversation_id="",
    )


def build_snapshot(interval: float = REFRESH_SECONDS) -> ViewState:
    """Build a fully loaded state for a one-off standalone render, with the first conversation selected."""
    state = ViewState(interval=interval, refresh_in=math.ceil(interval))
    reload_state(state)
    state.selected = 1 if len(visible_items(state)) > 1 else 0
    state.now = datetime.now(timezone.utc)
    item = selected_item(state)
    if item is not None:
        state.transcript = load_transcript(item.conversation_id)
    return state


def build_pane_snapshot(pane: str, interval: float = REFRESH_SECONDS, state_path: Path | None = None) -> ViewState:
    """Loaded state for a one-off tmux pane render (``--once --pane left|right``)."""
    state = ViewState(interval=interval, refresh_in=math.ceil(interval))
    reload_state(state)
    state.now = datetime.now(timezone.utc)
    if pane == "right":
        active = read_active_state(state_path or DEFAULT_STATE_PATH) or ActiveState()
        state.pinned = pinned_for(active, state.conversations)
        if state.pinned is None:
            state.pinned_note = "Waiting for a new conversation…"
        else:
            state.transcript = load_transcript(state.pinned.conversation_id)
    else:
        state.selected = 1 if len(visible_items(state)) > 1 else 0
        item = selected_item(state)
        if item is not None:
            state.transcript = load_transcript(item.conversation_id)
    return state


def _mtime(path: Path) -> int | None:
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return None


class App:
    def __init__(
        self,
        interval: float = REFRESH_SECONDS,
        fd: int | None = None,
        mode: str = "standalone",
        bridge: CenterBridge | None = None,
        state_path: Path | None = None,
        tmux: Tmux | None = None,
        layout_path: Path | None = None,
    ) -> None:
        if mode not in ("standalone", "left", "right"):
            raise ValueError(f"unknown mode: {mode}")
        self.interval = interval
        self.mode = mode
        self.bridge = bridge
        self._tmux = tmux
        self.state_path = state_path or DEFAULT_STATE_PATH
        # None keeps widths in memory only; the CLI always passes the real layout file.
        self.layout_path = layout_path
        self.fd = sys.stdin.fileno() if fd is None else fd
        self.state = ViewState(interval=interval, refresh_in=math.ceil(interval))
        if layout_path is not None and mode == "standalone":
            saved = read_layout(layout_path)
            self.state.left_delta = saved.left_delta
            self.state.right_delta = saved.right_delta
        self._pane_width: int | None = None  # last width of this pane, to spot a border drag
        self._cache: dict[str, Transcript] = {}
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._pending = ""
        self._saved_attrs: list | None = None
        self._running = True
        self._resized = False
        self._last_refresh = 0.0
        self._notice_until = 0.0
        self._last_click: tuple[float, int] | None = None
        self._active = ActiveState()
        self._state_mtime: int | None = None

    # ----- lifecycle -------------------------------------------------------

    def run(self) -> None:
        if not os.isatty(self.fd):
            raise SystemExit("agy-tui needs an interactive terminal; use --once for a static frame")
        self._saved_attrs = termios.tcgetattr(self.fd)
        previous = self._install_signals()
        try:
            self._enter_screen()
            self.refresh_data()
            self._loop()
        finally:
            self._leave_screen()
            for sig, handler in previous.items():
                signal.signal(sig, handler)

    def _install_signals(self) -> dict[int, Callable | int | None]:
        previous = {sig: signal.getsignal(sig) for sig in (signal.SIGWINCH, signal.SIGTERM, signal.SIGINT)}
        signal.signal(signal.SIGWINCH, self._on_winch)
        signal.signal(signal.SIGTERM, self._on_terminate)
        signal.signal(signal.SIGINT, self._on_terminate)
        return previous

    def _on_winch(self, signum: int, frame: object) -> None:
        self._resized = True

    def _on_terminate(self, signum: int, frame: object) -> None:
        raise SystemExit(128 + signum)

    def _enter_screen(self) -> None:
        tty.setraw(self.fd)
        termios.tcflush(self.fd, termios.TCIFLUSH)
        mouse = MOUSE_ON if self.state.mouse_enabled else ""
        sys.stdout.write(ENTER_SCREEN + mouse + "\x1b[2J")
        sys.stdout.flush()

    def _leave_screen(self) -> None:
        # Mouse tracking is always switched off on the way out, even if the user toggled it.
        sys.stdout.write(MOUSE_OFF + LEAVE_SCREEN)
        sys.stdout.flush()
        if self._saved_attrs is not None:
            termios.tcsetattr(self.fd, termios.TCSADRAIN, self._saved_attrs)

    # ----- main loop -------------------------------------------------------

    def _loop(self) -> None:
        while self._running:
            if time.monotonic() - self._last_refresh >= self.interval:
                self.refresh_data()
            self._sync()
            self._draw()
            wait = self._last_refresh + self.interval - time.monotonic()
            ready, _, _ = select.select([self.fd], [], [], min(1.0, max(0.05, wait)))
            if ready:
                self._read_input()

    def _size(self) -> tuple[int, int]:
        try:
            size = os.get_terminal_size(self.fd)
        except OSError:
            return 80, 24
        return size.columns, size.lines

    def _draw(self) -> None:
        cols, rows = self._size()
        if self.mode == "standalone":
            frame = render_screen(self.state, cols, rows)
        else:
            frame = render_pane(self.mode, self.state, cols, rows)
        clear = "\x1b[2J" if self._resized else ""
        self._resized = False
        sys.stdout.write("\x1b[H" + clear + "\x1b[K\r\n".join(frame.split("\n")) + "\x1b[K\x1b[J")
        sys.stdout.flush()

    def _sync(self) -> None:
        state = self.state
        now = time.monotonic()
        state.refresh_in = max(0, math.ceil(self.interval - (now - self._last_refresh)))
        state.now = datetime.now(timezone.utc)
        if state.message and now >= self._notice_until:
            state.message = ""
        if self.mode == "right":
            self._sync_pinned(now)
        if self.mode != "standalone":
            self._check_pane_drag()
        clamp_selection(state)
        item = state.pinned if self.mode == "right" else selected_item(state)
        state.transcript = None if item is None else self._transcript(item.conversation_id)

    def _sync_pinned(self, now: float) -> None:
        """Follow the shared state file; resolve a fresh conversation when none is named yet."""
        path = self.state_path
        mtime = _mtime(path)
        if mtime != self._state_mtime:
            self._state_mtime = mtime
            self._active = read_active_state(path) or ActiveState()
            self._last_refresh = now  # a switch restarts the countdown
        if self._active.conversation_id is None:
            self.state.conversations = load_conversations()
            found = resolve_new_conversation(self.state.conversations, self._active)
            if found is not None:
                self._active = replace(
                    self._active,
                    conversation_id=found.conversation_id,
                    workspace_path=found.workspace_path or self._active.workspace_path,
                    title=found.title,
                )
                try:
                    write_active_state(self._active, path)
                except OSError as exc:
                    self._notify(f"could not record new conversation: {exc.strerror or exc}")
                self._state_mtime = _mtime(path)
                self._last_refresh = now
        self.state.pinned = pinned_for(self._active, self.state.conversations)
        self.state.pinned_note = "" if self.state.pinned else "Waiting for a new conversation…"

    def _transcript(self, conv_id: str) -> Transcript:
        if conv_id not in self._cache:
            self._cache[conv_id] = load_transcript(conv_id)
        return self._cache[conv_id]

    def refresh_data(self) -> None:
        reload_state(self.state)
        self._cache.clear()
        self._last_refresh = time.monotonic()

    def _read_input(self) -> None:
        data = os.read(self.fd, 256)
        if not data:
            self._running = False
            return
        text = self._pending + self._decoder.decode(data)
        cut = incomplete_tail(text)
        self._pending = text[cut:]
        for key in tokenize_keys(text[:cut]):
            if isinstance(key, MouseEvent):
                self._handle_mouse(key)
            else:
                self._handle_key(key)

    # ----- keyboard --------------------------------------------------------

    def _handle_key(self, key: str) -> None:
        state = self.state
        if key == "\x03":
            self._running = False
        elif state.dropdown_open:
            self._handle_dropdown_key(key)
        elif state.search_mode:
            self._handle_search_key(key)
        elif key in ("q", "Q"):
            self._running = False
        elif key == "m":
            self._toggle_mouse()
        elif key in ("[", "]", "="):
            self._resize_key(key)
        elif key in ("f2", "alt_1"):
            self._toggle_side("left")
        elif key in ("f3", "alt_2"):
            self._toggle_side("right")
        elif key in ("f4", "alt_0"):
            self._toggle_zen()
        elif self.mode == "right":
            if key == "r":
                self.refresh_data()
                self._notify("refreshed")
        elif key == "w":
            self._open_dropdown()
        elif key in ("up", "k"):
            self._move(-1)
        elif key in ("down", "j"):
            self._move(1)
        elif key == "K":
            self._scroll_transcript(SCROLL_STEP)
        elif key == "J":
            self._scroll_transcript(-SCROLL_STEP)
        elif key == "left":
            self._cycle_workspace(-1)
        elif key in ("right", "p"):
            self._cycle_workspace(1)
        elif key == "\t":
            state.focus = NEXT_FOCUS[state.focus]
        elif key == "/":
            state.search_mode = True
        elif key == "esc":
            self._set_query("")
        elif key in ("\r", "\n"):
            self._activate(selected_item(state))
        elif key == "o":
            self._open_window()
        elif key == "n":
            self._activate(None)
        elif key == "r":
            self.refresh_data()
            self._notify("refreshed")

    def _handle_search_key(self, key: str) -> None:
        state = self.state
        if key in ("\r", "\n"):
            state.search_mode = False
        elif key == "esc":
            state.search_mode = False
            self._set_query("")
        elif key in ("\x7f", "\x08"):
            self._set_query(state.query[:-1])
        elif key == "up":
            self._move(-1)
        elif key == "down":
            self._move(1)
        elif len(key) == 1 and key.isprintable():
            self._set_query(state.query + key)

    def _handle_dropdown_key(self, key: str) -> None:
        state = self.state
        last = len(state.workspaces) - 1
        if key in ("up", "k"):
            state.dropdown_cursor = max(0, state.dropdown_cursor - 1)
        elif key in ("down", "j"):
            state.dropdown_cursor = min(last, state.dropdown_cursor + 1)
        elif key in ("\r", "\n"):
            self._apply_dropdown(state.dropdown_cursor)
        elif key in ("esc", "w", "W"):
            state.dropdown_open = False
        elif key in ("q", "Q"):
            self._running = False

    def _move(self, step: int) -> None:
        if self.state.focus == "center":
            self._scroll_transcript(-step)
            return
        self._move_selection(step)

    def _move_selection(self, step: int) -> None:
        state = self.state
        count = len(visible_items(state))
        new = min(max(0, state.selected + step), count - 1)
        if new != state.selected:
            state.selected = new
            state.transcript_scroll = 0

    def _scroll_transcript(self, lines: int) -> None:
        self.state.transcript_scroll = max(0, self.state.transcript_scroll + lines)

    def _cycle_workspace(self, step: int) -> None:
        state = self.state
        count = len(state.workspaces)
        if count <= 1:
            return
        state.workspace_index = (state.workspace_index + step) % count
        state.selected = 0
        state.list_offset = 0
        state.transcript_scroll = 0

    def _set_query(self, query: str) -> None:
        state = self.state
        state.query = query
        state.selected = 0
        state.list_offset = 0
        state.transcript_scroll = 0

    def _open_dropdown(self) -> None:
        state = self.state
        state.dropdown_open = True
        state.dropdown_cursor = state.workspace_index
        state.focus = "list"

    def _apply_dropdown(self, index: int) -> None:
        state = self.state
        state.workspace_index = min(max(0, index), len(state.workspaces) - 1)
        state.dropdown_open = False
        state.selected = 0
        state.list_offset = 0
        state.transcript_scroll = 0

    # ----- pane widths -----------------------------------------------------

    def _resize_key(self, key: str) -> None:
        if self.mode == "standalone":
            self._resize_standalone(key)
        else:
            self._resize_tmux_pane(key)

    def _resize_standalone(self, key: str) -> None:
        """Adjust the 3-column side widths; ``=`` returns both to the default proportions."""
        state = self.state
        if key == "=":
            state.left_delta = 0
            state.right_delta = 0
            self._forget_saved_layout()
            self._notify("pane widths reset to the default proportions")
            return
        cols, _rows = self._size()
        if layout_mode(cols) != "three":
            self._notify("pane widths apply in the 95+ column layout")
            return
        step = RESIZE_STEP if key == "]" else -RESIZE_STEP
        if state.focus == "right":
            state.right_delta += step
        else:
            state.left_delta += step
        _, _, _, state.left_delta, state.right_delta = three_column_widths(cols, state.left_delta, state.right_delta)
        self._persist_deltas()

    def _persist_deltas(self) -> None:
        """Store the standalone deltas, keeping any tmux widths already in the file."""
        if self.layout_path is None:
            return
        state = self.state
        try:
            write_layout(with_deltas(read_layout(self.layout_path), state.left_delta, state.right_delta), self.layout_path)
        except OSError as exc:
            self._notify(f"could not save pane widths: {exc.strerror or exc}")

    def _forget_saved_layout(self) -> None:
        if self.layout_path is None:
            return
        try:
            clear_layout(self.layout_path)
        except OSError as exc:
            self._notify(f"could not clear saved pane widths: {exc.strerror or exc}")

    # ----- collapsing side panes -------------------------------------------

    def _toggle_side(self, side: str) -> None:
        """Collapse or expand the left/right pane: a standalone column, or a tmux pane in workspace mode."""
        if self.mode != "standalone":
            self._tmux_toggle(side)
            return
        state = self.state
        if side == "left":
            state.show_left = not state.show_left
        else:
            state.show_right = not state.show_right
        shown = state.show_left if side == "left" else state.show_right
        self._clamp_focus()
        self._notify(f"{'sidebar' if side == 'left' else 'context'} {'shown' if shown else 'hidden'}")

    def _toggle_zen(self) -> None:
        """Hide both side panes if either is visible, otherwise show both."""
        if self.mode != "standalone":
            self._tmux_toggle("zen")
            return
        state = self.state
        show = not (state.show_left or state.show_right)
        state.show_left = show
        state.show_right = show
        self._clamp_focus()
        self._notify("both side panes shown" if show else "zen: side panes hidden")

    def _clamp_focus(self) -> None:
        """Move focus off a hidden pane so keys keep landing somewhere visible."""
        state = self.state
        if (state.focus == "list" and not state.show_left) or (state.focus == "right" and not state.show_right):
            state.focus = "center"

    def _tmux_toggle(self, target: str) -> None:
        try:
            toggle_pane(self._tmux_client(), target)
        except (TmuxError, ValueError, OSError) as exc:
            self._notify(f"pane toggle failed: {exc}")

    def _tmux_client(self) -> Tmux:
        if self._tmux is None:
            self._tmux = Tmux()
        return self._tmux

    def _resize_tmux_pane(self, key: str) -> None:
        """``[`` narrows the pane's left edge and ``]`` widens its right edge; ``=`` resets all three."""
        try:
            if key == "=":
                left, centre, right = reset_pane_widths(self._tmux_client(), layout_path=self.layout_path)
                self._notify(f"pane widths reset to {left}/{centre}/{right} columns")
                return
            pane = os.environ.get("TMUX_PANE")
            if not pane:
                self._notify("pane resize needs tmux (TMUX_PANE is not set)")
                return
            self._tmux_client().resize_pane(pane, "L" if key == "[" else "R", RESIZE_STEP)
            save_current_tmux_widths(self._tmux_client(), self.layout_path)
        except (TmuxError, ValueError, OSError) as exc:
            self._notify(f"resize failed: {exc}")

    def _check_pane_drag(self) -> None:
        """Persist widths after a tmux border drag, which shows up as a change in this pane's width.

        The first observation only records the width, so starting up never writes.
        A collapse or a restore that leaves all three panes in place counts too, and
        saves the same widths again. Missing tmux is ignored: there is nothing to save.
        """
        if self.layout_path is None:
            return
        width, _rows = self._size()
        previous, self._pane_width = self._pane_width, width
        if previous is None or width == previous:
            return
        try:
            save_current_tmux_widths(self._tmux_client(), self.layout_path)
        except (TmuxError, ValueError, OSError):
            pass

    def _toggle_mouse(self) -> None:
        state = self.state
        state.mouse_enabled = not state.mouse_enabled
        sys.stdout.write(MOUSE_ON if state.mouse_enabled else MOUSE_OFF)
        sys.stdout.flush()
        if state.mouse_enabled:
            self._notify("mouse on: click and wheel work (hold Shift to select text)")
        else:
            self._notify("mouse off: terminal text selection works normally")

    # ----- mouse -----------------------------------------------------------

    def _pane(self) -> str | None:
        return self.mode if self.mode in ("left", "right") else None

    def _handle_mouse(self, event: MouseEvent) -> None:
        state = self.state
        cols, rows = self._size()
        hit = hit_test(state, cols, rows, event.col - 1, event.row - 1, pane=self._pane())
        if event.is_wheel_up or event.is_wheel_down:
            self._wheel(hit.kind, hit.index, -1 if event.is_wheel_up else 1)
            return
        if not event.is_left_press:
            return
        if state.dropdown_open:
            if hit.kind == "dropdown":
                self._apply_dropdown(hit.index)
            elif hit.kind == "button":
                state.dropdown_open = False
            elif hit.kind != "dropdown_edge":
                state.dropdown_open = False  # a click outside the dropdown closes it
            return
        if hit.kind == "collapse_left":
            self._toggle_side("left")
            return
        if hit.kind == "collapse_right":
            self._toggle_side("right")
            return
        if self.mode == "right":
            if hit.kind == "right_refresh":
                self.refresh_data()
                self._notify("refreshed")
            elif hit.kind == "right":
                state.focus = "right"
            return
        if hit.kind == "top":
            self.refresh_data()
            self._notify("refreshed")
        elif hit.kind == "button":
            self._open_dropdown()
        elif hit.kind == "item":
            self._click_item(hit.index)
        elif hit.kind in ("list_header", "list_blank"):
            state.focus = "list"
        elif hit.kind == "center":
            state.focus = "center"
        elif hit.kind == "right_refresh":
            state.focus = "right"
            self.refresh_data()
            self._notify("refreshed")
        elif hit.kind == "right":
            state.focus = "right"

    def _click_item(self, index: int) -> None:
        state = self.state
        state.focus = "list"
        state.selected = index
        state.transcript_scroll = 0
        if self.mode == "left" and index == 0:
            # In the tmux sidebar the [+ New Conversation] button launches on a single click.
            self._last_click = None
            self._activate(None)
            return
        now = time.monotonic()
        previous = self._last_click
        self._last_click = (now, index)
        if previous is not None and previous[1] == index and now - previous[0] <= DOUBLE_CLICK_SECONDS:
            self._last_click = None
            self._activate(visible_items(state)[index])

    def _wheel(self, kind: str, index: int, step: int) -> None:
        state = self.state
        if state.dropdown_open:
            if kind in ("dropdown", "dropdown_edge"):
                state.dropdown_cursor = min(max(0, state.dropdown_cursor + step), len(state.workspaces) - 1)
            return
        if kind == "center":
            self._scroll_transcript(-step * WHEEL_LINES)
        elif kind in ("item", "list_header", "list_blank", "button") and self.mode != "right":
            self._move_selection(step)

    # ----- launching -------------------------------------------------------

    def _activate(self, item: ConversationSummary | None) -> None:
        """Resume ``item`` (or start a new session when None) in the way this mode supports."""
        if self.mode == "left" and self.bridge is not None:
            self._switch_center(item)
            return
        if item is None:
            self._run_agy([], target_workspace(self.state))
        else:
            self._run_agy(["-r", item.conversation_id], item.workspace_path)

    def _switch_center(self, item: ConversationSummary | None) -> None:
        state = self.state
        known = [conv.conversation_id for conv in state.conversations]
        try:
            self.bridge.switch(item, target_workspace(state), known)  # type: ignore[union-attr]
        except (OSError, RuntimeError) as exc:
            self._notify(f"switch failed: {exc}")
            return
        title = item.title if item is not None else "new agy session"
        self._notify(f"centre pane: {title}")

    def _run_agy(self, args: list[str], workspace: str) -> None:
        """Run ``agy`` in the foreground with the terminal restored, then resume the TUI."""
        cwd = existing_dir(workspace)
        env = dict(os.environ, TERMUX_VERSION="1")
        error = ""
        self._leave_screen()
        try:
            subprocess.run(["agy", *args], cwd=cwd, env=env, check=False)
        except FileNotFoundError:
            error = "agy not found in PATH"
        except OSError as exc:
            error = f"agy failed to start: {exc.strerror or exc}"
        except KeyboardInterrupt:
            pass
        finally:
            self._enter_screen()
        self.refresh_data()
        if error:
            self._notify(error)

    def _open_window(self) -> None:
        """Open the same agy session in a detached xfce4-terminal window."""
        if not shutil.which("xfce4-terminal") or not os.environ.get("DISPLAY"):
            self._notify("o needs xfce4-terminal and $DISPLAY (run inside Termux:X11)")
            return
        item = selected_item(self.state)
        if item is None:
            args, workspace, title = [], target_workspace(self.state), "new session"
        else:
            args, workspace, title = ["-r", item.conversation_id], item.workspace_path, item.title
        cwd = existing_dir(workspace)
        command = [
            "xfce4-terminal",
            "--disable-server",
            f"--working-directory={cwd}",
            f"--title=agy: {title}",
            "-x",
            "agy",
            *args,
        ]
        try:
            subprocess.Popen(
                command,
                cwd=cwd,
                env=dict(os.environ, TERMUX_VERSION="1"),
                stdin=DEVNULL,
                stdout=DEVNULL,
                stderr=DEVNULL,
                start_new_session=True,
            )
        except OSError as exc:
            self._notify(f"could not open window: {exc.strerror or exc}")
            return
        self._notify(f"opened agy in a new window ({Path(cwd).name})")

    def _notify(self, text: str) -> None:
        self.state.message = text
        self._notice_until = time.monotonic() + NOTICE_SECONDS
